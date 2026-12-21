"""Edge-case battery: code paths the main smoke test never executes.

Run:  python -X utf8 edge_checks.py
"""

import json
import os
import shutil
import subprocess
import sys

# 控制台代码页不是我们能选的：中文 Windows 默认 cp936、西文 cp1252，而检查标签里
# 有 µ、°、≤ 和中文。一条检查都还没跑就 UnicodeEncodeError，等于把"你可以自己复跑"
# 这条路堵死——所以先把两个输出流设成"写不出来的字符用 ? 代替"，而不是崩。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import smoke_test as S  # noqa: E402

SANDBOX = os.path.join(HERE, "edge")
results = []


def check(label, cond, detail=""):
    ok = bool(cond)
    results.append((label, ok))
    print("%-5s %-42s %s" % ("PASS" if ok else "FAIL", label, str(detail)[:150]))


def main():
    shutil.rmtree(SANDBOX, ignore_errors=True)
    os.makedirs(SANDBOX, exist_ok=True)
    rpc = S.Rpc(S.PY, S.SERVER)
    rpc.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                               "clientInfo": {"name": "edge", "version": "1"}})
    rpc.notify("notifications/initialized")

    # 1) every export format the tool claims to support
    imp = rpc.tool("origin_import", {"path": os.path.join(HERE, "sample.dat")})
    ws = imp["worksheet"]
    p = rpc.tool("origin_plot", {"worksheet": ws, "plot_type": "line"})
    gr = p["graph"]
    for fmt, magic in (("svg", b"<"), ("pdf", b"%PDF"), ("tif", b"II*\x00"), ("emf", b"\x01\x00\x00\x00")):
        target = os.path.join(SANDBOX, "chart." + fmt)
        r = rpc.tool("origin_export", {"graph": gr, "path": target, "fmt": fmt})
        head = b""
        if os.path.isfile(target):
            with open(target, "rb") as fh:
                head = fh.read(8)
        check("export %s" % fmt, r.get("ok") and head.startswith(magic),
              (r.get("bytes"), head[:4], r.get("code")))

    # 2) inline data end to end (no file at all)
    fig = rpc.tool("origin_figure", {
        "columns": {"Dose": [0, 1, 2, 3, 4], "Response": [1.2, 4.1, 8.8, 12.2, 19.5]},
        "x": 1, "y": 2, "plot_type": "scatter", "output_dir": os.path.join(SANDBOX, "inline"),
        "x_title": "Dose (mg)", "y_title": "Response"})
    check("figure from inline columns", fig.get("ok") and fig.get("data", {}).get("rows") == 5,
          (fig.get("data", {}).get("rows"), fig.get("delivered"), fig.get("code")))

    # 3) address columns by label instead of index
    bylabel = rpc.tool("origin_plot", {"worksheet": ws, "x": "X", "y": "Y", "plot_type": "column"})
    check("plot by column label", bylabel.get("ok") and bylabel.get("y_columns") == [2],
          (bylabel.get("x_column"), bylabel.get("y_columns"), bylabel.get("code")))
    both = rpc.tool("origin_plot", {"worksheet": ws, "x": "X", "y": ["Y", "Y"],
                                    "plot_type": "line"})
    check("plot several labelled series", both.get("ok") and both.get("y_columns") == [2, 2]
          and both.get("plots_in_layer") == 2,
          (both.get("y_columns"), both.get("plots_in_layer"), both.get("code")))
    badlabel = rpc.tool("origin_plot", {"worksheet": ws, "x": "nope", "y": "Y"})
    check("unknown label lists real ones", badlabel.get("code") == "bad_column"
          and "X" in str(badlabel.get("message")), badlabel.get("message"))

    # 4) error branches that must be clean, not internal_error
    bs = rpc.tool("origin_style", {"graph": gr, "series": 9, "color": "#000"})
    check("style bad series", bs.get("code") == "bad_series", bs.get("code"))
    bl = rpc.tool("origin_style", {"graph": gr, "layer": 7, "x_title": "z"})
    check("style bad layer", bl.get("code") == "bad_layer", bl.get("code"))
    nf = rpc.tool("origin_fit", {"worksheet": ws, "kind": "nlfitsing", "func": "totally_bogus_fn"})
    check("bogus fit function", nf.get("code") == "fit_function_unavailable", nf.get("code"))
    vwbad = rpc.tool("origin_view", {"graph": "gr-99999"})
    check("view refuses unknown handle", vwbad.get("ok") is False
          and vwbad.get("code") == "graph_not_found", vwbad.get("code"))
    exbad = rpc.tool("origin_export", {"graph": "gr-99999",
                                       "path": os.path.join(SANDBOX, "wrong.png")})
    check("export refuses unknown handle", exbad.get("ok") is False
          and not os.path.isfile(os.path.join(SANDBOX, "wrong.png")), exbad.get("code"))
    check("write unequal lengths rejected", rpc.tool("origin_write", {"columns": {"a": [1, 2], "b": [1]}}).get("code")
          == "bad_arguments", "bad_arguments")
    strcol = rpc.tool("origin_write", {"columns": {"a": ["x", "y"]}})
    check("non-numeric data gives clean error", strcol.get("code") == "bad_arguments"
          and "a" in str(strcol.get("message")), (strcol.get("code"), str(strcol.get("message"))[:60]))
    # 0.4.22: an unrecognised argument is now REFUSED. Tolerating it meant a
    # misspelled key ("colour" for "color", "xscale" for "x_scale") reached the
    # engine, matched nothing, and changed nothing while the call looked successful.
    unknown = rpc.tool("origin_status", {"wat": 1})
    check("unknown extra param refused", unknown.get("code") == "unknown_arguments",
          (unknown.get("code"), str(unknown.get("message"))[:70]))

    # 5) CJK + spaces in the data path (Origin/LabTalk historically choke here)
    hard = os.path.join(SANDBOX, "中文 目录 with spaces")
    os.makedirs(hard, exist_ok=True)
    hard_dat = os.path.join(hard, "数据 表.dat")
    shutil.copyfile(os.path.join(HERE, "sample.dat"), hard_dat)
    cjk = rpc.tool("origin_import", {"path": hard_dat})
    check("import from CJK+space path", cjk.get("rows") == 24, (cjk.get("rows"), cjk.get("code")))
    cfig = rpc.tool("origin_figure", {"source": hard_dat,
                                      "output_dir": os.path.join(hard, "输出 out"),
                                      "x_title": "时间 (s)", "y_title": "信号 (mV)"})
    files = cfig.get("delivered", {})
    check("deliver into CJK+space dir", cfig.get("ok") and all(
        os.path.isfile(v) for v in files.values()), files or cfig.get("message", "")[:80])

    # 6) xlsx round trip
    try:
        import openpyxl
        wbk = openpyxl.Workbook()
        sh = wbk.active
        sh.title = "First"
        sh.append(["Temp", "Value"])
        for i in range(20):
            sh.append([i * 1.0, (i ** 0.5) * 3])
        extra = wbk.create_sheet("Second")
        extra.append(["P", "Q"])
        for i in range(6):
            extra.append([100.0 + i, 200.0 + i])
        xp = os.path.join(SANDBOX, "data.xlsx")
        wbk.save(xp)
        xr = rpc.tool("origin_import", {"path": xp})
        check("import xlsx", xr.get("rows") == 20 and xr.get("cols") == 2,
              (xr.get("rows"), xr.get("cols"), xr.get("code")))
        # 0.4.24: the second sheet is reachable by NAME (Origin's sel= takes the name;
        # a numeric index imports 0 rows). Before this there was no way at all.
        xr2 = rpc.tool("origin_import", {"path": xp, "sheet": "Second"})
        got2 = rpc.tool("origin_read_sheet", {"worksheet": xr2.get("worksheet"), "rows": 8})
        col2 = (got2.get("columns") or [{}])[1]
        vals2 = (got2.get("sample") or {}).get(col2.get("name")) or []
        check("import the second sheet by name",
              xr2.get("ok") is True
              and any(isinstance(v, (int, float)) and v >= 200 for v in vals2),
              (xr2.get("rows"), col2.get("name"), vals2[:4]))
        check("the multi-sheet warning names what was imported and how to get the other",
              any("sheet=" in w for w in (xr2.get("warnings") or [])),
              xr2.get("warnings"))
        xr3 = rpc.tool("origin_import", {"path": xp, "sheet": "NoSuchSheet"})
        check("an unknown sheet name is sheet_not_found, not an empty import",
              xr3.get("code") == "sheet_not_found", xr3.get("code"))
    except ImportError:
        print("SKIP  import xlsx (openpyxl not installed in this venv)")

    # 7) formula that creates a brand-new column
    fx = rpc.tool("origin_formula", {"worksheet": ws, "col": 3, "formula": "Col(2)*2", "label": "Doubled"})
    check("formula creates new column", fx.get("ok") and fx.get("computed_rows") == 24,
          (fx.get("computed_rows"), fx.get("code"), fx.get("message", "")[:60]))

    # 8) big table: 5000 rows through write_block
    rows = [[float(i), float(i * i % 977), float((i * 7) % 311)] for i in range(5000)]
    t0 = time.time()
    big = rpc.tool("origin_write", {"headers": ["i", "a", "b"], "rows": rows})
    dt = time.time() - t0
    check("5000x3 block write", big.get("rows") == 5000 and big.get("cols") == 3,
          "%d rows in %.1fs" % (big.get("rows") or 0, dt))
    bigplot = rpc.tool("origin_plot", {"worksheet": big["worksheet"], "x": 1, "y": 2})
    check("plot big table", bigplot.get("ok") and (bigplot.get("x_axis_to") or 0) >= 4990,
          (bigplot.get("x_axis_to"), bigplot.get("code")))

    # 9) open a project we saved earlier, then exit and reconnect in one process
    saved = (fig.get("project") or {}).get("path")
    if saved and os.path.isfile(saved):
        op = rpc.tool("origin_open", {"path": saved})
        check("reopen saved opju", op.get("ok") and len(op.get("open_pages", [])) >= 1,
              (op.get("open_pages"), op.get("code")))
    bad_open = rpc.tool("origin_open", {"path": os.path.join(SANDBOX, "nope.opju")})
    check("open missing file", bad_open.get("code") == "file_not_found", bad_open.get("code"))

    ex = rpc.tool("origin_exit", {})
    after = rpc.tool("origin_status", {}, timeout=200)
    check("exit then auto-reconnect", ex.get("exited") and after.get("connected") is True,
          (ex.get("exited"), after.get("connected"), after.get("code")))

    # 9a) batch export against a fresh (empty) project and then a real one.
    no = rpc.tool("origin_export", {"path": os.path.join(SANDBOX, "all_empty"),
                                    "all_graphs": True}, timeout=120)
    check("export_all on empty project -> no_graphs", no.get("code") == "no_graphs",
          (no.get("code"), str(no.get("message"))[:60]))
    imp = rpc.tool("origin_import", {"path": os.path.join(HERE, "sample.dat")}, timeout=200)
    pl = rpc.tool("origin_plot", {"worksheet": imp["worksheet"], "x": 1, "y": 2}, timeout=200)
    pl2 = rpc.tool("origin_plot", {"worksheet": imp["worksheet"], "x": 1, "y": 2,
                                   "plot_type": "scatter"}, timeout=200)
    batch = rpc.tool("origin_export", {"path": os.path.join(SANDBOX, "all_out"),
                                       "all_graphs": True, "fmt": "png"}, timeout=240)
    items = batch.get("exported") or []
    ok_files = [i for i in items if os.path.isfile(i.get("file", ""))]
    check("export_all writes every graph page (two pages, two files)",
          batch.get("ok") is True and len(items) == 2 and len(ok_files) == 2
          and {i.get("graph") for i in items} == {pl.get("graph_page"), pl2.get("graph_page")},
          (batch.get("code"), len(items), len(ok_files),
           [i.get("graph") for i in items]))

    # 9b) a page whose target is unwritable lands in `failed` without dragging
    # the batch down. The plotted page's name is known from the plot response.
    import stat as _stat
    page_name = pl.get("graph_page") or "Graph1"
    other_page = pl2.get("graph_page") or "Graph2"
    fail_dir = os.path.join(SANDBOX, "all_fail")
    os.makedirs(fail_dir, exist_ok=True)
    blocker = os.path.join(fail_dir, page_name + ".png")
    with open(blocker, "wb") as fh:
        fh.write(b"placeholder")
    os.chmod(blocker, _stat.S_IREAD)
    try:
        bf = rpc.tool("origin_export", {"path": fail_dir, "all_graphs": True}, timeout=240)
        failed = bf.get("failed") or []
        exported = bf.get("exported") or []
        check("export_all reports exactly the blocked page",
              bf.get("ok") is True and [f.get("graph") for f in failed] == [page_name]
              and failed[0].get("code") == "target_locked",
              (bf.get("code"), [(f.get("graph"), f.get("code")) for f in failed]))
        check("the other page is still exported and on disk",
              [i.get("graph") for i in exported] == [other_page]
              and os.path.isfile(exported[0].get("file", "")),
              [(i.get("graph"), os.path.isfile(i.get("file", ""))) for i in exported])
        check("proof_level degrades to partial (not unverified)",
              bf.get("proof_level") == "partial", bf.get("proof_level"))
    finally:
        os.chmod(blocker, _stat.S_IWRITE)

    rpc.tool("origin_close_pages", {"kind": "graph"}, timeout=120)

    # 9b) matrix arg validation happens before any COM work, so a garbage grid
    # must come back as named bad_arguments even when Origin is wedged.
    bad = rpc.tool("origin_matrix", {"rows": [[1, 2], [3, "x"]]}, timeout=60)
    check("matrix text cell -> bad_arguments",
          bad.get("code") == "bad_arguments" and bad.get("ok") is False,
          (bad.get("code"), str(bad.get("message"))[:60]))
    bad = rpc.tool("origin_matrix", {"rows": [[1, 2]], "xy_range": "0 1 0 1"}, timeout=60)
    check("matrix string xy_range -> bad_arguments",
          bad.get("code") == "bad_arguments", (bad.get("code"), str(bad.get("message"))[:60]))
    bad = rpc.tool("origin_matrix", {"rows": [[1, 2]], "xy_range": [0, 1, 0]}, timeout=60)
    check("matrix 3-value xy_range -> bad_arguments",
          bad.get("code") == "bad_arguments", (bad.get("code"), str(bad.get("message"))[:60]))

    # 9c) MCP cancellation end-to-end: a tools/call queued behind a slow one is
    # cancelled by notifications/cancelled and answered with -32800, and the
    # bridge serves normally afterwards.
    def send_call(cid, name, args):
        rpc.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": cid, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}}) + "\n")
        rpc.p.stdin.flush()

    def wait_reply(cid, timeout=40):
        t0 = time.time()
        while time.time() - t0 < timeout:
            with rpc.lock:
                for raw in rpc.lines:
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if msg.get("id") == cid:
                        return msg
            time.sleep(0.05)
        return None

    slow_id = rpc.id + 1
    rpc.id = slow_id
    send_call(slow_id, "origin_labtalk", {"script": "sec -p 3"})
    time.sleep(0.2)
    queued_id = rpc.id + 1
    rpc.id = queued_id
    send_call(queued_id, "origin_status", {})
    time.sleep(0.1)
    rpc.notify("notifications/cancelled", {"requestId": queued_id})
    cancelled_reply = wait_reply(queued_id)
    check("queued call cancelled -> -32800",
          isinstance(cancelled_reply, dict)
          and (cancelled_reply.get("error") or {}).get("code") == -32800,
          cancelled_reply)
    slow_reply = wait_reply(slow_id, timeout=60)
    check("the blocking call still returns a result",
          isinstance(slow_reply, dict) and "result" in slow_reply, slow_reply)
    recovered = None
    t0 = time.time()
    while time.time() - t0 < 25:
        st = rpc.tool("origin_status", {}, timeout=30)
        if st.get("code") != "origin_busy":
            recovered = st
            break
        time.sleep(1)
    check("bridge serves again after a cancellation",
          recovered is not None and recovered.get("connected") is True, recovered)

    rpc.close()

    # 9d) COM wrapper release proof: attach from this process, create page
    # wrappers, detach on the COM worker, then read originpro's own counter.
    # before > 0 and after == 0 means the wrappers really were collected (their
    # __del__ ran) — not just dropped from our handle table.
    OL = S.originlab
    try:
        OL._session_lock_release()          # the dead server's lock: no-op or stale
    except Exception:
        pass
    try:
        OL.call(lambda: OL.origin().path(), timeout=180)
        imp = OL.import_file(os.path.join(HERE, "sample.dat"))
        OL.plot(imp["worksheet"], 1, 2)
        OL.plot(imp["worksheet"], 1, 2)
        before = OL._com_object_count()
        OL.call(OL._reset_connection, timeout=30)
        after = OL._com_object_count()
        stats = list(OL._release_stats)
        check("reset collects every COM page wrapper",
              isinstance(before, int) and before > 0 and after == 0,
              (before, after, stats[-1:] if stats else []))
        check("the collecting reset ran on the COM worker",
              bool(stats) and stats[-1].get("thread") == OL._thread.ident,
              stats[-1:] if stats else [])
    finally:
        # This harness attached to an instance it did not start, so cleanup is
        # explicit and forced; verify it is gone before the teardown test below.
        try:
            OL.exit_origin(force=True)
        except Exception as exc:
            check("release-probe cleanup exit", False, repr(exc)[:120])
            try:
                OL.reclaim(include_orphans=True)
            except Exception:
                pass

    # 10) 0.4.23: the read-back layer, the handle lifecycle and the named refusals.
    #     Each of these was a measured "answered ok while doing something else"
    #     (or "refused something legitimate") on the 0.4.22 tree.
    #     The harness above was closed by the COM-release probe, so this block starts
    #     its own server (same shape: a real stdio MCP client).
    rpc = S.Rpc(S.PY, S.SERVER)
    peek = rpc.tool("origin_write", {"columns": {"x": [1.0, 2.0, 3.0],
                                                 "y": [3.0, 4.0, 5.0]}})
    pws = peek.get("worksheet")
    popt = rpc.tool("origin_plot", {"worksheet": pws, "x": 1, "y": 2, "plot_type": "line"})
    pgr = popt.get("graph")
    badcolor = rpc.tool("origin_style", {"graph": pgr, "color": "notacolor"})
    check("style refuses a colour name Origin would paint black",
          badcolor.get("code") == "bad_arguments", (badcolor.get("code"),
                                                    str(badcolor.get("message"))[:70]))
    rng = rpc.tool("origin_style", {"graph": pgr, "transparency": 101})
    check("style refuses an out-of-range transparency",
          rng.get("code") == "bad_arguments", rng.get("code"))
    good = rpc.tool("origin_style", {"graph": pgr, "color": "lightblue",
                                     "transparency": 0, "symbol_interior": 0})
    check("style verifies lightblue (Origin's own setter made it black)",
          good.get("ok") is True and bool((good.get("applied") or [])), good.get("applied"))
    check("style reports failed rather than applied when the readback differs",
          all("wanted" in f for f in (good.get("failed") or [])), good.get("failed"))

    # _layer_count used to stop at 16 and inspect at 8; both are wrong answers to
    # "how many layers is this figure".
    grows = [rpc.tool("origin_layer", {"graph": pgr, "layer_type": 6}) for _ in range(10)]
    last = grows[-1]
    check("10 inset layers all report growth", (last.get("layers_after") or 0) > 8,
          (grows[0].get("layers_before"), last.get("layers_after")))
    check("a repeated layer type still counts as verified (RightY1/Inset1)",
          all(g.get("proof_level") == "verified" for g in grows),
          [g.get("proof_level") for g in grows])
    deep = rpc.tool("origin_inspect", {"graph": pgr})
    check("inspect lists every layer it counts",
          deep.get("layer_count") == len(deep.get("layers") or [])
          and deep.get("layer_count") == last.get("layers_after"),
          (deep.get("layer_count"), len(deep.get("layers") or []), last.get("layers_after")))
    check("inspect does not report Origin's unset-title token as a title",
          deep.get("axis_titles_unset") is not None
          or all("%(?" not in str(l.get("x_title")) for l in (deep.get("layers") or [])),
          deep.get("axis_titles_unset"))

    # read_sheet by NAME: after origin_open the handle table is (correctly) empty, and
    # there was no way at all to reach the sheets that came with the project.
    sheet_name = peek.get("name") or "Sheet1"
    by_name = rpc.tool("origin_read_sheet", {"worksheet": sheet_name, "rows": 3})
    check("read_sheet resolves a sheet by name", by_name.get("ok") is True
          and by_name.get("rows") == 3, (by_name.get("code"), by_name.get("message")))
    by_handle = rpc.tool("origin_read_sheet", {"worksheet": "ws-999"})
    check("a stale handle is refused by name, not by COM",
          by_handle.get("code") == "worksheet_not_found", by_handle.get("code"))

    # 0.4.24: fit/formula honesty. Each of these was measured wrong on the 0.4.23 tree.
    fit_sheet = rpc.tool("origin_write", {"columns": {
        "x": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0],
        "y": [0.5 + 3.0 * (2.718281828459045 ** (-((i - 5) ** 2) / 2.0)) for i in
              [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0]]}})
    fws = fit_sheet.get("worksheet")
    bounded = rpc.tool("origin_fit", {"worksheet": fws, "x": 1, "y": 2, "kind": "gauss",
                                      "bounds": {"y0": [1.0, None]}})
    cons = bounded.get("constraints") or []
    bound = next((c for c in cons if c.get("action") == "bounds"), {})
    check("nonlinear bounds really switch on (lbon flag + value)",
          bound.get("ok") is True and (bound.get("readback") or {}).get("lower_on"),
          bound)
    unknown = rpc.tool("origin_fit", {"worksheet": fws, "x": 1, "y": 2, "kind": "gauss",
                                      "fixed": {"nope": 1.0}})
    bad = next((c for c in (unknown.get("constraints") or [])
                if c.get("param") == "nope"), {})
    check("a parameter Origin does not know is reported as failed, not ok",
          bad.get("ok") is False and bool(bad.get("why")), bad)
    # Straight-line data fitted with a Gauss: Origin burns every iteration and does not
    # converge; that used to come back as a plain success with a flattering r².
    liney = rpc.tool("origin_write", {"columns": {"x": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
                                                  "y": [2.0, 4.0, 6.0, 8.0, 10.0, 12.0]}})
    noconv = rpc.tool("origin_fit", {"worksheet": liney.get("worksheet"), "x": 1, "y": 2,
                                     "kind": "gauss"})
    check("an unconverged fit is reported, not sold as success",
          noconv.get("converged") is False and bool(noconv.get("warnings"))
          and noconv.get("proof_level") == "unverified",
          (noconv.get("converged"), noconv.get("fit_status"), noconv.get("warnings")))
    report = rpc.tool("origin_fit", {"worksheet": fws, "x": 1, "y": 2, "kind": "gauss",
                                     "make_report": True})
    check("make_report actually produces report pages and names them",
          bool(report.get("report_pages")), report.get("report_pages") or report.get("code"))
    # A y column of text: previously a "successful" fit full of nulls.
    texty = rpc.tool("origin_write", {"headers": ["x", "label"],
                                      "rows": [[1.0, "a"], [2.0, "b"], [3.0, "c"]]})
    fittext = rpc.tool("origin_fit", {"worksheet": texty.get("worksheet"), "x": 1, "y": 2,
                                      "kind": "linear"})
    check("a text y column is fit_no_data, not a null success",
          fittext.get("code") == "fit_no_data", fittext.get("code"))

    # formula: setting it must recalculate once, and re-setting the same one must not
    # be reported as "Origin may not have run it".
    fx = rpc.tool("origin_write", {"columns": {"a": [1.0, 2.0, 3.0]}})
    f1 = rpc.tool("origin_formula", {"worksheet": fx.get("worksheet"), "col": 2,
                                     "formula": "Col(1)*2", "label": "twice"})
    check("setting a formula recalculates the column", f1.get("recalculated") is True
          and f1.get("first") == 2.0, (f1.get("recalculated"), f1.get("first")))
    f2 = rpc.tool("origin_formula", {"worksheet": fx.get("worksheet"), "col": 2,
                                     "formula": "Col(1)*2"})
    check("re-setting the same formula is not a false alarm",
          f2.get("proof_level") == "verified", (f2.get("proof_level"), f2.get("warnings")))
    check("the previous formula is read back, not assumed empty",
          f2.get("previous_formula") == "Col(1)*2", f2.get("previous_formula"))

    # 0.4.25: the export evidence itself. A prefix is not proof — a truncated file and an
    # HTML error page both used to pass. Each format gets a structural fact checked.
    ev = rpc.tool("origin_write", {"columns": {"x": [1.0, 2.0, 3.0, 4.0],
                                               "y": [2.5, 4.1, 9.2, 16.3]}})
    evp = rpc.tool("origin_plot", {"worksheet": ev.get("worksheet"), "x": 1, "y": 2})
    evg = evp.get("graph")
    exdir = os.path.join(SANDBOX, "formats")
    os.makedirs(exdir, exist_ok=True)
    for fmt, tail in (("png", b"IEND"), ("pdf", b"%%EOF"), ("svg", b"</svg>"),
                      ("jpg", b"\xff\xd9")):
        tgt = os.path.join(exdir, "fig.%s" % fmt)
        got = rpc.tool("origin_export", {"graph": evg, "path": tgt, "fmt": fmt})
        with open(tgt, "rb") as fh:
            body = fh.read()
        check("a real %s export is verified AND has the structure we check" % fmt,
              got.get("ok") is True and tail in body, (got.get("ok"), got.get("code"),
                                                       len(body)))
        # Now truncate it and export again over the same path: the write is refused
        # because the bytes did not change, which is a different check. Truncate a copy
        # and verify it directly through the same engine function instead.
        half = os.path.join(exdir, "half.%s" % fmt)
        with open(half, "wb") as fh:
            fh.write(body[: len(body) // 2])
        info = S.originlab._verify_file(half)
        check("a truncated %s is refused by the verifier" % fmt, info["ok"] is False, info)
        html = os.path.join(exdir, "page.%s" % fmt)
        with open(html, "wb") as fh:
            fh.write(b"<!DOCTYPE html><html><body>" + b"x" * 3000 + b"</body></html>")
        info2 = S.originlab._verify_file(html)
        check("an HTML page at a .%s path is refused" % fmt, info2["ok"] is False, info2)

    view = rpc.tool("origin_view", {"graph": evg, "width": 900})
    check("view reports the width it actually used",
          view.get("width") == 900 and view.get("width_applied") is True,
          (view.get("width"), view.get("width_applied"), view.get("dimensions")))
    check("and the picture really is that wide",
          bool(view.get("dimensions")) and abs(int(view["dimensions"][0]) - 900) <= 18,
          view.get("dimensions"))

    # .opj cannot be written by Origin 2024; that must be a named refusal, not a
    # permission hint.
    legacy = rpc.tool("origin_save_project", {"path": os.path.join(SANDBOX, "old.opj")})
    check("saving a legacy .opj is refused by name",
          legacy.get("code") == "legacy_format", (legacy.get("code"),
                                                  str(legacy.get("message"))[:70]))
    proj = rpc.tool("origin_save_project", {"path": os.path.join(SANDBOX, "new.opju")})
    check("a real .opju save is verified against its signature",
          proj.get("saved") is True and proj.get("proof_level") == "verified",
          (proj.get("saved"), proj.get("proof_level"), proj.get("code")))

    # dates="iso" on a column that Origin really typed as a date.
    dstamp = rpc.tool("origin_write", {"columns": {"day": [45292.0, 45293.0, 45294.5]}})
    rpc.tool("origin_labtalk", {"script": "wks.col1.setformat(4, 4, 4, 0);"})
    raw_read = rpc.tool("origin_read_sheet", {"worksheet": dstamp.get("worksheet"),
                                              "rows": 5})
    iso_read = rpc.tool("origin_read_sheet", {"worksheet": dstamp.get("worksheet"),
                                              "rows": 5, "dates": "iso"})
    check("dates=raw leaves the serial alone",
          (raw_read.get("sample") or {}).get("day", [None])[0] == 45292.0,
          (raw_read.get("sample") or {}).get("day"))
    check("dates=iso never invents a conversion for a non-date column",
          (iso_read.get("sample") or {}).get("day", [None])[0] == 45292.0
          or "dates_converted" in iso_read,
          ((iso_read.get("sample") or {}).get("day"), iso_read.get("dates_converted")))
    check("an unknown dates value is refused",
          rpc.tool("origin_read_sheet", {"worksheet": dstamp.get("worksheet"),
                                         "dates": "excel"}).get("code") == "bad_arguments")

    # 0.4.26: inspect answers "which book has my numbers" without a second round trip.
    ins = rpc.tool("origin_inspect", {})
    books = ins.get("books") or []
    check("inspect lists every worksheet with its columns",
          bool(books) and all(s.get("columns") is not None
                              for b in books for s in b.get("sheets") or []),
          [b.get("book") for b in books])
    flat = [(b.get("book"), s.get("name"), c.get("name"), c.get("kind"))
            for b in books for s in b.get("sheets") or [] for c in s.get("columns") or []]
    check("and the kinds are real ones", all(k in ("numeric", "text", "mixed", "empty", "code")
                                             for _b, _s, _n, k in flat), flat[:6])
    check("a text column is not called numeric",
          any(k == "text" for _b, _s, _n, k in flat), flat[:8])

    # 0.4.27: three plot types that Origin can really draw, verified by looking at the
    # exported picture (plotxy answers True for ids it draws nothing for, so the return
    # value alone proves nothing).
    nt = rpc.tool("origin_write", {"columns": {"x": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
                                               "y": [2.0, 4.0, 3.0, 5.0, 4.5, 6.0]}})
    nth = nt.get("worksheet")
    for kind, expect in (("box", "category"), ("horizontal_bar", None),
                         ("scatter_arrow", None)):
        got = rpc.tool("origin_plot", {"worksheet": nth, "x": 1, "y": 2,
                                       "plot_type": kind})
        check("%s really draws a series" % kind,
              got.get("ok") is True and (got.get("plots_in_layer") or 0) >= 1,
              (got.get("code"), got.get("plots_in_layer")))
        if expect:
            check("%s reports its X axis as a category axis" % kind,
                  got.get("x_axis_kind") == expect, got.get("x_axis_kind"))
    # A box plot's axis is categorical, so the "axis span must match the data" guard
    # must not call a correct box plot empty (measured 2026-12-03: it did).
    check("a box plot is not rejected as an empty chart",
          rpc.tool("origin_plot", {"worksheet": nth, "x": 1, "y": 2,
                                   "plot_type": "box"}).get("code") is None,
          rpc.tool("origin_plot", {"worksheet": nth, "x": 1, "y": 2,
                                   "plot_type": "box"}).get("code"))
    # add_plot has no box/horizontal/arrow letter: asking for one on a multi-series
    # call must be refused, not silently drawn as a plain series.
    multi = rpc.tool("origin_plot", {"worksheet": nth, "x": 1, "y": [2, 1],
                                     "plot_type": "box"})
    check("box on a multi-series call is refused by name",
          multi.get("code") == "plot_type_needs_single_series", multi.get("code"))

    # 0.4.29: a real-machine audit found place_layer wrote the AXIS range properties
    # (layerN.x.from/to), so the layer never moved, data fell outside the new range and
    # vanished while plots_in_layer still said 1, and reading the same wrong properties
    # back "verified" it. Three assertions now: the rectangle moved, the axis did NOT,
    # and the series is still there.
    lp = rpc.tool("origin_plot", {"worksheet": nth, "x": 1, "y": 2,
                                  "plot_type": "horizontal_bar"})
    lp_graph = lp.get("graph")
    placed = rpc.tool("origin_layer_place", {"graph": lp_graph, "layer": 0,
                                             "position": [12, 10, 88, 48]})
    pos = placed.get("position") or {}
    check("place_layer reports a verified move", placed.get("proof_level") == "verified",
          placed.get("code") or placed.get("proof_level"))
    rb = pos.get("readback") or {}
    check("the layer rectangle really moved (left/width/top/height)",
          abs((rb.get("left") or -1) - 12) < 1 and abs((rb.get("width") or -1) - 76) < 1
          and abs((rb.get("top") or -1) - 52) < 1 and abs((rb.get("height") or -1) - 38) < 1,
          rb)
    check("moving the layer did NOT change the axis ranges",
          pos.get("axes_moved") is False,
          (pos.get("axes_before"), pos.get("axes_after")))
    check("the series survived the move", (pos.get("plots_after") or 0) >= 1, pos)
    check("a bad rect is refused by name",
          rpc.tool("origin_layer_place", {"graph": lp_graph, "layer": 0,
                                          "position": [90, 10, 12, 48]}).get("code")
          == "bad_arguments",
          rpc.tool("origin_layer_place", {"graph": lp_graph, "layer": 0,
                                          "position": [90, 10, 12, 48]}).get("code"))

    # 0.4.29: dates="iso" never converted anything before — the D label it keyed on is
    # always "" in originpro 1.1.15. It now reads the column's real data format.
    # The format must be set BEFORE the values: measured 2026-12-21, changing an existing
    # numeric column to a date format wipes its values in Origin itself (LabTalk
    # col(1)[1] reads nan), so the date serials are assigned after the format is set.
    dsheet = rpc.tool("origin_write", {"columns": {"day": [1.0, 1.0], "v": [1.0, 2.0]}})
    dh = dsheet.get("worksheet")
    rpc.tool("origin_labtalk", {"script": "wks.col1.format=4; col(1)={45292,45293.5};"})
    iso = rpc.tool("origin_read_sheet", {"worksheet": dh, "rows": 5, "dates": "iso"})
    sample = iso.get("sample") or {}
    check("dates=iso converts a real date column to ISO",
          sample.get("day") == ["2024-01-01", "2024-01-02T12:00:00"], sample.get("day"))
    check("dates=iso says which columns and which format",
          (iso.get("dates_converted") or {}).get("day") == "date", iso.get("dates_converted"))
    check("dates=iso keeps the raw serials too",
          (iso.get("sample_raw") or {}).get("day") == [45292.0, 45293.5], iso.get("sample_raw"))
    check("dates=iso leaves a non-date column alone", sample.get("v") == [1.0, 2.0],
          sample.get("v"))

    # 0.4.29: style()'s token cleanup used to run `xb.text$=""`, which is the ACTIVE
    # window's property — it cleared another graph's real X title. It now goes through
    # the layer object.
    ga = rpc.tool("origin_plot", {"worksheet": nth, "x": 1, "y": 2, "plot_type": "line"})
    rpc.tool("origin_style", {"graph": ga.get("graph"), "x_title": "KEEPME"})
    gb = rpc.tool("origin_plot", {"worksheet": nth, "x": 1, "y": 2, "plot_type": "box"})
    # Activate A, then style B without an x_title: A must keep its title.
    rpc.tool("origin_labtalk", {"script": "win -a %s;" % ga.get("graph_page")
                                if ga.get("graph_page") else ""})
    rpc.tool("origin_style", {"graph": gb.get("graph"), "y_title": "RESP"})
    check("styling one graph does not clear another graph's X title",
          rpc.tool("origin_inspect", {"graph": ga.get("graph")})
          .get("layers", [{}])[0].get("x_title") == "KEEPME",
          rpc.tool("origin_inspect", {"graph": ga.get("graph")})
          .get("layers", [{}])[0].get("x_title"))

    closed_sheet = rpc.tool("origin_close_pages", {"kind": "worksheet", "names": [sheet_name]})
    check("close_pages accepts the sheet name the other tools hand out",
          sheet_name in (closed_sheet.get("closed_matched_by") or {}).values(),
          (closed_sheet.get("closed"), closed_sheet.get("closed_matched_by")))
    no_handle = rpc.tool("origin_read_sheet", {"worksheet": pws})
    check("a closed worksheet's handle is dropped from the table",
          no_handle.get("code") == "worksheet_not_found", no_handle.get("code"))
    rpc.close()

    # 11) the node launcher shipped in bin/ must actually start the server
    node = shutil.which("node")
    if node:
        mjs = os.path.join(HERE, "bin", "origin-bridge.mjs")
        proc = subprocess.Popen([node, mjs], cwd=HERE, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "node", "version": "1"}}}) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            info = json.loads(line)["result"]["serverInfo"]
            check("bin/origin-bridge.mjs launcher", info.get("name") == "origin-bridge", info)
        except Exception as exc:
            check("bin/origin-bridge.mjs launcher", False, repr(exc)[:120])
        finally:
            proc.kill()
    else:
        print("SKIP  node launcher (node not on PATH)")

    # 11) teardown regression: a client that exits gracefully must close its own
    # windowless Origin without parking the "正由另一个程序控制" box on screen.
    # The child attaches like a real session, then just ends; its atexit has to
    # drop the COM refs BEFORE the close request, or the box shows up here.
    child = (
        "import os, sys, time\n"
        "sys.path.insert(0, os.environ['BRIDGE_DIR'])\n"
        "import originlab\n"
        "originlab.call(lambda: originlab.origin().path())\n"
        "time.sleep(0.5)\n"
        "rows = originlab._process_rows() or []\n"
        "ours = [r['pid'] for r in rows if r['pid'] in originlab._started_pids and not r['window']]\n"
        "print('PID %d' % ours[0] if ours else 'PID NONE', flush=True)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", child], env=dict(os.environ, BRIDGE_DIR=HERE),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8")
    target = None
    boxes = []
    gone = False
    t0 = time.time()
    try:
        for line in proc.stdout:
            if line.startswith("PID "):
                target = int(line.split()[1]) if line.split()[1] != "NONE" else None
                break
        while target and time.time() - t0 < 30:
            rr = S.originlab._process_rows() or []
            if not any(r["pid"] == target for r in rr):
                gone = True
                break
            boxes.extend(b["body"].replace("\n", " ")[:44]
                         for b in S.originlab._busy_dialogs(target))
            time.sleep(0.4)
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    check("teardown 关得快且全程无 busy 弹窗",
          gone and not boxes and target is not None,
          (target, gone, boxes[:2]))

    # Same teardown as smoke_test: reclaim only the windowless instances this run
    # started; an older one may belong to a live dsh session.
    late = [r for r in S.originlab._process_rows()
            if not r["window"] and str(r.get("started") or "") >= S.STARTED_AT]
    for row in late:
        S.originlab._close_pid(row["pid"], row.get("started", ""))
    left = [r for r in S.originlab._process_rows()
            if not r["window"] and str(r.get("started") or "") >= S.STARTED_AT]
    check("run leaves no Origin instance", not left, left)

    # Only now compute failures: this used to run before the final check, so a
    # failing teardown still exited 0.
    bad = [n for n, ok in results if not ok]
    print("\n%d/%d passed" % (len(results) - len(bad), len(results)))
    if bad:
        print("FAILED:", ", ".join(bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
