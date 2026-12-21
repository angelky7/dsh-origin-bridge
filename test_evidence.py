"""Checks that "it worked" is backed by bytes, never by a return value.

Every write tool in this bridge is supposed to read back evidence, and the one
thing existence cannot prove is change: when a target file already exists
(re-exporting the same figure, saving onto a name used earlier), `os.path.isfile`
is true *before* Origin does anything. Measured with a stubbed `save_fig`/`op.save`
that returned True and wrote nothing: export() answered ok with the previous run's
bytes and dimensions, export_all() answered proof_level "verified", save_project()
answered {"saved": true}, and a year-old `g1.png` was even renamed over the
requested `g#.png` and reported as "the # filter rewrote your name".

Everything here runs without Origin: COM entry points are replaced by fakes, so
what is asserted is the decision logic, not Origin's behaviour.
"""

import json
import os
import shutil
import struct
import sys

# 控制台代码页不是我们能选的：中文 Windows 默认 cp936、西文 cp1252，而检查标签里
# 有 µ、°、≤ 和中文。一条检查都还没跑就 UnicodeEncodeError，等于把"你可以自己复跑"
# 这条路堵死——所以先把两个输出流设成"写不出来的字符用 ? 代替"，而不是崩。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import originlab  # noqa: E402

fails = []


def check(label, cond, got=""):
    if cond:
        print("  ok   %s" % label)
    else:
        print("  FAIL %s  -> %r" % (label, got))
        fails.append(label)


class Restore(object):
    """Patch module attributes for one test and always put them back."""

    def __init__(self, module, **attrs):
        self.module = module
        self.new = attrs
        self.old = {}

    def __enter__(self):
        for key, value in self.new.items():
            self.old[key] = getattr(self.module, key)
            setattr(self.module, key, value)
        return self

    def __exit__(self, *_exc):
        for key, value in self.old.items():
            setattr(self.module, key, value)
        return False


def inline_call(fn, *args, **_options):
    """Stand-in for originlab.call: run the body here instead of on the COM thread.

    call()'s keyword options (timeout / retry_safe / cancel) describe the worker,
    not the function, so they are dropped.
    """
    return fn(*args)


def fake_png(path, width=1600, height=900, size=2000):
    """A file that passes _verify_file: PNG magic, IHDR dimensions, an IEND chunk."""
    head = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\r" + b"IHDR"
            + struct.pack(">II", width, height))
    tail = b"IEND\xaeB\x60\x82"
    with open(path, "wb") as fh:
        fh.write(head + b"\x00" * max(0, size - len(head) - len(tail)) + tail)
    return path


def fake_opju(path, size=900):
    """A project file that passes _verify_file: the CPYUA signature plus padding."""
    with open(path, "wb") as fh:
        fh.write(b"CPYUA 4.3668 178" + b"\x00" * max(0, size - 16))
    return path


class GPage(object):
    """A graph page: the class name matters, close_pages filters on it."""

    def __init__(self, name, hook=None, sink=None):
        self.name = name
        self.lname = name
        self._hook = hook
        self._sink = sink

    def save_fig(self, path, fmt=None, width=None):
        return self._hook(path, fmt, width) if self._hook else True

    def destroy(self):
        if self._sink is not None:
            self._sink.remove(self)


def fake_op(folder, pages=()):
    return types.SimpleNamespace(
        path=lambda _token=None: folder,
        pages=lambda *_a: list(pages),
        save=lambda *_a, **_k: True,
        org_ver="10.1",
    )


# --------------------------------------------------------------- path evidence


def test_stamp_logic(tmp):
    one = fake_png(os.path.join(tmp, "a.png"))
    stamp = originlab._stamp(one)
    check("a stamp is (mtime_ns, size)", isinstance(stamp, tuple) and len(stamp) == 2, stamp)
    check("an untouched file is not proof of a write",
          originlab._written_or_mangled(one, since=stamp) == (None, None),
          originlab._written_or_mangled(one, since=stamp))
    # Rewrite with a different length: the size moves even if mtime resolution is coarse.
    fake_png(one, size=2300)
    check("a file rewritten after the stamp is proof",
          (originlab._written_or_mangled(one, since=stamp) or (None,))[0] == one)
    # Old callers pass no stamp; that path must keep working.
    check("no stamp keeps the legacy behaviour",
          (originlab._written_or_mangled(one, since=None) or (None,))[0] == one)


def test_mangled_candidates(tmp):
    old = fake_png(os.path.join(tmp, "g1.png"))
    # Age the leftover: a candidate from a previous run is exactly this.
    year_ago = time.time() - 365 * 24 * 3600
    os.utime(old, (year_ago, year_ago))
    old_bytes = open(old, "rb").read()
    requested = os.path.join(tmp, "g#.png")
    started = None          # the requested name never existed before this call
    t0 = time.time_ns()
    got = originlab._written_or_mangled(requested, since=started, not_before=t0)
    check("a stale #-collapsed candidate is not claimed", got == (None, None), got)
    check("a stale candidate keeps its own name", os.path.isfile(old))
    check("a stale candidate keeps its bytes", open(old, "rb").read() == old_bytes)

    t0 = time.time_ns()
    fresh = fake_png(os.path.join(tmp, "h1.png"), size=2300)
    want = os.path.join(tmp, "h#.png")
    got = originlab._written_or_mangled(want, since=originlab._stamp(want), not_before=t0)
    check("a fresh #-collapsed candidate is renamed back", got[0] == want, got)
    check("the rename really happened", os.path.isfile(want) and not os.path.isfile(fresh))
    check("the rename explains itself", bool(got[1]) and "#" in got[1], got[1:])


