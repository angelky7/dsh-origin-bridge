"""Regenerate the composite figures in docs/ through the real engine.

Each image is a genuine Origin export built from closed-form synthetic data: no
measurement from a real lab appears anywhere, and rerunning this script reproduces
every file on the same Origin build.

    python scripts/make_composites.py                  # all of them
    python scripts/make_composites.py --only dual

Why a separate script: make_screenshots.py makes ONE plot per file. A composite puts
several panels on one page, which is a different code path, and the claim worth showing
is that each panel keeps its own axes.

What is MEASURED, and therefore what this script is allowed to do (2026-12-03):
  * `add_layer(layer_type="right")` + `origin_plot(graph=…, layer=1)` gives a real
    dual-Y page: left axis 0..80, right axis 0..8, one plot in each layer. Used below.
  * `plotxy` cannot target an existing layer (`layer:=N` / `dest:=N` return False,
    `ogl:=1` builds a new page, and `layer -i` / `laycopy` / `page.move` all return
    True while the target stays empty), so a box / horizontal-bar panel cannot be
    composed into a shared page. Those get their own file.
  * STACKED panels are NOT included. `place_layer` + `add_layer(position=…)` does move
    a layer's rect, but the result still drew the panels over each other and lost the
    first curve in this build. Rather than ship a misleading figure, there is no
    stacked screenshot until that is measured working.

Every panel's readback is asserted before the file is kept, and nothing is retouched
afterwards: the file on disk is exactly what Origin wrote.
"""

import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import originlab  # noqa: E402

DOCS = os.path.join(ROOT, "docs")
WIDTH = 1600


# ------------------------------------------------------------------ synthetic data
def _decay(n=41):
    """First-order decay with a deterministic ripple: y = 100 e^-kt + small sine."""
    xs = [i * 0.5 for i in range(n)]
    return xs, [round(100.0 * math.exp(-0.12 * x) + 1.5 * math.sin(x), 4) for x in xs]


def _residual(xs, ys):
    return [round(y - 100.0 * math.exp(-0.12 * x), 4) for x, y in zip(xs, ys)]


def _bars():
    return {"category": [1.0, 2.0, 3.0, 4.0],
            "value": [128.0, 204.0, 92.0, 161.0]}


def _groups():
    return {"group": [1.0] * 7 + [2.0] * 7 + [3.0] * 7,
            "value": [4.2, 4.8, 5.1, 4.4, 5.3, 4.9, 5.0,
                      6.1, 6.8, 7.2, 6.4, 7.5, 6.9, 7.1,
                      3.1, 3.6, 3.3, 2.9, 3.8, 3.4, 3.2]}


# ------------------------------------------------------------------------ helpers
def _finish(graph, out, label, expect_panels=None, expect_plots=None):
    """Hide the legend, export, and refuse to keep a file that lost a panel."""
    try:
        originlab.legend_entries(graph, show=False)
    except originlab.OriginError:
        pass
    info = originlab.inspect(graph)
    if expect_panels is not None and info.get("layer_count") != expect_panels:
        raise SystemExit("%s：图页有 %r 层，应有 %d 层，不导出"
                         % (label, info.get("layer_count"), expect_panels))
    if expect_plots is not None:
        got = [l.get("plots") for l in info.get("layers") or []]
        if got != expect_plots:
            raise SystemExit("%s：各层曲线数是 %r，应有 %r，不导出"
                             % (label, got, expect_plots))
    e = originlab.export(graph, out, fmt="png", width=WIDTH)
    print("  %-18s -> %s  (%d 字节, %s)" % (label, os.path.basename(out), e["bytes"],
                                            e.get("dimensions")))
    return e


def _line(graph, color="blue", width=2.5, series=0, layer=0, symbol=0, size=0.0):
    args = {"graph": graph, "series": series, "layer": layer,
            "color": color, "line_width": width}
    if symbol:
        args["symbol_kind"] = symbol
    if size:
        args["symbol_size"] = size
    return originlab.style(**args)


