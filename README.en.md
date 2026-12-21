<p align="center">
  <img src="icon.svg" width="128" height="128" alt="Origin Bridge">
</p>

<h1 align="center">Origin Bridge</h1>

<p align="center">
  <a href="README.md">中文说明</a> · <b>English</b>
</p>

<p align="center">
  Drive <b>local</b> Origin / OriginPro from chat in plain language:<br>
  hand it a <code>.dat</code> / <code>.csv</code> / Excel / electrochemical-workstation <code>.bin</code> file,<br>
  get back a publication-ready image and an <code>.opju</code> project you can <b>keep editing in Origin</b>.
</p>

<p align="center">
  <sub>29 tools · <b>1060/1060 shipped checks passing</b> · data never leaves the machine · workstation <code>.txt</code> / <code>.bin</code> supported</sub>
</p>

<p align="center">
  <a href="#requirements"><img alt="platform" src="https://img.shields.io/badge/platform-Windows%20%2B%20Origin%202021%2B-blue"></a>
  <img alt="tests" src="https://img.shields.io/badge/tests-1060%2F1060%20passing-brightgreen">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-lightgrey">
  <a href="https://github.com/angelky7/dsh-origin-bridge/actions/workflows/offline-checks.yml"><img alt="offline checks" src="https://github.com/angelky7/dsh-origin-bridge/actions/workflows/offline-checks.yml/badge.svg"></a>
</p>

## What this code is for

Not "the Origin MCP with the most tools" — the one you can trust on real lab data. Every trade-off serves these five goals:

1. **Finish the whole chain.** Import → analyse → plot → style → export → an editable project, each step proven on real workstation files, not just synthetic samples.
2. **Never report success it cannot prove.** A write either reads evidence back or fails/degrades honestly; `unknown` stays `unknown`. "The request was sent" is never treated as "the thing was done".
3. **Fail closed on lifecycle.** Session lock, instance ownership, exit, timeouts: when in doubt, refuse or report — never guess, never silently replay a write, never kill an instance whose ownership is unproven.
4. **Never touch what is the user's.** A windowed Origin is never killed; read-only files are never overwritten; test data and prompts are never uploaded or shipped.
5. **Numbers must be reproducible.** Every coverage number in this README is checked by `check_claims.py`, and **1060** offline/edge checks ship inside the package for anyone to re-run.

**Explicit non-goals:** a tool-count race, cloud rendering, rewriting Origin itself. A single COM worker is a deliberate choice — no multi-worker complexity unless measurement proves COM cannot be isolated.

**Cancellation semantics (0.4.18):** MCP `notifications/cancelled` takes effect immediately — a queued task that has not started is skipped and answered with JSON-RPC `-32800`; a call already inside Origin cannot be stopped and is reported as `executed:"unknown"`, with new calls refused until the worker frees up.

**COM release (0.4.19, measured):** a reset clears the handle table, then runs `gc.collect()` on the COM worker and reads originpro's own wrapper counter `_OBJS_COUNT`. On real hardware, import + two plots produced **3 wrappers; after the reset the counter was 0**, and the collecting thread was the worker that attached — the wrappers' `__del__` and the SWIG objects they hold were released on that thread. `po.Detach()` only runs at interpreter exit and is not on this path.