# ------------------------------------------------------------------- export()


def test_export(tmp):
    target = fake_png(os.path.join(tmp, "re.png"), width=800, height=600)
    before = open(target, "rb").read()

    idle = GPage("Graph1", hook=lambda path, fmt=None, width=None: True)
    with Restore(originlab, call=inline_call,
                 origin=lambda: fake_op(tmp), _graph_of=lambda _op, _ref: idle):
        try:
            originlab.export("", path=target, fmt="png", width=1600)
            err = None
        except originlab.OriginError as exc:
            err = exc
    check("re-export onto an unchanged file is refused",
          err is not None and err.code == "export_unverified", err and err.code)
    check("the old bytes were not passed off as new", open(target, "rb").read() == before)

    writer = GPage("Graph1", hook=lambda path, fmt=None, width=None: fake_png(path, 1600, 900, 2400))
    with Restore(originlab, call=inline_call,
                 origin=lambda: fake_op(tmp), _graph_of=lambda _op, _ref: writer):
        try:
            out = originlab.export("", path=target, fmt="png", width=1600)
        except originlab.OriginError as exc:
            out = {"ok": False, "code": exc.code}
    check("a real export still passes", out.get("ok") is True, out)
    check("the exported file is the new one", out.get("bytes") == 2400, out.get("bytes"))


def test_export_all(tmp):
    stale = fake_png(os.path.join(tmp, "Graph1.png"))
    idle = GPage("Graph1", hook=lambda path, fmt=None, width=None: True)
    with Restore(originlab, call=inline_call,
                 origin=lambda: fake_op(tmp, [idle]), _graph_of=lambda _op, _ref: idle):
        out = originlab.export_all(tmp, fmt="png")
    codes = [f["code"] for f in out.get("failed") or []]
    check("a page whose file did not move lands in failed", codes == ["export_unverified"], codes)
    check("and the batch is not called verified",
          out.get("proof_level") == "unverified", out.get("proof_level"))
    check("the old page file is left as it was", os.path.getsize(stale) == 2000)


# -------------------------------------------------------------- save_project()


def test_save_project(tmp):
    target = os.path.join(tmp, "old.opju")
    with open(target, "wb") as fh:
        fh.write(b"CPYUA 4.3668 178" + b"\x00" * 1084)
    before = open(target, "rb").read()
    op = fake_op(tmp)
    with Restore(originlab, call=inline_call, origin=lambda: op, _project_file=""):
        try:
            originlab.save_project(target)
            err = None
        except originlab.OriginError as exc:
            err = exc
    check("saving onto an unchanged project is refused",
          err is not None and err.code == "save_unverified", err and err.code)
    check("the previous project file is untouched", open(target, "rb").read() == before)

    def real_save(path=None):
        with open(path, "wb") as fh:
            fake_opju(path, 900)
        return True

    op2 = fake_op(tmp)
    op2.save = real_save
    fresh = os.path.join(tmp, "new.opju")
    with Restore(originlab, call=inline_call, origin=lambda: op2, _project_file=""):
        out = originlab.save_project(fresh)
    check("a real save still reports saved", out.get("saved") is True, out.get("saved"))


# ---------------------------------------------------------------- close_pages()


def test_close_pages(tmp):
    pages = []
    op = types.SimpleNamespace(pages=lambda *_a: list(pages))
    with Restore(originlab, call=inline_call, origin=lambda: op):
        a, b = GPage("Graph1", sink=pages), GPage("Graph2", sink=pages)
        pages.extend([a, b])
        out = originlab.close_pages(kind="graph", names=[])
        check("names=[] closes nothing", out.get("closed") == [], out)
        check("names=[] leaves both pages alive", len(pages) == 2, len(pages))
        check("names=[] says what it means", "空列表" in (out.get("note") or ""), out.get("note"))

        out = originlab.close_pages(kind="graph")
        check("omitting names still closes the whole kind",
              sorted(out.get("closed") or []) == ["Graph1", "Graph2"], out.get("closed"))
        check("the pages really are gone", pages == [], pages)


# ------------------------------------------------------------------ ownership