# ------------------------------------------------------------------------ figures
def composite_dual_axis():
    """Dual-Y: a decay on the left axis, its residual on the right.

    The one composite that is measured working end to end: the right-Y layer gets its
    own scale, so the residual (amplitude ~1.5) is visible beside the decay (100).
    """
    xs, ys = _decay()
    sheet = originlab.write_columns({"t / s": xs, "signal / a.u.": ys,
                                     "residual": _residual(xs, ys)})
    p = originlab.plot(sheet["worksheet"], x=1, y=2, plot_type="line",
                       title="", graph_name="DualAxis")
    graph = p["graph"]
    originlab.style(graph, x_title="t / s", y_title="signal / a.u.")
    _line(graph, "blue", 2.6)

    added = originlab.add_layer(graph, layer_type="right")
    if added.get("layer_name_from_origin") not in ("RightY",):
        raise SystemExit("右 Y 层没建对：%r" % (added.get("layer_name_from_origin"),))
    originlab.plot(sheet["worksheet"], x=1, y=3, plot_type="scatter",
                   graph=graph, layer=1)
    originlab.style(graph, layer=1, y_title="residual")
    _line(graph, "orange", 1.0, layer=1, symbol=2, size=5.0)
    return _finish(graph, os.path.join(DOCS, "shot-composite-dual.png"),
                   "dual axis", expect_panels=2, expect_plots=[1, 1])


def composite_horizontal_bar():
    """The 0.4.27 horizontal bar.

    No axis title on purpose. horizontal_bar transposes the data onto the page (xlim
    0.5..4.5 is the category axis, ylim 0..225 the value axis), and Origin puts the
    transposed X title in the `xb` slot at the very bottom of the page, where the
    default page margin clips it. Measured 2026-12-03: clearing `xb.text$` reads back as
    "" but the rendered page still shows the clipped line, and moving the layer's rect
    (place_layer) CLEARS the bars while still reporting one plot. Both are worse than no
    title, so the tick labels are left to speak for themselves — and this is recorded in
    the README as a known limitation rather than hidden.
    """
    b = originlab.write_columns(_bars())
    p = originlab.plot(b["worksheet"], x=1, y=2, plot_type="horizontal_bar",
                       title="", graph_name="HBar")
    graph = p["graph"]
    _line(graph, "teal", 1.0)
    return _finish(graph, os.path.join(DOCS, "shot-composite-hbar.png"),
                   "horizontal bar", expect_panels=1, expect_plots=[1])


def composite_box():
    """The 0.4.27 box plot. Its X axis is a category axis: one column makes one box.

    The X title is left alone on purpose: Origin writes the value column's name there
    as the category label, and `style()` clears the leftover `%(?X)` token when the
    caller does not set one. Setting a title here would only add a second line.
    """
    g = _groups()
    sheet = originlab.write_columns({"treatment": g["group"], "response": g["value"]})
    p = originlab.plot(sheet["worksheet"], x=1, y=2, plot_type="box",
                       title="", graph_name="Box")
    graph = p["graph"]
    originlab.style(graph, y_title="response")
    return _finish(graph, os.path.join(DOCS, "shot-composite-box.png"),
                   "box plot", expect_panels=1, expect_plots=[1])


FIGURES = {"dual": composite_dual_axis,
           "hbar": composite_horizontal_bar,
           "box": composite_box}


def main():
    only = None
    if "--only" in sys.argv:
        only = sys.argv[sys.argv.index("--only") + 1]
    os.makedirs(DOCS, exist_ok=True)
    made = []
    try:
        for name, fn in FIGURES.items():
            if only and name != only:
                continue
            print("生成 %s ..." % name)
            fn()
            made.append(name)
    finally:
        try:
            originlab.exit_origin(force=True)
        except Exception as exc:      # noqa: BLE001
            print("退出 Origin 时：%s" % exc)
    print("完成：%s" % ", ".join(made))
    return 0


if __name__ == "__main__":
    sys.exit(main())