**Read-back evidence (0.4.20):** the four write destinations (`export`, `export_all`, `origin_save_project`, and the matrix/preset image path) used to treat "the file exists" as "this call wrote it". Re-export a figure under the same name, or Save-As onto a name used before, and the file is already there before Origin does anything — so a stale file was handed out as the new result (measured: a `save_fig` stub returning True while writing nothing made `export` answer ok with the old file's bytes and dimensions, and `export_all` answer `proof_level:"verified"`). All four now share one piece of evidence: the `(mtime_ns, size)` stamp and the call's own start time are taken before the write, and afterwards the file must prove it **changed** and changed for **this** call. A leftover file, and a `#`-numbered candidate older than the call, are no longer accepted and no longer renamed; without proof the answer is `export_unverified` / `save_unverified`, not success.

## Why

Existing attempts at wiring Origin into chat either upload your data to a cloud or are 200-line toys. Origin Bridge is the opposite:

- **Data never leaves the machine.** No API keys, no cloud component. dsh starts a local Python process that drives the Origin on your machine through OriginLab's official [`originpro`](https://pypi.org/project/originpro/) package.
- **Every step carries evidence.** Origin's X-Functions routinely "succeed" without doing anything. Here, plotting reads the axis range back and compares it against the data span; exporting verifies existence, size and the file-header magic; styling is read back item by item — anything that cannot be read back lands in a `failed` list instead of pretending to succeed.
- **29 tools, not 74.** Each one has a measured use, and each description states its measured limits, so the model does not step into traps.
- **1060 shipped checks, not a claim.** Nine Origin-free suites (asciiio 150, binio 26, lifecycle 147, paths 62, json 63, readfile 12, labtalk 47, evidence 180, sheet 75) plus three real-Origin suites (smoke 136, edge 102, fidelity 60) **ship inside the package and you can re-run every one of them**; `check_claims.py` re-measures them and holds every number in this README to the measurement. The numbers here all come from actual runs: 762 offline checks on an interpreter **without Origin**, smoke and edge on a real OriginPro 2024 + originpro 1.1.15 (**136/136, 102/102, 60/60** — and the edge case "the shipped launcher can start the server" was RED on the 0.4.19 tree). A **1139-case full-chain bank** also exists as a development-side asset (`cases/` + `run_cases.py`, prompts and synthetic data, not distributed); it was last fully green in the 0.4.19 round and has not been re-run since because it lives outside this repository — every regression added here landed in the shipped suites above instead. originpro's dozen-plus documented traps are all recorded and worked around.

## What it can do

| You say | It does |
|---|---|
| "Plot `D:\data\spectrum.dat` as a line-symbol plot, X axis "Time (s)", export to `D:\out`" | `origin_figure`: import → plot → axis titles → PNG + .opju |
| "Put these two files on one graph with a double Y axis" | `origin_layer` (right Y) + `origin_plot` (plot into a named layer) |
| "Add a legend to this spectrum, top right" | `origin_legend` (text / position / visibility all read back) |
| "Fit this EIS data" | `origin_fit` (gauss / lorentz / voigt / expdec1… presets, parameters can be fixed) |
| "Here is a cv.bin from a CHI workstation" | `origin_import` reads the binary; the potential axis is reconstructed from the header's method parameters |
| "Workstation txt export with a wall of parameters first" | `origin_import` skips the header, treats the row next to the data (`Potential/V, Current/A`) as column names, splits units into column Units, keeps parameters in `metadata` |
| "Make an XPS figure" | `origin_chart_render` (40 scientific presets: axis titles / plot kind / suggested fit) |
| "Show this matrix as a heatmap" | `origin_matrix` (heat_map / cmap / mesh / contline, Origin's own templates) |
| "Export the data in Book1 as a CSV for me" | `origin_read_sheet` (read every column back, write the whole sheet as csv and check it by re-reading; Origin's own expASC cannot be driven — see below) |
| "Did that column I just wrote actually land?" | `origin_read_sheet` (column kinds / filled rows / first values, missing as null) |

Sources: `.dat` `.csv` `.txt` `.tsv` (`origin_read_file` parses these only; `.xls/.xlsx/.wks` are refused with `unsupported_file_type` pointing at `origin_import`; delimiter sniffing; encodings UTF-8 / GBK / **UTF-16 with or without BOM** / cp1252; multi-row headers; Fortran exponents; `NA`/`-`; decorated numbers like `<0.001`, `2.5±0.1`, `25 mV`, `1,234.5`, `(500)`, `2.5*` — each unwrapping states in `warnings` what it substituted), `.xls` `.xlsx`, electrochemical-workstation `.txt` exports (CH Instruments and friends; the parameter preamble lands in `metadata`), and workstation binary `.bin` files whose header starts `80 F2 1B 00`.

## Requirements

Windows, Origin/OriginPro **2021 or newer** (hard floor from `originpro`; 2018 measured as unusable), Python 3.10+.

## Install

### With dsh (recommended)

```bash
dsh plugin --profile desktop add dsh-origin-bridge
```

Installs exactly **one package** (the host's `@deepseek-ai/dsh-mcp-client` is an optional peer, so no second loader copy lands in the profile). If the install fails with `ERR_PNPM_NO_MATCHING_VERSION`, that is a **lagging npm mirror**, not a missing release: check `npm config get registry` and either point at the official registry once,

```bash
dsh plugin --profile desktop add dsh-origin-bridge --registry=https://registry.npmjs.org/
```

or install an offline bundle without touching any registry:

```bash
dsh plugin --profile desktop add file:C:\path\to\dsh-origin-bridge
```

npm only distributes the files — **your Python environment is your job**. The dependencies must go into the interpreter dsh actually launches:

```powershell
pip install originpro numpy
```

Two failure modes behave differently (measured, do not guess):

- **Interpreter present, `originpro` missing**: all 29 tools still register, and every call returns `code=missing_originpro` with the reason and `isError: true` — visible and actionable.
- **No `python` on PATH** (the patch's default command): the bridge process never starts. `failOnStartupError: false` keeps dsh alive, but that round has **no tools registered and no error**. Set `ORIGIN_BRIDGE_PYTHON` first.

Origin not running does **not** affect registration: the COM connection is built on the first tool call.

> **The `python` on PATH may be the Windows Store alias.** It is a 0-byte app-execution alias that exits 9009 and shadows the real interpreter, which is exactly the "no tools registered, no error" symptom above. After installing, run the shipped self-check:
> ```powershell
> node "$env:USERPROFILE\.dsh\profiles\desktop\node_modules\dsh-origin-bridge\bin\origin-bridge.mjs" --check
> ```
> It prints the interpreter it picked, whether `server.py` is readable, and whether `numpy` / `originpro` import (a missing `originpro` only warns — the tools still register). If it picks the wrong one, `setx ORIGIN_BRIDGE_PYTHON "<real interpreter>"` and fully restart dsh.

If the dependencies live in a venv, or you use a different profile, set these user environment variables (then reopen the terminal and fully restart dsh):

```powershell
setx ORIGIN_BRIDGE_PYTHON "C:\path\to\.venv\Scripts\python.exe"
setx ORIGIN_BRIDGE_HOME   "$env:USERPROFILE\.dsh\profiles\web\node_modules\dsh-origin-bridge"
```

Fully quit dsh and reopen; in a new chat say "list tools whose names contain origin" — you should see the 28 `mcp__origin_bridge__origin_*` tools. Uninstall: `dsh plugin --profile desktop remove dsh-origin-bridge`.

### Any other stdio MCP client (Claude Desktop, Cursor, Codex…)

`npm install dsh-origin-bridge` ships a launcher at `bin/origin-bridge.mjs`. Point your client's `command` at it (or at `node_modules/dsh-origin-bridge/bin/origin-bridge.mjs`), keep `serverName: origin_bridge`, and the tool names are `mcp__origin_bridge__origin_*`. The launcher probes every candidate in turn — `ORIGIN_BRIDGE_PYTHON`, then a `.venv` next to the package, then **each** `python`/`python3` on PATH (a Windows Store "app execution alias" is 0 bytes and exits 9009; it used to shadow the real interpreter and kill the server with no message) — and spawns the first one that actually reports a version. Run `node bin/origin-bridge.mjs --check` to see which interpreter it picked and whether `numpy` / `originpro` import (a missing `originpro` only warns: the tools still register and answer `missing_originpro`). When nothing works it prints every candidate with its reason and how to fix it, instead of a stack trace or a bare exit code.

### From source (to run tests or hack)

```powershell
cd C:\path\to\dsh-origin-bridge
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

The Origin-free suites run anywhere; `smoke_test.py` and `edge_checks.py` drive a real Origin:

```powershell
.\.venv\Scripts\python.exe smoke_test.py              # 136 checks, needs Origin
.\.venv\Scripts\python.exe edge_checks.py             # 102 checks, needs Origin
.\.venv\Scripts\python.exe fidelity_check.py           # 60 checks, needs Origin: does a value survive file -> sheet -> CSV
.\.venv\Scripts\python.exe test_asciiio.py            # 150 checks, Origin-free
.\.venv\Scripts\python.exe test_binio.py              # 26 checks, Origin-free; cross-checks point-for-point against a vendor .txt when one exists
.\.venv\Scripts\python.exe test_lifecycle.py          # 147 checks, Origin-free
.\.venv\Scripts\python.exe test_evidence.py           # 180 checks, Origin-free: a stale file is not evidence, freshness of the '#'-renamed candidate, empty names on close_pages, no ownership claimed when the probe failed
.\.venv\Scripts\python.exe test_paths.py              # 62 checks, Origin-free
.\.venv\Scripts\python.exe test_json_safety.py        # 63 checks, Origin-free
.\.venv\Scripts\python.exe test_readfile.py           # 12 checks, Origin-free
.\.venv\Scripts\python.exe test_sheet.py              # 75 checks, Origin-free: reading a worksheet back out and proving the data file it writes
.\.venv\Scripts\python.exe test_labtalk_guard.py      # 47 checks, Origin-free
.\.venv\Scripts\python.exe check_claims.py            # re-measures the suites and holds the README counts to them (CI runs it too)
.\.venv\Scripts\python.exe check_patch.py             # validates cordis.patch.yml (both inserts present, profile path from the host)
```

`requirements.txt` carries `pyyaml` next to `originpro`/`numpy` because the installer uses it to validate the YAML it writes into your profile; without it the installer can only warn that nothing was validated. To verify with the **official MCP SDK** instead of the raw JSON-RPC client here, `pip install "mcp>=1.0"` and run `python client_check.py` — it is intentionally not a bridge dependency, and it now says so instead of raising a bare ModuleNotFoundError.

For dsh registration from a source checkout, run `install_dsh.ps1` (backs up your profile patch, writes the insert block, validates the YAML afterwards) — see the [Chinese README](README.md) for the manual YAML and the three things that must be exactly right.

## The 29 tools

| Tool | Purpose |
|---|---|
| `origin_status` | Connection check, Origin version, open pages. **Call this first** |
| `origin_read_file` | Parse a file without touching Origin: encoding, delimiter, header rows, per-column long name/units/valid rows, a 3-value `sample` per column; refuses `.xls/.xlsx/.wks`; `.bin` gets the technique/points/method/axis-source route |
| `origin_import` | Import `.dat/.csv/.txt/.tsv/.xls/.xlsx/.wks` and workstation `.bin`; returns a `ws-N` handle and the column list. Multi-sheet Excel: pick one with `sheet="name"` (Origin's `sel=` takes the NAME; a numeric index imports 0 rows, and a wrong name is `sheet_not_found` listing the real sheets). Zero-padded code columns come in as text so `007` stays `007` |
| `origin_read_sheet` | **The reverse of import**: read the data back out of a worksheet — long names/units/display formats/column kinds (numeric, text, mixed, empty, **code**)/filled rows, plus the first `rows` values (1–200, missing as null); give `path` to write the whole sheet as csv/tsv/txt and have it **read back and checked** (header, row count, every row's width, sampled cells), with byte count and sha256. dates="iso" converts date columns' serials to ISO text (only for columns whose D label is a date format; raw values stay in sample_raw) |
| `origin_write` | Build a sheet from inline data: `columns={name:[values…]}` or `headers`+`rows` |
| `origin_formula` | Set a column formula (Fx) and recalculate once before reading back (`recalculated`), with `previous_formula`. Measured limit: Origin does NOT recalculate a formula column after a source cell changes externally — trigger it yourself with `origin_labtalk("run -p au;")` |
| `origin_plot` | Single or **multiple** curves; `template` uses Origin's own graph templates; `graph`+`layer` plots into a named layer. `plot_type` takes `line`/`scatter`/`line_symbol`/`column` plus, since 0.4.27, `box` (box plot — X axis is a category axis and the quartiles use Origin's own convention), `horizontal_bar`, and `scatter_arrow` (a fixed right-pointing decorative arrow on every point — not a vector or a difference between adjacent points); the last three are single-series only |
| `origin_layer` | Add a layer (right Y, stacked panels); returns the name Origin gave it as proof |
| `origin_layer_place` | Move an **existing** layer to a page rectangle `position=[left,bottom,right,top]` (percent). Stacked panels need layer 0 moved too, or the two draw over each other. The layer rectangle is `left/width/top/height`, NOT `x.from/x.to` (those are the axis ranges) — the move is verified only if the four values match, the axes did not move, and no series was lost |
| `origin_legend` | Legend from column long names or verbatim entries; 13 positions; text/visibility/coordinates read back. The auto-generated path is judged by "one row per plot", not by "the command did not complain" |
| `origin_style` | Axis titles, **log axes**, ranges and steps, per-curve color/width/symbol/size/fill/transparency — **each item read back** |
| `origin_annotate` | Text labels and reference lines in data coordinates |
| `origin_matrix` | Grid data → matrix → **heatmap / contour / 3D colored surface** |
| `origin_fit` | `linear`; presets `gauss/lorentz/voigt/expdec1/expdec2/sine/power/logistic/boltzmann/doseresp/cubic`; or `nlfitsing`+`func`. `fixed/starts/bounds` are each read back and verified (uniform `constraints`: `{param, action, ok, readback, why}`); a fit that did not converge (`fitstatus<0`, or iterations hitting the cap) reports `converged:false` with warnings instead of counting as success; `make_report` really creates the report pages and returns `report_pages`; nonlinear results carry parameter errors and derived values |
| `origin_chart_presets` | 40 scientific chart presets (XPS/XRD/UV-Vis/fluorescence/CV/Arrhenius…) |
| `origin_chart_preset` | One preset's full contract: required columns, default titles, suggested fit |
| `origin_chart_check` | Dry-run a preset's column expectations against your data, no Origin involved |
| `origin_chart_render` | One call: preset → styled figure (titles/kind/legend/image/opju) |
| `origin_export` | Export with existence/size/magic verification; PNG dimensions are read back; `all_graphs: true` exports every graph page into a directory in one call, each verified |
| `origin_view` | Render the graph and return it **as MCP image content the model can see** |
| `origin_save_project` | Save an editable `.opju` project |
| `origin_open` | Open an existing project |
| `origin_inspect` | Pages / layers / plot counts / live handles — **look before you guess indices** |
| `origin_close_pages` | Clean up accumulated pages (the root cause of stale pointers in long sessions); has `dry_run` |
| `origin_labtalk` | Escape hatch: raw LabTalk with mandatory read-back; a deny list blocks destructive statements (advisory, not a sandbox) |
| `origin_exit` | Quit Origin, optionally saving first; by default only instances this bridge started — an Origin the user opened is refused with `foreign_instance`, and `force:true` overrides it |
| `origin_instances` | List Origin instances: windowless background leftovers vs foreground windows, marking which this process started |
| `origin_reclaim` | Reclaim leftovers — **only instances this bridge can prove it started** (this session, or a recorded pid + process start time from an earlier run), and windowless only; unknown-ownership windowless instances are reported in `unowned` and need explicit `include_orphans:true`; anything with a window is listed for you to close yourself. A forced kill is confirmed against the process table; a survivor is reported as `stuck` |
| `origin_figure` | Main path: import → plot → titles → legend → image + opju in one call |

## Workstation `.bin` files

Files whose header starts `80 F2 1B 00` and name `Cyclic Voltammetry` / `A.C. Impedance` / `Amperometric i-t Curve` (CHI660E-class exports) end in **one** float32 array — the measured channel (current in A). **The potential axis is not in the file.** Origin Bridge reads the method block (Init/High/Low E, step, segments) from the header, rebuilds the triangle-wave axis, and **only accepts the reconstruction when the point count matches the file exactly** — otherwise it degrades to `axis=none` and says why, never plotting against a wrong X. i-t / CA / CP get a time axis from the sample interval; EIS frequency tables are a different parameter set and are reported as unavailable rather than guessed. The reconstruction was verified point-for-point against the vendor's own `.txt` exports (5 files × 600 points, 0 mismatches).

## Known limits

- `originpro` needs Origin **2021+**; OriginPro 2018C connects but imports 0 rows and `add_plot` kills the connector.
- Nonlinear fitting needs an **OriginPro** license; the standard edition gets an explicit `fit_function_unavailable`.
- `.bin` covers the `80 F2 1B 00` workstation format only; EIS .bin has the measured column only. Other vendors' binaries (Gamry / Autolab / Pine) are not attempted.
- Network paths are refused (`bad_path`): no UNC, no unmapped drives. Local paths with Chinese names, spaces, 200+ characters, `tiff→tif` renaming and auto-created directories all verified on real hardware.
- **Concurrency is guarded by a lock**: two sessions driving one Origin stomp each other's pages and handles. The first bridge to attach holds `%LOCALAPPDATA%\origin-bridge\session.lock`; a second live bridge gets a named `origin_busy` error naming the holder's pid. The lock is released on `origin_exit` or process exit, and a dead owner's lock is taken over through a rename that exactly one racer wins. A lock that cannot be read (empty/half-written) is **never** treated as dead: it answers `lock_unreadable` and is left untouched; an unwritable lock directory answers `lock_unavailable` instead of driving Origin unprotected (`ORIGIN_BRIDGE_LOCK_DIR` relocates it). Deleting the file is always the manual override.
- Long sessions accumulate pages; past ~200 the per-plot cost grows (0.7 s → 2.8 s at 300 pages). The engine warns every 50 new pages and `origin_close_pages` / `origin_exit` reset the counter.
- A windowless Origin is the *normal* state for a dsh-driven instance, so nothing ever kills instances implicitly: `origin_reclaim` acts only on windowless instances it can prove it started (pid + process start time), and only when you call it. Unknown-ownership windowless instances are reported, never silently killed.
- A close attempt while Origin is under automation pops the modal "being controlled by another program" box, and every COM call queues behind it until someone clicks OK. The bridge matches that box **by body text** — dismissed automatically on the timeout path (with a grace window), swept after each call for instances it spawned, reported per-instance by `origin_instances`, and cleared before `origin_reclaim`/`origin_exit` act. Every other dialog (save prompts, license) is reported but never clicked.
- **Cancellation is handled by the server, not the executor**: MCP `notifications/cancelled` is processed by the stdin reader and sets the cancellation event immediately. A queued task that has not started is skipped and answered with JSON-RPC `-32800`; a COM call already inside Origin cannot be stopped, reports `executed:"unknown"`, and new work is refused until the worker frees up.
- **numpy's first load deadlocks on Windows** if another thread is parked in a blocking stdin read: the worker's first `import originpro` hangs inside `_multiarray_umath`'s DLL load (reproduced). The server imports numpy before starting the reader thread to avoid it.
- Statistics (t-test / ANOVA / PCA / survival) are not provided — `originpro` doesn't offer them either.

## Troubleshooting

| Symptom | First check |
|---|---|
| Tools missing in dsh | Is the block a `- insert:` entry; is `name:` exactly `@deepseek-ai/dsh-mcp-client`; did you fully restart dsh; does `python server.py --tools` list 28 |
| `connection_error` | Origin ≥ 2021? `pip show originpro`? Exactly one `Origin64.exe` in Task Manager? |
| "Instance limit exceeded" | `origin_instances` to see them, `origin_reclaim` to close windowless leftovers; windows with titles may be your own unsaved work |
| `import_empty` | `origin_read_file` first; space-aligned and multi-header files are handled, so this means the file truly has no numeric rows |
| `com_timeout` | Origin stuck on some other dialog / license popup; the "being controlled by another program" box is dismissed by the bridge itself, plus a 15 s grace window. A timeout ends the **wait** only: a queued task that never started is cancelled (`executed:"cancelled"`), an in-flight one is reported as `executed:"unknown"` and is **never replayed** — inspect the real state before redoing a write |
| `foreign_instance` | The attached Origin was not started by this bridge (likely a project you opened yourself). Use `origin_exit(force=true)` if you really want it closed; otherwise `origin_save_project` first, or use `origin_reclaim` for leftovers only |
| Image missing | `origin_inspect` → `plots` count; Chinese/space/long paths are verified, no need to ASCII-fy |
| `bad_path` / `target_locked` | The path is wrong (directory as filename, unmapped drive) or the target exists read-only; the bridge will not overwrite |
| `origin_busy` | Another bridge session holds Origin (lock at `%LOCALAPPDATA%\origin-bridge\session.lock`). Wait for it, or delete the lock file if it is wedged |
| Install fails `ERR_PNPM_NO_MATCHING_VERSION` | Mirror lag: add `--registry=https://registry.npmjs.org/` once, or use a `file:` offline bundle |
| Installed, but zero `origin_*` tools (any profile but desktop) | Run `python check_patch.py` on the profile patch: the `server.py` path must come from `ctx.get('profileContext').dir`. A hardcoded `profiles/desktop` makes every other profile lose all tools silently, because `failOnStartupError: false` downgrades "cannot open server.py" to a log line the UI never shows. Patches from ≤0.4.21 hardcode it |
| The installer says "already installed" but there are no tools | `install_dsh.ps1` used to match the entry id as a substring of the whole file, so its own comment lines counted as the entry and it wrote nothing, exit 0. 0.4.22 anchors the match to a real YAML line and validates the result with PyYAML, rolling back from a backup on failure |
| `unknown_arguments` | A misspelled argument name (`colour` for `color`, `xscale` for `x_scale`). Since 0.4.22 these are refused with the list of allowed names — before, they were accepted and changed nothing, which looked like a successful call |
| `plot_empty_column` | The y column has no numeric value (text, or empty). It used to draw an empty 0..10 axis labelled `verified`; `origin_read_sheet` shows what is really in the column |
| `origin_layer_place` rectangle properties | 0.4.27 wrote `[left,bottom,right,top]` into `layerN.x.from/x.to/y.from/y.to` — those are the **axis ranges**, not the layer rectangle. Measured: the layer never moved, the data fell outside the new range and vanished, `plot_list()` still said 1, and reading the same wrong properties back "verified" it | Now writes `layerN.left/width/top/height` (`top = 100 - top`) and checks three things: rectangle matches, axis ranges unchanged, series count not reduced. Any failure is `layer_position_failed` |
| `dates="iso"` never converted | It keyed on `ws.get_label(i,"D")`, which returns `""` for every column in originpro 1.1.15, so the conversion never happened and never errored — you silently got 45292 back | It reads the column object's `col.GetDataFormat()` (`DF_DATE=3`/`DF_TIME=2`), the same test originpro's own `to_list` uses; `dates_converted` reports `date`/`time`. Note: setting a date format on a column that already holds numbers **wipes the values in Origin** — format first, then write |
| `style()` axis-title token cleanup | Clearing `%(?X)` used `xb.text$=""`, a property of the **active window**. Measured: with graph A active, styling graph B's Y title wiped A's real title `"AAA"` to `""` and left B's debris | It now goes through the layer object `lay.axis("x").title = ""`, reads back, and records `failed` if the token survived instead of pretending it went away |
| preset_kind_unsupported | The preset's plot kind cannot be drawn here (radar / sankey / heatmap / 3d / ridgeline / forest / bubble / paired_line / matrix…). The error names the tool that can (origin_matrix, origin_layer+origin_plot, origin_fit). ox, horizontal_bar and scatter_arrow became drawable in 0.4.27 — each verified by exporting and looking at the picture; iolin has no drawable type and is rendered as a BOX plot with a warning (since 0.4.29 it no longer claims kind_faithful); the rest take plot_type= for line/scatter/line+symbol/column |
| `plot_type_needs_single_series` | `box` / `horizontal_bar` / `scatter_arrow` exist only on the single-series plotxy path; a multi-column call, or one carrying `layer`/`graph`/`template`, goes through `add_plot`, which has no letter option for them. Split it into one call per series |
| `linear_ignored_starts` | `origin_fit(kind="linear")` has no initial guesses; `starts` used to be applied as a pin. Use `fixed={"Intercept": 0}` to fix a parameter, or a nonlinear `kind=nlfitsing` to set starts |
| `client_check.py` says `No module named 'mcp'` | That check drives the official MCP SDK, which the bridge deliberately does not use. `python -m pip install "mcp>=1.0"`; `smoke_test.py` covers the same protocol ground without it |
| `export_unverified` / `save_unverified` | Origin said success but the target file did not change — usually because a **previous** figure/project already sits at that path. Use a new name (a timestamp is easiest) or delete the old file; it may also be open in an image viewer, Origin, or a sync client and refused an overwrite |
| `origin_instances` reports `ownership: "uncertain"` | The pre-connect process probe failed (powershell blocked by AV, or timed out), so this session claims **no** instances and `origin_exit` answers `foreign_instance`. If you know the instance is the bridge's own, `origin_exit(force=true)`; a fresh dsh with a working probe clears it |
| `origin_close_pages(names=[])` closed nothing | Intended: an empty list means "nothing selected". Omit `names` to close every page of that kind, and check `dry_run: true` / `would_close` first |
| Interpreter not found / `origin-bridge` dies at once (9009) | The first `python` on PATH is often the Windows Store app-execution alias (0 bytes, exits 9009) shadowing the real one. Run `node bin/origin-bridge.mjs --check` to see what it picked and whether `numpy` / `originpro` import, then `setx ORIGIN_BRIDGE_PYTHON "<real interpreter>"`. Same for dsh: `cordis.patch.yml` defaults to `python` on PATH |

The [Chinese README](README.md) also carries a maintainer table of **30+ measured originpro/Origin traps** (silent no-ops, the real `plotxy` codes, `set_formula`'s actual 0-based index, COM thread affinity, the missing-value sentinel, the export filter rewriting `#`…) — if you maintain anything that drives Origin from Python, read it.

## Trademark & license

This is an independent third-party tool, **not affiliated with, endorsed by or sponsored by** OriginLab Corporation. Origin and OriginPro are trademarks of OriginLab Corporation; this tool drives Origin the normal way through OriginLab's publicly published `originpro` Python package and distributes none of OriginLab's binaries, icons or documentation.

MIT © Origin Bridge Contributors