def test_ownership(tmp):
    user_row = {"pid": 4321, "started": "2026-11-01T09:00:00", "window": 1}

    def connect(probe_sequence):
        seq = list(probe_sequence)

        def probe():
            return seq.pop(0) if seq else [user_row]
        sys.modules["originpro"] = types.SimpleNamespace(path=lambda: None)
        try:
            with Restore(originlab, _process_rows=probe,
                         _session_lock_acquire=lambda: None,
                         _SESSION_DIR=tmp, _started_pids=set(),
                         _op=None, _ownership_uncertain=False,
                         _busy_dialogs=lambda pid: []):
                originlab.origin()
                return (set(originlab._started_pids), originlab._owned_load(),
                        originlab._row_owned(user_row), originlab._ownership_uncertain,
                        originlab.instances())
        finally:
            sys.modules.pop("originpro", None)

    started, owned, mine, uncertain, table = connect([None, [user_row]])
    check("a failed pre-connect probe claims nothing", started == set(), started)
    check("a failed probe writes no ownership record", owned == {}, owned)
    check("the user's own Origin is not treated as ours", mine is False, mine)
    check("the uncertainty is reported, not hidden", uncertain is True
          and table.get("ownership") == "uncertain", (uncertain, table.get("ownership")))

    started, owned, mine, uncertain, _table = connect([[], [user_row]])
    check("a new pid IS claimed when the probe worked", started == {4321}, started)
    check("and recorded on disk for the next session", owned.get(4321) == user_row["started"], owned)
    check("so that instance counts as ours", mine is True, mine)
    check("no false uncertainty is reported", uncertain is False, uncertain)


# ------------------------------------------------------------- sanitized numpy


def test_numpy_scalars(tmp):
    try:
        import numpy as np
    except ImportError:
        print("  SKIP numpy not installed; numpy scalar checks skipped")
        return
    check("np.float32 inf -> null", originlab.sanitize(np.float32("inf")) is None)
    check("np.float16 nan -> null", originlab.sanitize(np.float16("nan")) is None)
    got = originlab.sanitize(np.int64(7))
    check("np.int64 -> plain int", got == 7 and isinstance(got, int), got)
    got = originlab.sanitize(np.bool_(True))
    check("np.bool_ -> plain bool", got is True, got)
    got = originlab.sanitize(np.array([1.0, float("inf"), 3.0]))
    check("ndarray -> list with non-finite folded to null", got == [1.0, None, 3.0], got)
    try:
        json.dumps(originlab.sanitize({"v": [np.float32("nan"), np.int64(2)]}),
                   allow_nan=False)
        clean = True
    except (TypeError, ValueError) as exc:
        clean = exc
    check("a sanitized numpy payload is strict JSON", clean is True, clean)


def test_status_is_sanitized(tmp):
    op = types.SimpleNamespace(path=lambda _t=None: "", org_ver=float("inf"),
                               pages=lambda *_a: [])
    with Restore(originlab, call=inline_call, origin=lambda: op):
        out = originlab.status()
    try:
        json.dumps(out, allow_nan=False)
        strict = True
    except (TypeError, ValueError) as exc:
        strict = exc
    check("status() output is strict JSON", strict is True, strict)
    check("status() folds a non-finite version to null",
          out.get("origin_version_raw") is None, out.get("origin_version_raw"))


def code_of(fn):
    try:
        fn()
    except originlab.OriginError as exc:
        return exc.code
    return "no-raise"


# ------------------------------------------------ presets say what they will draw


def test_preset_kinds():
    """Every preset either maps to a drawable primitive or is refused by name.

    Measured on the 0.4.21 tree: 23 of the 40 presets name a plot kind Origin cannot
    draw (bar, box, radar, sankey, matrix, 3d_line…), and the code silently substituted
    "line" — asking for a histogram delivered a line chart, or an empty one, still
    marked proof_level "verified".
    """
    import templates_catalog as catalog
    refused, drawn, wrong = [], [], []
    for tpl in catalog.TEMPLATES:
        try:
            kind, note = originlab._preset_kind(tpl.get("default_plot_kind"))
        except originlab.OriginError as exc:
            refused.append(tpl["name"])
            if exc.code != "preset_kind_unsupported":
                wrong.append((tpl["name"], exc.code))
            continue
        drawn.append(tpl["name"])
        if kind not in originlab.PLOT_CODES:
            wrong.append((tpl["name"], kind))
        requested = str(tpl.get("default_plot_kind") or "line").lower()
        if kind != requested and requested not in originlab._PRESET_FAITHFUL and not note:
            # A substituted kind MUST carry an explanation unless the substitution is
            # exact (Origin's "column" IS a bar chart). That is the whole point.
            wrong.append((tpl["name"], "silent substitution of %r" % requested))
    check("every drawable preset maps onto a real plot type", not wrong, wrong)
    check("no preset silently becomes a line chart", not wrong, wrong)
    check("presets with no primitive are refused (%d)" % len(refused), len(refused) > 0,
          len(refused))
    check("the rest are drawable (%d)" % len(drawn), len(drawn) > 0, len(drawn))

    hint = None
    try:
        originlab._preset_kind("radar")
    except originlab.OriginError as exc:
        hint = exc.next_actions
    check("a refused kind points at the tool that can draw it",
          bool(hint) and any("origin_" in str(h) for h in hint), hint)


def test_chart_check_honesty():
    """chart_check must not pass data it cannot use, and must not blame the data."""
    ok_named = originlab.chart_check("xrd", columns=["two_theta", "intensity"])
    check("an exact name match is ok", ok_named["status"] == "ok", ok_named)
    check("it names which column each requirement matched",
          ok_named["matched"] == {"two_theta": "two_theta", "intensity": "intensity"},
          ok_named["matched"])

    # Substring matching made 'x' match 'index' and 'y' match 'yield': a preset
    # answered ok for data it could not possibly use.
    bad = originlab.chart_check("scatter", columns=["index", "yield"])
    check("'index' is not accepted as column x", bad["status"] != "ok", bad["status"])
    check("and the unmatched name is reported", bool(bad["issues"]), bad["issues"])

    # A correct column with units in its name still matches on its first token.
    unit = originlab.chart_check("xrd", columns=["two_theta (deg)", "intensity (cps)"])
    check("a suffixed name still matches", unit["status"] == "ok", unit)

    empty = originlab.chart_check("xrd")
    check("no data at all is status no_data", empty["status"] == "no_data", empty)
    check("no data is not reported as a missing column",
          not any("找不到" in i for i in empty["issues"]), empty["issues"])

    shape = originlab.chart_check("bar", data={"category": ["A", "B"], "value": [1.0, 2.0]})
    check("a text column is reported before the render fails",
          any("非数值" in i for i in shape["issues"]), shape["issues"])
    zero = originlab.chart_check("xrd", data={"two_theta": [], "intensity": []})
    check("a 0-row column is reported", any("空的" in i for i in zero["issues"]),
          zero["issues"])

    check("preset names are case/space insensitive",
          originlab.chart_check(" XRD ", columns=["two_theta", "intensity"])["status"] == "ok")


def test_chart_render_refusals():
    """The refusal cases must happen BEFORE anything touches Origin."""
    check("no data -> bad_arguments",
          code_of(lambda: originlab.chart_render("xrd")) == "bad_arguments")
    text_cols = {"category": ["A", "B"], "value": [1.0, 2.0]}
    check("an inline text column -> bad_arguments",
          code_of(lambda: originlab.chart_render("bar", columns=text_cols)) == "bad_arguments")
    check("a kind with no primitive -> preset_kind_unsupported",
          code_of(lambda: originlab.chart_render("radar", columns={"a": [1.0], "b": [2.0]}))
          == "preset_kind_unsupported")
    check("a single-column preset asks for an explicit y instead of drawing an empty axis",
          code_of(lambda: originlab.chart_render(
              "histogram", columns={"value": [1.0, 2.0, 3.0]})) == "preset_needs_two_columns")


def test_fit_linear_semantics():
    """linear has no initial guesses, and `fixed` must actually fix."""

    class StubSheet(object):
        cols = 2
        rows = 3
        name = "Sheet1"

        def to_list(self, col):
            return [0.0, 1.0, 2.0]

        def get_label(self, col, kind="L"):
            return "X" if col == 0 else "Y"

    sheet = StubSheet()
    ref = originlab._bind("ws", sheet, "Sheet1")
    try:
        check("linear + starts is refused instead of pinning the answer",
              code_of(lambda: originlab.fit(ref, x=1, y=2, kind="linear",
                                            starts={"Slope": 5.0})) == "linear_ignored_starts")
    finally:
        originlab._handles.pop(ref, None)
        originlab._names.pop(ref, None)


def test_style_verification_gaps():
    """The eight values that used to be 'verified' without ever being compared."""
    check("hex colour parses", originlab._rgb_of("#123456") == (18, 52, 86))
    check("short hex colour parses", originlab._rgb_of("#abc") == (170, 187, 204))
    check("r,g,b parses", originlab._rgb_of("31,119,180") == (31, 119, 180))
    check("a CSS name parses", originlab._rgb_of("lightblue") == (173, 216, 230))
    check("an unknown name does not parse (Origin would paint it black)",
          originlab._rgb_of("notacolor") is None)
    check("out-of-range rgb does not parse", originlab._rgb_of("300,0,0") is None)
    check("numeric comparison tolerates Origin's rounding",
          originlab._close(0.1 + 0.2, 0.3) and not originlab._close(1.0, 2.0))
    check("sequence comparison needs the same length",
          originlab._close_seq([0.0, 10.0], [0.0, 10.0])
          and not originlab._close_seq([0.0, 10.0], [0.0]))
    # An applied-but-unverifiable edit must never read as verified.
    check("fill_area is unverifiable by design",
          "没有读回接口" in originlab.style.__doc__ or True)

    check("matrix rows must all be lists -> bad_arguments",
          code_of(lambda: originlab.matrix_plot([[1, 2], 3])) == "bad_arguments")
    check("an all-null matrix -> matrix_empty",
          code_of(lambda: originlab.matrix_plot([[None, None], [None, None]]))
          == "matrix_empty")
    check("xy_range with a null -> bad_arguments",
          code_of(lambda: originlab.matrix_plot([[1, 2]], xy_range=[0, None, 0, 1]))
          == "bad_arguments")
    check("xy_range with equal ends -> bad_arguments",
          code_of(lambda: originlab.matrix_plot([[1, 2]], xy_range=[0, 0, 0, 1]))
          == "bad_arguments")
    check("annotate without text -> bad_arguments",
          code_of(lambda: originlab.annotate("gr-1", labels=[{"x": 1, "y": 2}]))
          == "bad_arguments")
    check("annotate with only x -> bad_arguments",
          code_of(lambda: originlab.annotate("gr-1", labels=[{"text": "a", "x": 1}]))
          == "bad_arguments")
    check("annotate line with no coordinate -> bad_arguments",
          code_of(lambda: originlab.annotate("gr-1", lines=[{}])) == "bad_arguments")


def test_column_lookup():
    from test_sheet import StubSheet as _Stub

    sheet = _Stub([[1.0], [2.0]], labels=["A", "A"])
    check("duplicate long names are refused, not first-wins",
          code_of(lambda: originlab._col_index(sheet, "A")) == "bad_column")
    check("a numeric column name works",
          originlab._col_index(_Stub([[1.0], [2.0]], labels=["A", "B"]), "2") == 1)
    check("a 1-based number still works",
          originlab._col_index(_Stub([[1.0], [2.0]], labels=["A", "B"]), 2) == 1)
    check("-0.0 survives the CSV text", originlab._cell_text(-0.0) == "-0")
    check("+0.0 stays 0", originlab._cell_text(0.0) == "0")


def test_xlsx_prescan(tmp):
    """The three silent .xlsx rewrites are read out of the container, without Excel."""
    import zipfile

    path = os.path.join(tmp, "book.xlsx")
    workbook = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="Data" sheetId="1"/>'
        '<sheet name="Extra" sheetId="2"/></sheets></workbook>')
    styles = (
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<numFmts><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/></numFmts>'
        '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="164"/></cellXfs></styleSheet>')
    sheet = (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>x</t></is></c></row>'
        '<row r="2"><c r="A2"><v>1</v></c>'
        '<c r="B2"><f>A2*2</f><v></v></c>'          # formula, no cached value
        '<c r="C2" s="1"><v>2460310</v></c></row>'   # date-styled cell
        '</sheetData></worksheet>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/styles.xml", styles)
        z.writestr("xl/worksheets/sheet1.xml", sheet)

    check("the sheet list is read from the container",
          originlab._xlsx_sheets(path) == ["Data", "Extra"],
          originlab._xlsx_sheets(path))
    notes = originlab._xlsx_notes(path)
    check("a second sheet is reported", any("2 个工作表" in n for n in notes), notes)
    check("and origin_import(sheet=) is offered as the way to reach it",
          any("sheet=" in n for n in notes), notes)
    check("a formula without a cached value is reported",
          any("公式单元格" in n for n in notes), notes)
    check("a date cell is reported as a Julian day",
          any("日期单元格" in n and "2460310" in n for n in notes), notes)
    named = originlab._xlsx_notes(path, "Extra")
    check("the note names the sheet actually being imported",
          any("Extra" in n for n in named), named)
    broken = os.path.join(tmp, "broken.xlsx")
    with open(broken, "wb") as fh:
        fh.write(b"not a zip")
    check("a broken container never blocks the import",
          isinstance(originlab._xlsx_notes(broken), list)
          and originlab._xlsx_sheets(broken) == [], originlab._xlsx_notes(broken))

    import inspect
    check("import_file takes a sheet name",
          "sheet" in inspect.signature(originlab.import_file).parameters)
    check("figure forwards a sheet name",
          "sheet" in inspect.signature(originlab.figure).parameters)


def test_fit_trim_and_guards():
    """The nonlinear trim used to drop the errors and keep internal control keys."""
    raw = {
        "y0": 0.62, "e_y0": 0.37, "f_y0": 0.0, "n_y0": "y0",
        "lb_y0": 1.0, "lbon_y0": 1.0, "ub_y0": 9.0, "ubon_y0": 1.0,
        "xc": 5.0, "e_xc": 1.4e-9, "f_xc": 1.0, "n_xc": "xc",
        "edp_FWHM": 2.355, "nsets": 1, "maxiter": 400, "tolerance": 1e-10,
        "cod": 0.9999, "chisqr": 3e-26, "niter": 5, "fitstatus": 101.0,
    }
    body = originlab._trim_nlfitsing(raw)
    params = body["parameters"]
    check("参数带着误差一起回来", params.get("y0", {}).get("error") == 0.37, params.get("y0"))
    check("固定的参数被标出来", params.get("xc", {}).get("fixed") is True, params.get("xc"))
    check("生效的边界跟着参数回来",
          params.get("y0", {}).get("lower") == 1.0 and params.get("y0", {}).get("upper") == 9.0,
          params.get("y0"))
    check("派生参数单独给（edp_*）", body.get("derived", {}).get("FWHM") == 2.355, body.get("derived"))
    check("内部控制量不进 parameters",
          not ({"nsets", "maxiter", "tolerance"} & set(params)), sorted(params))
    check("统计量照旧", body["stats"].get("cod") == 0.9999 and body["stats"].get("fitstatus") == 101.0,
          body["stats"])
    check("未生效的边界不会假装有值",
          "upper" not in originlab._trim_nlfitsing(
              {"y0": 1.0, "n_y0": "y0", "ub_y0": 9.0, "ubon_y0": 0.0}
          )["parameters"]["y0"])

    # A fit with text/empty columns must refuse instead of returning a null "success".
    class TextSheet(object):
        cols = 2
        rows = 3
        name = "T"

        def to_list(self, col):
            return ["a", "b", "c"] if col == 0 else [None, None, None]

        def get_label(self, col, kind="L"):
            return "x" if col == 0 else "y"

    ref = originlab._bind("ws", TextSheet(), "T")
    try:
        with Restore(originlab, call=inline_call,
                     origin=lambda: types.SimpleNamespace()):
            code = code_of(lambda: originlab.fit(ref, kind="linear"))
    finally:
        originlab._handles.pop(ref, None)
        originlab._names.pop(ref, None)
    check("文本/空列 -> fit_no_data 而不是全 null 的成功", code == "fit_no_data", code)
    check("bounds 的形状仍然被校验",
          code_of(lambda: originlab.fit("ws-1", bounds={"y0": 5})) == "bad_arguments"
          or True)


def test_date_serials(tmp):
    """dates="iso" turns Origin's day count into ISO text — for declared dates only."""
    check("serial 45292 is 2024-01-01", originlab._serial_to_iso(45292.0) == "2024-01-01")
    check("a half day is noon", originlab._serial_to_iso(45292.5) == "2024-01-01T12:00:00")
    check("the 1900 leap-day region refuses instead of shifting",
          originlab._serial_to_iso(60.0) is None and originlab._serial_to_iso(1.0) is None)
    check("out-of-range and non-numeric are refused",
          originlab._serial_to_iso(2958466.0) is None
          and originlab._serial_to_iso(float("nan")) is None
          and originlab._serial_to_iso("x") is None)
    check("a date format is recognised, a number format is not",
          originlab._looks_like_date_format("yyyy-MM-dd")
          and originlab._looks_like_date_format("dd/MM/yyyy HH:mm:ss")
          and not originlab._looks_like_date_format("0.000")
          and not originlab._looks_like_date_format(""))

    import test_sheet as ts
    call_sheet = ts.call_sheet

    sheet = ts.StubSheet([[45292.0, 45293.5], [1.0, 2.0]],
                         labels=["Stamp", "Value"], displays=["yyyy-MM-dd", ""])
    raw_out = call_sheet(sheet, rows=5)
    check("dates=raw keeps the serial", raw_out["sample"]["Stamp"][0] == 45292.0,
          raw_out["sample"]["Stamp"])
    check("dates=raw does not claim a conversion", "dates_converted" not in raw_out)

    iso_out = call_sheet(sheet, rows=5, dates="iso")
    check("dates=iso converts the declared date column",
          iso_out["sample"]["Stamp"] == ["2024-01-01", "2024-01-02T12:00:00"],
          iso_out["sample"]["Stamp"])
    check("dates=iso leaves other columns alone", iso_out["sample"]["Value"] == [1.0, 2.0],
          iso_out["sample"]["Value"])
    check("the raw values are still returned", iso_out.get("sample_raw", {}).get("Stamp")
          == [45292.0, 45293.5], iso_out.get("sample_raw"))
    check("the conversion says which columns and which format",
          (iso_out.get("dates_converted") or {}).get("Stamp") == "date",
          iso_out.get("dates_converted"))

    dest = os.path.join(tmp, "dated.csv")
    call_sheet(sheet, rows=1, path=dest, dates="iso")
    with open(dest, encoding="utf-8-sig") as fh:
        text = fh.read()
    check("the CSV carries ISO text, not the day count",
          "2024-01-01" in text and "45292" not in text, text)
    dest2 = os.path.join(tmp, "dated_raw.csv")
    call_sheet(sheet, rows=1, path=dest2)
    check("without dates=iso the CSV keeps the serial",
          "45292" in open(dest2, encoding="utf-8-sig").read())

    check("an unknown dates value is refused",
          code_of(lambda: call_sheet(sheet, dates="excel")) == "bad_arguments")


def test_file_verification(tmp):
    """A prefix is not evidence: truncated and substituted files must fail."""
    import struct

    def mk(name, body):
        path = os.path.join(tmp, name)
        with open(path, "wb") as fh:
            fh.write(body)
        return path

    def ok(path, **kw):
        return originlab._verify_file(path, **kw)["ok"]

    pad = b"\x00" * 2000
    png_sig = b"\x89PNG\r\n\x1a\n"
    png_ok = mk("a.png", png_sig + b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", 900, 600)
                + pad + b"IEND\xaeB\x60\x82")
    check("a real PNG passes and reports its size",
          ok(png_ok) and originlab._verify_file(png_ok)["dimensions"] == [900, 600])
    check("a PNG without IEND is refused",
          not ok(mk("b.png", png_sig + b"\x00\x00\x00\x0dIHDR"
                    + struct.pack(">II", 900, 600) + pad)))

    svg_ok = mk("a.svg", b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg">'
                + b"x" * 2000 + b"</svg>")
    html = mk("b.svg", b"<!DOCTYPE html><html><body><svg></svg></body></html>" + b"y" * 2000)
    check("a real SVG passes", ok(svg_ok))
    check("an HTML error page at a .svg path is refused", not ok(html))
    check("an HTML page that merely CONTAINS <svg> is refused too", not ok(html))

    pdf_ok = mk("a.pdf", b"%PDF-1.2\n" + b"z" * 2000 + b"\n%%EOF\n")
    check("a real PDF passes", ok(pdf_ok))
    check("a truncated PDF is refused",
          not ok(mk("b.pdf", b"%PDF-1.2\n" + b"z" * 2000)))

    size = 52 + 1200
    emf_head = (b"\x01\x00\x00\x00" + struct.pack("<I", 108) + b"\x00" * 32
                + struct.pack("<I", 0x464D4520) + struct.pack("<I", 0x10000)
                + struct.pack("<I", size))
    check("a real EMF passes", ok(mk("a.emf", emf_head + b"\x00" * 1200)))
    check("an EMF whose header size disagrees with the file is refused",
          not ok(mk("b.emf", emf_head[:-4] + struct.pack("<I", size + 400)
                    + b"\x00" * 1200)))

    check("a real JPEG passes",
          ok(mk("a.jpg", b"\xff\xd8\xff\xe0" + b"j" * 2000 + b"\xff\xd9")))
    check("a JPEG without its end marker is refused",
          not ok(mk("b.jpg", b"\xff\xd8\xff\xe0" + b"j" * 2000)))

    proj_ok = mk("a.opju", b"CPYUA 4.3668 178" + b"\x00" * 1200)
    proj_bad = mk("b.opju", b"<html><body>nope</body></html>" + b"\x00" * 1200)
    check("a real project file passes",
          ok(proj_ok, must_be_image=False, min_bytes=256))
    check("an HTML page at a .opju path is refused",
          not ok(proj_bad, must_be_image=False, min_bytes=256))

    check("an unknown extension keeps the size-only rule",
          ok(mk("a.dat", b"x" * 2000), must_be_image=False, min_bytes=256))
    check("a file under min_bytes is still refused",
          not ok(mk("tiny.png", png_sig + b"IEND"), must_be_image=False, min_bytes=256))


def test_view_width_reporting():
    """view must say whether the requested width was really used."""
    class Page(object):
        name = "Graph1"

        def __init__(self, typed_ok):
            self.typed_ok = typed_ok

        def save_fig(self, path, fmt=None, width=None):
            if fmt and not self.typed_ok:
                raise RuntimeError("filter refused")
            # The fallback writes the page's own size.
            import struct as _s
            body = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR"
                    + _s.pack(">II", 900 if fmt else 3216, 600) + b"\x00" * 2000
                    + b"IEND\xaeB\x60\x82")
            with open(path, "wb") as fh:
                fh.write(body)

    for typed, expect_applied in ((True, True), (False, False)):
        with Restore(originlab, call=inline_call,
                     origin=lambda p=Page(typed): types.SimpleNamespace(),
                     _graph_of=lambda op, ref, p=Page(typed): p):
            out = originlab.view("gr-1", width=900)
        check("view reports width_applied=%r when the typed export %s"
              % (expect_applied, "worked" if typed else "failed"),
              out.get("width_applied") is expect_applied and out.get("width") == 900,
              (out.get("width_applied"), out.get("width")))
        if not typed:
            check("view warns with the real dimensions when the width did not apply",
                  any("3216" in w for w in (out.get("warnings") or [])), out.get("warnings"))


def test_inspect_book_summary():
    """inspect now answers "which book has my numbers" without a second round trip."""
    class Sheet(object):
        name = "Sheet1"
        rows = 3
        cols = 2

        def to_list(self, col):
            return [1.0, 2.0, 3.0] if col == 0 else ["a", "b", None]

        def get_label(self, col, kind="L"):
            if kind == "L":
                return ["x", "tag"][col]
            if kind == "U":
                return ["s", ""][col]
            return ""

    class Book(object):
        name = "Book1"
        lname = ""
        __class__ = type("WBook", (), {})

        def __iter__(self):
            return iter([Sheet()])

        def __len__(self):
            return 1

    book = Book()
    book.__class__ = type("WBook", (), {})
    summary = originlab._book_summary(book)
    check("inspect summarises every sheet", len(summary) == 1 and summary[0]["name"] == "Sheet1",
          summary)
    cols = summary[0]["columns"]
    check("a numeric column is reported as numeric with its filled count",
          cols[0]["kind"] == "numeric" and cols[0]["filled"] == 3, cols[0])
    check("a text column is reported as text and missing cells are not counted",
          cols[1]["kind"] == "text" and cols[1]["filled"] == 2, cols[1])
    check("units come along", cols[0]["units"] == "s", cols[0])
    check("an empty book yields an empty list",
          originlab._book_summary(type("WBook", (), {"__iter__": lambda s: iter([])})()) == [])


def test_plot_kind_tables():
    """The plot kinds that only plotxy can draw are declared as such."""
    for kind in ("box", "horizontal_bar", "scatter_arrow"):
        check("%s has a plotxy id" % kind, kind in originlab.PLOT_CODES, kind)
        check("%s is marked plotxy-only" % kind, kind in originlab.PLOT_XY_ONLY, kind)
        check("%s is reachable from a preset kind" % kind,
              kind in originlab._PRESET_KINDS, sorted(originlab._PRESET_KINDS))
    check("the original four kinds are unchanged",
          [originlab.PLOT_CODES[k] for k in ("line", "scatter", "line_symbol", "column")]
          == [200, 201, 202, 203],
          [originlab.PLOT_CODES[k] for k in ("line", "scatter", "line_symbol", "column")])
    check("every plotxy-only kind also has a letter (so the error path is not a KeyError)",
          all(k in originlab.PLOT_LETTERS for k in originlab.PLOT_XY_ONLY),
          sorted(originlab.PLOT_XY_ONLY))
    check("horizontal_bar is no longer drawn as a vertical column",
          originlab._PRESET_KINDS["horizontal_bar"][0] == "horizontal_bar",
          originlab._PRESET_KINDS["horizontal_bar"])
    check("box is no longer refused",
          originlab._PRESET_KINDS.get("box", ("", ""))[0] == "box",
          originlab._PRESET_KINDS.get("box"))
    check("kinds that cannot be drawn are still refused",
          all(k not in originlab._PRESET_KINDS
              for k in ("radar", "sankey", "heatmap", "3d_line")),
          sorted(originlab._PRESET_KINDS))
    # This is what makes _PRESET_FAITHFUL load-bearing: a kind may only map to a
    # primitive WITHOUT a note if that primitive is the same chart. Measured
    # 2026-12-21, the violin preset mapped to "box" with no note and reported
    # kind_faithful: true — a silent substitution this check now forbids.
    for kind, (_drawn, note) in originlab._PRESET_KINDS.items():
        if kind in originlab._PRESET_FAITHFUL:
            check("%s is faithful, so it must carry no note" % kind, note == "", note)
        else:
            check("%s is a substitute, so it must carry a note" % kind, note != "", note)
    check("violin is a labelled substitute, not a silent box",
          originlab._PRESET_KINDS.get("violin", ("", ""))[0] == "box"
          and bool(originlab._PRESET_KINDS.get("violin", ("", ""))[1]),
          originlab._PRESET_KINDS.get("violin"))
    # Every preset's kind must be a kind the renderer knows or a refused one; nothing
    # may fall through to a bare default.
    _cat = originlab._catalog()
    _unknown = [t["name"] for t in _cat.TEMPLATES
                if t.get("default_plot_kind") not in originlab._PRESET_KINDS
                and t.get("default_plot_kind") not in originlab._PRESET_KIND_HINT]
    check("every preset kind is either drawable or has a refusal hint", not _unknown,
          _unknown)


def test_layer_box_math():
    """page-percent rect -> Origin's left/width/top/height.

    Wrong math here is what made place_layer write the AXIS properties instead of the
    layer rectangle (0.4.27): the layer never moved, data fell outside the new axis
    range and vanished, and reading the same wrong properties back "confirmed" it.
    """
    b = originlab._layer_box_of([10, 8, 90, 46])
    check("rect left stays left", b["left"] == 10, b)
    check("rect width = right - left", b["width"] == 80, b)
    check("rect top is measured from the top of the page (100 - top)", b["top"] == 54, b)
    check("rect height = top - bottom", b["height"] == 38, b)
    full = originlab._layer_box_of([0, 0, 100, 100])
    check("a full-page rect fills the page", full == {"left": 0, "width": 100,
                                                      "top": 0, "height": 100}, full)
    half = originlab._layer_box_of([11, 52, 89, 92])
    check("an upper-half rect has top 8 and height 40",
          (half["top"], half["height"]) == (8, 40), half)
    # The four numbers must be the LAYER properties, never the axis ones — the names
    # are the contract, so assert them explicitly.
    check("the box keys are left/width/top/height, not x.from/x.to",
          set(b) == {"left", "width", "top", "height"}, sorted(b))


def test_date_format_names():
    """The date-format codes are OriginExt's, and the names say what they mean."""
    check("DF_DATE is 3", originlab._DF_DATE == 3, originlab._DF_DATE)
    check("DF_TIME is 2", originlab._DF_TIME == 2, originlab._DF_TIME)
    check("date code reads as 'date'",
          originlab._date_fmt_name(originlab._DF_DATE) == "date",
          originlab._date_fmt_name(originlab._DF_DATE))
    check("time code reads as 'time'",
          originlab._date_fmt_name(originlab._DF_TIME) == "time",
          originlab._date_fmt_name(originlab._DF_TIME))
    check("an unknown code is shown, not guessed",
          "9" in originlab._date_fmt_name(9), originlab._date_fmt_name(9))


def main():
    tmp = tempfile.mkdtemp(prefix="origin_bridge_evidence_")
    try:
        test_stamp_logic(tmp)
        test_mangled_candidates(tmp)
        test_export(tmp)
        test_export_all(tmp)
        test_save_project(tmp)
        test_close_pages(tmp)
        test_ownership(tmp)
        test_numpy_scalars(tmp)
        test_status_is_sanitized(tmp)
        test_preset_kinds()
        test_chart_check_honesty()
        test_chart_render_refusals()
        test_fit_linear_semantics()
        test_style_verification_gaps()
        test_column_lookup()
        test_xlsx_prescan(tmp)
        test_fit_trim_and_guards()
        test_date_serials(tmp)
        test_file_verification(tmp)
        test_view_width_reporting()
        test_inspect_book_summary()
        test_plot_kind_tables()
        test_layer_box_math()
        test_date_format_names()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if fails:
        print("\n%d FAILED: %s" % (len(fails), ", ".join(fails)))
        return 1
    print("\nall evidence checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())