"""Origin automation engine.

Every COM call is marshalled onto one dedicated worker thread: COM automation
is thread-affine, and driving Origin from the stdio reader thread is what makes
other bridges hang. (originpro 1.1.15 on Windows binds to OriginExt/SWIG, not
comtypes — the old comment said otherwise; the thread-affinity rule still holds.)

Object references handed to the model are opaque handles ("ws-1", "gr-2") backed
by a registry, because parsing Origin's own [Book]Sheet! range strings back and
forth is the most common source of silent failures.
"""

import atexit
import csv
import datetime
import gc
import hashlib
import json
import math
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time

import asciiio
import binio

MISSING_SENTINEL = -1.23456789e-300
_INF = float("inf")
# Verified against OriginPro 2024 SR1 by exporting each code and looking at the
# image: 200 line, 201 symbol, 202 line+symbol, 203 column.
PLOT_CODES = {"line": 200, "scatter": 201, "line_symbol": 202, "column": 203,
              # Measured on OriginPro 2024 SR1 (2026-12-03) by exporting each id and
              # looking at the picture, not by trusting the return value: plotxy
              # answers True for ids it then draws nothing for.
              "box": 206, "horizontal_bar": 215, "scatter_arrow": 208}
# Same kinds as the letters add_plot() takes (verified by viewing the export).
PLOT_LETTERS = {"line": "l", "scatter": "s", "line_symbol": "y", "column": "c",
                "box": "b", "horizontal_bar": "b", "scatter_arrow": "s"}
# Kinds that only work through plotxy. add_plot takes a letter and has no box /
# horizontal / arrow option, so asking for one of these on a multi-series or
# second-layer call has to be refused rather than silently drawn as a plain series.
PLOT_XY_ONLY = ("box", "horizontal_bar", "scatter_arrow")
# originpro passes this integer straight to layadd, and the layer's own name is the
# proof: read back as BottomXLeftY/TopX/RightY/LeftY/TopXRightY/BottomXRightY/Inset.
# Humans say "bottom" for the plain below-axis layer, which is code 0 (BottomXLeftY).
LAYER_TYPES = {"bottom": 0, "bottom_left": 0, "top": 1, "right": 2, "left": 3,
               "top_right": 4, "bottom_right": 5, "inset": 6}
# What Origin itself calls each layer, read back from layer.name after add_layer.
LAYER_NAME_BY_CODE = {0: "BottomXLeftY", 1: "TopX", 2: "RightY", 3: "LeftY",
                      4: "TopXRightY", 5: "BottomXRightY", 6: "Inset"}
# originpro's scale setter takes a name but the getter returns the int.
SCALE_TYPES = {"linear": 1, "log10": 2, "log": 2, "probability": 3, "probit": 4,
               "reciprocal": 5,
               "offset_reciprocal": 6, "logit": 7, "ln": 8, "natural_log": 8, "log2": 9}
# originpro's setter only understands its own names, so a friendly alias such as
# "log" has to be translated back before it reaches layer.xscale.
SCALE_NAMES = {1: "linear", 2: "log10", 3: "probability", 4: "probit", 5: "reciprocal",
               6: "offset_reciprocal", 7: "logit", 8: "ln", 9: "log2"}
# new_graph(template=NAME) accepts these OriginPro 2024 template stems (extension
# optional) and returns None for an unknown one, which is how they get validated.
GRAPH_TEMPLATES = ("line", "scatter", "linesymb", "column", "doubley",
                   "heat_map", "cmap", "mesh", "contline", "contgray", "3d",
                   "glwireface", "pie", "box", "histdist", "polar", "ternary",
                   "vector", "errbar")
# NLFit(func) raises "Invalid fitting function" for anything not installed, so
# these were each constructed successfully on OriginPro 2024 SR1.
FIT_PRESETS = {"gauss": "Gauss", "gaussian": "Gauss", "lorentz": "Lorentz",
               "voigt": "Voigt", "expdec1": "ExpDec1", "expdec2": "ExpDec2",
               "expdecay": "ExpDec1", "sine": "Sine", "power": "Power",
               "logistic": "Logistic", "boltzmann": "Boltzmann", "doseresp": "DoseResp",
               "cubic": "Cubic", "poly3": "Cubic"}
# Legend anchors are layer DATA coordinates (Legend.x/.y read back exactly), so a
# position is a fraction of the axis span rather than a page measurement.
LEGEND_POSITIONS = {
    "top_left": (-0.30, 1.10), "top": (0.50, 1.10), "top_right": (1.30, 1.10),
    "left": (-0.30, 0.50), "right": (1.30, 0.50),
    "bottom_left": (-0.30, -0.10), "bottom": (0.50, -0.10), "bottom_right": (1.30, -0.10),
    "inside_top_left": (0.12, 0.88), "inside_top_right": (0.88, 0.88),
    "inside_bottom_left": (0.12, 0.12), "inside_bottom_right": (0.88, 0.12),
    "inside": (0.75, 0.80),
}
IMAGE_MAGIC = {".png": b"\x89PNG\r\n\x1a\n", ".tif": b"II*\x00", ".tiff": b"II*\x00",
               ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff",
               ".pdf": b"%PDF", ".svg": b"<", ".emf": b"\x01\x00\x00\x00"}
ASCII_EXTS = (".dat", ".csv", ".txt", ".tsv")


class OriginError(Exception):
    def __init__(self, code, message, next_actions=(), **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.next_actions = list(next_actions)
        self.extra = extra


# ---------------------------------------------------------------- COM thread

_q = queue.Queue()
_thread = None
_thread_lock = threading.Lock()
_op = None
_suspect = False
_inflight = [None]    # box currently executing on the worker
_abandoned = [None]   # a timed-out box that may still be running
_thread_trace = {"attach": [], "reset": []}
_release_stats = []
_cancel_local = threading.local()


def _com_object_count():
    """originpro's live COM-wrapper counter, or None when it is not loaded.

    BaseObject.__init__ increments it, __del__ decrements it. A reset that really
    drops every wrapper leaves 0 here — the closest thing to a release proof
    without hooking SWIG.
    """
    mod = sys.modules.get("originpro")
    if mod is None:
        return None
    cfg = getattr(mod, "config", None) or sys.modules.get("originpro.config")
    counter = getattr(cfg, "_OBJS_COUNT", None) if cfg is not None else None
    try:
        return int(counter[0])
    except Exception:
        return None


def set_cancel_event(event):
    """Server hook: the cancellation event of the request running on this thread.

    None clears it. call() polls this event while waiting on the COM worker, so
    a queued task can be skipped instead of executing after the client gave up.
    """
    _cancel_local.event = event


def _trace_thread(kind):
    """Remember which threads attach/detach, for the thread-affinity experiment."""
    trace = _thread_trace[kind]
    trace.append(threading.get_ident())
    del trace[:-8]


def _worker():
    while True:
        fn, args, kwargs, box = _q.get()
        # A queued call whose caller already timed out must not run later as if
        # nothing happened: timeouts end the WAIT, not the work.
        if box.get("cancel") is not None and box["cancel"].is_set():
            box["cancelled"] = True
            box["done"].set()
            continue
        _inflight[0] = box
        box["started"] = True
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # re-raised on the caller's thread
            box["error"] = exc
        finally:
            _inflight[0] = None
            if _abandoned[0] is box:
                _abandoned[0] = None
        box["done"].set()


def _dismiss_all_busy_dialogs():
    """Click the busy box on every Origin instance; returns dismissed titles.

    Never raises. This runs on the timeout path inside call(), where an exception
    here would replace the `com_timeout` diagnosis the user actually needs with an
    unrelated OSError (measured: `EnumWindows failed` did exactly that). A failed
    probe means "no dialogs seen", which for a sweep is the safe direction — but the
    reason is kept in _probe_notes so a tool can still explain itself.
    """
    titles = []
    try:
        rows = _process_rows()
        if rows is None:
            _trace_probe("busy-dialog sweep skipped: the process table is unavailable")
            return titles
        for row in rows:
            try:
                titles.extend(_dismiss_busy_dialogs(row["pid"]))
            except Exception as exc:  # noqa: BLE001
                _trace_probe("busy-dialog sweep failed on pid %s: %r" % (row.get("pid"), exc))
    except Exception as exc:  # noqa: BLE001
        _trace_probe("busy-dialog sweep failed: %r" % (exc,))
    return titles


def _dismiss_own_busy_dialogs():
    """Post-call opportunistic sweep over the instances WE spawned.

    Only EnumWindows on known pids (~1ms): _process_rows' powershell probe is
    far too heavy to run per call. Attached instances the user spawned keep the
    instances/reclaim/timeout paths for coverage.
    """
    dismissed = []
    try:
        for pid in list(_started_pids):
            dismissed.extend(_dismiss_busy_dialogs(pid))
    except Exception:
        pass
    return dismissed


def call(fn, *args, timeout=240, retry_safe=False, cancel=None, **kwargs):
    """Run fn on the COM worker thread.

    retry_safe must only be set for functions that are safe to run twice (pure
    reads). A dead COM pointer used to replay every call once, including
    origin_write/origin_plot — the model then saw a timeout, retried, and the
    side effect had already been performed twice.

    cancel is an optional threading.Event (the server passes the MCP
    request-cancelled event via set_cancel_event). A queued task is skipped when
    the event fires; a task already inside Origin cannot be stopped and is
    reported as executed="unknown".
    """
    global _thread, _suspect
    ev = cancel if cancel is not None else getattr(_cancel_local, "event", None)
    with _thread_lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_worker, daemon=True, name="origin-com")
            _thread.start()
    busy = _abandoned[0]
    if busy is not None and busy.get("started") and not busy["done"].is_set():
        # The previous call timed out while the worker was inside COM; it may still
        # be running. Queueing behind it only produces a second timeout and hides
        # the real state, so refuse until the worker frees up.
        raise OriginError(
            "origin_busy",
            "上一次调用超时后仍在 Origin 里执行，结果未知；现在再排队只会撞在同一个卡住的 COM 调用后面",
            ["用 origin_instances 看 Origin 是否卡在弹窗/对话框",
             "必要时 origin_exit 或结束 Origin64.exe，然后重试"])
    if _suspect:
        # A previous call left Origin's COM channel in a bad state (a destroyed page
        # keeps a C-level error pending, which then surfaces from an unrelated call).
        # Re-attach once, lazily, so one wedge does not poison the whole session.
        _suspect = False
        _reset_connection_in_place()
    for attempt in (0, 1):
        box = {"done": threading.Event(), "cancel": threading.Event(), "started": False}
        _q.put((fn, args, kwargs, box))
        deadline = time.time() + timeout
        while not box["done"].wait(0.2):
            if ev is not None and ev.is_set():
                # Client gave up. If the worker has not picked the task up it will
                # skip it; if it is already inside Origin, this call reports the
                # truth and blocks new work until the worker frees up.
                box["cancel"].set()
                if box.get("started"):
                    _abandoned[0] = box
                    state = "unknown"
                    hint = "取消到达时任务已经在 Origin 里执行，结果未知"
                else:
                    box["done"].wait(1.0)   # let the worker skip it
                    state = "cancelled" if box["done"].is_set() else "queued"
                    hint = ("任务还没开始，已取消" if state == "cancelled"
                            else "取消标记已设下，排到队头时任务会被跳过")
                raise OriginError(
                    "cancelled",
                    "请求被 MCP 客户端取消；%s" % hint,
                    ["用 origin_inspect 确认真实状态，再决定要不要重做"],
                    executed=state)
            if time.time() >= deadline:
                break
        if not box["done"].is_set():
            # The likeliest non-crash block is the "正由另一个程序控制" message box:
            # someone asked Origin to close while a client holds COM. It is our hold
            # as often as not, so click the box and give the queued call a grace
            # window instead of timing out with advice the model cannot act on.
            box["cancel"].set()
            dismissed = _dismiss_all_busy_dialogs()
            if dismissed and box["done"].wait(15):
                pass
            elif box["done"].is_set():
                pass                       # finished (or cancelled) during the grace
            else:
                if box.get("started"):
                    _abandoned[0] = box
                    state = "unknown"      # it is inside Origin right now
                    hint = "这次任务可能仍在 Origin 里继续执行，结果未知"
                else:
                    box["done"].wait(1.0)  # give the worker a moment to skip it
                    state = "cancelled" if box["done"].is_set() else "queued"
                    hint = ("任务还没开始，已取消" if state == "cancelled"
                            else "任务还在队列里没开始，取消标记已设下")
                raise OriginError(
                    "com_timeout",
                    "Origin 在 %d 秒内没有响应；%s%s" % (
                        timeout, hint,
                        "（挡着一个「%s」的对话框，已替你点掉，重试仍超时说明还有别的弹窗）"
                        % dismissed[0] if dismissed else ""),
                    ["看 Origin 窗口是否卡在其他对话框或许可证弹窗（origin_instances 会逐个报告）",
                     "任务结果未知时先 origin_inspect 确认真实状态，再决定要不要重做",
                     "任务管理器结束 Origin64.exe 后重试"],
                    executed=state,
                )
        if "error" not in box:
            if box.get("cancelled"):
                raise OriginError(
                    "com_timeout",
                    "Origin 在 %d 秒内没有响应；任务还没开始，已取消" % timeout,
                    ["origin_instances 看 Origin 是否卡住", "必要时结束 Origin64.exe 后重试"],
                    executed="cancelled")
            # A close attempt during the call leaves the busy box on screen even
            # after the call succeeds — clear it before handing the result back.
            _dismiss_own_busy_dialogs()
            return box["value"]
        exc = box["error"]
        # Once per call: Origin's cached COM pointer can go stale when the process
        # dies (user closed it, instance limit, exit tool). Every later call then
        # fails identically, so always drop the pointer and let origin() re-attach
        # — but only declared-safe (read-only) functions are replayed. A write that
        # failed halfway must surface, not run twice.
        if attempt == 0 and _dead_app(exc):
            reset_ok = _reset_connection_in_place()
            if retry_safe and reset_ok:
                continue
        raise exc


_DEAD_APP_MARKS = ("returned a result with an exception set", "ApplicationBase_",
                   "-2147417851", "-2147023170", "RPC 服务器不可用",
                   "The object invoked has disconnected from its clients",
                   "com_error", "Pywintypes.com_error")


def _dead_app(exc):
    """True when Origin's COM connection itself is gone, not when an argument was bad."""
    if isinstance(exc, OriginError):
        # server.py flattens a raw SystemError into code="internal_error" before it
        # reaches here, so judge by the message text rather than the code.
        return any(m in exc.message for m in _DEAD_APP_MARKS)
    text = "%s: %s" % (type(exc).__name__, exc)
    return isinstance(exc, SystemError) or any(m in text for m in _DEAD_APP_MARKS)


def _reset_connection():
    """Forget the cached originpro module and its dangling Application pointer.

    Runs on the COM worker whenever the worker is free (call(), reclaim_safe,
    exit). After dropping our references, collect on this thread so originpro's
    wrapper __del__ (which decrements _OBJS_COUNT) runs here, next to the
    attachment, and record the counter before/after for the release proof.
    """
    global _op, _suspect
    _trace_thread("reset")
    before = _com_object_count()      # before dropping our references
    _op = None
    _suspect = False
    # Page wrappers belong to the Origin process we just lost: keeping them would
    # let the next call fail with a mystery error instead of "句柄无效，请重新导入".
    _handles.clear()
    _names.clear()
    mod = sys.modules.get("originpro")
    if mod is None:
        return False
    po = getattr(mod, "po", None)
    if po is not None and "_app" in getattr(po, "__dict__", {}):
        try:
            po.__dict__["_app"] = None
        except Exception:
            return False
    if before:
        gc.collect()
    after = _com_object_count()
    _release_stats.append({"thread": threading.get_ident(),
                           "before": before, "after": after})
    del _release_stats[:-8]
    return True


def mark_suspect():
    """Flag the COM channel as damaged: the next call re-attaches before running."""
    global _suspect
    _suspect = True


def origin():
    """Import originpro and force the COM connection (launches Origin if needed)."""
    global _op, _ownership_uncertain
    if _op is not None:
        return _op
    try:
        import originpro as op
    except ImportError as exc:
        raise OriginError("missing_originpro", "这个 Python 环境里没有 originpro：%s" % exc,
                          ["pip install originpro"])
    holder = _session_lock_acquire()
    if holder and holder.get("error"):
        # Fail closed: without a lock we cannot rule out a second session driving
        # the same Origin, and the damage (interleaved calls, one session's
        # close_pages evicting the other's handles) is worse than a clear refusal.
        raise OriginError(holder["error"], holder["message"],
                          holder.get("next_actions") or [])
    if holder:
        raise OriginError(
            "origin_busy",
            "另一个桥会话正在驱动 Origin（bridge_pid=%s，从 %s 起）——两个会话同时驱动会互相踩页面和句柄"
            % (holder["bridge_pid"], holder["started_at"]),
            ["等那个会话用完（它的桥进程退出或调用 origin_exit 会自动释放）",
             "确定那边已结束后重试；卡死了就删掉锁文件 %s 再重试" % _SESSION_LOCK])
    # Record who was already running: anything that appears after we connect was
    # started by us, and anything windowless that predates us is an orphan left by
    # a client that exited without releasing its Origin.
    before = _process_rows()
    try:
        op.path()
    except Exception as exc:
        raise OriginError(
            "connection_error",
            "连不上 Origin 自动化服务器：%s" % exc,
            ["确认装了 Origin/OriginPro 2021 或更高（originpro 的硬性下限）",
             "确认 Origin 与 Python 都是 64 位",
             "若任务管理器里有多个 Origin64.exe，只保留一个",
             "长会话攒页面后桥会坏：先 origin_exit 让插件重启 Origin",
             "实例数到上限时：origin_reclaim 会关掉没有窗口的残留实例"],
        )
    existing = {row["pid"] for row in before} if before is not None else set()
    after = _process_rows()
    if before is None:
        # Fail closed on ownership. The pre-connect probe timed out or powershell
        # was blocked (AV, cold spawn), so we cannot tell "started by us" from "the
        # user's own Origin". Recording everything as ours is the dangerous direction:
        # measured by stubbing _process_rows (None first, then the user's windowed
        # pid), the user's instance landed in _started_pids AND owned.json, after
        # which origin_exit no longer refused with foreign_instance and force-less
        # reclaim would close it.
        _ownership_uncertain = True
    elif after is not None:
        # Forget instances that died while we were not looking (user closed
        # Origin, crash): a stale pid would otherwise make _attached_pid()
        # ambiguous on the next exit.
        _started_pids.intersection_update({row["pid"] for row in after})
        new_rows = [row for row in after if row["pid"] not in existing]
        _started_pids.update(row["pid"] for row in new_rows)
        _owned_record(new_rows)
    _trace_thread("attach")
    _op = op
    return op


# ------------------------------------------------------- instance lifecycle

ORIGIN_EXE = "Origin64.exe"
_started_pids = set()   # instances that appeared because WE connected
# True when the pre-connect process probe failed, so "which Origin instances existed
# before us" is unknown. Ownership must then not be claimed at all: the fallback
# `existing = set()` made EVERY instance on the machine look like one we started,
# which hands origin_exit the right to quit the user's own project (and lets
# reclaim kill their background script instance).
_ownership_uncertain = False


# Ownership on disk: a bridge that crashes leaves its Origin running, and the
# next session must be able to tell "this orphan is ours from a previous run"
# apart from "somebody else's background Origin". pid alone is not proof (pids
# are reused); the pair (pid, process start time) is.
#
# Whether that record could be READ and WRITTEN is itself information: a silent {}
# turns "I could not load my own history" into "these instances were never mine", so
# reclaim reports them as unowned forever and origin_exit refuses them as
# foreign_instance. Measured: an unwritable session dir dropped the record and the
# bridge's own orphan then looked like a stranger's.
_owned_state = ["missing"]


def _owned_file():
    return os.path.join(_SESSION_DIR, "owned.json")


def _owned_load():
    try:
        with open(_owned_file(), encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        _owned_state[0] = "missing"
        return {}
    except OSError as exc:
        _owned_state[0] = "unreadable: %s" % (exc.strerror or exc)
        return {}
    except ValueError as exc:
        _owned_state[0] = "corrupt: %s" % exc
        return {}
    if not isinstance(data, dict):
        _owned_state[0] = "corrupt: not an object"
        return {}
    out = {}
    for key, value in data.items():
        try:
            if isinstance(value, str):
                out[int(key)] = value
        except (TypeError, ValueError):
            continue
    _owned_state[0] = "ok" if out else "empty"
    return out


def _owned_save(owned):
    """Persist the ownership record; record (and report) a write failure."""
    try:
        os.makedirs(_SESSION_DIR, exist_ok=True)
        tmp = _owned_file() + ".%d.tmp" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({str(k): v for k, v in owned.items()}, fh)
        os.replace(tmp, _owned_file())
        _owned_state[0] = "ok" if owned else "empty"
        return True
    except OSError as exc:
        _owned_state[0] = "unwritable: %s" % (exc.strerror or exc)
        _trace_probe("ownership record could not be written: %r" % (exc,))
        return False


def _owned_record(rows):
    """Remember instances we spawned: pid + the start time the probe saw."""
    owned = _owned_load()
    for row in rows:
        if row.get("started"):
            owned[int(row["pid"])] = row["started"]
    _owned_save(owned)


def _owned_forget(pids):
    owned = _owned_load()
    changed = False
    for pid in pids:
        if owned.pop(int(pid), None) is not None:
            changed = True
    if changed:
        _owned_save(owned)


def _row_owned(row, owned=None):
    """Proof of ownership: same session, or the recorded (pid, start time)."""
    pid = row["pid"]
    if pid in _started_pids:
        return True
    owned = _owned_load() if owned is None else owned
    return bool(row.get("started")) and owned.get(pid) == row["started"]


def _trace_probe(msg):
    """Remember why a probe failed, so the tool that gave up can say so."""
    _probe_notes.append(str(msg)[:200])
    del _probe_notes[:-4]


_probe_notes = []


def _process_rows():
    """List Origin64 processes as {pid, started, window}, or None if unknown.

    MainWindowHandle is what separates an instance the human can see from an
    orphan a departing client left behind: originpro launches Origin on demand
    and Origin does not quit when its client process exits.

    A failed probe returns None, never an empty list: an empty list reads as
    "there is nothing to reclaim", which is the one thing a caller must not be
    told when we could not actually look.
    """
    del _probe_notes[:]
    if os.name != "nt":
        return []
    # The sentinel matters: `Get-Process X -ErrorAction SilentlyContinue` sets $? to
    # false when nothing matches, and powershell -Command then EXITS 1 with empty
    # stdout — so "no Origin is running", the most common answer of all, is
    # indistinguishable from "powershell itself failed" if you only look at the exit
    # code. Measured 2026-11-26 on a machine with no Origin: rc=1, no stdout, no
    # stderr. The script now ends with a marker and an explicit exit 0, so rc != 0 or
    # a missing marker really does mean the probe could not run.
    probe_ok = "__OB_PROBE_OK__"
    script = ("$ErrorActionPreference='SilentlyContinue';"
              "Get-Process Origin64 -ErrorAction SilentlyContinue | ForEach-Object {"
              "\"$($_.Id)|\" + $(try { $_.StartTime.ToString('o') } catch { '' }) + "
              "\"|$($_.MainWindowHandle)\" };"
              "Write-Output '%s'; exit 0" % probe_ok)
    try:
        completed = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                                   capture_output=True, text=True, timeout=25)
    except Exception as exc:  # noqa: BLE001
        # Say WHY. A bare None here is the one answer that must stay explainable:
        # everything downstream (ownership, reclaim, exit) turns on it.
        _trace_probe("powershell could not be run: %r" % (exc,))
        return None
    out = completed.stdout or ""
    if completed.returncode != 0:
        _trace_probe("powershell exited %d: %s" % (completed.returncode,
                                                   (completed.stderr or "").strip()[:200]))
        return None
    if probe_ok not in out:
        # The script did not reach its last line: partial output, no conclusion.
        _trace_probe("powershell did not finish the probe (no end marker); stderr: %s"
                     % ((completed.stderr or "").strip()[:200],))
        return None
    rows = []
    dropped = 0
    for line in out.splitlines():
        line = line.strip()
        if not line or line == probe_ok:
            continue
        parts = line.split("|")
        if len(parts) != 3:
            dropped += 1
            continue
        try:
            rows.append({"pid": int(parts[0]), "started": parts[1], "window": int(parts[2] or 0)})
        except ValueError:
            dropped += 1
    if dropped:
        # Output we could not parse means the table is not trustworthy as a whole:
        # silently dropping a line would drop an instance from every downstream answer.
        _trace_probe("%d unparsable line(s) in the process table" % dropped)
        return None
    return rows


def _terminate(pid, force=False):
    args = ["taskkill"] + (["/F"] if force else []) + ["/PID", str(pid)]
    return subprocess.run(args, capture_output=True, text=True, timeout=30)


# The "Origin 正由另一个程序控制 / is being controlled by another program"
# message box: a client holds COM while something asks Origin to close. The box
# is system-modal for that process and every COM call queues behind it until
# someone clicks 确定 — which is our fault when the "another program" is us, so
# we click it ourselves. Text-matched on purpose: a save prompt or a license
# dialog gets REPORTED (instances) but never clicked, because guessing wrong
# there loses work.
_BUSY_DIALOG_TEXT = ("另一个程序控制", "controlled by another program")
_DIALOG_CLASS = "#32770"
_BTN_CLICK = 0x00F5


def _window_text(hwnd):
    import ctypes
    buf = ctypes.create_unicode_buffer(512)
    ctypes.windll.user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _dialog_body(hwnd):
    """A MessageBox keeps its message in a child Static control — the window
    title is just 'OriginPro 2024'. Concatenate title + child texts."""
    import ctypes
    texts = [_window_text(hwnd)]
    FindWindowExW = ctypes.windll.user32.FindWindowExW
    child = FindWindowExW(hwnd, None, None, None)
    while child:
        cls = ctypes.create_unicode_buffer(64)
        ctypes.windll.user32.GetClassNameW(child, cls, 64)
        if cls.value == "Static":
            texts.append(_window_text(child))
        child = FindWindowExW(hwnd, child, None, None)
    return "\n".join(t for t in texts if t)


def _busy_dialogs(pid):
    """Visible dialog windows of `pid` whose text matches the busy message."""
    if os.name != "nt":
        return []
    import ctypes
    import ctypes.wintypes as wt
    found = []
    EnumWindows = ctypes.windll.user32.EnumWindows
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    GetClassName = ctypes.windll.user32.GetClassNameW
    IsWindowVisible = ctypes.windll.user32.IsWindowVisible
    GetWindowThreadProcessId = ctypes.windll.user32.GetWindowThreadProcessId

    @WNDENUMPROC
    def on_window(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(256)
        GetClassName(hwnd, buf, 256)
        if buf.value != _DIALOG_CLASS or not IsWindowVisible(hwnd):
            return True
        owner_pid = wt.DWORD()
        GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if owner_pid.value != pid:
            return True
        body = _dialog_body(hwnd)
        if any(t in body for t in _BUSY_DIALOG_TEXT):
            found.append({"hwnd": hwnd, "title": _window_text(hwnd), "body": body})
        return True

    EnumWindows(on_window, 0)
    return found


def _dismiss_busy_dialogs(pid):
    """Click 确定 on the busy dialog. Returns the matched texts dismissed."""
    import ctypes
    dismissed = []
    for box in _busy_dialogs(pid):
        # The default button (确定/OK) receives BM_CLICK without needing its hwnd:
        # PostMessage to the box itself with an IDC override is unreliable across
        # localizations, so find the button child and click that.
        hwnd = box["hwnd"]
        btn = ctypes.windll.user32.FindWindowExW(hwnd, None, "Button", None)
        target = btn if btn else hwnd
        ctypes.windll.user32.PostMessageW(target, _BTN_CLICK, 0, 0)
        dismissed.append(box["body"].replace("\n", " ")[:80])
    return dismissed


def _wait_pid_gone(pid, started="", timeout=5.0):
    """'gone' | 'alive' | 'unknown'. Polls the cheap liveness check; the process
    table (one powershell spawn) is consulted once, at the deadline, so a 5 s
    wait no longer spawns ~20 powershell processes."""
    deadline = time.time() + timeout
    while True:
        if not _pid_alive(pid):
            return "gone"          # exit code already says dead (pid may be a zombie)
        if time.time() >= deadline:
            rows = _process_rows()
            if rows is None:
                return "unknown"
            row = next((r for r in rows if r["pid"] == pid), None)
            if row is None:
                return "gone"
            if started and row.get("started") and row["started"] != started:
                return "gone"
            return "alive"
        time.sleep(0.25)


def _close_pid(pid, started="", verify_timeout=5.0):
    """Ask for a polite exit first; escalate to a forced kill only if it survives.

    Returns 'closed' | 'force_closed' | 'stuck' | 'unverified'. 'force_closed'
    means taskkill ran AND the process is confirmed gone — reporting the kill
    alone is how a still-running Origin got counted as reclaimed.
    """
    _terminate(pid)
    for _ in range(6):
        time.sleep(0.5)
        # A close that Origin refuses (the controlling client is still attached —
        # possibly someone else's) parks the "正由另一个程序控制" box on screen for
        # as long as we keep polling. Clicking 确定 does not make Origin exit, but
        # it does stop the box from sitting there until the force-kill lands.
        _dismiss_busy_dialogs(pid)
        rows = _process_rows()
        if rows is None:
            continue  # probe failed; keep polling rather than guessing "gone"
        row = next((r for r in rows if r["pid"] == pid), None)
        if row is None:
            return "closed"
        if started and row.get("started") and row["started"] != started:
            return "closed"                   # pid reused: our instance is gone
    rows = _process_rows()
    if rows is not None:
        row = next((r for r in rows if r["pid"] == pid), None)
        if row is None:
            return "closed"
        if started and row.get("started") and row["started"] != started:
            return "closed"                   # pid reused before the kill landed
    _terminate(pid, force=True)
    state = _wait_pid_gone(pid, started, timeout=verify_timeout)
    if state == "gone":
        return "force_closed"
    return "stuck" if state == "alive" else "unverified"


def instances():
    """Report every Origin instance: background (reclaimable) vs foreground (the user's)."""
    rows = _process_rows()
    if rows is None:
        return sanitize({"count": None, "probe": "unavailable",
                         "probe_detail": list(_probe_notes),
                         "error": "读不到进程表（powershell 不可用、运行失败或超时），无法确定实例数量",
                         "next_actions": ["重试 origin_instances", "或在任务管理器里看 Origin64.exe"]})
    owned = _owned_load()
    for row in rows:
        row["foreground"] = bool(row["window"])
        row["ours"] = _row_owned(row, owned)
        row["busy_dialogs"] = [b["body"].replace("\n", " ")[:60] for b in _busy_dialogs(row["pid"])]
    out = {"count": len(rows), "probe": "ok",
           "background": [r for r in rows if not r["foreground"]],
           "foreground": [r for r in rows if r["foreground"]],
           "started_by_us": sorted(_started_pids),
           "ownership": "uncertain" if _ownership_uncertain else "ok",
           "ownership_note": (
               "连接前的进程探测失败过，本会话不认领任何实例（避免误关你自己开的 Origin）："
               "ours 只反映磁盘上 pid+启动时间的历史记录" if _ownership_uncertain else ""),
           "ownership_record": _owned_state[0]}
    if _owned_state[0] not in ("ok", "empty", "missing"):
        # A record we could not read/write makes our own orphans look like strangers,
        # so their `ours` flags below are not trustworthy. Say which way it broke.
        out["ownership_note"] = ("归属记录（%s）的状态是 %s：ours 可能把本桥上一轮启动的实例"
                                 "误报成别人的" % (_owned_file(), _owned_state[0]))
        out["next_actions"] = ["确认 %s 可写后重试，或用 origin_reclaim(include_orphans=true) 明确关掉"
                               % _SESSION_DIR]
    return sanitize(out)


def reclaim(close_background=True, include_orphans=False, _detach=True):
    """Close Origin instances this bridge can prove it started; a visible window
    is reported, never killed.

    No window does NOT mean "no owner": a script started by someone else also
    runs without one. Ownership is this session's `_started_pids` or the on-disk
    (pid, start time) record from a previous bridge run; everything else is
    reported as `unowned` and left alone unless `include_orphans` is explicitly
    requested. Every close is confirmed against the process table — `force_closed`
    means "taskkill ran and the process is gone", not "a kill was sent".
    """
    state, held = _session_lock_read()
    if state == "ok" and held.get("bridge_pid") != os.getpid() \
            and _pid_alive(held.get("bridge_pid")):
        return sanitize({"probe": "locked", "closed": [], "force_closed": [],
                         "stuck": [], "unverified": [], "unowned": [],
                         "left_running": [],
                         "locked_by": held.get("bridge_pid"),
                         "error": "另一个桥会话正在驱动 Origin（bridge_pid=%s）"
                                  % held.get("bridge_pid"),
                         "notify": "另一个会话持有 Origin，这次什么都没动（它可能正在用这些实例）。"
                                   "等它退出或调用 origin_exit 后再回收。"})
    if state in ("corrupt", "unreadable"):
        return sanitize({"probe": "locked", "closed": [], "force_closed": [],
                         "stuck": [], "unverified": [], "unowned": [],
                         "left_running": [],
                         "error": "会话锁读不出来（%s），无法确认有没有别的桥在用 Origin" % state,
                         "notify": "锁文件 %s 读不出来，这次什么都没动；确认没有别的桥在跑后删掉它再试。"
                                   % _SESSION_LOCK})
    rows = _process_rows()
    if rows is None:
        return sanitize({"closed": [], "force_closed": [], "stuck": [], "unverified": [],
                         "unowned": [], "left_running": [],
                         "probe": "unavailable",
                         "probe_detail": list(_probe_notes),
                         "error": "读不到进程表，没有动任何进程",
                         "notify": "无法确认实例情况（进程探测失败），这次什么都没关。"})
    back = [r for r in rows if not r["window"]]
    front = [r for r in rows if r["window"]]
    owned = _owned_load()
    result = {"probe": "ok", "closed": [], "force_closed": [], "stuck": [],
              "unverified": [], "unowned": [], "left_running": [r["pid"] for r in front],
              "notify": "", "dismissed_dialogs": []}
    # A foreground instance with the busy box up is stuck BECAUSE a client holds
    # COM (ours as often as not): click the box even though the instance itself
    # stays hands-off. Any other dialog is never touched.
    for row in rows:
        for title in _dismiss_busy_dialogs(row["pid"]):
            result["dismissed_dialogs"].append({"pid": row["pid"], "title": title})
    if result["dismissed_dialogs"]:
        result["notify"] += "替你点掉了 %d 个「另一个程序控制」弹窗；" % len(result["dismissed_dialogs"])

    mine = [r for r in back if _row_owned(r, owned)]
    others = [r for r in back if not _row_owned(r, owned)]
    for row in others:
        result["unowned"].append({"pid": row["pid"], "started": row.get("started", "")})

    if not close_background:
        result["skipped"] = [r["pid"] for r in mine]
        if others:
            result["notify"] += ("%d 个无窗口实例归属不明（不是本桥启动的），没有动它们；"
                                 % len(others))
        return sanitize(result)

    for row in back:
        pid = row["pid"]
        is_owned = _row_owned(row, owned)
        if not is_owned and not include_orphans:
            continue
        try:
            if is_owned and _detach:
                # Reclaiming an instance WE are attached to: a WM_CLOSE while our
                # COM connection is alive parks the "正由另一个程序控制" box on
                # screen until the force-kill lands. Dropping the cached pointer
                # first gives the close a chance to exit clean. The server calls
                # reclaim_safe(), which runs this on the COM worker whenever the
                # worker is free — the thread that attached.
                _reset_connection()
            outcome = _close_pid(pid, row.get("started", ""))
        except Exception as exc:
            result["left_running"].append(pid)
            result["notify"] += "PID %s 关不掉：%s；" % (pid, exc)
            continue
        result[outcome].append(pid)
        if outcome in ("closed", "force_closed"):
            _started_pids.discard(pid)
            _owned_forget([pid])
        else:
            result["left_running"].append(pid)

    # A forced orphan that did get closed is no longer "unowned leftover".
    closed_now = set(result["closed"]) | set(result["force_closed"])
    result["unowned"] = [u for u in result["unowned"] if u["pid"] not in closed_now]

    for pid in result["stuck"]:
        result["notify"] += "PID %s 强杀后仍在运行，需要手动处理；" % pid
    for pid in result["unverified"]:
        result["notify"] += "PID %s 是否已退出无法核实（进程探测不可用）；" % pid
    if others and not include_orphans:
        result["notify"] += ("%d 个无窗口实例不是本桥启动的，没有动它们（pid %s）；"
                             "确认可以关就 origin_reclaim(include_orphans=true)。"
                             % (len(others), ", ".join(str(r["pid"]) for r in others)))
    if front:
        result["notify"] += ("检测到 %d 个**有窗口**的 Origin 实例，没有动它们（可能是你自己开着的项目，"
                            "含未保存工作）。要释放实例配额请自己关掉这些窗口，"
                            "或先 origin_save_project 保存。") % len(front)
    if not result["notify"]:
        result["notify"] = "已回收全部本桥启动的后台实例，没有发现前台窗口。"
    return sanitize(result)


def reclaim_safe(close_background=True, include_orphans=False):
    """Reclaim from the server thread without detaching on the wrong thread.

    When the COM worker is free the whole reclaim runs on it, so the detach
    happens where the attachment lives. When the worker is wedged inside COM,
    killing processes still works but touching the COM globals would race a live
    call — the kill runs on the caller and the wedge is left to fail on its own.
    """
    if _inflight[0] is None:
        return call(lambda: reclaim(close_background, include_orphans), timeout=180)
    return reclaim(close_background, include_orphans, _detach=False)


def _reset_connection_in_place():
    """Prefer detaching on the COM worker; fall back to the caller when the
    worker is wedged or gone (interpreter shutdown). Returns the reset result."""
    if _inflight[0] is None and _thread is not None and _thread.is_alive():
        try:
            return bool(call(_reset_connection, timeout=5))
        except Exception:
            pass
    return _reset_connection()


def _release_on_exit():
    """A client that exits must not leave its own Origin instance running.

    Cleanup first, lock last: releasing the lock before the instance is gone
    lets the next session start against a half-closed Origin. Only instances
    THIS process started are touched: another bridge's on-disk record must not
    let a short-lived client kill a live session's Origin at interpreter exit.

    Fail closed on the lock. Four measured ways the old code let go while the
    instance was still there: the probe returned None, _close_pid answered
    "stuck", _close_pid raised, or the probe answered [] (which the old
    _process_rows could not tell from "no Origin on this machine"). Every one of
    them dropped the lock in the `finally` — the exact opposite of its own
    "cleanup first, lock last". Keeping the lock costs nothing if it goes wrong:
    `_session_lock_acquire` takes over a dead owner's lock through a rename, so a
    leftover lock file is a one-rename delay, not a permanent block.
    """
    remaining = set(_started_pids)
    if not remaining:
        _session_lock_release()
        return
    try:
        rows = _process_rows()
        if rows is None:
            return  # cannot tell which pids are ours: keep the lock, leave Origin
        _reset_connection_in_place()
        seen = {row["pid"] for row in rows}
        # An instance that is not in the table any more is gone; stop counting it.
        remaining &= seen
        for row in rows:
            if row["window"]:
                continue
            if row["pid"] not in _started_pids:
                continue
            verdict = _close_pid(row["pid"], row.get("started", ""))
            if verdict in ("closed", "force_closed"):
                remaining.discard(row["pid"])
    except Exception:
        # Cleanup did not finish: any pid still in `remaining` keeps the lock.
        pass
    finally:
        if not remaining:
            _session_lock_release()


# ------------------------------------------------- cross-session Origin lock
# "无并发保护：两个会话同时驱动 Origin 会互相踩" was a documented limit since
# the first release: two bridge processes attach to one Origin and their calls
# interleave (shared pages, one session's close_pages evicting the other's
# handles). The busy-modal fix made the symptom rarer, not impossible. A lock
# file turns the silent stomp into a named origin_busy error naming the other
# bridge's pid. Advisory by nature — a user can always delete the file.

_SESSION_DIR = os.environ.get("ORIGIN_BRIDGE_LOCK_DIR") or os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "origin-bridge")
_SESSION_LOCK = os.path.join(_SESSION_DIR, "session.lock")


def _pid_alive(pid):
    """True when the pid is (or might be) alive. Unknown pids count as alive:
    treating an unreadable owner as dead is what let two sessions claim the
    same lock."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True
    if pid == os.getpid():
        return True
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    import ctypes.wintypes as wt
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        # ERROR_INVALID_PARAMETER (87) is the only "this pid does not exist" answer.
        # Anything else — ERROR_ACCESS_DENIED (5) for a process owned by another
        # elevated account, a service, or System — means we could not look. Returning
        # False there said "dead" about a live session and let a second bridge take
        # over the lock it held: measured, pid 4 (System) answered False while
        # tasklist showed it running, and _session_lock_acquire() then reported no
        # conflict and overwrote the lock file.
        try:
            return k32.GetLastError() != 87
        except Exception:
            return True
    # A TerminateProcess'd pid whose handles are still open (a test harness
    # holding the Popen) is a zombie: OpenProcess succeeds, so the exit code
    # decides liveness, not the handle.
    try:
        code = wt.DWORD()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True          # could not read it: assume alive, never steal
        return code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def _session_lock_read(path=None):
    """Return (state, info). state: missing | ok | corrupt | unreadable.

    `corrupt` covers an empty or half-written file: during a scan the old code
    read `{}`, judged the owner dead and stole a lock that was being written.
    A corrupt file is now its own state and is never a reason to steal.
    """
    path = path or _SESSION_LOCK
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unreadable", None
    try:
        info = json.loads(raw)
    except ValueError:
        return "corrupt", None
    if (not isinstance(info, dict)
            or not isinstance(info.get("bridge_pid"), int)
            or isinstance(info.get("bridge_pid"), bool)):
        return "corrupt", None
    return "ok", info


def _session_lock_write_new(info):
    """Create the lock with its content already in it. Atomic on NTFS: the
    content is written to a private temp file and hard-linked into place, so a
    concurrent reader can never observe an empty lock.

    Returns None on success, "exists" when someone else holds it. OSError on a
    filesystem without hard links / unwritable directory."""
    payload = json.dumps(info) + "\n"
    tmp = "%s.%d.tmp" % (_SESSION_LOCK, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
        try:
            os.link(tmp, _SESSION_LOCK)
        except FileExistsError:
            return "exists"
        except OSError:
            # No hard-link support (FAT/network share): fall back to O_EXCL +
            # write. The half-written window remains, but readers now refuse to
            # steal a corrupt file instead of declaring it dead.
            try:
                with open(_SESSION_LOCK, "x", encoding="utf-8") as fh:
                    fh.write(payload)
            except FileExistsError:
                return "exists"
            except OSError:
                # We created the file but could not fill it; leaving an empty
                # lock behind would block every future session. Remove our own
                # half-written file (O_EXCL guarantees nobody else owns it).
                try:
                    os.remove(_SESSION_LOCK)
                except OSError:
                    pass
                raise
        return None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _session_lock_acquire():
    """Claim exclusive driving rights.

    None = acquired (fresh, ours already, or a proven-dead owner's lock taken
    over). Dict with bridge_pid/started_at = another live session. Dict with
    `error` = cannot establish ownership (unwritable path, unreadable/corrupt
    lock); the caller must NOT drive Origin in that state.
    """
    info = {"bridge_pid": os.getpid(),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    try:
        os.makedirs(_SESSION_DIR, exist_ok=True)
    except OSError as exc:
        return {"error": "lock_unavailable", "path": _SESSION_LOCK,
                "message": "建不了锁目录 %s：%s。没有锁就无法排除另一个会话正在驱动 Origin"
                           % (_SESSION_DIR, exc),
                "next_actions": ["把 ORIGIN_BRIDGE_LOCK_DIR 指到一个可写目录后重试",
                                 "确认 %s 的权限后重试" % _SESSION_DIR]}

    for _ in range(4):
        try:
            made = _session_lock_write_new(info)
        except OSError as exc:
            return {"error": "lock_unavailable", "path": _SESSION_LOCK,
                    "message": "写不了锁文件 %s：%s。拒绝在无法确认独占的情况下驱动 Origin"
                               % (_SESSION_LOCK, exc),
                    "next_actions": ["把 ORIGIN_BRIDGE_LOCK_DIR 指到一个可写目录后重试",
                                     "检查杀毒软件/权限是否锁住了 %s" % _SESSION_DIR]}
        if made is None:
            return None
        state, held = _session_lock_read()
        if state == "missing":
            continue                     # released between create-fail and read
        if state in ("corrupt", "unreadable"):
            return {"error": "lock_unreadable", "path": _SESSION_LOCK,
                    "message": "锁文件 %s 读不出来（%s）。可能是另一个会话正在写，"
                               "也可能是文件坏了；两种情况都不能安全抢占" % (_SESSION_LOCK, state),
                    "next_actions": ["等几秒重试", "确认没有别的桥在跑后删掉这个文件再重试"]}
        other = held.get("bridge_pid")
        if other == os.getpid():
            return None                  # our own lock from an earlier connect
        if _pid_alive(other):
            return {"bridge_pid": other, "started_at": held.get("started_at", "?")}
        # Stale lock: move it aside. os.rename is the arbitration — exactly one
        # of two racing processes wins the rename, the other gets FileNotFoundError
        # and loops to inspect whoever took over.
        stale = "%s.stale.%d" % (_SESSION_LOCK, os.getpid())
        try:
            os.rename(_SESSION_LOCK, stale)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return {"error": "lock_unreadable", "path": _SESSION_LOCK,
                    "message": "锁属于已退出的进程，但挪不走：%s" % exc,
                    "next_actions": ["手动删除 %s 后重试" % _SESSION_LOCK]}
        state2, held2 = _session_lock_read(stale)
        if state2 == "ok" and _pid_alive(held2.get("bridge_pid")):
            # Lost the race to a live owner (it re-created the lock): restore.
            try:
                os.link(stale, _SESSION_LOCK)
            except OSError:
                pass
            try:
                os.remove(stale)
            except OSError:
                pass
            return {"bridge_pid": held2.get("bridge_pid"),
                    "started_at": held2.get("started_at", "?")}
        try:
            os.remove(stale)
        except OSError:
            pass
        # loop: create the fresh lock (may lose to another thief, that's fine)
    return {"error": "lock_unavailable", "path": _SESSION_LOCK,
            "message": "锁在反复抢占中一直不稳定（4 次重试）",
            "next_actions": ["稍后重试", "确认没有别的桥在跑后删掉锁文件"]}


def _session_lock_release():
    """Give up the lock. Returns (ok, why) so the caller can say what happened.

    Returning a bare False made a failure silent at all three call sites (the atexit
    hook, exit_origin, edge checks). Measured: a lock left read-only stayed behind
    holding OUR live pid, and the next session was told `origin_busy bridge_pid=…`
    about a bridge that had already finished.
    """
    state, held = _session_lock_read()
    if state == "missing":
        return True, ""              # nothing to release
    if state in ("corrupt", "unreadable"):
        # Not ours to reason about, and not ours to delete blindly either.
        return False, "锁文件读不出来（%s），没有动它" % state
    if held.get("bridge_pid") != os.getpid():
        return False, "锁的持有者是 pid %s，不是本进程" % held.get("bridge_pid")
    try:
        os.remove(_SESSION_LOCK)
        return True, ""
    except OSError as exc:
        return False, "删不掉 %s（%s）；下一个会话会被告知这里仍有桥在占用" % (
            _SESSION_LOCK, exc.strerror or exc)


atexit.register(_release_on_exit)


# ---------------------------------------------------------------- handles

_handles = {}
_names = {}

# Measured 2026-10-20: 300 graph pages do not break the bridge, but each plot slows
# from ~0.7 s (first 100) to ~2.8 s (200-300), because Origin's COM surface grows with
# the project. Counting pages we create costs nothing (no extra COM call), so we can
# tell the caller before it becomes painful.
_page_growth = [0]
_GROWTH_HINT_EVERY = 25


def _growth_warning(created=True):
    if not created:
        return None
    _page_growth[0] += 1
    n = _page_growth[0]
    if n % _GROWTH_HINT_EVERY:
        return None
    return ("本次会话已新建约 %d 个图页且未清理：实测 300 页时每张图约 2.8 秒（100 页时约 0.7 秒）。"
            "长会话建议 origin_close_pages(kind='graph')，或 origin_exit 后重开" % n)


def _reset_growth():
    _page_growth[0] = 0
_seq = [0]
_project_file = ""


def _bind(kind, obj, name=""):
    """Hand back an opaque handle, remembering the page name WITHOUT a COM call.

    Reading .name later can hit a destroyed page and leave a C-level error pending,
    which then surfaces as a confusing SystemError from an unrelated len() call.
    """
    _seq[0] += 1
    ref = "%s-%d" % (kind, _seq[0])
    _handles[ref] = obj
    _names[ref] = name or ""
    return ref


def _resolve(kind, ref):
    """Handle-table lookup only. Never touches COM: the caller may be on the
    server thread, and origin() must run on the COM thread (see _graph_of)."""
    if ref is None:
        return None
    if not isinstance(ref, str):
        return ref
    return _handles.get(ref)


def _graph_of(op, ref):
    """Resolve a graph handle. Must be called ON the COM thread: _resolve's
    fallback used to call origin() from the caller thread, which initialised COM
    on the wrong apartment while still working by luck."""
    if not ref:
        return _safe(lambda: op.find_graph(""))
    if not isinstance(ref, str):
        return ref
    obj = _handles.get(ref)
    if obj is not None:
        return obj
    if ref.startswith("gr-"):
        # An unknown handle must NOT fall back to the active page: previewing or
        # exporting some other graph while claiming success is worse than failing.
        return None
    return _safe(lambda: op.find_graph(ref))


def sanitize(obj):
    """Origin encodes missing numbers as -1.23456789e-300; never leak that upstream.

    +-Infinity belongs here too. json.dumps happily writes a bare ``Infinity``,
    which is not valid JSON, so a single overflowed fit parameter or a ``1e400``
    read out of a file would make the whole tool response unparseable for a strict
    client — the failure looks like "the bridge is broken", not like one bad number.
    """
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize(v) for v in obj]
    if isinstance(obj, float):
        if obj != obj or obj in (_INF, -_INF) or abs(obj - MISSING_SENTINEL) < 1e-310:
            return None
    elif obj.__class__.__module__ == "numpy":
        # numpy scalars are not all float subclasses (float32, int64, bool_, ndarray),
        # so json.dumps raised TypeError on them and the server's strict-JSON guard
        # turned the WHOLE tool reply into "internal error" — one leaked numpy number
        # reads as "the bridge is broken". tolist() maps every scalar to a plain
        # Python value, which then goes through this function again.
        if hasattr(obj, "tolist"):
            return sanitize(obj.tolist())
    return obj


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _round2(v):
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _col_index(ws, col):
    ncol = int(_safe(lambda: ws.cols, 0) or 0)
    if ncol == 0:
        # A handle that resolves to a page with no columns is always either stale
        # (the project was closed underneath us) or an empty book. Saying "列号超出
        # 范围（共 0 列）" would send the model to re-count columns.
        raise OriginError("sheet_empty", "这张工作表没有任何列，句柄可能已失效：%s"
                          % (_safe(lambda: ws.name, "?"),),
                          ["origin_inspect 看当前页面", "重新 origin_import 或 origin_write 拿新句柄"])
    if isinstance(col, str) and col.strip().isdigit():
        # "2" is what a model sends for a column number surprisingly often; the
        # error used to say "找不到列 '2'，实际列名：[...]", pointing at the wrong thing.
        col = int(col.strip())
    idx = int(col) if isinstance(col, float) and float(col).is_integer() else (
        int(col) if isinstance(col, int) else None)
    if idx is not None:
        # Column numbers are 1-based everywhere in this API. Passing the internal
        # 0-based index straight through would silently rewrite the first column.
        if idx < 1:
            raise OriginError("bad_column", "列号从 1 开始，收到 %s" % col,
                              ["想操作第 1 列就传 1，或改用列名字符串"])
        idx = idx - 1
        if idx < ncol:
            return idx
        raise OriginError("bad_column", "列号 %s 超出范围（共 %d 列）" % (col, ncol),
                          ["列号从 1 开始，或用列名字符串"])
    hits = [i for i in range(ncol)
            if str(_safe(lambda i=i: ws.get_label(i, "L"), "")).strip().lower()
            == str(col).strip().lower()]
    if len(hits) == 1:
        return hits[0]
    names = [_safe(lambda i=i: ws.get_label(i, "L"), "") for i in range(ncol)]
    if len(hits) > 1:
        # Two columns can share a long name (origin_write(headers=["A","A"]) does).
        # Taking the first one silently is how a model reads the wrong column.
        raise OriginError("bad_column",
                          "列名 %r 对应多列（第 %s 列），没法确定是哪一列"
                          % (col, ", ".join(str(h + 1) for h in hits)),
                          ["改用列号（1 起始）：%s" % ", ".join(str(h + 1) for h in hits),
                           "或先 origin_read_sheet 看这些列的 sample 与值"])
    raise OriginError("bad_column", "找不到列 %r，实际列名：%s" % (col, names))


def _col_exists(ws, col):
    try:
        _col_index(ws, col)
        return True
    except OriginError:
        return False


def _extend_to(ws, col):
    """Add columns up to the requested 1-based index so a formula can create one."""
    if isinstance(col, str):
        raise OriginError("bad_column", "要新建派生列请给列号，不要给列名：%r" % col)
    want = int(col)
    if want < 1:
        raise OriginError("bad_column", "列号从 1 开始，收到 %s" % col)
    have = int(_safe(lambda: ws.cols, 0) or 0)
    if want > have + 10:
        raise OriginError("bad_column", "列号 %d 离现有 %d 列太远" % (want, have))
    ws.cols = want
    return want - 1


def _numeric_columns(ws):
    """Column indices that hold at least one real number (0-based)."""
    out = []
    for i in range(int(_safe(lambda: ws.cols, 0) or 0)):
        vals = _safe(lambda i=i: ws.to_list(i), []) or []
        if any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
            out.append(i)
    return out


def _sheet_info(ws):
    rows = int(_safe(lambda: ws.rows, 0) or 0)
    cols = int(_safe(lambda: ws.cols, 0) or 0)
    nm = _safe(lambda: ws.name, "")
    # Bind under the BOOK name: that is what origin_close_pages enumerates, so the
    # handle table can be cleaned when a page is closed. Binding the sheet name left
    # every ws handle dangling after a close (measured 2026-11-27).
    book = _safe(lambda: ws.get_book().name, "") or nm
    return {
        "worksheet": _bind("ws", ws, book),
        "name": nm,
        "book": book,
        "rows": rows,
        "cols": cols,
        "columns": [{"index": i + 1,
                     "label": _safe(lambda i=i: ws.get_label(i, "L"), ""),
                     "units": _safe(lambda i=i: ws.get_label(i, "U"), ""),
                     "axis": _safe(lambda i=i: str(ws.get_label(i, "D")), "")} for i in range(cols)],
    }


def _check_svg(path):
    """Is this really an SVG document? A 1-byte < magic is not evidence.

    `<!DOCTYPE html>` also starts with `<`, so an HTML error page (or a captive-portal
    login page) written to a .svg path used to be verified as an image — measured
    2026-12-02. Parsing the document and requiring the ROOT to be <svg> also rejects the
    subtler case of an HTML page that embeds an inline <svg> icon.
    """
    try:
        import xml.etree.ElementTree as ET
        root = ET.parse(path).getroot()
    except Exception:                   # not XML at all, or truncated mid-document
        return False
    return str(getattr(root, "tag", "")).split("}")[-1].lower() == "svg"


def _verify_file(path, must_be_image=True, min_bytes=1024):
    """Size + magic + STRUCTURE. `ok` means "this really is the format the name claims".

    A prefix is not enough: measured 2026-12-02, a truncated PDF (half its bytes), a
    truncated EMF, an HTML 502 page at a .svg path and a 1 KB HTML page at a .opju path
    all passed the old size+magic test and were delivered as verified. Each format now
    gets one structural fact that a truncated or substituted file cannot fake:
      png  IEND chunk in the tail            tif  a plausible IFD offset
      jpg  the FFD9 end-of-image marker      pdf  %%EOF in the tail
      svg  the document's root element is <svg>
      emf  the header's nBytes equals the file size
      opju the CPYUA signature
    """
    size = os.path.getsize(path)
    ext = os.path.splitext(path)[1].lower()
    with open(path, "rb") as fh:
        head = fh.read(1024)
        tail = b""
        if size > 1024:
            fh.seek(max(0, size - 2048))
            tail = fh.read()
    magic = IMAGE_MAGIC.get(ext) if must_be_image else None
    ok = size > min_bytes and (magic is None or head.startswith(magic))
    if ok:
        if ext == ".svg":
            ok = _check_svg(path)
        elif ext == ".pdf":
            ok = b"%%EOF" in tail
        elif ext == ".emf":
            ok = size >= 52 and struct.unpack_from("<I", head, 48)[0] == size
        elif ext in (".tif", ".tiff"):
            ok = size >= 8 and 8 <= struct.unpack_from("<I", head, 4)[0] < size
        elif ext in (".jpg", ".jpeg"):
            ok = tail.endswith(b"\xff\xd9")
        elif ext == ".png":
            ok = b"IEND" in tail
        elif ext in (".opju", ".opj"):
            ok = head.startswith(b"CPYUA")
    dims = None
    if ext == ".png" and head[12:16] == b"IHDR":
        dims = list(struct.unpack(">II", head[16:24]))
    return {"ok": ok, "path": path, "bytes": size, "dimensions": dims,
            "head": head[:8].hex()}


# Measured 2026-10-12 against the live bridge: Origin's export filter treats '#'
# in the filename as a numbering token — asking for 100%_a#b[1].png produced
# 100%_a1b[1].png (the '#' became "1"), while '%', '[]', spaces and 中文 survive.
# A trailing space or dot in any component is stripped by Win32 before creation,
# so isfile() on the literal path we asked for says False while the bytes really
# are on disk. And a path that carries no real filename (".", "   ", ".png")
# used to resolve into the process CWD and come back as a dotfile named ".png" —
# littering the plugin install folder.
_HASH_RUN = re.compile(r"#+")


def _stamp(path):
    """(mtime_ns, size) of a file, or None when it is not there.

    This is the cheap evidence that a write really happened. Existence alone is
    not evidence: when a target already exists (re-exporting the same figure,
    save-as onto a name used earlier), "the file is there" is true before Origin
    does anything — measured with a stubbed save_fig returning True and writing
    nothing: export() answered ok with the OLD file's bytes and dimensions.

    "Not there" and "could not look" are different answers. A stat that fails for
    any reason other than ENOENT raises: collapsing it into None made a file whose
    stat was denied (EACCES, a filter driver, a network hiccup) read as
    "Origin did not write it", and the user got `export_failed: Origin 说导出了但
    文件不存在` about a file that was right there.
    """
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OriginError("io_error", "读不到文件状态（%s）：%s" % (exc.strerror or exc, path),
                          ["确认路径还存在、没有被同步盘/杀软锁住",
                           "换一个普通本地目录重试"])
    return (st.st_mtime_ns, st.st_size)


# Filesystem timestamps are coarser than time.time_ns() and the two clocks need not
# agree to the tick, so a write that lands "in the same second" must not be judged
# stale. One second of slack only matters for a file created in that very second —
# which, for the leftover-file case this guards, is never the situation.
_SLACK_NS = 1000000000


def _proof_of_write(path, since=None, not_before=None):
    """Did `path` appear or change as a result of the write we are checking?

    since      = the stamp the target had BEFORE the call (None = it was absent)
    not_before = time.time_ns() taken just before handing the work to Origin

    Existence alone is not proof: a year-old `g1.png` used to satisfy the "#-filter
    collapsed your name" search and even got renamed over the requested file.
    """
    st = _stamp(path)
    if st is None:
        return False
    if since is not None and st == since:
        return False
    if not_before is not None and st[0] < not_before - _SLACK_NS:
        return False
    return True


def _clean_component(part):
    stripped = part.rstrip(" .")
    return stripped if stripped else part


_WIN_BAD = set('<>:"|?*')
_RESERVED = {"CON", "PRN", "AUX", "NUL"} \
    | {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}
_MAX_PATH = 259        # the classic Win32 limit, which Origin's writers also live under


def _check_component(part, where):
    """Refuse a path component Win32 cannot name. Measured 2026-11-26:
    CreateFileW on '…\\a|b.png' fails with ERROR_INVALID_NAME (123) while
    _prepare_write happily created the parent directory, so the failure surfaced
    later as `export_failed: Origin 说导出了但文件不存在` — the diagnosis blamed
    Origin for a path any Win32 writer refuses."""
    bad = sorted({c for c in part if c in _WIN_BAD})
    if bad:
        raise OriginError("bad_path",
                          "路径的%s里有 Windows 不允许的字符 %s：%r"
                          % (where, " ".join(bad), part),
                          ["这些字符 Win32 一律拒绝：< > : \" | ? *",
                           "换掉它们再试（Origin 也会拒绝，不是桥的问题）"])
    ctrl = sorted({c for c in part if ord(c) < 32})
    if ctrl:
        raise OriginError("bad_path", "路径的%s里有控制字符（码 %s）：%r"
                          % (where, ", ".join(str(ord(c)) for c in ctrl), part),
                          ["从文件名里去掉换行/制表等控制字符"])
    stem = part.rstrip(" .").split(".")[0].strip().upper()
    if stem in _RESERVED:
        raise OriginError(
            "bad_path",
            "路径的%s用了 Windows 保留设备名 %s：%r" % (where, stem, part),
            ["CON/PRN/AUX/NUL/COM1-9/LPT1-9 在多数 Windows 机器和网络盘上是设备而不是文件，"
             "有的版本上写得出、有的上静默失败——换个名字（例如 report_NUL.png）",
             "裸 NUL 尤其危险：写入成功但文件永远不出现"])


def _norm_target(path, fmt=None):
    """Absolute, expanduser'd, and normalised the way Windows will do it anyway.

    Also the place where a path is refused for being unwritable in principle. The
    four write destinations all go through here, and every rule below is one that
    otherwise turns into a misleading `export_failed` blaming Origin.
    """
    raw = str(path or "").strip()
    if not raw:
        return ""
    if raw.startswith("\\\\?\\"):
        # Verbatim prefix: its whole point is to disable the normalisation below
        # (trailing spaces and dots are real, ".." is not resolved) — and it can name
        # devices. Measured: `\\\\?\\…\\a <sp>.png` was rewritten to `…\\a\\x.png`,
        # i.e. onto a DIFFERENT file, which is the one thing a delivery path must
        # never do silently.
        raise OriginError("bad_path", "不接受 \\\\?\\ 长路径前缀：%r" % raw,
                          ["给普通绝对路径；目录太深就缩短它（长度上限 %d）" % _MAX_PATH,
                           "\\\\?\\ 会关闭尾部空格/点的规整，桥无法保证写到的就是你点的那个文件"])
    if raw.startswith("\\\\.\\"):
        raise OriginError("bad_path", "不接受 \\\\.\\ 设备路径：%r" % raw,
                          ["那是设备命名空间（\\\\.\\NUL、\\\\.\\PhysicalDrive0…），不是文件",
                           "给普通绝对路径，例如 D:\\out\\图.png"])
    # Drive-relative forms hijack the destination: measured, 'c:d.png' abspath'd to
    # C:\\<C drive current dir>\\d.png and wrote the file somewhere the user never
    # named. This has to be checked BEFORE abspath, which does the resolving.
    drive0, rest0 = os.path.splitdrive(raw)
    if drive0 and rest0 and rest0[0] not in ("\\", "/"):
        raise OriginError("bad_path", "这是盘符相对路径，落点取决于 C 盘当前目录：%r" % raw,
                          ["给完整路径，例如 %s\\%s" % (drive0, os.path.basename(rest0)),
                           "或去掉盘符，让它落在一个明确的目录里"])
    target = os.path.abspath(os.path.expanduser(raw))
    drive, rest = os.path.splitdrive(target)
    pieces = rest.split(os.sep)
    cleaned = []
    for index, part in enumerate(pieces):
        if part:
            _check_component(part, "文件名" if index == len(pieces) - 1 else "目录")
        cleaned.append(_clean_component(part) if part else part)
    target = drive + os.sep.join(cleaned)
    if len(target) > _MAX_PATH:
        raise OriginError("bad_path", "路径太长（%d 字符，上限 %d）：%s"
                          % (len(target), _MAX_PATH, target),
                          ["把目录层级缩短或换个更短的文件夹名",
                           "Win32 的经典上限是 259 字符，Origin 的写出器也受这个限制"])
    base = os.path.basename(target)
    if not base.split(".")[0].strip(" ."):
        raise OriginError("bad_path", "路径里没有真正的文件名：%r" % path,
                          ["给完整的文件名，例如 D:\\out\\图.png",
                           "只想用默认目录就别传 path"])
    if os.path.isdir(target):
        raise OriginError("bad_path", "path 指向一个目录，不是文件：%s" % target,
                          ["把文件名补上，例如 %s\\figure.png" % target])
    stem, ext = os.path.splitext(base)
    if fmt and ext.lower().lstrip(".") != fmt:
        target = os.path.splitext(target)[0] + "." + fmt
    return target


def _prepare_write(target):
    """Make the directory and refuse up front what Origin cannot write anyway."""
    folder = os.path.dirname(target) or "."
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        raise OriginError("bad_path", "输出目录建不出来：%s（%s）" % (folder, exc.strerror or exc),
                          ["盘符存在吗（例如 Q: 未映射）",
                           "网络路径要用 \\服务器\\共享\\… 且当前身份有写权限",
                           "路径里去掉尾部空格或点，Windows 会静默截掉"])
    if os.path.isdir(target):
        raise OriginError("bad_path", "path 是一个目录，不是文件：%s" % target,
                          ["把文件名补上，例如 %s\\figure.png" % target])
    if os.path.exists(target) and not os.access(target, os.W_OK):
        raise OriginError("target_locked", "目标文件已存在且不可写（只读或被占用）：%s" % target,
                          ["去掉只读属性或换文件名", "文件可能正被 Origin/图片查看器占用，先关掉"])


def _rel_note(path):
    """A relative path resolves against the process CWD, which under dsh is the
    plugin's own install folder — worth saying so instead of littering it."""
    raw = str(path or "").strip()
    if raw and not os.path.isabs(os.path.expanduser(raw)):
        return ("path 是相对路径，已解析到进程工作目录 %s；dsh 下那是插件安装目录，"
                "交付文件请给绝对路径" % os.path.abspath(raw))
    return None


def _lift_warnings(out):
    """Nested export/project notes belong at the top of the result too.

    A model reads the head of a tool result first; if Origin rewrote a filename
    and the note only lives under out["export"]["warnings"], the delivery looks
    clean when it is not.
    """
    lifted = list(out.get("warnings") or [])
    for part in ("export", "project"):
        sub = out.get(part) or {}
        for note in (sub.get("warnings") or []):
            if note not in lifted:
                lifted.append(note)
    if lifted:
        out["warnings"] = lifted
    return out


def _written_or_mangled(target, since=None, not_before=None):
    """Locate what Origin actually wrote; rename it back when its filter rewrote '#'.

    `since` / `not_before` are the write's evidence: a file that still carries the
    pre-call stamp, or one that is older than the call itself, is a leftover from an
    earlier run — never proof, and never renamed. Measured: a year-old `g1.png`
    sitting in the folder was "found", renamed over the requested `g#.png`, and
    reported as "the # filter rewrote your name". That both lied and moved a file
    the user had.
    """
    if os.path.isfile(target) and _proof_of_write(target, since, not_before):
        return target, None
    folder = os.path.dirname(target) or "."
    stem, ext = os.path.splitext(os.path.basename(target))
    if not _HASH_RUN.search(stem):
        return None, None
    # Origin replaced every run of '#' with digits; turn the requested name into a
    # pattern and accept a single unambiguous match that THIS call produced.
    pattern = []
    i = 0
    while i < len(stem):
        m = _HASH_RUN.match(stem, i)
        if m:
            pattern.append(r"\d+")
            i = m.end()
        else:
            pattern.append(re.escape(stem[i]))
            i += 1
    rx = re.compile("^%s%s$" % ("".join(pattern), re.escape(ext)))
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []                      # the folder is not there: nothing was written
    except OSError as exc:
        # Could not look. Reporting "Origin did not write it" here would be a guess
        # with a misleading blame, so fail with the real reason.
        raise OriginError("io_error", "列不出目录内容（%s）：%s"
                          % (exc.strerror or exc, folder),
                          ["确认目录还存在、没有被同步盘/杀软锁住"])
    hits = [n for n in names
            if rx.match(n) and _proof_of_write(os.path.join(folder, n), None, not_before)]
    if len(hits) != 1:
        return None, None
    cand = os.path.join(folder, hits[0])
    try:
        os.replace(cand, target)
        return target, ("Origin 的导出滤镜把文件名里的 # 换成了编号（实际写成 %s），已改名回你要求的路径；"
                        "要避免就别说文件名里带 #" % hits[0])
    except OSError as exc:
        return cand, ("Origin 把文件名写成了 %s（# 被换成编号），改名回原路径失败：%s"
                      % (hits[0], exc.strerror or exc))


# ---------------------------------------------------------------- operations


def status():
    def run():
        op = origin()
        paths = {t: _safe(lambda t=t: op.path(t), "") for t in ("u", "p", "e", "l", "s")}
        return {
            "connected": True,
            "origin_version_raw": _safe(op.org_ver),
            "python": sys.executable,
            "paths": paths,
            "pro_hint": any("originpro" in str(v).lower() for v in paths.values() if v),
            "open_pages": _safe(lambda: [p.name for p in op.pages()], []),
            "com_objects": _com_object_count(),
            "note": "pro_hint 只是从安装路径推断；Pro 能力以 origin_fit 能否跑通为准",
        }

    # Every other tool result goes through sanitize(); status() was the one that did
    # not, so a single numpy/inf value leaking from op.org_ver would have taken the
    # whole reply down through the strict-JSON guard.
    return sanitize(call(run, retry_safe=True))


def read_file(path, comment=None):
    """Parse a data file without touching Origin.

    Cheap and side-effect free, so the model can look at a messy file before
    deciding what to plot. Origin's own ASCII import is the thing that needs a
    second opinion, not this.
    """
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        raise OriginError("file_not_found", "文件不存在：%s" % path)
    ext = os.path.splitext(path)[1].lower()
    if ext in (".xls", ".xlsx", ".wks"):
        # Decoding a zip/OLE container as text "succeeds" into mojibake and then reports
        # "只有表头？", blaming the user's file for our mistake (measured 2026-10-19).
        raise OriginError(
            "unsupported_file_type",
            "%s 是二进制表格，origin_read_file 只读文本类数据" % ext,
            ["用 origin_import 直接导入（走 Origin 原生导入）",
             "或先在 Excel 里另存为 .csv，再用 origin_read_file 预览结构"])
    if ext == ".bin":
        try:
            decoded = binio.read_bin(path)
        except binio.BinFormatError as exc:
            raise OriginError("parse_failed", str(exc),
                              ["这个 .bin 不是电化学工作站导出的格式",
                               "工作站二进制没有通用规范，需要按厂商解析"])
        decoded.pop("series", None)          # values belong in Origin, not in context
        decoded["proof_level"] = "verified" if decoded["axis"] == "reconstructed" \
            else "readback_only"
        decoded["next_actions"] = [
            "origin_import 会把 X/Y 两列写进 Origin 工作表",
            "axis=none 时先问用户要 X 轴（EIS 的频率表不在文件里）",
        ]
        return sanitize(decoded)
    try:
        parsed = asciiio.parse(path, comment=comment)
    except ValueError as exc:
        raise OriginError("parse_failed", str(exc),
                          ["确认文件里有数值行", "给 comment 指定实际的注释前缀"])
    # Three raw values per column: enough for the model to spot a shifted column or a
    # column that parsed to nothing, without putting the whole dataset in context.
    # A code column shows its raw text ("007"), because that is what will be imported
    # and because "7" would answer the wrong question.
    parsed["columns"] = [
        dict({k: v for k, v in c.items() if k not in ("values", "text_values")},
             sample=((c.get("text_values") or [])[:3]
                     if c.get("kind") == "code" else (c.get("values") or [])[:3]))
        for c in parsed["columns"]]
    parsed["sample_note"] = ("sample 是每列前 3 个原始值（缺值为 null），只用来抽查解析是否正确；"
                            "kind=code 的列显示的是原文本（前导零会被保住）；"
                            "完整数据用 origin_import 进 Origin")
    parsed["proof_level"] = "verified"
    return sanitize(parsed)


def _xlsx_sheets(path):
    """Sheet names inside an .xlsx, in workbook order ([] when it cannot be read).

    Used twice: to say which sheets an import will skip, and to answer
    sheet_not_found with the names that do exist.
    """
    import xml.etree.ElementTree as ET
    import zipfile

    NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    try:
        with zipfile.ZipFile(path) as z:
            if "xl/workbook.xml" not in z.namelist():
                return []
            root = ET.fromstring(z.read("xl/workbook.xml"))
            return [s.get("name") or "?" for s in root.iter(NS + "sheet")]
    except Exception:                   # noqa: BLE001 - never block the import
        return []


def _xlsx_notes(path, want_sheet=""):
    """What an .xlsx will NOT import faithfully, read straight from the container.

    Measured 2026-11-27 with originpro 1.1.15 / OriginPro 2024:
      * a formula cell with no cached <v> (Excel re-saved it without values) imports as
        0 — a computed column silently becomes zeros;
      * only the FIRST sheet is imported and the others are not mentioned at all;
      * a date cell imports as a Julian day (2460310 for 2024-01-01), not as Origin's
        serial (45292), so the column reads as a meaningless seven-digit number.

    None of that is visible from the sheet afterwards, so the notes are produced here,
    before the import, from the same file Origin is about to read. Pure stdlib
    (zipfile + ElementTree): no Excel, no COM, and it cannot fail the import.
    """
    import xml.etree.ElementTree as ET
    import zipfile

    NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    notes = []
    sheets = _xlsx_sheets(path)
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            # Which style ids are dates?
            date_styles = set()
            if "xl/styles.xml" in names:
                sroot = ET.fromstring(z.read("xl/styles.xml"))
                custom = {}
                for fmt in sroot.iter(NS + "numFmt"):
                    fid = fmt.get("numFmtId")
                    code = (fmt.get("formatCode") or "").lower()
                    if fid and any(tok in code for tok in ("yy", "dd", "mm/", "hh",
                                                           "ss", "d:", "m/d")):
                        custom[fid] = True
                builtin_dates = {str(i) for i in list(range(14, 23)) + list(range(45, 48))}
                xfs = sroot.find(NS + "cellXfs")
                for idx, xf in enumerate(list(xfs) if xfs is not None else []):
                    fid = xf.get("numFmtId") or "0"
                    if fid in builtin_dates or custom.get(fid):
                        date_styles.add(str(idx))
            first = None
            for cand in ("xl/worksheets/sheet1.xml",):
                if cand in names:
                    first = cand
            if first is None:
                worksheets = sorted(n for n in names
                                    if n.startswith("xl/worksheets/sheet")
                                    and n.endswith(".xml"))
                first = worksheets[0] if worksheets else None
            blank_formulas = 0
            date_cells = 0
            if first:
                root = ET.fromstring(z.read(first))
                for cell in root.iter(NS + "c"):
                    has_f = cell.find(NS + "f") is not None
                    v = cell.find(NS + "v")
                    # openpyxl (and Excel after "save without calculating") writes an
                    # EMPTY <v></v> next to the formula, so "no <v> at all" is too
                    # narrow a test — measured 2026-11-27.
                    cached = v is not None and (v.text or "").strip() != ""
                    if has_f and not cached:
                        blank_formulas += 1
                    if (cell.get("s") or "") in date_styles:
                        date_cells += 1
    except Exception as exc:            # a malformed container must not block the import
        return ["读不了这个 Excel 容器来做预览检查（%s）；导入结果以 Origin 实际读到的为准"
                % str(exc)[:80]]
    if len(sheets) > 1:
        chosen = want_sheet or sheets[0]
        notes.append("这个文件有 %d 个工作表（%s），origin_import 这次导入的是：%s；"
                     "要导另一个就把 sheet= 设成它的名字（实测 Origin 只认工作表名，"
                     "数字序号 '2' 会得到 0 行）"
                     % (len(sheets), ", ".join(sheets[:6]), chosen))
    if blank_formulas:
        notes.append("有 %d 个公式单元格没有缓存值（Excel 存盘时没算出来），导入后是 0 而不是公式结果："
                     "先在 Excel 里打开并另存一次，或把结果粘成数值" % blank_formulas)
    if date_cells:
        notes.append("有 %d 个日期单元格：Origin 的自动导入会把它当成序列号（儒略日，例如 2024-01-01 "
                     "= 2460310），不是 Origin 的日期序号 45292；要真日期请先在 Excel 里转成文本"
                     % date_cells)
    return notes


def _import_ascii(op, path, book_name, parsed):
    """Fill a fresh sheet from our own parser, keeping long names and units."""
    ws = op.new_sheet(lname=book_name or "")
    ws.cols = max(1, len(parsed["columns"]))
    for i, col in enumerate(parsed["columns"]):
        axis = "X" if i == 0 else "Y"
        if col.get("kind") == "code" and col.get("text_values"):
            # Zero-padded codes stay text. Setting the column's data format to text
            # (1) BEFORE writing is the only thing that works: measured 2026-11-27,
            # from_list(["007"]) alone stores 7.0 (Origin coerces numeric-looking
            # strings), while SetDataFormat(1) then from_list keeps '007'. The LabTalk
            # route (`lt_exec("wks.col1.type=1")`) returns True and does nothing —
            # another instance of that trap.
            _safe(lambda: ws.obj.Columns[i].SetDataFormat(1))
            ws.from_list(i, [("" if not t else str(t)) for t in col["text_values"]],
                         lname=col["name"], units=col["units"], axis=axis)
        else:
            ws.from_list(i, col["values"], lname=col["name"], units=col["units"], axis=axis)
    return ws


def import_file(path, book_name="", sheet=""):
    """Import a file into a new sheet.

    `sheet` picks a worksheet inside a multi-sheet container (.xlsx/.xls/.wks); it is
    the only way to reach anything past the first sheet — measured 2026-11-27,
    `from_file(sel="Second")` works and `sel="2"` returns an empty sheet, so the value
    has to be the sheet NAME.
    """
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        raise OriginError("file_not_found", "文件不存在：%s" % path)
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".dat", ".csv", ".txt", ".tsv", ".xls", ".xlsx", ".wks", ".bin"):
        raise OriginError("unsupported_file_type", "不支持的类型 %s" % ext,
                          ["支持 .dat/.csv/.txt/.tsv/.xls/.xlsx/.wks/.bin"])

    def run():
        op = origin()
        if ext == ".bin":
            decoded = binio.read_bin(path)
            series = decoded["series"]
            ws = op.new_sheet(lname=book_name or decoded["technique_name"] or "")
            cols = []
            if series["x"]:
                cols.append((decoded["x"]["name"] or "X", series["x"], "X"))
            cols.append((decoded["y"]["name"] or "Y", series["y"], "Y"))
            ws.cols = len(cols)
            for i, (label, values, axis) in enumerate(cols):
                # binio names its columns "E / V" / "I / A". Writing that whole string
                # as the long name left the Units row empty (measured 2026-11-27), so
                # the unit moved into the name and axis titles read "E / V" instead of
                # the "E" + units "V" every Origin sheet uses.
                lname, units = asciiio.split_name_units(label)
                ws.from_list(i, values, lname=lname or label, units=units, axis=axis,
                             comments="%s %s" % (decoded["technique"], decoded["technique_name"]))
            info = _sheet_info(ws)
            info.update({"source": path, "format": ext, "channel": "binio",
                         "technique": decoded["technique"],
                         "technique_name": decoded["technique_name"],
                         "method": decoded["method"], "axis": decoded["axis"],
                         "warnings": decoded["warnings"],
                         "proof_level": "verified" if decoded["axis"] == "reconstructed"
                                        else "readback_only"})
            if decoded["axis"] != "reconstructed":
                info["next_actions"] = ["没有重建出 X 轴：只有测量列，X 需要用户给参数或另配导出文件"]
            return sanitize(info)
        parsed = None
        if ext in ASCII_EXTS:
            # Origin's ASCII import gives up on space-aligned columns and on
            # multi-row headers by returning an empty sheet, so parse those here.
            try:
                parsed = asciiio.parse(path)
            except ValueError as exc:
                parsed = {"fallback_reason": str(exc)}
        if parsed is not None and "columns" in parsed:
            ws = _import_ascii(op, path, book_name, parsed)
            info = _sheet_info(ws)
            info.update({"source": path, "format": ext, "channel": "asciiio",
                         "delimiter": parsed["delimiter"], "encoding": parsed["encoding"],
                         "warnings": parsed["warnings"],
                         "units": [c["units"] for c in parsed["columns"]]})
            return sanitize(info)

        # Look inside the container first: formulas without cached values import as 0,
        # extra sheets are dropped, and dates arrive as Julian days. All silent.
        want_sheet = str(sheet or "").strip()
        pre_notes = _xlsx_notes(path, want_sheet) if ext == ".xlsx" else []
        ws = op.new_sheet(lname=book_name or "")
        try:
            if want_sheet:
                ws.from_file(path, sel=want_sheet)
            else:
                ws.from_file(path)
        except Exception as exc:            # noqa: BLE001
            raise OriginError("import_failed", "Origin 读这个表格时报错：%s" % str(exc)[:140],
                              ["确认文件没被占用、不是改了扩展名的另一种格式",
                               "在 Excel 里另存为 .xlsx 再试"])
        info = _sheet_info(ws)
        if not info["rows"] and want_sheet:
            # sel=<unknown name> is not an error to Origin: it just imports nothing.
            known = _xlsx_sheets(path) if ext == ".xlsx" else []
            raise OriginError(
                "sheet_not_found",
                "这个文件里没有叫 %r 的工作表（读回来 0 行）" % want_sheet,
                (["实际的工作表：%s" % ", ".join(known)] if known else []) +
                ["sheet= 只认工作表名字；数字序号（'2'）在 Origin 里会得到 0 行",
                 "省略 sheet 就导第一个"])
        if not info["rows"]:
            raise OriginError("import_empty", "读进来了但是 0 行：%s" % path,
                              pre_notes + [
                                  "确认文件里有数值行",
                                  "二进制 .xls（BIFF）没有自研解析器，先另存成 .xlsx 或 .csv",
                                  "先 origin_read_file 看文本文件的结构"])
        warns = list(pre_notes)
        if want_sheet:
            info["sheet"] = want_sheet
        if not _numeric_columns(ws):
            # Origin happily turns prose into a one-row text sheet; saying rows=1
            # and calling it a success is how a bad file reaches a plot step.
            warns.append("导进来的列里没有一列是数值（共 %d 列 %d 行），这张表画不出图：%s"
                         % (info.get("cols"), info.get("rows"), path))
        info.update({"source": path, "format": ext, "channel": "origin_from_file",
                     "warnings": info.get("warnings", []) + warns})
        if warns:
            info["next_actions"] = ["用 origin_read_file 看文件真实结构，确认它是不是数据文件"]
        return sanitize(info)

    return call(run)


def write_columns(columns, book_name=""):
    if not isinstance(columns, dict) or not columns:
        raise OriginError("bad_arguments", "columns 必须是非空 dict：{列名: [数值...]}")
    lengths = {len(v) for v in columns.values() if isinstance(v, (list, tuple))}
    if len(lengths) > 1:
        raise OriginError("bad_arguments", "各列长度不一致：%s" % sorted(lengths))

    def run():
        op = origin()
        ws = op.new_sheet(lname=book_name or "")
        for i, (name, values) in enumerate(columns.items()):
            try:
                # None is a documented missing value, not a non-numeric cell: it has
                # to reach Origin as an empty cell instead of killing the write.
                nums = [None if v is None else float(v) for v in values]
            except (TypeError, ValueError) as exc:
                raise OriginError("bad_arguments", "列 %r 里有非数值项：%s" % (name, exc),
                                  ["数值列只接受数字或 null；文本请放 Notes 页，或先把分类编码成数字"])
            ws.from_list(i, nums, str(name))
        return sanitize(_sheet_info(ws))

    return call(run)


def write_block(headers, rows, book_name=""):
    """Wide table in one shot. from_list costs one COM round trip per column,
    which is why a 40-column sheet is slow; from_list2 writes the block at once."""
    if not rows or not isinstance(rows, (list, tuple)):
        raise OriginError("bad_arguments", "rows 必须是非空的二维列表")
    if any(not isinstance(r, (list, tuple)) for r in rows):
        raise OriginError("bad_arguments",
                          "rows 得是二维的（每行一个列表），收到 %r" % (rows[0],),
                          [['[["x","y"],[1,2],[3,4]] 这种形状']])
    ncol = max(len(r) for r in rows)
    if headers and len(headers) != ncol:
        raise OriginError("bad_arguments", "headers 有 %d 项，但 rows 最宽 %d 列" % (len(headers), ncol))

    def run():
        op = origin()
        ws = op.new_sheet(lname=book_name or "")
        try:
            if int(ws.cols) < ncol:
                ws.cols = ncol
        except Exception:
            pass
        # originpro's from_list2 takes a list of COLUMNS, not of rows.
        cols_major = [[r[i] if i < len(r) else None for r in rows] for i in range(ncol)]
        ws.from_list2(cols_major)
        if headers:
            _safe(lambda: ws.set_labels([str(h) for h in headers], "L"))
        info = _sheet_info(ws)
        if not info["rows"]:
            raise OriginError("write_empty", "写入后 0 行，可能被 Origin 拒收",
                              ["确认每个值都是数字或空，不要塞字符串进数值列"])
        return sanitize(info)

    return call(run)


# ------------------------------------------------- reading data back out
#
# Every other write path in this file puts data INTO Origin and reads a little of it
# back as proof. There was no way to get the numbers OUT again: a sheet that arrived
# by origin_import, was computed by origin_formula, or was opened from the user's own
# .opju could only be inspected through column labels. That is the missing half of
# import, and it is the one thing this release adds.
#
# Measured against originpro 1.1.15 / OriginPro 2024, because each of these decided
# how the tool is built:
#   * ws.to_list(col)  raw column values: float (nan for missing) or str. 3 x 20000
#                      rows in 0.07 s, so a whole-sheet read is cheap.
#   * ws.cell(r, c)    the DISPLAY text (what the user sees in Origin), ~0.4 ms per
#                      call. Fine for a bounded sample, far too slow for a sheet.
#   * expASC           Origin's own ASCII export CANNOT be driven from here: every
#                      form of lt_exec('expASC path:="..."') returns False and writes
#                      no file — the same lt_exec/string-assignment trap the LabTalk
#                      section documents. So the bytes are written by this module.
#   * as_date/as_time  ws.as_date(col, fmt) DESTROYS the column: measured, a numeric
#                      column [45292.0, 45293.5, 45294.25] became [nan, nan, nan] and
#                      its D label went empty. Never call them. Consequence: a date
#                      column comes back as Origin's serial number (day 1 = 1900-01-01,
#                      45292.0 = 2024-01-01), so this tool reports the display format
#                      and says so rather than pretending the bare number is a date.
_DATA_FMTS = {"csv": ",", "tsv": "\t", "txt": "\t"}
_DATA_ENCODINGS = ("utf-8-sig", "utf-8", "gbk", "utf-16")
_SHEET_SAMPLE_MAX = 200


# Origin uses the Excel-style 1900 date system: the serial is the number of days since
# 1899-12-30, which is why 45292.0 is 2024-01-01 (the same number Excel shows for that
# day). Excel renders serial 1 as 1900-01-01 because it counts a leap day that never
# existed (1900 is not a leap year); the same convention makes every serial below 61
# one day off in the other direction here, so those are reported as "too early to
# convert" instead of being silently shifted.
_ORIGIN_DATE_EPOCH = datetime.datetime(1899, 12, 30)
_ORIGIN_PHANTOM_LIMIT = 61        # serials below this sit in the 1900 leap-day region
_DATE_FMT_HINT = re.compile(r"(yy.*(mm|dd)|(mm|dd).*yy)", re.IGNORECASE)
# OriginExt.DataFormat values. Read from the column object (`col.GetDataFormat()`),
# which is exactly how originpro's own Worksheet.to_list decides, rather than from the
# D label row — that row always answers "" in originpro 1.1.15.
_DF_TIME = 2
_DF_DATE = 3
_DATE_FORMAT_NAMES = {_DF_DATE: "date", _DF_TIME: "time"}


def _date_fmt_name(code):
    """Readable name for a column's DataFormat code ('date' / 'time' / the number)."""
    return _DATE_FORMAT_NAMES.get(code, "format=%r" % (code,))


def _looks_like_date_format(text):
    """True when a column's D label describes a date/time (needs year AND month/day).

    Kept for callers that only have the label text; the reader itself no longer uses it
    to decide, because that label is empty for every column in originpro 1.1.15.
    """
    return bool(_DATE_FMT_HINT.search(str(text or "")))


def _serial_to_iso(value):
    """Origin date serial -> ISO 8601 text, or None when it is not a usable serial.

    Only called for columns whose display format says "date"; the value itself never
    claims to be one. A serial is a day count, so the fraction is the time of day —
    it is rounded to the millisecond, not to the nearest day, because a real timestamp
    at 23:59:59.9 is not tomorrow.
    """
    try:
        days = float(value)
    except (TypeError, ValueError):
        return None
    if days != days or days < _ORIGIN_PHANTOM_LIMIT or days > 2958465:
        return None
    try:
        moment = _ORIGIN_DATE_EPOCH + datetime.timedelta(seconds=round(days * 86400, 3))
    except (OverflowError, ValueError):
        return None
    if (moment.hour, moment.minute, moment.second) == (0, 0, 0):
        return moment.strftime("%Y-%m-%d")
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def _cell_text(value):
    """One Origin value -> the text a data cell should carry.

    Origin holds everything as a double or a string. Straight repr() turns a value
    that is really an integer into "1.0" (and a missing value into "nan"); neither
    is what the user sees in their own Origin window.
    """
    if value is None:
        return ""
    if isinstance(value, float):
        if value != value or value in (_INF, -_INF):
            return ""
        if value == 0.0:
            # int(-0.0) is 0, which would drop the sign the worksheet really holds.
            return "-0" if math.copysign(1.0, value) < 0 else "0"
        if float(value).is_integer() and abs(value) < 1e15:
            return str(int(value))
        return repr(value)
    return str(value)


def _column_kind(values):
    """numeric / text / mixed / empty — decided from the values, not from a label."""
    nums = sum(1 for v in values
               if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v)
    texts = sum(1 for v in values if isinstance(v, str) and v != "")
    if not nums and not texts:
        return "empty"
    if nums and not texts:
        return "numeric"
    if texts and not nums:
        return "text"
    return "mixed"


def _unique_headers(names, cols):
    """Header names must be unique or a duplicated long name silently loses a column."""
    out, seen, notes = [], {}, []
    for i in range(cols):
        given = names[i] if i < len(names) else ""
        raw = str(given or "").strip() or "col%d" % (i + 1)
        name = raw
        if name in seen:
            n = 2
            while "%s_%d" % (raw, n) in seen:
                n += 1
            name = "%s_%d" % (raw, n)
            notes.append("第 %d 列与前面的列同为 %r，表头改成 %r 以免两列互相覆盖"
                         % (i + 1, raw, name))
        seen[name] = True
        out.append(name)
    return out, notes


def _sheet_by_name(op, ref):
    """Resolve a worksheet by book/sheet name on a project we did not create.

    Accepts "Book1", "Sheet1", "Book1/Sheet1" and Origin's own "[Book1]Sheet1".
    Returns None when nothing matches, so the caller can answer worksheet_not_found
    with the name it tried instead of silently working on the active sheet.
    """
    if not isinstance(ref, str) or not ref.strip():
        return None
    name = ref.strip()
    cands = []
    if name.startswith("[") and "]" in name:
        cands.append(name)                                   # [Book1]Sheet1
    if "/" in name:
        book, _, sheet = name.partition("/")
        cands.insert(0, "[%s]%s" % (book.strip(), sheet.strip()))
    cands += [name, "[%s]1" % name]
    for cand in cands:
        got = _safe(lambda c=cand: op.find_sheet("w", c), None)
        if got is not None:
            return got
    # A bare SHEET name is not resolvable through find_sheet (that wants [book]sheet or
    # a book name), so scan the workbooks: "Sheet1" is the name every tool reports for
    # a freshly imported sheet, and it must be reachable.
    for book in list(_safe(lambda: op.pages("w"), []) or []):
        for sheet in list(_safe(lambda b=book: list(b), []) or []):
            if _safe(lambda s=sheet: s.name, "") == name:
                return sheet
    return None


def _check_data_file(target, encoding, delim, header, expected_rows, checkpoints):
    """Re-read the file we just wrote and prove it holds what the sheet held.

    Streaming on purpose: a 1M-row export must not cost a second copy in memory just
    to verify. Only the header, the row count, every row's width and a few checkpoint
    cells are compared, which is what catches a wrong delimiter, a lost column, an
    off-by-one and a broken encoding.
    """
    problems = []
    with open(target, "r", encoding=encoding, newline="") as fh:
        reader = csv.reader(fh, delimiter=delim)
        first = next(reader, None)
        if first is None:
            problems.append("文件是空的")
        elif first != header:
            problems.append("表头回读是 %r，写出时是 %r" % (first[:6], header[:6]))
        count = 0
        for row in reader:
            if len(row) != len(header):
                problems.append("第 %d 行有 %d 格，应为 %d" % (count + 2, len(row), len(header)))
                break
            for (ri, ci, text) in checkpoints:
                if ri == count and row[ci] != text:
                    problems.append("第 %d 行第 %d 列回读是 %r，内存里是 %r"
                                    % (count + 2, ci + 1, row[ci], text))
            count += 1
    if count != expected_rows:
        problems.append("数据行回读 %d 行，应为 %d" % (count, expected_rows))
    return count, problems


def read_sheet(worksheet, rows=20, columns=None, path="", fmt="csv", encoding="utf-8-sig",
               dates="raw"):
    """Read a worksheet back: values inline, plus a data file on disk if asked.

    The read side of import. `rows` bounds how many values come back inline (a whole
    20000-row sheet does not belong in a tool result); `path` optionally writes the
    FULL sheet out and the file is re-read to prove it. Column labels, units and
    display formats come back with every column so the model can tell a numeric
    column from a text one and a date from its serial number.

    `worksheet` also accepts a NAME: a handle from this session, or "Book1",
    "Sheet1", "Book1/Sheet1", or an Origin range like "[Book1]Sheet1". That is what
    makes an opened project readable — until 0.4.23 every tool only resolved handles,
    so after origin_open (which correctly clears the handle table) there was no way to
    reach the sheets that came with it, while the README advertised exactly that.
    """
    ws = _resolve("ws", worksheet)      # fast path: a live handle, no COM needed
    if ws is None and re.match(r"^ws-\d+$", str(worksheet or "")):
        # A handle-shaped ref that we no longer hold is stale (the page was closed or
        # the project was replaced). Failing here is honest and costs no COM call, and
        # it keeps name lookup from ever "finding" something called "ws-42".
        raise OriginError("worksheet_not_found",
                          "这个工作表句柄已失效：%s（页面被关闭，或工程被换掉了）" % worksheet,
                          ["origin_inspect 看当前页面清单",
                           "重新 origin_import / origin_write 拿新句柄",
                           "也可以按名字读：Book1 / Sheet1 / [Book1]Sheet1"])
    fmt = str(fmt or "csv").lstrip(".").lower()
    if fmt not in _DATA_FMTS:
        raise OriginError("bad_format", "fmt 只支持 csv/tsv/txt，收到 %r" % (fmt,),
                          ["要表格数据用 csv；制表符分隔用 tsv 或 txt"])
    delim = _DATA_FMTS[fmt]
    enc = str(encoding or "utf-8-sig").lower().strip()
    if enc not in _DATA_ENCODINGS:
        raise OriginError("bad_encoding", "encoding 只支持 %s，收到 %r"
                          % ("/".join(_DATA_ENCODINGS), encoding),
                          ["中文 Windows 上用 Excel 打开就用默认的 utf-8-sig"])
    try:
        want = int(rows)
    except (TypeError, ValueError):
        raise OriginError("bad_arguments", "rows 必须是正整数，收到 %r" % (rows,))
    if want < 1:
        raise OriginError("bad_arguments", "rows 至少为 1，收到 %d" % want)
    if want > _SHEET_SAMPLE_MAX:
        raise OriginError("bad_arguments", "rows 上限 %d，收到 %d" % (_SHEET_SAMPLE_MAX, want),
                          ["要看全部数据就传 path 导出成文件，别把整张表塞进对话框"])
    dates = str(dates or "raw").lower().strip()
    if dates not in ("raw", "iso"):
        raise OriginError("bad_arguments", "dates 只支持 raw / iso，收到 %r" % (dates,),
                          ["raw = 导出 Origin 的原始数值（日期是序列号）",
                           "iso = 把日期列的序列号换算成 ISO 文本（只对 D 标签是日期格式的列生效）"])

    def run():
        nonlocal ws
        if ws is None:
            # On the COM thread, resolve a name instead of a handle.
            ws = _sheet_by_name(origin(), worksheet)
        if ws is None:
            raise OriginError(
                "worksheet_not_found",
                "找不到这张工作表：%r（既不是本会话发出的句柄，也查不到这个名字）"
                % (worksheet,),
                ["origin_inspect 看当前页面清单（含每页的名字）",
                 "名字写法：Book1 / Sheet1 / Book1/Sheet1 / [Book1]Sheet1",
                 "或重新 origin_import / origin_write 拿一个新句柄"])
        n_cols = int(_safe(lambda: ws.cols, 0) or 0)
        if n_cols == 0:
            raise OriginError("sheet_empty", "这张工作表没有任何列：%s"
                              % (_safe(lambda: ws.name, "?"),),
                              ["origin_inspect 看当前页面",
                               "重新 origin_import / origin_write 拿新句柄"])
        if columns:
            idxs = [_col_index(ws, c) for c in columns]
        else:
            idxs = list(range(n_cols))

        labels = [_safe(lambda i=i: str(ws.get_label(i, "L") or ""), "") for i in idxs]
        units = [_safe(lambda i=i: str(ws.get_label(i, "U") or ""), "") for i in idxs]
        display = [_safe(lambda i=i: str(ws.get_label(i, "D") or ""), "") for i in idxs]
        headers, name_notes = _unique_headers(labels, len(idxs))

        cols_values = []
        for i in idxs:
            got = _safe(lambda i=i: list(ws.to_list(i)), None)
            if got is None:
                raise OriginError("sheet_read_failed",
                                  "读不出第 %d 列的值（句柄可能已失效）" % (i + 1),
                                  ["origin_inspect 看页面还在不在",
                                   "重新 origin_import / origin_write 拿新句柄"])
            cols_values.append(got)

        declared = int(_safe(lambda: ws.rows, 0) or 0)
        longest = max([len(v) for v in cols_values] + [0])
        n_rows = max(declared, longest)
        warnings = list(name_notes)
        if declared and longest and declared > longest:
            # A sheet can report more rows than any column holds (trailing blank
            # rows the user typed over). Exporting fewer rows than the sheet says it
            # has would silently drop rows the user sees in Origin.
            warnings.append("工作表报告 %d 行，最长的一列只有 %d 个值：后 %d 行是空行，"
                            "导出时照实写成空" % (declared, longest, declared - longest))
        elif declared and longest and declared < longest:
            warnings.append("工作表报告 %d 行，但最长的一列有 %d 个值：已按 %d 行读，短的列补空" % (declared, longest, longest))
        short = ["%s(%d/%d)" % (headers[k], len(v), n_rows)
                 for k, v in enumerate(cols_values) if v and len(v) < n_rows]
        if short and not (declared and declared > longest):
            warnings.append("这些列比工作表短，导出时空着：%s" % ", ".join(short))

        off = [k for k, d in enumerate(display) if d]
        if off:
            warnings.append("这些列声明了显示格式（D 标签），导出的是 Origin 的原始数值："
                            "日期/时间列就是序列号（1 = 1900-01-01，45292.0 = 2024-01-01），"
                            "不是屏幕上那段文字：%s（要显示文本见 sample_display；"
                            "它与原始值相同就说明该列只声明了格式、并没有按日期类型显示）"
                            % ", ".join("%s(%s)" % (headers[k], display[k]) for k in off))
        kinds = [_column_kind(v) for v in cols_values]
        for k, kind in enumerate(kinds):
            if kind == "empty" and n_rows:
                warnings.append("第 %d 列 %r 一行有效值都没有（空列照样导出，只有表头）"
                                % (idxs[k] + 1, headers[k]))

        # dates="iso": a column is converted only when Origin says its DATA FORMAT is
        # date/time. `ws.get_label(i, "D")` was used before and always returns "" in
        # originpro 1.1.15 (a real-machine audit found the feature therefore never
        # converted anything and silently returned the raw day count for every column),
        # so the format is read from the column object, exactly as originpro's own
        # Worksheet.to_list does: `col.GetDataFormat()` against OriginExt's DF_* codes.
        fmt_codes = [_safe(lambda i=i: int(ws._find_col(i).GetDataFormat()), None)
                     for i in idxs] if hasattr(ws, "_find_col") else [None] * len(idxs)
        is_date = [f in (_DF_DATE, _DF_TIME) for f in fmt_codes]
        date_cols = [k for k, d in enumerate(is_date) if d]
        iso_cols = set(date_cols) if dates == "iso" else set()

        def text_of(k, value):
            if k in iso_cols:
                iso = _serial_to_iso(value)
                if iso is not None:
                    return iso
            return _cell_text(value)

        if iso_cols:
            warnings.append("dates=iso：这些列的日期序列号已按 1899-12-30 原点换算成 ISO 文本 "
                            "（45292.0 -> 2024-01-01）：%s；原始数值仍在 sample_raw 里"
                            % ", ".join("%s(%s)" % (headers[k], _date_fmt_name(fmt_codes[k]))
                                        for k in sorted(iso_cols)))

        sample = {}
        for k, vals in enumerate(cols_values):
            if k in iso_cols:
                converted = []
                for v in vals[:want]:
                    iso = _serial_to_iso(v)
                    converted.append(iso if iso is not None else sanitize(v))
                sample[headers[k]] = converted
            else:
                sample[headers[k]] = [sanitize(v) for v in vals[:want]]
        sample_raw = {headers[k]: [sanitize(v) for v in cols_values[k][:want]]
                      for k in sorted(iso_cols)}
        sample_display = {}
        for k in off:
            vals = cols_values[k]
            shown = {}
            for r in range(min(want, 3, len(vals))):
                text = _safe(lambda r=r, c=idxs[k]: str(ws.cell(r, c)), "")
                if text:
                    shown[str(r + 1)] = text
            if shown:
                sample_display[headers[k]] = shown

        out = {
            "worksheet": _bind("ws", ws, _safe(lambda: ws.get_book().name, "")
                               or _safe(lambda: ws.name, "")),
            "name": _safe(lambda: ws.name, ""),
            "book": _safe(lambda: ws.get_book().name, ""),
            "rows": n_rows,
            "cols": len(idxs),
            "columns": [{"index": idxs[k] + 1, "name": headers[k],
                         "units": units[k], "display": display[k],
                         "kind": kinds[k],
                         "filled": sum(1 for v in cols_values[k]
                                       if v is not None and v == v and v != "")}
                        for k in range(len(idxs))],
            "sample": sample,
            "sample_rows": min(want, n_rows),
        }
        if sample_raw:
            out["sample_raw"] = sample_raw
        if iso_cols:
            out["dates_converted"] = {headers[k]: _date_fmt_name(fmt_codes[k])
                                      for k in sorted(iso_cols)}
        if sample_display:
            out["sample_display"] = sample_display

        raw_path = str(path or "").strip()
        if raw_path:
            target = _norm_target(raw_path, fmt)
            _prepare_write(target)
            header_text = ["%s%s" % (h, (" [%s]" % units[k]) if units[k] else "")
                           for k, h in enumerate(headers)]
            checkpoints = []
            for r in sorted({0, n_rows // 2, n_rows - 1}):
                if 0 <= r < n_rows:
                    for c in sorted({0, len(idxs) - 1}):
                        checkpoints.append((r, c, text_of(c, cols_values[c][r])
                                             if r < len(cols_values[c]) else ""))
            written_rows = 0
            try:
                with open(target, "w", encoding=enc, newline="") as fh:
                    writer = csv.writer(fh, delimiter=delim, lineterminator="\r\n")
                    writer.writerow(header_text)
                    for r in range(n_rows):
                        row = []
                        for c, vals in enumerate(cols_values):
                            row.append(text_of(c, vals[r]) if r < len(vals) else "")
                        writer.writerow(row)
                        written_rows += 1
            except OSError as exc:
                raise OriginError("export_failed", "数据文件写不出来：%s（%s）"
                                  % (target, exc.strerror or exc),
                                  ["路径必须可写；UNC/未映射盘先排除",
                                   "文件是否正被 Excel 打开着"])
            # Header text in the file carries the units, so verify against that same
            # list rather than the bare names.
            got_rows, problems = _check_data_file(target, enc, delim, header_text,
                                                  written_rows, checkpoints)
            with open(target, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            size = os.path.getsize(target)
            if problems:
                raise OriginError("writeback_mismatch",
                                  "写出去的文件回读对不上（%d 行写入 / %d 行读回）：%s"
                                  % (written_rows, got_rows, "；".join(problems[:3])),
                                  ["换一个文件名再导一次",
                                   "文件可能正被 Excel 等程序占用：先关掉",
                                   "这条说明数据落盘不可靠，别把它当成导好了"])
            out["exported"] = {"path": target, "bytes": size, "sha256": digest,
                               "rows_written": got_rows, "cols_written": len(idxs),
                               "delimiter": {",": "comma", "\t": "tab"}[delim],
                               "encoding": enc, "verified": True}
            rel = _rel_note(path)
            if rel:
                warnings.append(rel)
            out["note"] = ("文件由桥自己写出并回读核对（表头、行数、每行格数、抽查格子）；"
                           "Origin 自带的 expASC 走不通，实测 lt_exec 一律返回 False 且不落盘")
        else:
            out["note"] = ("只读了前 %d 行；要全部数据就传 path，桥会把整张表写出去并回读核对"
                           % min(want, n_rows))
        out["warnings"] = warnings
        out["proof_level"] = "verified"
        return sanitize(out)

    return call(run)


def _lt_recalc():
    """Recalculate every Fx column in the project; True when the command ran.

    `run -p au` is what the Origin GUI's "Recalculate" does. Neither the column's
    recalc property (col(2).recalc = N returns False and reads back 0 — measured
    2026-11-27) nor setting the formula fills values on its own.
    """
    return bool(origin().lt_exec("run -p au;"))


def column_formula(worksheet, col, formula, label="", units=""):
    """Set a column formula (Fx) and recalculate it once.

    Measured limits this documents instead of glossing over: Origin does not
    recalculate a formula column when a source cell changes, so numbers read back
    later (origin_read_sheet, CSV export) can be stale unless something triggers a
    recalc. This tool recalculates when it sets the formula; for later edits use
    origin_labtalk(script="run -p au;").
    """
    ws = _resolve("ws", worksheet)
    if ws is None:
        raise OriginError("worksheet_not_found", "工作表句柄无效：%s" % worksheet)
    if not str(formula).strip():
        raise OriginError("bad_arguments", "formula 不能为空")

    def run():
        idx = _col_index(ws, col) if _col_exists(ws, col) else _extend_to(ws, col)
        # originpro's WSheet has NO get_formula (measured 2026-11-27: hasattr is False),
        # so `prev_formula` was always "" and re-setting the same formula was reported
        # as "the values did not change, Origin may not have run it". Read the stored
        # expression off the column object instead.
        prev_formula = str(_safe(
            lambda: ws._find_col(idx).GetStrProp("formula"), "") or "")
        before = [v for v in _safe(lambda: list(ws.to_list(idx)), []) if v is not None]
        # originpro 1.1.15 documents set_formula's column as 1-offset, but it is
        # 0-based here: passing idx+1 grabs a non-existent column and the library
        # dies inside SetStrProp on a None object.
        ws.set_formula(idx, str(formula))
        if label:
            _safe(lambda: ws.set_label(idx, label, "L"))
        if units:
            _safe(lambda: ws.set_label(idx, units, "U"))
        # Setting Fx does not fill the column by itself, and Origin does not recalculate
        # a formula column when a sibling changes (measured: source 1,2,3 -> 50,2,3 left
        # the formula column at 2,4,6 until "run -p au"). Recalculate once here so the
        # values this call reports are the ones the formula actually produces.
        recalc_ran = _safe(_lt_recalc, False)
        vals = _safe(lambda: [v for v in ws.to_list(idx) if v is not None], [])
        info = _sheet_info(ws)
        if not vals:
            raise OriginError("formula_no_effect",
                              "公式设了但这一列还是空的：%s" % formula,
                              ["LabTalk 里底 10 对数是 log() 不是 log10()",
                               "跨列引用要先绑定 range，不能内联 [Book]Sheet!col(N)",
                               "列号用 Col(1) 这种当前表写法试试"])
        warns = []
        proof = "verified"
        same_values = bool(before) and before == vals
        changed_formula = prev_formula.strip() != str(formula).strip()
        if same_values and changed_formula:
            # A bogus LabTalk formula on a column that already had data leaves the
            # old numbers in place, so "computed_rows > 0" alone cannot prove much.
            warns.append("改了公式但这一列的数值一个都没变（%d 行原样保留）：Origin 可能没有执行它"
                         % len(vals))
            proof = "unverified"
        elif same_values and not changed_formula:
            # Same formula, same numbers: that is the correct outcome, not a failure.
            warns.append("这一列本来就是这条公式、算出来也没变（重设同一公式属正常）")
        if not recalc_ran:
            warns.append("设置公式后没能触发重算（run -p au 返回失败）：列里的值可能还是旧的，"
                         "origin_read_sheet 前先 origin_labtalk(script=\"run -p au;\")")
            proof = "unverified"
        return sanitize({"column": idx + 1, "formula": str(formula),
                         "computed_rows": len(vals), "first": vals[0], "last": vals[-1],
                         "previous_formula": prev_formula,
                         "recalculated": bool(recalc_ran),
                         "columns": info["columns"], "warnings": warns, "proof_level": proof,
                         **({"next_actions": ["origin_inspect 看这一列现在到底是什么值"]}
                            if proof != "verified" else {})})

    return call(run)


def _decade_span(values):
    """How many orders of magnitude the positive values cover (0 if not measurable)."""
    pos = [v for v in (values or []) if isinstance(v, (int, float)) and v > 0]
    if len(pos) < 2:
        return 0.0
    lo, hi = min(pos), max(pos)
    return math.log10(hi / lo) if hi > lo else 0.0


def _axis_review(lay, xvals):
    """Flag a plot whose X axis is linear across several orders of magnitude.

    A Bode/EIS sweep spans 1e5..1e-2 Hz: on a linear axis every point piles up
    against the y axis and the exported PNG is unreadable, yet nothing about the
    call failed. The bridge cannot decide for the user whether they want a log
    axis, a zoomed range or a Nyquist view, so it says so and hands the choice
    back.
    """
    scale = _safe(lambda: lay.xscale)
    decades = _decade_span(xvals)
    if scale not in (None, 1) or decades < 3:
        return None
    return ("X 轴是线性刻度但数据跨了 %.1f 个数量级（%g..%g），点会全挤在最左边，"
            "图基本没法看。这不算出错，但要让用户决定怎么处理，别自己改轴"
            % (decades, min(v for v in xvals if v > 0), max(v for v in xvals if v > 0)))


REVIEW_OPTIONS = ["origin_style 把 x_scale 设成 log10（对数横轴，Bode 图常用）",
                  "只画其中一段：origin_style 用 xlim 限定范围",
                  "换成别的 X 轴：如阻抗用 Z' 对 Z'' 画 Nyquist 图",
                  "保持现状（用户就是想看线性轴）"]


def plot(worksheet, x=1, y=2, plot_type="line", graph_name="", title="",
         graph="", layer=0, template=""):
    """Draw one or more series.

    A single x/y pair on a fresh page goes through LabTalk plotxy, which is the
    path Origin's own toolbar uses and therefore gets the default theme. Anything
    else (several y columns, a second layer, a named template) uses
    layer.add_plot + rescale, which is the only way that provably targets a given
    layer: plotxy with a qualified range returned True while drawing somewhere else.
    """
    if plot_type not in PLOT_CODES:
        raise OriginError("bad_plot_type", "plot_type 只能是 %s" % sorted(PLOT_CODES))
    ws = _resolve("ws", worksheet)
    if ws is None:
        raise OriginError("worksheet_not_found", "句柄无效：%s（用 origin_import 返回的 worksheet）" % worksheet)
    ys = [y] if isinstance(y, (int, float, str)) else list(y or [])
    if not ys:
        raise OriginError("bad_arguments", "y 不能为空")
    tpl = str(template or "").strip()
    if tpl and tpl.lower() not in GRAPH_TEMPLATES:
        raise OriginError("bad_template", "没有这个图模模板：%r" % template,
                          ["可用：%s" % ", ".join(sorted(GRAPH_TEMPLATES))])

    def run():
        op = origin()
        xi = _col_index(ws, x)
        yis = [_col_index(ws, c) for c in ys]
        # An all-empty or all-text y column draws nothing while every other check
        # still passes: x has values, so the axis span is right, and add_plot reports
        # one plot in the layer. Measured through chart_render: a preset with one
        # required column got y=2, Origin keeps a second EMPTY column, and the result
        # was an empty 0..10 chart marked proof_level "verified".
        blanks = []
        for yi in yis:
            vals = _safe(lambda yi=yi: list(ws.to_list(yi)), []) or []
            if not any(isinstance(v, (int, float)) and not isinstance(v, bool) and v == v
                       for v in vals):
                blanks.append(yi + 1)
        if blanks:
            raise OriginError("plot_empty_column",
                              "这些 y 列一个数值都没有，画出来会是空图：第 %s 列"
                              % ", ".join(str(c) for c in blanks),
                              ["origin_read_sheet 看列里到底是什么值",
                               "换成有数据的列（列号从 1 开始）",
                               "文本分类列要先编码成数字再画"])
        book = ws.get_book().name
        # plotxy resolves its range against the ACTIVE worksheet, so activate the
        # book first or it silently plots the wrong sheet.
        op.lt_exec("win -a %s;" % book)
        if len(yis) == 1 and not layer and not tpl and not graph:
            before = {g.name for g in _safe(lambda: op.graph_list(), []) or []}
            if not op.lt_exec("plotxy iy:=(%d,%d) plot:=%d;"
                              % (xi + 1, yis[0] + 1, PLOT_CODES[plot_type])):
                raise OriginError("plot_failed", "plotxy 返回 False，图没有画出来",
                                  ["确认两列都有数值（不是文本列）", "先用 origin_inspect 看列情况"])
            fresh = [g for g in op.graph_list() if g.name not in before]
            gr = fresh[-1] if fresh else op.find_graph("")
            if gr is None:
                raise OriginError("plot_failed", "plotxy 说成功了但项目里找不到新图页",
                                  ["origin_inspect 看当前页面清单"])
            channel = "plotxy"
        else:
            if plot_type in PLOT_XY_ONLY:
                # add_plot takes a one-letter kind and has no box / horizontal /
                # arrow option, and there is NO measured way to put one of these into a
                # chosen layer: `plotxy ... layer:=N` and `dest:=N` return False,
                # `ogl:=1` and the bare form each build a NEW page, and `layer -i` /
                # `laycopy` / `page.move` all return True while the target layer stays
                # empty (all measured 2026-12-03). Refusing is the only honest answer —
                # drawing a plain series, or a composite with an empty panel, would hand
                # back a picture that is not the one that was asked for.
                raise OriginError(
                    "plot_type_needs_single_series",
                    "plot_type=%r 只有单序列 plotxy 路径支持：这条调用会走 add_plot" % plot_type,
                    ["把它拆成单独一次 origin_plot（一次一列 y，不要给 layer/graph/template）",
                     "或用 plot_type=line/scatter/line_symbol/column 画多层多列"])
            if layer:
                gr = _graph_of(op, graph)
                if gr is None:
                    raise OriginError("graph_not_found",
                                      "往第 %d 层画之前要先有图页：给 graph 句柄" % layer,
                                      ["origin_inspect 看现有图页", "或先 origin_plot 建第 0 层"])
            elif tpl:
                gr = op.new_graph(graph_name or "", template=tpl)
                if gr is None:
                    raise OriginError("bad_template", "Origin 拒绝用模板 %r 建图页" % tpl,
                                      ["模板名不区分大小写、可不带扩展名",
                                       "可用：%s" % ", ".join(sorted(GRAPH_TEMPLATES))])
            elif graph:
                # A graph handle without a layer used to fall through to plotxy, which
                # always builds a NEW page: measured, plot(ws, graph="gr-2") answered
                # channel "plotxy" and left the target page untouched while adding an
                # orphan Graph2 to the project. `layer` defaults to 0, so "no layer"
                # and "layer 0" are the same value and cannot be told apart — the
                # presence of `graph` is what decides.
                gr = _graph_of(op, graph)
                if gr is None:
                    raise OriginError("graph_not_found", "找不到图页：%s" % graph,
                                      ["origin_inspect 看现有图页",
                                       "要新建图就不要传 graph"])
            else:
                gr = op.new_graph(graph_name or "")
            try:
                lay = gr[int(layer)]
            except Exception:
                raise OriginError("bad_layer", "图页 %s 没有第 %d 层" % (gr.name, int(layer)),
                                  ["先 origin_add_layer 加层"])
            letter = PLOT_LETTERS[plot_type]
            for yi in yis:
                lay.add_plot(ws, yi, xi, type=letter)
            lay.rescale()
            channel = "add_plot"

        if graph_name and channel == "plotxy":
            _safe(lambda: setattr(gr, "lname", graph_name))
        if title:
            _safe(lambda: setattr(gr[0], "title", title))

        lay = gr[int(layer)]
        drawn = len(_safe(lambda: lay.plot_list(), []) or [])
        # Read the axes back rather than trusting the command's return value: the
        # add_plot path used to return a Plot object and still draw an empty 0..1 axis.
        x_from = _safe(lambda: lay.xlim[0])
        x_to = _safe(lambda: lay.xlim[1])
        # Only numbers can be an axis. A text/code column (an imported "007" lot code) used
        # to reach max()/min() below and surface as an internal error instead of an
        # answer.
        raw_x = _safe(lambda: list(ws.to_list(xi)), []) or []
        xvals = [v for v in raw_x
                 if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v]
        if raw_x and not xvals:
            raise OriginError(
                "plot_non_numeric_x",
                "x 指定的第 %d 列 %r 一个数值都没有（%d 个值全是文本）：文本列当不了轴"
                % (xi + 1, _safe(lambda: ws.get_label(xi, "L"), ""), len(raw_x)),
                ["origin_read_sheet 看这列到底是什么值",
                 "先把分类编码成数字（origin_formula，例如 Col(2)）",
                 "或者换一个数值列当 x"])
        span = {"x_axis_from": x_from, "x_axis_to": x_to, "graph_page": gr.name,
                "layer": int(layer), "plots_in_layer": drawn}
        # A box plot's X axis is the CATEGORY axis: Origin lays the one box out at
        # position 1 whatever the x values are, so comparing the axis span with the
        # data range called a correct box plot "空的" (measured 2026-12-03: 0.5..1.5
        # against data 1..6). The check exists to catch an empty plot, so it is
        # skipped exactly for the kinds whose axis is not the data.
        categorical_x = plot_type == "box"
        if xvals and x_from is not None and x_to is not None and not categorical_x:
            want = max(xvals) - min(xvals)
            got = abs(x_to - x_from)
            span["x_data_span"] = want
            if want > 0 and got < want * 0.5:
                raise OriginError(
                    "plot_axis_degenerate",
                    "X 轴读回 %g..%g 与数据范围 %g..%g 不符，图是空的" % (x_from, x_to, min(xvals), max(xvals)),
                    ["确认 x 指定的列是数值列且非空"],
                )
        if categorical_x:
            span["x_axis_kind"] = "category"
            span["note"] = ("箱线图的 X 轴是分类轴：一列数据画一个箱，箱的位置与 x 的数值无关；"
                            "要按组对比，每组单独画一次，或先把分组编码")
            # Origin's box statistics are not numpy's: measured 2026-12-21 on
            # [1,2,3,4,5,6,100], Origin gives Q1=2 / Q3=6 while numpy's default linear
            # method gives 2.5 / 5.5, and the whiskers run to the data min/max rather
            # than 1.5*IQR. Say so, or the user will think the data is wrong when it
            # simply does not match a matplotlib/numpy figure.
            span.setdefault("warnings", []).append(
                "箱体与须线用的是 Origin 自己的算法：分位数与 numpy 默认线性分位数不同"
                "（实测 [1,2,3,4,5,6,100] 下 Origin Q1/Q3=2/6，numpy=2.5/5.5），"
                "须线到数据最大/最小而不是 1.5×IQR；与 matplotlib 图对不上是算法差异，不是数据错")
        if plot_type == "horizontal_bar":
            # The data is transposed onto the page: the category axis is X and the
            # values run along Y (measured xlim 0.5..4.5 against ylim 0..225). Say so,
            # because origin_style(x_title=…, y_title=…) takes PAGE axes, not data ones.
            span["x_axis_kind"] = "category"
            span["axis_mapping"] = {"x": "category", "y": "value"}
            span["note"] = ("横向柱把数据转置了：X 轴是类别、Y 轴才是数值；"
                            "origin_style 的 x_title/y_title 指的是页面上这两根轴，"
                            "不是数据的 x/y")
        if drawn < len(yis):
            raise OriginError("plot_incomplete",
                              "要求 %d 条曲线，层里只有 %d 条" % (len(yis), drawn),
                              ["origin_inspect 看该层，或改用 origin_view 目视确认"])
        review = _axis_review(lay, xvals)
        if review:
            span["warnings"] = [review]
            span["next_actions"] = list(REVIEW_OPTIONS)
        grown = _growth_warning(created=(int(layer) == 0))
        if grown:
            span.setdefault("warnings", []).append(grown)
        return sanitize({"graph": _bind("gr", gr, gr.name), "plot_type": plot_type,
                         "channel": channel, "template": tpl,
                         # A bare sheet name is not a handle: origin_fit(worksheet=…)
                         # rejected it with worksheet_not_found, so following this
                         # tool's own "next step" hint failed (measured 2026-12-02).
                         # Both are returned, and the handle is what the hint uses.
                         "source_sheet": _bind("ws", ws, _safe(lambda: ws.get_book().name, "")
                                               or _safe(lambda: ws.name, "")),
                         "source_sheet_name": _safe(lambda: ws.name, ""),
                         "x_column": xi + 1, "y_columns": [c + 1 for c in yis],
                         "proof_level": "verified" if xvals else "readback_only", **span})

    return call(run)


# A small CSS table with the names lab plots actually use. Origin's own setter accepts
# a palette that is NOT the CSS one: measured 2026-11-27, p.color = "navy" gives
# (0,0,128) and "#123456" gives (18,52,86), but "lightblue" / "darkred" / "gold" /
# anything unknown silently become BLACK (0,0,0). So we translate the name ourselves,
# hand Origin a hex string (the form it provably honours), and compare the readback.
_COLOR_NAMES = {
    "black": (0, 0, 0), "white": (255, 255, 255), "red": (255, 0, 0),
    "green": (0, 128, 0), "lime": (0, 255, 0), "blue": (0, 0, 255),
    "yellow": (255, 255, 0), "cyan": (0, 255, 255), "aqua": (0, 255, 255),
    "magenta": (255, 0, 255), "fuchsia": (255, 0, 255), "gray": (128, 128, 128),
    "grey": (128, 128, 128), "silver": (192, 192, 192), "maroon": (128, 0, 0),
    "olive": (128, 128, 0), "navy": (0, 0, 128), "teal": (0, 128, 128),
    "purple": (128, 0, 128), "orange": (255, 165, 0), "gold": (255, 215, 0),
    "pink": (255, 192, 203), "brown": (165, 42, 42), "darkred": (139, 0, 0),
    "darkgreen": (0, 100, 0), "darkblue": (0, 0, 139), "darkcyan": (0, 139, 139),
    "darkorange": (255, 140, 0), "darkmagenta": (139, 0, 139),
    "lightblue": (173, 216, 230), "lightgreen": (144, 238, 144),
    "lightgray": (211, 211, 211), "lightgrey": (211, 211, 211),
    "lightyellow": (255, 255, 224), "lightcyan": (224, 255, 255),
    "lightpink": (255, 182, 193), "steelblue": (70, 130, 180),
    "royalblue": (65, 105, 225), "skyblue": (135, 206, 235),
    "firebrick": (178, 34, 34), "crimson": (220, 20, 60),
    "indigo": (75, 0, 130), "violet": (238, 130, 238),
    "salmon": (250, 128, 114), "coral": (255, 127, 80),
    "chocolate": (210, 105, 30), "tan": (210, 180, 140),
    "beige": (245, 245, 220), "ivory": (255, 255, 240),
    "khaki": (240, 230, 140), "turquoise": (64, 224, 208),
    "slategray": (112, 128, 144), "slategrey": (112, 128, 144),
    "dimgray": (105, 105, 105), "dimgrey": (105, 105, 105),
    "aliceblue": (240, 248, 255), "azure": (240, 255, 255),
}


def _rgb_of(text):
    """Color text -> (r, g, b), or None when it cannot be resolved honestly.

    Accepts #RRGGBB, #RGB, "r,g,b", and the CSS names above. Anything else returns
    None so the caller can answer bad_arguments instead of silently painting black.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.startswith("#"):
        body = raw[1:]
        if len(body) == 3 and all(c in "0123456789abcdefABCDEF" for c in body):
            return tuple(int(c * 2, 16) for c in body)
        if len(body) == 6 and all(c in "0123456789abcdefABCDEF" for c in body):
            return tuple(int(body[i:i + 2], 16) for i in (0, 2, 4))
        return None
    if "," in raw:
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) == 3:
            try:
                vals = tuple(int(round(float(p))) for p in parts)
            except ValueError:
                return None
            if all(0 <= v <= 255 for v in vals):
                return vals
        return None
    return _COLOR_NAMES.get(raw.lower())


def _close(a, b, tol=1e-6):
    """Numeric comparison with a relative tolerance (Origin rounds/clamps floats)."""
    try:
        fa, fb = float(a), float(b)
    except (TypeError, ValueError):
        return a == b
    if fa != fa or fb != fb:
        return fa != fa and fb != fb
    return abs(fa - fb) <= tol * max(1.0, abs(fa), abs(fb))


def _close_seq(got, want, tol=1e-6):
    try:
        got, want = list(got), list(want)
    except TypeError:
        return False
    return len(got) == len(want) and all(_close(a, b, tol) for a, b in zip(got, want))


def _plot_rgb(plot):
    """A Plot's colour readback as (r, g, b), tolerating tuple or string forms."""
    raw = _safe(lambda: plot.color)
    if isinstance(raw, str):
        return _rgb_of(raw)
    try:
        vals = tuple(int(round(float(v))) for v in raw)
    except (TypeError, ValueError):
        return None
    return vals if len(vals) == 3 else None


def style(graph, layer=0, series=None, x_title="", y_title="", x_scale="", y_scale="",
          xlim=None, ylim=None, xtick=None, ytick=None, color="", symbol_kind=None,
          symbol_size=None, symbol_interior=None, line_width=None, transparency=None,
          fill_area=None):
    """Apply edits and read every one of them back.

    Plot exposes getters (color/symbol_kind/symbol_size/...), so a style op is only
    reported as applied when the value comes back AND matches the request. Two
    measured holes this closes (2026-11-27):

    * every numeric/boolean parameter used a falsy sentinel (`if transparency:`), so
      `0` and `False` were indistinguishable from "not given": asking for
      `symbol_interior=0` or `transparency=0` did nothing at all and still reported
      `applied: []`. They default to None now.
    * `attempt(..., expect=None)` — which was the case for xlim/ylim/xtick/ytick,
      color, symbol_size, transparency and fill_area — set `ok = True` unconditionally.
      Measured: `transparency=101` (Origin clamps to 1), `symbol_size=-3` (becomes
      128.072), `xlim=[0,0]` (becomes 0..1), `color="lightblue"` (painted BLACK) and a
      fill that has no getter all came back as `applied` with `proof_level: verified`.
      Every one of them is compared now, or explicitly marked unverifiable.
    """
    series = 0 if series is None else int(series)
    # Validate BEFORE the COM round trip: a bad value should cost nothing and must not
    # be able to touch the graph at all.
    if color and _rgb_of(color) is None:
        raise OriginError(
            "bad_arguments",
            "颜色 %r 认不出来：不认识的色名会被 Origin 静默画成黑色" % color,
            ["给 #RRGGBB 或 r,g,b，例如 #1f77b4 / 31,119,180",
             "或用常见色名（red, blue, navy, lightblue, orange…）",
             "可用色名：%s" % ", ".join(sorted(_COLOR_NAMES))])
    for label, value, low, high in (
        ("line_width", line_width, 0, None),
        ("symbol_size", symbol_size, 0, None),
        ("symbol_interior", symbol_interior, 0, 3),
        ("transparency", transparency, 0, 100),
        ("xtick", xtick, 0, None),
        ("ytick", ytick, 0, None),
    ):
        if value is None:
            continue
        num = float(value)
        if num != num or (low is not None and num < low) or (high is not None and num > high):
            span = ("必须大于 %s" % low) if high is None else ("只能是 %s–%s" % (low, high))
            raise OriginError("bad_arguments", "%s %s，收到 %r" % (label, span, value),
                              ["要不改这项就别传它"])
    rgb_want = _rgb_of(color) if color else None

    def run():
        op = origin()
        gr = _graph_of(op, graph)
        if gr is None:
            raise OriginError("graph_not_found", "图页句柄无效：%s" % graph)
        try:
            lay = gr[layer]
        except Exception:
            raise OriginError("bad_layer", "图页 %s 没有第 %d 层" % (gr.name, layer),
                              ["先用 origin_inspect 看层数"])
        applied, failed, unverified = [], [], []

        def attempt(desc, setter, getter=None, expect=None, tol=1e-6):
            try:
                setter()
            except Exception as exc:
                failed.append({"op": desc, "error": str(exc)[:120],
                               **({} if expect is None else {"wanted": expect})})
                return
            if getter is None:
                # No getter means no evidence. Record it as applied-but-unverified so
                # a caller can never read proof_level "verified" out of it.
                unverified.append({"op": desc, "readback": None,
                                   "why": "这个属性没有读回接口，无法证明它生效了"})
                return
            got = _safe(getter)
            ok = True if expect is None else _close_seq(got, expect, tol) \
                if isinstance(expect, (list, tuple)) else _close(got, expect, tol)
            (applied if ok else failed).append({"op": desc, "readback": got,
                                                **({} if ok else {"wanted": expect})})

        if x_title:
            attempt("x_title", lambda: setattr(lay.axis("x"), "title", x_title),
                    lambda: lay.axis("x").title, x_title)
        if y_title:
            attempt("y_title", lambda: setattr(lay.axis("y"), "title", y_title),
                    lambda: lay.axis("y").title, y_title)
        # A box plot leaves Origin's unset-title token on the X axis UNDER the category
        # name, so the axis shows "response" and "%(?X)" on two lines (measured
        # 2026-12-03). When the caller did not set an X title, clear the token: the
        # category name Origin wrote is the useful line, the token is debris.
        #
        # This MUST go through the layer object. `xb.text$` is a LabTalk property of the
        # ACTIVE window, and style() never activates the target — measured 2026-12-21,
        # calling style(graphB, y_title=…) while graphA was active CLEARED graphA's X
        # title ("AAA" -> "") and left graphB's debris in place.
        if not x_title:
            xt_now = _safe(lambda l=lay: str(l.axis("x").title), "")
            if _title_token(xt_now):
                _safe(lambda: setattr(lay.axis("x"), "title", ""), None)
                still = _safe(lambda l=lay: str(l.axis("x").title), "")
                if _title_token(still):
                    # The token did not go away; say so rather than pretend it did.
                    failed.append({"op": "x_title_token_clear", "readback": still,
                                   "error": "轴标题仍是未展开的令牌 %r" % still})
        if x_scale:
            want = SCALE_TYPES.get(str(x_scale).lower())
            if want is None:
                raise OriginError("bad_scale", "未知刻度类型：%r" % x_scale,
                                  ["可选 %s" % sorted(SCALE_TYPES)])
            attempt("x_scale", lambda: setattr(lay, "xscale", SCALE_NAMES[want]),
                    lambda: lay.xscale, want)
        if y_scale:
            want = SCALE_TYPES.get(str(y_scale).lower())
            if want is None:
                raise OriginError("bad_scale", "未知刻度类型：%r" % y_scale,
                                  ["可选 %s" % sorted(SCALE_TYPES)])
            attempt("y_scale", lambda: setattr(lay, "yscale", SCALE_NAMES[want]),
                    lambda: lay.yscale, want)
        if xlim is not None:
            want = _pair(xlim)[:2]
            attempt("xlim", lambda: lay.set_xlim(*_pair(xlim)),
                    lambda: list(lay.xlim)[:2], want)
        if ylim is not None:
            want = _pair(ylim)[:2]
            attempt("ylim", lambda: lay.set_ylim(*_pair(ylim)),
                    lambda: list(lay.ylim)[:2], want)
        if xtick is not None:
            step = float(xtick)
            if step < 0:
                raise OriginError("bad_arguments", "xtick 不能为负：%r" % xtick,
                                  ["要不改刻度步长就别传 xtick；0 表示让 Origin 自定"])
            attempt("xtick", lambda: lay.set_xlim(step=step),
                    lambda: list(lay.xlim)[2], step)
        if ytick is not None:
            step = float(ytick)
            if step < 0:
                raise OriginError("bad_arguments", "ytick 不能为负：%r" % ytick,
                                  ["要不改刻度步长就别传 ytick；0 表示让 Origin 自定"])
            attempt("ytick", lambda: lay.set_ylim(step=step),
                    lambda: list(lay.ylim)[2], step)

        if series is not None and (color or symbol_kind is not None
                                   or symbol_size is not None or symbol_interior is not None
                                   or line_width is not None or transparency is not None
                                   or fill_area is not None):
            plots = _safe(lambda: lay.plot_list(), []) or []
            if not plots:
                failed.append({"op": "series", "error": "这一层里没有任何曲线（plot_list 为空）"})
            elif series >= len(plots):
                raise OriginError("bad_series", "series=%d 超出范围（本层 %d 条曲线）" % (series, len(plots)),
                                  ["origin_inspect 会返回每层的曲线数"])
            else:
                p = plots[series]
                if color:
                    rgb = _rgb_of(color)
                    if rgb is None:
                        raise OriginError(
                            "bad_arguments",
                            "颜色 %r 认不出来：不认识的色名会被 Origin 静默画成黑色" % color,
                            ["给 #RRGGBB 或 r,g,b，例如 #1f77b4 / 31,119,180",
                             "或用常见色名（red, blue, navy, lightblue, orange…）",
                             "可用色名：%s" % ", ".join(sorted(_COLOR_NAMES))])
                    hexed = "#%02x%02x%02x" % rgb
                    attempt("p%d.color" % series, lambda h=hexed: setattr(p, "color", h),
                            lambda: _plot_rgb(p), rgb)
                if line_width is not None:
                    # set_cmd("w=...") reads back unchanged: it is a dialog command,
                    # not a property write. set_float('line.width') is the real one.
                    want = float(line_width)
                    if want <= 0:
                        raise OriginError("bad_arguments", "line_width 必须大于 0：%r" % line_width)
                    attempt("p%d.line.width" % series,
                            lambda w=want: p.set_float("line.width", w),
                            lambda: _round2(_safe(lambda: p.get_float("line.width"))),
                            round(want, 2))
                if symbol_kind is not None:
                    attempt("p%d.symbol_kind" % series,
                            lambda: setattr(p, "symbol_kind", int(symbol_kind)),
                            lambda: p.symbol_kind, int(symbol_kind))
                if symbol_size is not None:
                    want = float(symbol_size)
                    if want <= 0:
                        raise OriginError("bad_arguments",
                                          "symbol_size 必须大于 0：%r（Origin 会把负值变成 128.07）"
                                          % symbol_size)
                    attempt("p%d.symbol_size" % series,
                            lambda w=want: setattr(p, "symbol_size", w),
                            lambda: p.symbol_size, want)
                if symbol_interior is not None:
                    want = int(symbol_interior)
                    if want < 0 or want > 3:
                        raise OriginError("bad_arguments",
                                          "symbol_interior 只能是 0/1/2/3，收到 %r" % symbol_interior,
                                          ["0=无符号内部，1~3 是三种填充"])
                    attempt("p%d.symbol_interior" % series,
                            lambda: setattr(p, "symbol_interior", want),
                            lambda: p.symbol_interior, want)
                if transparency is not None:
                    want = float(transparency)
                    if want < 0 or want > 100:
                        raise OriginError("bad_arguments",
                                          "transparency 是 0–100 的百分比，收到 %r"
                                          "（Origin 会把 101 变成 1、-5 变成 95）" % transparency,
                                          ["0 = 完全不透明，100 = 完全透明"])
                    attempt("p%d.transparency" % series,
                            lambda w=want: setattr(p, "transparency", w),
                            lambda: p.transparency, want)
                if fill_area is not None:
                    # Origin has no getter for this (get_float('fill.area') is nan), so
                    # it can be applied but never proven — say that instead of claiming
                    # a verification that cannot exist.
                    def set_fill(v=bool(fill_area)):
                        if v:
                            p.set_fill_area(9, 9)
                        else:
                            p.set_float("fill.area", 0.0)
                    attempt("p%d.fill_area" % series, set_fill, None)

        out = {"graph": gr.name, "layer": layer, "series": series,
               "applied": applied, "failed": failed,
               "proof_level": "verified" if applied and not failed and not unverified
                              else ("partial" if applied else "unverified")}
        if unverified:
            out["unverified"] = unverified
            out["proof_level"] = "readback_only" if not failed else "partial"
        if failed:
            out["next_actions"] = ["读回不一致的项改用 origin_labtalk 走 LabTalk，或 origin_view 目视确认"]
        return sanitize(out)

    return call(run)


def _pair(v):
    """Accept [begin,end] / [begin,end,step] / (begin,end)."""
    vals = list(v)
    while len(vals) < 3:
        vals.append(None)
    return vals[:3]


def _axis_span(lay, which):
    """(begin, end) of an axis, via the layer's xlim/ylim — axis.from_ is not readable here."""
    limits = _safe(lambda: getattr(lay, "%slim" % which))
    try:
        lo, hi = float(limits[0]), float(limits[1])
    except (TypeError, ValueError, IndexError):
        return None, None
    return (lo, hi) if lo <= hi else (hi, lo)


def _line_coords(lay, item):
    """Reference lines are usually given as one coordinate: x=12 is a vertical line."""
    if all(k in item for k in ("x1", "y1", "x2", "y2")):
        return [item[k] for k in ("x1", "y1", "x2", "y2")]
    has_x, has_y = "x" in item, "y" in item
    if has_x and not has_y:
        lo, hi = _axis_span(lay, "y")
        if lo is None or hi is None:
            raise OriginError("bad_arguments", "读不到 Y 轴范围，竖参考线请给 x1/y1/x2/y2")
        return [item["x"], lo, item["x"], hi]
    if has_y and not has_x:
        lo, hi = _axis_span(lay, "x")
        if lo is None or hi is None:
            raise OriginError("bad_arguments", "读不到 X 轴范围，横参考线请给 x1/y1/x2/y2")
        return [lo, item["y"], hi, item["y"]]
    raise OriginError("bad_arguments",
                      "lines 的每一项要有 x 或 y（单坐标=参考线），或 x1/y1/x2/y2（线段）：收到 %r" % (item,),
                      ['竖线 {"x": 12}，横线 {"y": 50}，任意线段 {"x1":0,"y1":0,"x2":1,"y2":2}'])


def annotate(graph, labels=(), lines=(), layer=0):
    """Text labels and reference lines in data coordinates."""
    if not labels and not lines:
        raise OriginError("bad_arguments", "labels 和 lines 至少给一个")
    for name, items in (("labels", labels or ()), ("lines", lines or ())):
        if isinstance(items, str) or not isinstance(items, (list, tuple)):
            raise OriginError("bad_arguments", "%s 要是列表，收到 %r" % (name, type(items).__name__))
        for item in items:
            if not isinstance(item, dict):
                raise OriginError("bad_arguments",
                                  "%s 的每一项要是对象，如 {\"text\":..,\"x\":..,\"y\":..}；收到 %r"
                                  % (name, item),
                                  ["labels: [{\"text\":\"峰值\",\"x\":1.2,\"y\":30}]"])
            if name == "labels":
                # An empty text and a half-given position are client errors; they used
                # to "succeed" by creating an invisible empty object.
                if not str(item.get("text", "")).strip():
                    raise OriginError("bad_arguments",
                                      "labels 里有一项没有 text：%r" % (item,),
                                      ["给 {\"text\":\"峰值\",\"x\":1.2,\"y\":30}"])
                if item.get("x") is None or item.get("y") is None:
                    raise OriginError("bad_arguments",
                                      "labels 的 x 和 y 都要给：%r" % (item,),
                                      ["坐标是数据坐标，可以用 origin_style xlim/ylim 先确认范围"])
            else:
                # Two accepted shapes: one coordinate (x=12 or y=50 -> a reference
                # line) or a full segment x1/y1/x2/y2. Anything else is a client error,
                # and it must be caught HERE: it used to pass validation, then fail
                # inside the COM thread.
                whole = all(k in item for k in ("x1", "y1", "x2", "y2"))
                if not whole and item.get("x") is None and item.get("y") is None:
                    raise OriginError("bad_arguments",
                                      "lines 的每一项要有 x 或 y（参考线），或 x1/y1/x2/y2（线段）：收到 %r"
                                      % (item,),
                                      ['竖线 {"x": 12}，横线 {"y": 50}，'
                                       '线段 {"x1":0,"y1":0,"x2":1,"y2":2}'])
                if whole and (item.get("x1") is None or item.get("y1") is None
                              or item.get("x2") is None or item.get("y2") is None):
                    raise OriginError("bad_arguments",
                                      "线段要给齐 x1/y1/x2/y2 且都不能是 null：%r" % (item,))

    def run():
        gr = _graph_of(origin(), graph)
        if gr is None:
            raise OriginError("graph_not_found", "图页句柄无效：%s" % graph)
        try:
            lay = gr[layer]
        except Exception:
            raise OriginError("bad_layer", "图页 %s 没有第 %d 层（共 %d 层）"
                              % (_safe(lambda: gr.name, "?"), layer, _layer_count(gr)),
                              ["先用 origin_inspect 看层数"])
        xlo, xhi = _safe(lambda: (lay.xlim[0], lay.xlim[1]), (None, None))
        ylo, yhi = _safe(lambda: (lay.ylim[0], lay.ylim[1]), (None, None))

        def outside(x, y):
            """Is this point off the axis range (i.e. drawn off the page)?"""
            if x is not None and xlo is not None and xhi is not None:
                lo, hi = min(xlo, xhi), max(xlo, xhi)
                if not (lo <= float(x) <= hi):
                    return "x"
            if y is not None and ylo is not None and yhi is not None:
                lo, hi = min(ylo, yhi), max(ylo, yhi)
                if not (lo <= float(y) <= hi):
                    return "y"
            return ""

        done = []
        for item in labels or ():
            text = str(item.get("text", ""))
            x, y = item.get("x"), item.get("y")
            off = outside(x, y)
            lab = _safe(lambda: lay.add_label(text, x, y))
            entry = {"kind": "label", "text": text, "at": [x, y], "ok": lab is not None}
            if off:
                # Origin accepts it and draws it off the page: the object exists, the
                # user sees nothing. Measured 2026-11-27 with x=y=1e6.
                entry["ok"] = False
                entry["error"] = "坐标在轴范围（%s..%s, %s..%s）之外，画到页面外看不见" % (
                    xlo, xhi, ylo, yhi)
                entry["outside"] = off
            done.append(entry)
        for item in lines or ():
            coords = _line_coords(lay, item)
            off = "x" if outside(coords[0], None) else ("y" if outside(None, coords[1]) else "")
            ln = _safe(lambda c=coords: lay.add_line(*c))
            entry = {"kind": "line", "coords": coords, "ok": ln is not None,
                     "width": _safe(lambda: ln.width) if ln is not None else None,
                     "type": _safe(lambda: ln.type) if ln is not None else None}
            if off:
                entry["ok"] = False
                entry["error"] = "参考线在轴范围之外，页面外看不见"
                entry["outside"] = off
            done.append(entry)
        ok_all = all(d["ok"] for d in done)
        return sanitize({"graph": gr.name, "layer": layer, "items": done,
                         "proof_level": "readback_only" if ok_all else "unverified",
                         "note": "标注没有值可读回，要确证请 origin_view 看图",
                         **({} if ok_all else {"next_actions": ["有项没加上：确认坐标落在轴范围内"]})})

    return call(run)


def legend_entries(graph="", layer=0, entries=None, position="", show=True):
    """Add-Modify the layer's legend, with readbacks.

    `legend -r` regenerates one row per plot using each Y column's long name
    (rendered from the %(i) tokens), which is what makes the names appear instead
    of the "111" that `legend 1` produces. Position is written as layer DATA
    coordinates because that is the only legend geometry that reads back.
    """
    if position and position.lower() not in LEGEND_POSITIONS:
        raise OriginError("bad_position", "图例位置不认识：%r" % position,
                          ["可用：%s" % ", ".join(sorted(LEGEND_POSITIONS))])

    def run():
        op = origin()
        gr = _graph_of(op, graph)
        if gr is None:
            raise OriginError("graph_not_found", "图页句柄无效：%s" % (graph or ""),
                              ["先 origin_plot 建图，或 origin_inspect 看现有图页"])
        try:
            lay = gr[int(layer)]
        except Exception:
            raise OriginError("bad_layer", "图页 %s 没有第 %d 层" % (gr.name, int(layer)))
        op.lt_exec("win -a %s;" % gr.name)
        _safe(lambda: lay.activate())
        lab = _safe(lambda: lay.label("Legend"))
        if lab is None:
            _safe(lambda: op.lt_exec("legend -r;"))
            lab = _safe(lambda: lay.label("Legend"))
        if lab is None:
            raise OriginError("legend_failed", "这一层里没有 Legend 对象，也建不出来",
                              ["确认层里已经画了曲线（origin_inspect 看 plots 数）"])
        applied, failed, unverified = [], [], []

        def attempt(desc, setter, getter=None, expect=None):
            try:
                setter()
            except Exception as exc:
                failed.append({"op": desc, "error": str(exc)[:120]})
                return
            if getter is None or expect is None:
                # No comparable expectation means no proof. Recording it as "applied"
                # is how the auto-generated legend below used to be reported as verified
                # without anything having changed (same root cause as origin_style in
                # 0.4.23: `ok = True if expect is None`).
                unverified.append({"op": desc, "readback": _safe(getter) if getter else None,
                                   "why": "没有可比对的期望值，无法证明它生效了"})
                return
            got = _safe(getter)
            ok = (got == expect)
            (applied if ok else failed).append({"op": desc, "readback": got,
                                                **({} if ok else {"wanted": expect})})

        attempt("show", lambda: op.lt_exec("Legend.Show = %d;" % (1 if show else 0)),
                lambda: op.lt_int("Legend.Show"), 1 if show else 0)
        if entries:
            text = "\r".join(str(e) for e in entries)
            attempt("text", lambda: setattr(lab, "text", text),
                    lambda: str(_safe(lambda: lab.text, "")).replace("\r\n", "\r"), text)
        else:
            # `legend -r` regenerates one row per plot from the Y columns' long names.
            # What we can prove: the command ran, and the text now has one non-empty
            # row per plot. Measured 2026-11-27: with expect=None this branch reported
            # "applied" even when lt_exec returned False and the old text stayed.
            plots = len(_safe(lambda: lay.plot_list(), []) or [])
            before_text = str(_safe(lambda: lab.text, ""))
            ran = _safe(lambda: op.lt_exec("legend -r;"))
            after_text = str(_safe(lambda: lab.text, ""))
            rows = len([ln for ln in after_text.splitlines() if ln.strip()])
            # `legend -r` fills the text with UNEXPANDED tokens like "\l(1) %(1)";
            # Origin expands them when it draws. Counting rows therefore proves the
            # row count and nothing about the visible names (measured 2026-12-02), so
            # the raw text is reported and the row-count match is only readback_only.
            has_token = "%(" in after_text or "\\l(" in after_text
            if plots and rows == plots:
                entry = {"op": "auto_from_columns", "readback": rows, "wanted": plots,
                         "text_raw": after_text[:200]}
                if has_token:
                    entry["note"] = "文字里是未展开的 token（%s），显示名由 Origin 渲染，读回证明不了" \
                                    % after_text.strip().splitlines()[0][:40]
                    unverified.append(entry)
                else:
                    applied.append(entry)
            else:
                failed.append({"op": "auto_from_columns", "readback": rows,
                               "wanted": plots,
                               "error": "图例行数 %d 与本层曲线数 %d 不符（lt_exec=%r，文字%s）"
                                        % (rows, plots, ran,
                                           "未变" if after_text == before_text else "变了")})
        placed = None
        if position:
            fx, fy = LEGEND_POSITIONS[position.lower()]
            x0, x1 = _safe(lambda: lay.xlim[:2], (0, 1)) or (0, 1)
            y0, y1 = _safe(lambda: lay.ylim[:2], (0, 1)) or (0, 1)
            tx, ty = x0 + fx * (x1 - x0), y0 + fy * (y1 - y0)
            placed = [tx, ty]
            try:
                op.lt_exec("Legend.x = %g; Legend.y = %g;" % (tx, ty))
                # Origin round-trips these through page units, so compare with a
                # tolerance: 78.0 written comes back as 78.01.
                got = [_safe(lambda: op.lt_float("Legend.x")), _safe(lambda: op.lt_float("Legend.y"))]
                tol = max(0.05, 0.005 * max(abs(tx), abs(ty)))
                ok = all(g is not None and abs(g - w) <= tol for g, w in zip(got, (tx, ty)))
                (applied if ok else failed).append(
                    {"op": "position:%s" % position, "readback": got,
                     **({} if ok else {"wanted": [tx, ty]})})
            except Exception as exc:
                failed.append({"op": "position:%s" % position, "error": str(exc)[:120]})
        return sanitize({"graph": gr.name, "layer": int(layer),
                         "text": _safe(lambda: lab.text, ""),
                         "wanted_position": position, "anchor_data_coords": placed,
                         "applied": applied, "failed": failed,
                         **({"unverified": unverified} if unverified else {}),
                         "proof_level": ("verified" if applied and not failed and not unverified
                                         else ("partial" if applied else "unverified")),
                         "note": "图例锚点是图例中心，坐标为该层的数据坐标"})

    return call(run)


def _layer_box_of(rect):
    """[left, bottom, right, top] (page %) -> the layer's own box properties.

    Origin's layer rectangle is left/width/top/height, with `top` measured from the TOP
    of the page, so top = 100 - rect[3]. Pure so the conversion can be tested without
    Origin — getting it wrong is what made place_layer write axis ranges instead.
    """
    left, bottom, right, top = rect
    return {"left": left, "width": right - left,
            "top": 100.0 - top, "height": top - bottom}


def _set_layer_rect(op, graph_name, index, rect):
    """Put layer `index` at `rect` = [left, bottom, right, top] in page percent.

    The layer's RECTANGLE is `left`/`width`/`top`/`height` (page percent when
    `layerN.unit=1`), NOT `x.from`/`x.to`/`y.from`/`y.to` — those are the layer's AXIS
    ranges. Measured 2026-12-21 by a real-machine audit: the earlier version wrote the
    axis properties, so the layer never moved, the data fell outside the new axis range
    and vanished from the picture, `plot_list()` still reported 1, and reading the same
    wrong properties back "confirmed" the success. The three assertions below exist so
    that mistake cannot pass again: the rectangle must match, the axis ranges must NOT
    have moved, and the plots must still be there.

    `top` is measured from the TOP of the page, so top = 100 - rect[3].
    """
    op.lt_exec("win -a %s;" % graph_name)
    want = _layer_box_of(rect)
    # Snapshot the axis ranges and the plot count: moving a layer must not change them.
    _ax = lambda: [_safe(lambda p=p: op.lt_float(p), None) for p in
                   ("layer%d.x.from" % (index + 1), "layer%d.x.to" % (index + 1),
                    "layer%d.y.from" % (index + 1), "layer%d.y.to" % (index + 1))]
    axes_before = _ax()
    plots_before = _safe(lambda: len(op.find_graph(graph_name)[index].plot_list()), -1)

    steps = ("layer%d.unit=1;" % (index + 1),
             "layer%d.left=%g;" % (index + 1, want["left"]),
             "layer%d.width=%g;" % (index + 1, want["width"]),
             "layer%d.top=%g;" % (index + 1, want["top"]),
             "layer%d.height=%g;" % (index + 1, want["height"]))
    for stmt in steps:
        _safe(lambda s=stmt: op.lt_exec(s), False)

    got = {k: _safe(lambda k=k: op.lt_float("layer%d.%s" % (index + 1, k)), None)
           for k in ("left", "width", "top", "height")}
    rect_ok = all(got[k] is not None and abs(got[k] - want[k]) < 0.5 for k in want)
    axes_after = _ax()
    axes_moved = any(a is not None and b is not None and abs(a - b) > 1e-6
                     for a, b in zip(axes_before, axes_after))
    plots_after = _safe(lambda: len(op.find_graph(graph_name)[index].plot_list()), -1)
    plots_kept = plots_before < 0 or plots_after >= plots_before
    ok = rect_ok and not axes_moved and plots_kept
    return {"wanted": rect, "readback": got, "ok": bool(ok),
            "rect_ok": bool(rect_ok),
            "axes_before": axes_before, "axes_after": axes_after,
            "axes_moved": bool(axes_moved),
            "plots_before": plots_before, "plots_after": plots_after}


def place_layer(graph, layer=0, position=None):
    """Move an EXISTING layer to a rectangle on the page.

    Needed because add_layer only positions the layer it just created: a stacked figure
    also has to squeeze layer 0 into the other half, otherwise both panels draw over
    each other (measured 2026-12-03 while building the composite screenshot).
    """
    if position is None:
        raise OriginError("bad_arguments", "position 不能为空：给 [left, bottom, right, top]")
    rect = _rect_of(position)

    def run():
        op = origin()
        gr = _graph_of(op, graph)
        if gr is None:
            raise OriginError("graph_not_found", "图页句柄无效：%s" % graph)
        count = _layer_count(gr)
        idx = int(layer)
        if idx < 0 or idx >= count:
            raise OriginError("bad_layer", "图页 %s 只有 %d 层，没有第 %d 层"
                              % (_safe(lambda: gr.name, "?"), count, idx),
                              ["origin_inspect 看层数"])
        res = _set_layer_rect(op, gr.name, idx, rect)
        if not res["ok"]:
            raise OriginError(
                "layer_position_failed",
                "第 %d 层位置没设成：要 [left,bottom,right,top]=%r（→ left/width/top/height "
                "%r），读回 %r%s"
                % (idx, rect, res["wanted"], res["readback"],
                   "；而且坐标轴范围被改动了（%r → %r），这是改错属性的症状"
                   % (res["axes_before"], res["axes_after"]) if res["axes_moved"] else ""),
                ["position 是页面百分比 [left, bottom, right, top]",
                 "层矩形是 left/width/top/height，不是 x.from/x.to（那是坐标轴范围）"])
        return sanitize({"graph": _bind("gr", gr, gr.name), "graph_page": gr.name,
                         "layer": idx, "position": res,
                         "proof_level": "verified"})


    return call(run)


def _rect_of(position):
    """Validate [left, bottom, right, top] as page percentages."""
    if isinstance(position, str) or not isinstance(position, (list, tuple)) \
            or len(position) != 4:
        raise OriginError(
            "bad_arguments",
            "position 要是 [left, bottom, right, top] 四个百分比，收到 %r" % (position,),
            ['例如下半页：[10, 8, 90, 46]；整页：[10, 8, 90, 90]'])
    try:
        rect = [float(v) for v in position]
    except (TypeError, ValueError):
        raise OriginError("bad_arguments", "position 的四个值必须是数字：%r" % (position,))
    if not all(0 <= v <= 100 for v in rect):
        raise OriginError("bad_arguments", "position 是页面百分比，每项都要在 0–100：%r"
                          % (position,))
    if rect[0] >= rect[2] or rect[1] >= rect[3]:
        raise OriginError("bad_arguments",
                          "position 要 left<right 且 bottom<top：%r" % (position,),
                          ['下半页：[10, 8, 90, 46]'])
    return rect


def add_layer(graph, layer_type="right", position=None):
    """Add a layer to an existing graph page (dual-Y, stacked panels).

    The layer's own name is the proof: Origin derives it from the position, so a
    right-Y layer reads back as 'RightY'. Filling it is left to origin_plot with
    layer=<index>, which is the only path measured to draw into a chosen layer.

    `position` = [left, bottom, right, top] in PERCENT of the page puts the new layer
    where the caller wants it. Without it a new layer lands ON TOP of layer 0, which is
    what a "stacked panel" composite must not do — measured 2026-12-03: add_layer(0)
    produced a `BottomXLeftY` layer sharing layer 0's rectangle, so both curves drew on
    top of each other with overlapping axes. The geometry is set through LabTalk
    (`layer.unit=1` = percent, then `layerN.x/y.from/to`), which reads back exactly.
    """
    if isinstance(layer_type, str) and layer_type.strip().isdigit():
        layer_type = int(layer_type.strip())   # "2" from a model is still the code 2
    if isinstance(layer_type, str) and layer_type.lower() in LAYER_TYPES:
        code = LAYER_TYPES[layer_type.lower()]
    elif isinstance(layer_type, int) and layer_type in LAYER_TYPES.values():
        code = layer_type
    else:
        raise OriginError("bad_layer_type", "layer_type 不认识：%r" % (layer_type,),
                          ["可用：%s" % ", ".join(sorted(LAYER_TYPES))])
    rect = _rect_of(position) if position is not None else None

    def run():
        gr = _graph_of(origin(), graph)
        if gr is None:
            raise OriginError("graph_not_found", "图页句柄无效：%s" % graph)
        before = _layer_count(gr)
        lay = _safe(lambda: gr.add_layer(code))
        after = _layer_count(gr)
        if lay is None and after <= before:
            raise OriginError("add_layer_failed", "加层失败（layer_type=%d）" % code,
                              ["layer_type 见 originlab.com/doc/X-Function/ref/layadd",
                               "可用名称：%s" % ", ".join(sorted(LAYER_TYPES))])
        made = _safe(lambda: lay.name, "") or ""
        base = LAYER_NAME_BY_CODE.get(code, "?")
        placed, geo_readback = None, None
        if rect is not None:
            placed = _set_layer_rect(origin(), gr.name, after - 1, rect)
            if not placed["ok"]:
                raise OriginError(
                    "layer_position_failed",
                    "层加上了，但位置没设成：要 [left,bottom,right,top]=%r（→ "
                    "left/width/top/height %r），读回 %r"
                    % (rect, placed["wanted"], placed["readback"]),
                    ["position 是页面百分比 [left, bottom, right, top]",
                     "省略 position 就沿用 Origin 默认位置（会叠在第 0 层上）"])
        # Origin numbers repeats: RightY / RightY1, Inset / Inset1... The old
        # endswith(base) test therefore rejected every second and later repeat and
        # downgraded a layer that really was added to "readback_only" (which reads as
        # "maybe it did not happen"). match a prefix instead, and use the count too.
        named_ok = bool(made) and re.match(r"^%s\d*$" % re.escape(base), made) is not None
        grew = after > before
        proof = "verified" if (named_ok or grew) else "readback_only"
        return sanitize({"graph": _bind("gr", gr, gr.name), "graph_page": gr.name,
                         "layers_before": before, "layers_after": after,
                         "layer_type": code, "layer_type_name": base,
                         "layer_name_from_origin": made,
                         "layer_index": after - 1,
                         "layer_counted_from": "page[i] until it stops existing",
                         **({"position": placed} if placed else {}),
                         "proof_level": proof if placed is None or placed["ok"] else "unverified",
                         "next_actions": ["origin_plot 时给 graph 和 layer=%d 往这层画曲线" % (after - 1)]})

    return call(run)


def _layer_count(gr):
    """How many layers the page really has.

    The cap used to be 16, which is not a limit Origin has (measured: 25 layers work
    fine). Past 16 it simply stopped counting, so `layers_after == layers_before`,
    `layer_index` stuck at 15 and the returned next_action pointed at a layer that had
    been added much earlier. 100 is Origin's own ceiling, far above anything a figure
    needs; the loop still stops at the first index that does not exist.
    """
    n = 0
    while n < 100:
        if _safe(lambda i=n: gr[i]) is None:
            break
        n += 1
    return n


def _image_width(value, default, hi):
    """Validate a rendering width. Both ends matter: 0 or negative is nonsense, and
    a huge number makes Origin render a file too big to hand back."""
    try:
        width = int(value)
    except (TypeError, ValueError):
        width = default
    if width <= 0:
        raise OriginError("bad_arguments", "width 必须是正整数，收到 %r" % (value,))
    if width > hi:
        raise OriginError("bad_arguments", "width 太大：上限 %d，收到 %d" % (hi, width),
                          ["出版图给 1600–3000 就够；预览图给 900"])
    return max(100, width)


def view(graph, width=900):
    """Render the graph to a small PNG and hand the bytes back for visual check."""
    width = _image_width(width, 900, 2400)

    def run():
        import base64
        import tempfile
        op = origin()
        page = _graph_of(op, graph)
        if page is None:
            raise OriginError("graph_not_found", "没有可预览的图页；先 origin_inspect 看页面")
        # Unique name: a fixed path would let two dsh sessions overwrite each
        # other's preview mid-read.
        fd, tmp = tempfile.mkstemp(prefix="origin_bridge_view_", suffix=".png")
        os.close(fd)
        os.remove(tmp)
        # save_fig rejects a type that disagrees with the extension, and its
        # width only applies when a type is given, so try explicit then fall back.
        why = ""
        typed = False
        try:
            page.save_fig(tmp, "png", width=int(width))
            typed = os.path.isfile(tmp)
        except Exception as exc:            # noqa: BLE001
            why = str(exc)[:140]
        if not os.path.isfile(tmp):
            try:
                page.save_fig(tmp)
            except Exception as exc2:        # noqa: BLE001
                why = (why + " / " if why else "") + str(exc2)[:100]
        if not os.path.isfile(tmp):
            raise OriginError("preview_failed", "预览图没生成：%s%s"
                              % (tmp, ("（Origin 报错：" + why + "）") if why else ""),
                              ["改用 origin_export 指定 ASCII 路径"])
        info = _verify_file(tmp)
        if not info["ok"]:
            raise OriginError("preview_suspect", "预览图异常：%s" % info)
        with open(tmp, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode("ascii")
        _safe(lambda: os.remove(tmp))  # previews accumulate in %TEMP% otherwise
        out = {"graph": _safe(lambda: page.name, ""), "mime": "image/png",
               "image_base64": b64, "bytes": info["bytes"],
               "dimensions": info["dimensions"], "width": int(width),
               "width_applied": typed}
        dims = info.get("dimensions")
        if not typed and dims:
            # The typed call did not produce a file and the plain fallback did, so the
            # picture is at the page's own size — saying nothing here handed back a
            # 900-px-wide "preview" that was actually 3216 px, or vice versa.
            out["width_applied"] = False
            out["warnings"] = ["width=%d 没有生效：带尺寸的导出失败了%s，回退到不带尺寸，实际是 %dx%d"
                               % (int(width), ("（" + why + "）") if why else "",
                                  int(dims[0]), int(dims[1]))]
        elif dims and abs(int(dims[0]) - int(width)) > max(2, int(width) * 0.02):
            out["width_applied"] = False
            out["warnings"] = ["width=%d 没有生效：Origin 实际给了 %dx%d"
                               % (int(width), int(dims[0]), int(dims[1]))]
        return out

    return call(run)


def export_all(directory, fmt="png", width=1600):
    """Export every graph page in the project into `directory`.

    One call instead of N: a lab session with five figures should not need five
    origin_export round-trips. Each file is named after its page (Origin page
    names are unique inside a project) and verified individually — a page whose
    export silently failed lands in `failed`, it does not fail the batch.
    """
    width = _image_width(width, 1600, 12000)
    fmt = str(fmt).lstrip(".").lower()
    fmt = {"tiff": "tif", "jpeg": "jpg"}.get(fmt, fmt)
    if fmt not in ("png", "tif", "jpg", "svg", "pdf", "emf"):
        raise OriginError("bad_format", "fmt 只支持 png/tif/jpg/svg/pdf/emf，收到 %s" % fmt)
    if not str(directory or "").strip():
        raise OriginError("bad_path", "all_graphs 导出需要 path 给一个目标目录",
                          ["例如 path: r\"D:\\out\"，每个图页导成 <页名>.<fmt>"])

    def prepare_dir():
        folder = os.path.abspath(os.path.expanduser(str(directory).strip()))
        parts = [p for p in folder.replace("/", "\\").split("\\") if p not in ("", ".")]
        if not parts or any(p.rstrip(" .") == "" for p in parts[1:]):
            raise OriginError("bad_path", "目录路径不对：%r" % directory)
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            raise OriginError("bad_path", "目录建不出来：%s（%s）" % (folder, exc.strerror or exc),
                              ["换一个可写的目录"])
        if not os.path.isdir(folder):
            raise OriginError("bad_path", "路径不是目录：%s" % folder)
        return folder

    def run():
        op = origin()
        folder = prepare_dir()
        # pages() is a generator (measured: a second iteration yields nothing),
        # so land it immediately; only graph pages export.
        pages = list(_safe(lambda: op.pages("g"), []) or [])
        pages = [p for p in pages if type(p).__name__ == "GPage"]
        if not pages:
            raise OriginError("no_graphs", "工程里没有图页可导出",
                              ["先 origin_plot 或 origin_open 一个有图的工程",
                               "origin_inspect 看当前有哪些页面"])
        exported, failed = [], []
        for page in pages:
            name = _safe(lambda p=page: p.name, "")
            target = os.path.join(folder, "%s.%s" % (name or "Graph", fmt))
            try:
                _prepare_write(target)
                stamp = _stamp(target)
                t0 = time.time_ns()
                # Do not swallow the exception: `_safe` turned "the export filter
                # refused" into "Origin said it exported but the file is missing",
                # which sends the caller to inspect a page that is fine.
                try:
                    page.save_fig(target, fmt, width=int(width))
                except Exception as exc:            # noqa: BLE001
                    raise OriginError("export_failed",
                                      "Origin 导出第 %s 页时报错：%s"
                                      % (name or "?", str(exc)[:140]),
                                      ["origin_view 看一眼这页是否完好",
                                       "换一个 fmt 或更小的 width 再试"])
                if not os.path.isfile(target):
                    try:
                        page.save_fig(target)
                    except Exception as exc:        # noqa: BLE001
                        raise OriginError("export_failed",
                                          "Origin 导出第 %s 页时报错（不带类型）：%s"
                                          % (name or "?", str(exc)[:140]))
                written, note = _written_or_mangled(target, since=stamp, not_before=t0)
                if not written:
                    if os.path.isfile(target) and _stamp(target) == stamp:
                        raise OriginError("export_unverified",
                                          "Origin 报成功但文件没有任何变化（疑似旧图）：%s" % target)
                    raise OriginError("export_failed", "Origin 说导出了但文件不存在：%s" % target)
                info = _verify_file(written, must_be_image=fmt in IMAGE_MAGIC)
                if not info["ok"]:
                    raise OriginError("export_suspect", "导出文件异常：%s" % info)
                item = {"graph": name, "file": written, "bytes": info["bytes"]}
                if info.get("dimensions"):
                    item["dimensions"] = info["dimensions"]
                if note:
                    item["warnings"] = [note]
                exported.append(item)
            except OriginError as exc:
                failed.append({"graph": name, "code": exc.code,
                               "message": str(exc)[:120]})
        result = {"directory": folder, "fmt": fmt, "width": int(width),
                  "exported": exported, "failed": failed,
                  "proof_level": "verified" if exported and not failed else
                                 ("partial" if exported else "unverified"),
                  "note": "每个文件都验过存在、体积与文件头；单页失败不影响其余页面"}
        if failed:
            result["next_actions"] = ["origin_inspect 看失败的页面是否完好",
                                      "对失败的单页改用 origin_export 重试"]
        grown = _growth_warning()
        if grown:
            result.setdefault("warnings", []).append(grown)
        return sanitize(result)

    return call(run)


# Substring matching let 37 of 45 dangerous statements through (measured 2026-10-20):
# `win -cd` destroyed a page, `doc -n` replaced the project, `run -p`/`run.file` run
# external code, and `doc -o` bypassed the handle reset that origin_open performs.
# These are anchored per statement (split on ';', newline and '{') with word
# boundaries, so option spelling and whitespace no longer decide the outcome.
LABTALK_DENY = ("saveas", "openb", "fopen", "exitloop")
# LabTalk option letters are written flush against the command word at least as often
# as with a space: measured 2026-12-02, `win-c Graph1` and `win-cdGraph1` destroyed the
# graph page while `win -c` was refused — the rule demanded whitespace, so the whole
# class slipped through. Every rule below therefore allows zero-or-more whitespace.
LABTALK_DENY_STATEMENTS = (
    # Only `doc -a` (activate) is harmless; every other switch can save, replace,
    # open or close the project. Inverting the match keeps unknown switches blocked.
    (r"doc\s*-(?![aA](?:\s|;|$))", "doc 开关（-s 存、-n 新建、-o 打开都会丢当前工程；只放 -a）"),
    (r"win\s*-c", "关闭/销毁页面（-c、-cd）"),
    (r"(?:del|delete)(?:\s|;|$|-)", "删除数据集"),
    (r"layer\s*-d", "删除图层"),
    (r"page\s*-d", "删除页面"),
    (r"(?:quit|exit)(?:\s|;|$|\()", "退出 Origin"),
    (r"run(?:\.|\s*-)", "执行外部脚本或程序"),
    (r"(?:system|shell)(?:\s|;|$|\()", "调用系统命令"),
    (r"(?:rmdir|mkdir)(?:\s|;|$)", "创建/删除目录"),
    (r"type\s*-", "type 开关（-a 会用外部程序打开文件）"),
    (r"close(?:\s|;|$|\()", "关闭窗口"),
    (r"new\s*-(?:book|sheet|graph|layout|matrix|notes)\b", "新建页面（会替换当前工程内容）"),
)


def labtalk_denied(script):
    """Return the reasons a LabTalk script is refused (empty list = allowed).

    Exposed as a function so the test suite exercises the same matcher the tool uses
    instead of a copy that silently drifts.
    """
    low = re.sub(r"\s+", " ", str(script).lower())
    blocked = [p for p in LABTALK_DENY if p in low]
    statements = [st.strip() for st in re.split('[;\\n{}]', low) if st.strip()]
    for rule, why in LABTALK_DENY_STATEMENTS:
        if any(re.search(r"(?:^|[\s,(=])" + rule, st) for st in statements):
            blocked.append(why)
    return blocked


def labtalk(script, readback=(), numeric=()):
    """Escape hatch: run raw LabTalk, then read the variables you name.

    Destructive statements are refused because a mis-targeted command is the #1
    way these bridges corrupt a session, and because a bare script with no
    readback proves nothing.
    """
    if not str(script).strip():
        raise OriginError("bad_arguments", "script 不能为空")
    # Advisory guardrail, not a sandbox: it stops the model from wiping the
    # session by accident, not from trying hard. Whitespace is collapsed so
    # 'doc  -s' does not slip past the literal match.
    blocked = labtalk_denied(script)
    if blocked:
        raise OriginError("labtalk_denied", "这些命令不允许通过 origin_labtalk 执行：%s" % blocked,
                          ["关工程/退 Origin 请用 origin_exit 或 origin_save_project",
                           "句柄/页面管理用 origin_close_pages、保存用 origin_save_project"])

    def run():
        op = origin()
        pages_before = len(list(_safe(lambda: op.pages(), []) or []))
        ret = op.lt_exec(str(script))
        strs = {}
        for name in readback or ():
            strs[str(name)] = _safe(lambda n=name: op.get_lt_str(n), None)
        nums = {}
        for name in numeric or ():
            def read(n=name):
                # lt_float returns nan for integer-typed LabTalk variables
                # (layer.showlegend, Legend.Show), which would make a successful
                # change look unverifiable.
                value = op.lt_float(n)
                if isinstance(value, float) and math.isnan(value):
                    return op.lt_int(n)
                return value
            nums[str(name)] = _safe(read, None)
        pages_after = len(list(_safe(lambda: op.pages(), []) or []))
        warns = []
        # A readback of 0/"" is what LabTalk answers for a name that does not exist,
        # and the old code called that "verified" (measured 2026-12-02: numeric=["no_
        # such_variable"] answered {name: 0}, proof_level verified). A proof that could
        # be a constant is not a proof.
        empty_reads = [n for n, v in list(nums.items()) + list(strs.items())
                       if v in (0, 0.0, "", None, False)]
        if empty_reads and (nums or strs):
            warns.append("这些读回值是空的/0，LabTalk 对不存在的变量也返回 0，"
                         "所以不能当作证据：%s" % ", ".join(empty_reads))
        if pages_after < pages_before:
            # The guard is a denylist, so a command it does not know can still destroy
            # a page. Saying nothing turned that into a silent loss.
            warns.append("页面数从 %d 变成 %d：这条脚本删掉了页面"
                         % (pages_before, pages_after))
        proof = "unverified"
        if ret:
            proof = "verified" if ((strs or nums) and not empty_reads) else "readback_only"
        out = {"script": str(script), "returned": bool(ret),
               "readback": strs, "numeric": nums,
               "pages_before": pages_before, "pages_after": pages_after,
               "proof_level": proof}
        if warns:
            out["warnings"] = warns
        if not ret:
            out["next_actions"] = [
                "LabTalk 返回 False：多半是命令本身报错或作用在不活动的窗口",
                "先 win -a <页面短名>; 激活目标页再执行"]
        return sanitize(out)

    return call(run)


FIT_STATS = ("chisqr", "cod", "cor", "r", "adjr", "dof", "niter", "pts", "ssr", "rmse",
             "fitstatus", "func", "nfuncparams", "nderivparams", "confc", "confp")
FIT_PREFIXES = ("f", "s", "e", "u", "l", "ub", "lb", "ubon", "lbon", "ubx", "lbx", "d", "n")


def _trim_linear(res):
    p = res.get("Parameters") or {}
    st = (res.get("RegStats") or {}).get("C1") or {}

    def pv(name):
        d = p.get(name) or {}
        return {"value": d.get("Value"), "error": d.get("Error")}

    return {"equation": (res.get("Notes") or {}).get("Equation"),
            "slope": pv("Slope"), "intercept": pv("Intercept"),
            "r_squared": st.get("RSqCOD") or st.get("Rvalue"),
            "adj_r_squared": st.get("AdjRSq"), "n": st.get("N"),
            "dof": st.get("DOF"), "rmse": st.get("RMSESD")}


_NL_CONTROL_KEYS = {"nsets", "replica", "constr", "constraints", "maxiter",
                    "tolerance", "fitstatus", "niter"}


def _trim_nlfitsing(res):
    """Nonlinear result -> {parameters: {name: {value,error,fixed,bounds}}, stats}.

    The old version kept every top-level key that was not a stat and did not contain an
    underscore, which threw away the parameter ERRORS (`e_<p>`), the fixed flags
    (`f_<p>`) and the derived parameters (`edp_*`) while keeping internal control keys
    (nsets/maxiter/tolerance) — the opposite of what a caller needs (measured
    2026-11-27). Now a parameter is recognised by its name key `n_<p>` == p, and its
    error/fixed/bounds are attached to it.
    """
    stats = {k: res[k] for k in FIT_STATS if k in res}
    params = {}
    for key, name in res.items():
        if not key.startswith("n_") or not isinstance(name, str) or not name:
            continue
        entry = {"value": res.get(name), "error": res.get("e_" + name)}
        try:
            fixed_flag = float(res.get("f_" + name))
            if fixed_flag:
                entry["fixed"] = True
        except (TypeError, ValueError):
            pass
        for tag, keys in (("lower", ("lb_" + name, "lbon_" + name)),
                          ("upper", ("ub_" + name, "ubon_" + name))):
            bound, on = res.get(keys[0]), res.get(keys[1])
            try:
                if on and float(on):
                    entry[tag] = bound
            except (TypeError, ValueError):
                pass
        params[name] = entry
    derived = {k[4:]: v for k, v in res.items() if k.startswith("edp_")}
    out = {"parameters": params, "stats": stats}
    if derived:
        out["derived"] = derived
    return out


def fit(worksheet, x=1, y=2, kind="linear", func="", fixed=None, starts=None,
        bounds=None, make_report=False, full=False):
    """Fit a curve. fixed/starts/bounds are {param_name: value} for NLFit.

    bounds value is [lo, hi] (either end may be null to leave it open).
    """
    ws = _resolve("ws", worksheet)
    if ws is None:
        raise OriginError("worksheet_not_found", "工作表句柄无效：%s" % worksheet)
    kind = str(kind or "").lower()
    switched = False
    if func and kind in ("", "linear"):
        # Naming a fitting function means a nonlinear fit: running the linear one
        # anyway returned slope/intercept for a caller who asked for Gauss.
        kind, switched = "nlfitsing", True
    if not kind:
        kind = "linear"
    if kind in FIT_PRESETS:
        func, kind = FIT_PRESETS[kind], "nlfitsing"
    if kind not in ("linear", "nlfitsing", "nlfit"):
        raise OriginError("bad_kind", "kind 只能是 linear、nlfitsing，或内置预设 %s"
                          % sorted(FIT_PRESETS))
    if kind == "nlfitsing" and str(func).lower() in FIT_PRESETS:
        func = FIT_PRESETS[str(func).lower()]
    for name, pair in (bounds or {}).items():
        # A wrong-typed pair used to be dropped silently: the fit ran with no
        # bounds and only a lo/hi:null note hinted at it.
        if not isinstance(pair, (list, tuple)) or not pair:
            raise OriginError("bad_arguments",
                              "bounds 的值要是 [下界, 上界]，参数 %s 收到 %r" % (name, pair),
                              ['如 {"y0": [0, null]}，null 表示不设该侧'])

    if kind == "linear" and starts:
        # LinearFit has no initial-guess API, so `starts` used to be quietly turned
        # into a PIN: measured, starts={"Slope": 5.0} made the slope come back exactly
        # 5.0 (and r_squared null) — the caller asked for a starting point and got the
        # answer fixed instead. Refused up front, before any COM round trip.
        raise OriginError(
            "linear_ignored_starts",
            "linear 拟合没有初值可设：starts 会被当成「把参数钉死」，所以不接受",
            ["要固定截距/斜率就用 fixed={\"Intercept\": 0} 或 {\"Slope\": 1}",
             "要设初值请用非线性拟合：kind=nlfitsing func=… starts={…}"])

    def run():
        op = origin()
        xi, yi = _col_index(ws, x), _col_index(ws, y)

        def numbers(idx):
            vals = _safe(lambda i=idx: list(ws.to_list(i)), []) or []
            return [v for v in vals
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v]

        nx, ny = numbers(xi), numbers(yi)
        if len(nx) < 2 or len(ny) < 2:
            # Text columns, empty columns and single-point columns used to come back as
            # a "successful" fit full of nulls with no warning (measured 2026-11-27).
            raise OriginError(
                "fit_no_data",
                "这两列的有效数值不够拟合：x 有 %d 个、y 有 %d 个（各至少要 2 个）"
                % (len(nx), len(ny)),
                ["用 origin_read_sheet 看列里到底是什么值",
                 "文本/编码列要先 origin_formula 编码成数字"])
        pmin = min(len(nx), len(ny))
        if pmin < 3:
            underdetermined = True
        else:
            underdetermined = False

        if kind == "linear":
            lf = op.LinearFit()
            lf.set_data(ws, xi, yi)
            notes = []
            fixed_req = {}
            for name, val in (fixed or {}).items():
                key = str(name).strip().lower()
                if key not in ("slope", "intercept"):
                    notes.append({"param": str(name), "action": "fix", "ok": False,
                                  "why": "linear 只认 Slope / Intercept"})
                    continue
                fixed_req[key] = _safe(lambda v=val: float(v), None)
                setter = lf.fix_slope if key == "slope" else lf.fix_intercept
                notes.append({"param": key.capitalize(), "action": "fix",
                              "value": fixed_req[key],
                              "ok": _safe(lambda s=setter, v=val: s(float(v)), "err") != "err"})
            res = lf.result()
            pages = _safe(lambda: lf.report(), None) if make_report else None
            body = res if full else _trim_linear(res)
            # Verify the pins against the returned coefficients: fix_slope returning
            # None is not proof that the number landed.
            fitted = body if isinstance(body, dict) and "slope" in body else {}
            for key, want in fixed_req.items():
                got = (fitted.get(key) or {}).get("value") if isinstance(
                    fitted.get(key), dict) else fitted.get(key)
                if want is not None and got is not None:
                    for entry in notes:
                        if entry.get("action") == "fix" and entry.get("param", "").lower() == key:
                            entry["readback"] = got
                            entry["ok"] = bool(entry["ok"]) and _close(got, want)
                            if not entry["ok"]:
                                entry["why"] = "固定值没落到结果里（读回 %r，要 %r）" % (got, want)
            out = {"kind": "linear", "constraints": notes, "trimmed": not full,
                   **({"result": body} if full else {"fit": body})}
            if pages:
                out["report_pages"] = pages
            if underdetermined:
                out["warnings"] = ["只有 %d 个有效点：linear 能算出数来，但拟合结果几乎没有意义"
                                   % pmin]
                out["proof_level"] = "unverified"
            else:
                out["proof_level"] = "verified"
            return sanitize(out)
        if not func:
            raise OriginError("bad_arguments", "非线性拟合必须给 func",
                              ["预设名：%s" % ", ".join(sorted(FIT_PRESETS)),
                               "或直接给 Origin 的函数名（区分大小写，如 Gauss 而不是 gauss1）"])
        try:
            nl = op.NLFit(func)
        except Exception as exc:
            raise OriginError("fit_function_unavailable",
                              "函数 %r 不是 Origin 里已定义的拟合函数：%s" % (func, exc),
                              ["func 只能是 Origin 内置函数名，自定义表达式（如 a*exp(-b*x)+c）不支持",
                               "本机实测可用的预设：%s" % ", ".join(sorted(set(FIT_PRESETS))),
                               "NLFit 需要 OriginPro 授权"])
        nl.set_data(ws, xi, yi)
        notes = []
        wanted = {"start": {}, "fix": {}, "bounds": {}}
        for name, val in (starts or {}).items():
            wanted["start"][str(name)] = _safe(lambda v=val: float(v), val)
            _safe(lambda n=name, v=val: nl.set_param(n, float(v)))
        for name, val in (fixed or {}).items():
            wanted["fix"][str(name)] = _safe(lambda v=val: float(v), val)
            _safe(lambda n=name, v=val: nl.fix_param(n, float(v)))
        for name, pair in (bounds or {}).items():
            lo, hi = (list(pair) + [None, None])[:2]
            wanted["bounds"][str(name)] = (lo, hi)
            if lo is not None:
                # ctrl is REQUIRED: originpro's _set_bound only switches the bound on
                # when ctrl matches ">="/">" — passing None left lbon_<p> at 0, so the
                # bound silently did nothing (measured 2026-11-27).
                _safe(lambda n=name, v=lo: nl.set_lbound(n, ">=", float(v)))
                if float(lo) == 0.0:
                    # _set_bound skips a falsy val, so 0 has to be written directly.
                    _safe(lambda n=name: nl._set("lb_%s" % n, 0.0))
            if hi is not None:
                _safe(lambda n=name, v=hi: nl.set_ubound(n, "<=", float(v)))
                if float(hi) == 0.0:
                    _safe(lambda n=name: nl._set("ub_%s" % n, 0.0))
        nl.fit()
        # report() must run BEFORE result(): measured, after result() it raises
        # "You must call report() before calling result()" and the report is never
        # produced — the old code called it after and swallowed the exception.
        pages = _safe(lambda: nl.report(), None) if make_report else None
        res = nl.result()
        _safe(nl.__del__)
        known = {str(res.get(k)) for k in res if k.startswith("n_")}
        # Every constraint is now verified against the result this fit actually
        # produced: a name Origin ignored shows up as missing from n_*, a pin as a
        # falsy f_<p>, a bound as a disabled lbon_/ubon_ flag.
        for name, val in wanted["start"].items():
            notes.append({"param": name, "action": "start", "value": val,
                          "ok": name in known,
                          **({} if name in known else
                             {"why": "Origin 不认识这个参数名：设了也等于没设"})})
        for name, val in wanted["fix"].items():
            flag = _safe(lambda n=name: res.get("f_%s" % n), None)
            got = _safe(lambda n=name: res.get(n), None)
            # Both the flag and the value: Origin can pin a parameter to within its own
            # optimiser tolerance (fixed y0=0 came back as 2.2e-16), so compare with a
            # relative tolerance instead of demanding bit equality.
            ok = (name in known and bool(_safe(lambda f=flag: float(f), 0))
                  and got is not None
                  and (val is None or _close(got, val)))
            notes.append({"param": name, "action": "fix", "value": val, "readback": got,
                          "ok": ok,
                          **({} if ok else
                             {"why": "没有固定成功（f_%s=%r，读回 %r，参数%s）"
                                     % (name, flag, got,
                                        "不存在" if name not in known else "存在")})})
        for name, (lo, hi) in wanted["bounds"].items():
            lon = _safe(lambda n=name: res.get("lbon_%s" % n), None)
            ubn = _safe(lambda n=name: res.get("ubon_%s" % n), None)
            lbv = _safe(lambda n=name: res.get("lb_%s" % n), None)
            ubv = _safe(lambda n=name: res.get("ub_%s" % n), None)
            ok = name in known
            if lo is not None:
                ok = ok and bool(_safe(lambda v=lon: float(v), 0)) and _close(lbv, lo)
            if hi is not None:
                ok = ok and bool(_safe(lambda v=ubn: float(v), 0)) and _close(ubv, hi)
            notes.append({"param": name, "action": "bounds", "lo": lo, "hi": hi,
                          "readback": {"lower": lbv, "lower_on": lon,
                                       "upper": ubv, "upper_on": ubn},
                          "ok": ok,
                          **({} if ok else {"why": "边界没有生效（lbon/ubon 为 0 或值不符）"})})
        status = res.get("fitstatus") if isinstance(res, dict) else None
        niter = res.get("niter") if isinstance(res, dict) else None
        maxiter = res.get("maxiter") if isinstance(res, dict) else None
        warns = []
        converged = True
        if isinstance(status, (int, float)) and status < 0:
            converged = False
            warns.append("拟合没有收敛（Origin fitstatus=%s）：参数只是迭代过程中的值，不能当结果用"
                         % status)
        if niter is not None and maxiter is not None:
            try:
                if float(niter) >= float(maxiter):
                    converged = False
                    warns.append("迭代次数撞到了上限（%s/%s）：换初值、固定一个参数或换函数再试"
                                 % (niter, maxiter))
            except (TypeError, ValueError):
                pass
        r2 = res.get("cod") if isinstance(res, dict) else None
        body = res if full else _trim_nlfitsing(res)
        out = {"kind": "nlfitsing", "func": func, "r_squared": r2,
               "fit_status": status, "niter": niter, "maxiter": maxiter,
               "converged": converged,
               "constraints": notes, "trimmed": not full,
               "proof_level": "verified" if converged else "unverified",
               **({"note": "你给了 func，所以按非线性拟合执行（kind 省略时默认 linear）"}
                  if switched else {}),
               **({"result": body} if full else {"fit": body})}
        if pages:
            out["report_pages"] = pages
        if warns:
            out["warnings"] = warns
            out["next_actions"] = ["origin_view 看一眼拟合曲线形状再判断",
                                   "换初值 starts=、固定一个参数 fixed=，或换更合适的函数"]
        if underdetermined:
            out.setdefault("warnings", []).append(
                "只有 %d 个有效点拟合 %s：参数个数可能不少于数据点，结果几乎必然不可信" % (pmin, func))
            out["proof_level"] = "unverified"
        return sanitize(out)

    return call(run, timeout=300)


def export(graph, path="", fmt="png", width=1600):
    width = _image_width(width, 1600, 12000)
    fmt = str(fmt).lstrip(".").lower()
    # Origin's export filter only recognises the short names: asking for a.tiff
    # leaves no file behind, which reads as a failed export.
    fmt = {"tiff": "tif", "jpeg": "jpg"}.get(fmt, fmt)
    if fmt not in ("png", "tif", "jpg", "svg", "pdf", "emf"):
        raise OriginError("bad_format", "fmt 只支持 png/tif/jpg/svg/pdf/emf，收到 %s" % fmt)

    def run():
        op = origin()
        page = _graph_of(op, graph)
        if page is None:
            raise OriginError("graph_not_found", "找不到图页：%s（项目里可能还没有图）" % (graph or ""))
        name = _safe(lambda: page.name, "Graph1")
        # No path is not an invitation to write into the process CWD: under dsh that
        # is the plugin's node_modules folder. Origin's User Files wins — and when
        # even that cannot be read, say so instead of falling back to the CWD.
        # Measured: with op.path('u') raising, export(path="") wrote a real PNG into
        # the process CWD and reported it as a successful delivery, with no warning —
        # the exact pollution the comment above promises never to do.
        folder = _safe(lambda: op.path("u"), "") or ""
        if not str(path or "").strip() and not folder:
            raise OriginError(
                "user_files_unknown",
                "读不到 Origin 的 User Files 目录，又没给 path：不猜就会写进进程工作目录（dsh 下是插件安装目录）",
                ["给一个绝对路径，例如 path=\"D:\\\\out\\\\图.png\"",
                 "或先 origin_status 看 paths.user 是否有值"])
        raw_path = str(path or "").strip()
        target_path = _norm_target(raw_path or os.path.join(folder, "%s.%s" % (name, fmt)), fmt)
        _prepare_write(target_path)
        # Stamp first: everything below must be able to prove that THIS call wrote
        # something, not that a file by that name already existed.
        stamp = _stamp(target_path)
        t0 = time.time_ns()
        # width only applies when a type is passed as well; the old call passed
        # neither, so `width` never did anything (measured: 400 and 12000 both came
        # back as the page size, 3216 px). Fall back to the plain call if the typed
        # one does not produce a file.
        # The exception is NOT swallowed: "the filter refused" and "the file is
        # missing" are different diagnoses, and the old `_safe` collapsed them.
        try:
            page.save_fig(target_path, fmt, width=int(width))
        except Exception as exc:            # noqa: BLE001
            raise OriginError("export_failed", "Origin 导出时报错：%s" % str(exc)[:140],
                              ["origin_view 看一眼这页是否完好", "换一个文件名/格式再试"])
        if not os.path.isfile(target_path):
            try:
                page.save_fig(target_path)
            except Exception as exc:        # noqa: BLE001
                raise OriginError("export_failed", "Origin 导出时报错（不带类型）：%s"
                                  % str(exc)[:140])
        written, note = _written_or_mangled(target_path, since=stamp, not_before=t0)
        if not written:
            if os.path.isfile(target_path) and _stamp(target_path) == stamp:
                raise OriginError(
                    "export_unverified",
                    "Origin 报成功，但目标文件没有任何变化，这很可能是上一次留下的旧图：%s" % target_path,
                    ["换一个文件名再导出（例如在名字里加时间戳）",
                     "文件可能被图片查看器/Origin 占用而无法覆盖：先关掉它",
                     "先 origin_inspect 确认图页非空、origin_view 看一眼图"])
            raise OriginError("export_failed", "Origin 说导出了但文件不存在：%s" % target_path,
                              ["路径必须可写；UNC/未映射盘先排除",
                               "先 origin_inspect 确认图页非空"])
        info = _verify_file(written)
        if not info["ok"]:
            raise OriginError("export_suspect", "导出文件过小或文件头不对：%s" % info,
                              ["图页可能是空的：origin_inspect 看 plots 数"])
        if note:
            info["warnings"] = [note]
        dims = info.get("dimensions")
        if dims and fmt == "png" and abs(int(dims[0]) - int(width)) > max(2, int(width) * 0.02):
            # Tell the caller instead of pretending the request was honoured.
            info["warnings"] = (info.get("warnings") or []) + [
                "width=%d 没有生效：实际导出 %dx%d（Origin 对该图/滤镜接受了别的尺寸）" % (width, dims[0], dims[1])]
        rel = _rel_note(path)
        if rel:
            info["warnings"] = (info.get("warnings") or []) + [rel]
        return sanitize(dict(info, channel="originpro.save_fig", graph=name))

    return call(run)


def _save_project(path=""):
    """Runs ON the COM thread. Call via save_project(); never from another run()."""
    def run():
        global _project_file
        op = origin()
        if str(path).strip():
            target = _norm_target(path)
        elif _project_file:
            target = _project_file
        else:
            # Never default to the process CWD: under dsh that is the plugin's
            # node_modules folder, so an unnamed save would litter the install.
            folder = _safe(lambda: op.path("u"), "") or ""
            if not folder:
                raise OriginError(
                    "user_files_unknown",
                    "读不到 Origin 的 User Files 目录，又没给 path：不猜就会写进进程工作目录"
                    "（dsh 下是插件安装目录）",
                    ["给一个绝对路径，例如 path=\"D:\\\\out\\\\工程.opju\"",
                     "或先 origin_status 看 paths.user 是否有值"])
            target = os.path.join(folder, time.strftime("origin_bridge_%Y%m%d_%H%M%S.opju"))
        low = target.lower()
        if low.endswith(".opj"):
            # Origin 2024 cannot write the old container: measured, op.save("x.opj")
            # returns False and leaves no file, and the old message blamed directory
            # permissions — a dead end for the caller.
            raise OriginError(
                "legacy_format",
                "Origin 2024 写不出老格式 .opj（实测 op.save 直接返回 False，不落盘）：%s" % target,
                ["把路径改成 .opju（Origin 2021+ 的工程格式）",
                 "老的 .opj 仍然可以 origin_open 打开，只是不能存回去"])
        if not low.endswith(".opju"):
            target += ".opju"
        _prepare_write(target)

        # op.save(file) is Origin's Save-As: once the project is bound to that
        # file, saving the same name again returns False without meaning failure.
        # Note originpro's path('p') is the project *folder*, so the bound file
        # has to be tracked here rather than asked from Origin.
        same_file = bool(_project_file) and os.path.normcase(_project_file) == os.path.normcase(target)
        # Evidence that this call wrote something: op.save() returning True is a
        # claim, the file's (mtime, size) moving is proof. Measured with a stubbed
        # op.save returning True and writing nothing: save_project answered
        # {"saved": true, "bytes": 1100} about the previous run's file.
        stamp = _stamp(target)
        t0 = time.time_ns()
        ok = bool(op.save()) if same_file else bool(op.save(target))

        written, _note = _written_or_mangled(target, since=stamp, not_before=t0)
        fresh = written is not None
        if written:
            target = written
        # A project already bound to this path legitimately writes nothing when it
        # has no pending edits — that is Origin's own Save-as-noop, not a failure.
        unchanged = bool(same_file and not fresh and os.path.isfile(target))
        if not fresh and not unchanged:
            if os.path.isfile(target) and _stamp(target) == stamp:
                raise OriginError("save_unverified",
                                  "Origin 报 ok=%s，但工程文件没有任何变化：%s" % (ok, target),
                                  ["文件可能正被 Origin 或另一个程序占用：先关掉再存",
                                   "换一个不冲突的文件名，或省略 path 用自动时间戳命名",
                                   "若只是想确认磁盘上的状态，用 origin_inspect 而不是重存"])
            raise OriginError("save_failed", "保存工程失败：%s (ok=%s)" % (target, ok),
                              ["确认目录可写；中文、空格、超长路径实测都能存，UNC/未映射盘不行",
                               "换一个不冲突的文件名，或省略 path 用自动时间戳命名"])
        doubt = bool(same_file and ok and not fresh)
        info = _verify_file(target, must_be_image=False, min_bytes=256)
        if not info["ok"]:
            raise OriginError("save_suspect", "工程文件异常：%s" % info,
                              ["项目里得先有工作表或图页再保存"])
        pages_now = len(list(_safe(lambda: op.pages(), []) or []))
        _project_file = target
        out = dict(info, editable=True, saved=bool(ok), pages=pages_now,
                   # The file moved AND its container signature checks out: that is a
                   # proof, not a claim. `doubt` below downgrades it.
                   proof_level="verified",
                   note="可在 Origin 里继续编辑的 .opju，不是图片快照")
        if not pages_now:
            # An empty project really is a few hundred bytes: calling that
            # "文件过小" was a false alarm on origin_exit(save_to=...).
            out["warnings"] = ["工程里一个页面都没有，存下来的 .opju 打开是空的"]
        if same_file and not ok:
            out["unchanged"] = True
            out["note"] = "项目已绑定在该文件上且无待写变更，文件保持原样"
        if doubt:
            # op.save() said yes but the bytes on disk did not move. On a bound
            # project that can be Origin refusing an overwrite silently, so say so
            # instead of letting "saved: true" stand on its own.
            out.setdefault("warnings", []).append(
                "Origin 报存成功，但 %s 的修改时间与大小都没有变化：可能本来就没有待写变更，"
                "也可能被其他程序占用而实际未写入" % os.path.basename(target))
            out["proof_level"] = "unverified"
        rel = _rel_note(path)
        if rel:
            # export() already warned about relative paths; save_project silently
            # wrote into the process CWD (under dsh: the plugin install folder) —
            # the exact pollution the export path was fixed for.
            out.setdefault("warnings", []).append(rel)
        return sanitize(out)

    return run()


def save_project(path=""):
    return call(_save_project, path)


def open_project(path):
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        raise OriginError("file_not_found", "工程文件不存在：%s" % path)

    def run():
        global _project_file
        op = origin()
        # Opening a project replaces every page, so every handle handed out earlier is
        # dead — and a *refused* open can still have closed the current project. Both
        # ways the table has to go: leaving it behind makes later calls act on dead
        # pages, where originpro's wrapper "succeeds" and Origin quietly writes nothing
        # (that is how three exports failed in the 1124-case run).
        try:
            ok = bool(op.open(path))
        finally:
            _handles.clear()
            _names.clear()
        if not ok:
            _project_file = ""
            raise OriginError("open_failed", "Origin 拒绝打开这个工程：%s" % path,
                              ["确认文件是 .opju/.opj 且没被另一个 Origin 实例锁住",
                               "Origin 版本低于该工程保存版本时也打不开",
                               "打开失败后旧句柄已作废，请重新 origin_inspect 看当前页面"])
        _project_file = path
        _reset_growth()
        return sanitize({"opened": path, "open_pages": [p.name for p in op.pages()],
                         "handles_reset": True,
                         "note": "之前拿到的 ws-/gr- 句柄全部作废（工程换了页面），请用这里的页面名或重新导入"})

    return call(run)


def _book_summary(book):
    """One line per worksheet inside a book: what a caller needs before using it.

    `origin_inspect` used to answer only page names, so deciding whether a book was
    worth plotting meant a second round trip per sheet (`origin_read_sheet`). Reading a
    few values per column here is cheap (measured: 106 ms for 65 handles) and it answers
    the question the model actually has — "is this column numbers or text, and is it
    filled?".
    """
    sheets = []
    for sheet in list(_safe(lambda: list(book), []) or [])[:20]:
        ncol = int(_safe(lambda s=sheet: s.cols, 0) or 0)
        cols = []
        for i in range(min(ncol, 40)):
            vals = _safe(lambda i=i, s=sheet: list(s.to_list(i)), []) or []
            filled = sum(1 for v in vals if v is not None and v == v and v != "")
            cols.append({"index": i + 1,
                         "name": _safe(lambda i=i, s=sheet: s.get_label(i, "L"), ""),
                         "units": _safe(lambda i=i, s=sheet: s.get_label(i, "U"), ""),
                         "kind": _column_kind(vals),
                         "filled": filled})
        sheets.append({"name": _safe(lambda s=sheet: s.name, ""),
                       "rows": int(_safe(lambda s=sheet: s.rows, 0) or 0),
                       "cols": ncol, "columns": cols})
    return sheets


def inspect(graph=""):
    def run():
        op = origin()
        pages = [{"name": p.name, "kind": type(p).__name__,
                  "lname": _safe(lambda p=p: p.lname, "")} for p in op.pages()]
        out = {"pages": pages, "handles": sorted(_handles)}
        # Sheet/column summaries for the data pages: without them "which book has my
        # numbers" cost one origin_read_sheet per book.
        books = []
        for p in op.pages("w"):
            if type(p).__name__ != "WBook":
                continue
            books.append({"book": _safe(lambda p=p: p.name, ""),
                          "sheets": _book_summary(p)})
        if books:
            out["books"] = books
        page = _graph_of(op, graph)
        if page is None and str(graph or "").strip():
            # A handle that no longer exists must not degrade into "here are the
            # other pages", which reads as a successful inspection of nothing.
            raise OriginError("graph_not_found", "图页句柄无效或已关闭：%s" % graph,
                              ["origin_inspect 不带 graph 先看页面清单", "或重新 origin_plot 拿句柄"])
        if page is not None:
            layers = []
            unset_titles = []
            i = 0
            while i < 100:
                lay = _safe(lambda i=i: page[i])
                if lay is None:
                    break
                xt = _safe(lambda l=lay: str(l.axis("x").title), "")
                yt = _safe(lambda l=lay: str(l.axis("y").title), "")
                # An UNSET axis title reads back as Origin's token ('%(?X)' / '%(?Y)'),
                # not as "": reporting the token made a graph with real titles look
                # broken and a graph without titles look like it had one.
                if _title_token(xt) or _title_token(yt):
                    unset_titles.append(i)
                layers.append({"layer": i,
                               "x_title": "" if _title_token(xt) else xt,
                               "y_title": "" if _title_token(yt) else yt,
                               "x_title_raw": xt, "y_title_raw": yt,
                               # GLayer has plot_list(), not plots(): `l.plots()` raised
                               # AttributeError, `_safe` swallowed it into 0, and this
                               # tool therefore reported "0 curves in every layer" for
                               # a graph that had just been drawn — measured right
                               # after plot() returned plots_in_layer 1. The model read
                               # that as "the graph is empty" and redrew.
                               "plots": _safe(lambda l=lay: len(l.plot_list()), 0)})
                i += 1
            out.update({"graph": _safe(lambda: page.name, ""), "layers": layers,
                        "layer_count": len(layers)})
            if unset_titles:
                out["axis_titles_unset"] = unset_titles
                out.setdefault("warnings", []).append(
                    "第 %s 层的轴标题没有设置（Origin 存的是令牌 %%(?X)/%%(?Y)）："
                    "要设标题用 origin_style x_title/y_title"
                    % ", ".join(str(n) for n in unset_titles))
        return sanitize(out)

    return call(run, retry_safe=True)


def _title_token(text):
    """True for Origin's unset-title tokens ('%(?X)', '%(?Y)')."""
    return re.match(r"^%\(\?[A-Za-z]+\)$", str(text or "").strip()) is not None


def _attached_pid(rows):
    """The Origin pid this session started, when it can be known unambiguously."""
    if len(_started_pids) == 1:
        return next(iter(_started_pids))
    return None


def _exit_confirmed(pid, before):
    """'gone' | 'alive' | 'unknown' after an exit request."""
    if pid is not None:
        started = next((r.get("started", "") for r in (before or []) if r["pid"] == pid), "")
        return _wait_pid_gone(pid, started, timeout=8.0)
    if _started_pids:
        # We DO know which instances are ours; a smaller total count proves nothing
        # (measured: with two of ours running and one of them dying, the count went
        # 3 -> 2 and this answered "gone" while the Origin we were driving still ran,
        # so origin_exit reported exited:true and released the lock).
        after = _process_rows()
        if after is None:
            return "unknown"
        left = {r["pid"] for r in after}
        mine = {p for p in _started_pids if p in left}
        if not mine:
            return "gone"
        return "alive" if mine else "unknown"
    # Attached to an instance we did not start: at least one Origin must vanish.
    after = _process_rows()
    if after is None or before is None:
        return "unknown"
    if len(after) < len(before):
        return "gone"
    return "alive"


def exit_origin(save_to="", force=False):
    def run():
        global _op, _project_file
        # op.exit() is itself a COM call: with the busy box up it queues behind
        # the dialog and times out. Clear the box before touching COM.
        dismissed = _dismiss_all_busy_dialogs()
        op = origin()
        before = _process_rows()
        pid = _attached_pid(before)
        row = next((r for r in before or [] if r["pid"] == pid), None) \
            if pid is not None else None
        # Ownership proof is "this pid is one we started", not "this pid happens to be
        # in the snapshot". Measured: after the instance we recorded had exited (or the
        # probe snapshot missed it), `row` was None and origin_exit answered
        # foreign_instance about the bridge's OWN instance — a lie that also blocks the
        # legitimate exit. A pid we started is ours whether or not the probe listed it;
        # an empty _started_pids (probe-uncertain session) still refuses, which is the
        # fail-closed direction that matters.
        owned = (pid is not None and pid in _started_pids) or bool(row and _row_owned(row))
        if not owned and not force:
            # The bridge may have attached to an Origin the user opened. Quitting
            # it would discard unsaved work that has nothing to do with this chat.
            raise OriginError(
                "foreign_instance",
                "当前 Origin 不是本桥启动的（pid %s%s），origin_exit 会把它整个退出，"
                "可能丢掉未保存的工程" % (pid or "未知",
                                          "，有窗口" if row and row.get("window") else ""),
                ["确认要退出就再调 origin_exit(force=true)",
                 "只想清残留实例用 origin_reclaim；有窗口的实例它不会动",
                 "先把用户的工程 origin_save_project 存下来"]
                + (["本次连接前的进程探测失败过（probe unavailable），所以桥不认领任何实例；"
                    "这确实是它自己拉起的实例也用 force=true 确认"] if _ownership_uncertain else []))
        saved = _save_project(save_to)["path"] if save_to else ""
        err = ""
        try:
            op.exit()
        except Exception as exc:
            # Do not report success on the strength of having *asked*: verify below,
            # then either say it worked (with the warning) or fail honestly.
            err = "%s: %s" % (type(exc).__name__, exc)
        state = _exit_confirmed(pid, before)
        escalated = []
        exit_verdict = state          # the pre-escalation answer, for the warning below
        # op.exit() is a request, and in this environment it does not always take:
        # measured 2026-11-26, after a COM reset the re-attach can launch a SECOND
        # Origin (the first one keeps running windowless), so op.exit() closed the new
        # one and the old one survived. The old code hid that with a "the instance
        # count went down" heuristic which answered gone while an instance we started
        # was still there; the previous release simply reported failure. origin_exit
        # promises to close what it owns, so escalate the way origin_reclaim does
        # (polite taskkill, then forced) and say which pids that took.
        # Escalate ONLY when the polite request did not already work. Measured 2026-12-02:
# `state` was already "gone", the loop still ran `_close_pid` on a dead pid, that
# answered "closed", and the result claimed `forced: true` with a warning saying
# "op.exit() did not make Origin exit (gone)" — a self-contradicting record of a
# forced kill that never happened. It also made every normal exit look suspicious.
        targets = []
        if state != "gone":
            if pid is not None and (owned or force):
                targets = [pid]
            elif pid is None and force:
                # Ambiguous (several instances are ours) and the caller forced it: close
                # every instance this session started, not just one.
                targets = sorted(_started_pids)
        for target in targets:
            verdict = _close_pid(target, next((r.get("started", "") for r in (before or [])
                                              if r.get("pid") == target), ""))
            escalated.append((target, verdict))
        if escalated and all(v in ("closed", "force_closed") for _p, v in escalated):
            state = "gone"
        _handles.clear()
        _names.clear()
        _project_file = ""
        _reset_connection()
        _reset_growth()
        if state != "gone":
            # Keep the lock: an Origin may still be running under this session, and
            # letting the next session in would attach to a half-closed instance.
            raise OriginError(
                "exit_unconfirmed",
                "发出退出请求后没能确认 Origin 已退出（%s%s）%s"
                % (state, ("，强制关闭也没成功：%s" % escalated) if escalated else "",
                   ("；退出调用还报错：" + err) if err else ""),
                ["用 origin_instances 看还有哪些实例在跑",
                 "还在的话再调一次 origin_exit，或在任务管理器结束 Origin64.exe",
                 "锁仍由本会话持有，避免另一个会话接上一个没关干净的 Origin"])
        released, why = _session_lock_release()   # only after the instance is confirmed gone
        if pid is not None:
            _started_pids.discard(pid)
            _owned_forget([pid])
        out = {"exited": True, "saved": saved, "pid": pid or "unknown"}
        if escalated:
            out["forced"] = True
            out["forced_pids"] = [{"pid": p, "how": v} for p, v in escalated]
            out.setdefault("warnings", []).append(
                "op.exit() 没有让 Origin 退出（%s），已按关闭流程强制结束：%s"
                % (exit_verdict, ", ".join("%s(%s)" % (p, v) for p, v in escalated)))
        if err:
            out["warning"] = "退出调用报了错，但进程已确认退出：" + err
        if not released:
            # A lock that could not be released is a fact the next session will run
            # into (it gets origin_busy about a bridge that already finished), so it
            # belongs in this result instead of being swallowed.
            out["lock_released"] = False
            out.setdefault("warnings", []).append("会话锁没能释放：" + why)
            out.setdefault("next_actions", []).append(
                "确认没有别的桥在跑后手动删掉 %s" % _SESSION_LOCK)
        else:
            out["lock_released"] = True
        if dismissed:
            out["dismissed_dialogs"] = dismissed
        return sanitize(out)

    return call(run)


def figure(source="", columns=None, x=1, y=2, plot_type="line", title="",
           x_title="", y_title="", fmt="png", width=1600, output_dir="",
           export_path="", project_path="", do_project=None,
           template="", legend=False, sheet=""):
    """One call: data in -> graph -> styled -> image + editable .opju on disk.

    Files only land on disk when the caller gives a destination (output_dir /
    export_path / project_path); otherwise Origin keeps the graph in its session
    and we say so instead of writing next to the server's CWD.
    """
    t0 = time.time()
    steps = []
    if source:
        info = import_file(source, sheet=sheet)
        steps.append({"step": "import", "rows": info["rows"], "source": info["source"],
                      "channel": info.get("channel", ""), "warnings": info.get("warnings", [])})
    elif columns:
        info = write_columns(columns)
        steps.append({"step": "write", "rows": info["rows"]})
    else:
        raise OriginError("bad_arguments", "figure 需要 source（文件路径）或 columns（内联数据）")

    p = plot(info["worksheet"], x=x, y=y, plot_type=plot_type, title=title, template=template)
    steps.append({"step": "plot", "graph": p["graph_page"], "type": plot_type,
                  "channel": p.get("channel", ""), "plots": p.get("plots_in_layer")})
    warns = list(p.get("warnings") or [])
    if warns:
        steps.append({"step": "review", "why": str(warns[0])[:90]})
    if x_title or y_title:
        st = style(p["graph"], x_title=x_title, y_title=y_title)
        steps.append({"step": "style", **st})
    else:
        st = {}
    lg = {}
    if legend:
        lg = legend_entries(p["graph"], entries=legend if isinstance(legend, list) else None)
        steps.append({"step": "legend", "proof_level": lg.get("proof_level")})

    out = {"data": info, "plot": p, "style": st, "legend": lg}
    if warns:
        # Top level, because a delivered-but-unreadable PNG is exactly the kind of
        # thing the model must raise with the user rather than quietly hand over.
        out["warnings"] = warns
        out["next_actions"] = list(p.get("next_actions") or []) + ["origin_view 目视确认后再决定"]
    deliver = {}
    if export_path or output_dir:
        base = export_path or os.path.join(output_dir, "%s.%s" % (p["graph_page"], fmt))
        e = export(p["graph"], base, fmt=fmt, width=width)
        deliver["image"] = e["path"]
        steps.append({"step": "export", "file": e["path"], "bytes": e["bytes"],
                      "dimensions": e.get("dimensions")})
        out["export"] = e
    if do_project or project_path or output_dir:
        proj = project_path or (os.path.join(
            output_dir, "%s_%s.opju" % (p["graph_page"], time.strftime("%H%M%S")))
            if output_dir else "")
        bound_before = _project_file
        s = save_project(proj)
        deliver["project"] = s["path"]
        steps.append({"step": "save_project", "file": s["path"], "bytes": s["bytes"]})
        out["project"] = s
        if not project_path:
            # Measured 2026-11-26: after a figure() with output_dir, the session's
            # project is BOUND to the delivery file (Origin's `op.save(file)` is
            # Save-As), so the user's next Ctrl+S in Origin — or the next
            # origin_save_project() without a path — writes there instead of to their
            # own project. The original file is not overwritten (that part is fine),
            # but the session's save target moved without anyone being told.
            out.setdefault("warnings", []).append(
                "工程已另存为 %s，并成为当前工程的保存目标（Origin 的 Save-As 语义）："
                "之后在 Origin 里按 Ctrl+S、或 origin_save_project() 不带 path，都会写到"
                "这个交付文件；原来的工程文件没有被覆盖。要回到原工程用 origin_open(原路径)。"
                % s["path"])
            if bound_before and os.path.normcase(bound_before) != os.path.normcase(s["path"]):
                out.setdefault("warnings", []).append(
                    "这次绑定是从 %s 换过去的：交付的 .opju 里包含当前工程的全部页面"
                    "（不只是这张图）" % bound_before)
            out.setdefault("next_actions", []).append(
                "想保留自己的工程，就把这张图单独处理，或者事后 origin_open 回原路径")
    elif not deliver:
        out["note"] = ("没给 output_dir/export_path/project_path，只建了图和曲线、没有落盘文件；"
                       "要交付物请至少给一个 output_dir")
    out["delivered"] = deliver
    out["proof_level"] = "verified" if deliver.get("image") else "readback_only"
    out["steps"] = steps
    out["duration_ms"] = int((time.time() - t0) * 1000)
    return _lift_warnings(out)


# ------------------------------------------------------- matrix / 3D / heat maps

MATRIX_TEMPLATES = ("heat_map", "cmap", "mesh", "contline", "contgray", "3d",
                    "glwireface", "glwirefrm", "bar3d")


def matrix_plot(rows, template="heat_map", book_name="", graph_name="",
                xy_range=None, title="", export_path="", project_path=""):
    """Grid data in -> Origin matrix sheet -> a template-driven matrix graph.

    type='?' on add_plot is what lets the .otp template choose the plot kind: with
    an explicit type Origin drew contour lines on top of the Heat_Map template.
    """
    tpl = str(template or "heat_map").lower()
    if tpl not in MATRIX_TEMPLATES:
        raise OriginError("bad_template", "矩阵图模板不认识：%r" % template,
                          ["可用：%s" % ", ".join(sorted(MATRIX_TEMPLATES))])
    if not isinstance(rows, (list, tuple)) or not rows:
        raise OriginError("bad_arguments", "rows 必须是二维数值列表（矩阵网格）")
    # Every row must be a list: the width check below used to skip non-list rows, and
    # [[1,2],3] then died inside the float() conversion as a TypeError, which the
    # server maps to "origin_unavailable / the COM channel is damaged" — for a purely
    # client-side mistake.
    stray = [(i + 1, r) for i, r in enumerate(rows) if not isinstance(r, (list, tuple))]
    if stray:
        line, value = stray[0]
        raise OriginError("bad_arguments",
                          "rows 的第 %d 行不是列表：%r（每行都要是数字列表）" % (line, value))
    widths = {len(r) for r in rows}
    if len(widths) != 1 or not widths.pop():
        raise OriginError("bad_arguments", "矩阵每行宽度必须一致且非空",
                          ["现在是 %s 列的行宽：%s" % (len(widths), sorted(widths))])
    for r in rows:
        for v in r:
            # A text cell used to die as float('x') inside run() and surface as
            # internal_error; type-check it here instead, before any COM work.
            if v is not None and not isinstance(v, (int, float)):
                raise OriginError("bad_arguments",
                                  "rows 里有不是数字的格子：%r（缺值请写 null）" % (v,))
            if isinstance(v, float) and v != v:
                raise OriginError("bad_arguments",
                                  "rows 里有 NaN：请写 null（NaN 不是合法 JSON，且会画成空洞）")
    if xy_range is not None:
        # null used to be allowed here and then blew up in float(None) inside run().
        if not isinstance(xy_range, (list, tuple)) or len(xy_range) != 4 or not all(
                isinstance(v, (int, float)) for v in xy_range):
            raise OriginError("bad_arguments",
                              "xy_range 要 4 个数字：[x1,x2,y1,y2]（缺值不能写 null），收到 %r"
                              % (xy_range,))
        if _close(xy_range[0], xy_range[1]) or _close(xy_range[2], xy_range[3]):
            raise OriginError("bad_arguments",
                              "xy_range 的起止不能相等：%r" % (xy_range,),
                              ["例如 [0, 10, 0, 10]"])
    try:
        import numpy as _np
        finite = any(v is not None and float(v) == float(v) for r in rows for v in r)
    except Exception:
        finite = True
    if not finite:
        # A matrix with no finite value cannot draw anything, yet the old code
        # answered proof_level "verified" with z_min/z_max null.
        raise OriginError("matrix_empty", "rows 里一个有效数值都没有（全是 null）：图会是空的",
                          ["至少给一个数值格子", "缺值用 null 只用于边缘"])

    def run():
        import numpy as np
        op = origin()
        arr = np.array([[float(v) if v is not None else np.nan for v in r] for r in rows],
                       dtype=float)
        mb = op.new_book("m", book_name or "")
        ms = mb[0]
        ms.from_np(arr, mv=np.nan)
        if xy_range:
            ms.xymap = [float(v) for v in xy_range]
        mapped = _safe(lambda: list(ms.xymap), [])
        gr = op.new_graph(graph_name or "", template=tpl)
        if gr is None:
            raise OriginError("bad_template", "Origin 拒绝用模板 %r 建图页" % tpl)
        lay = gr[0]
        lay.add_plot(ms, colz=0, type="?")
        _safe(lay.rescale)
        if title:
            _safe(lambda: setattr(lay, "title", title))
        drawn = len(_safe(lambda: lay.plot_list(), []) or [])
        if drawn < 1:
            raise OriginError("plot_failed", "矩阵图里一条曲线都没有（模板 %s）" % tpl,
                              ["origin_inspect 看页面", "换 heat_map / cmap 模板试试"])
        out = {"matrix_book": _safe(lambda: mb.name, ""), "shape": list(arr.shape),
               "z_min": float(np.nanmin(arr)), "z_max": float(np.nanmax(arr)),
               "xymap": mapped, "template": tpl,
               "graph": _bind("gr", gr, gr.name), "graph_page": gr.name,
               "plots_in_layer": drawn,
               "xlim": _safe(lambda: list(lay.xlim)), "ylim": _safe(lambda: list(lay.ylim)),
               "zlim": _safe(lambda: list(lay.zlim))}
        # "verified" has to be earned: the old code wrote it as a literal, so an
        # all-NaN grid and a reversed xy_range that Origin silently turned back
        # around both came back as verified.
        problems = []
        if xy_range:
            want = [float(v) for v in xy_range]
            if not _close_seq(mapped, want, 1e-9):
                problems.append("xy_range 没有兑现：要 %r，得到 %r（Origin 的 rescale 可能把方向拉回去了）"
                                % (want, mapped))
            if not (_close(lay.xlim[0], want[0]) and _close(lay.xlim[1], want[1])):
                problems.append("X 轴读回 %r 与 xy_range 的 x 部分 %r 不符"
                                % (list(_safe(lambda: lay.xlim, [])), want[:2]))
        if not np.isfinite(arr).any():
            problems.append("矩阵里没有有限值")
        out["proof_level"] = "verified" if drawn >= 1 and not problems else (
            "readback_only" if drawn >= 1 else "unverified")
        if problems:
            out.setdefault("warnings", []).extend(problems)
            out["next_actions"] = ["origin_view 目视确认矩阵方向与色标",
                                   "xy_range 反不过来就事后 origin_style(xlim=[高,低])"]
        grown = _growth_warning()
        if grown:
            out.setdefault("warnings", []).append(grown)
        if export_path:
            out["export"] = _export_on_com_thread(gr, export_path)
        if project_path:
            bound_before = _project_file
            out["project"] = _save_project(project_path)
            if os.path.normcase(bound_before or "") != os.path.normcase(project_path):
                # Same Save-As semantics as figure(): the session's save target moved.
                out.setdefault("warnings", []).append(
                    "工程已另存为 %s 并成为当前工程的保存目标：之后 Ctrl+S 或"
                    " origin_save_project() 不带 path 都会写到这里" % project_path)
        return sanitize(_lift_warnings(out))

    return call(run)


def _export_on_com_thread(page, path):
    """export() body, for reuse inside another run() that is already on the thread."""
    target = _norm_target(path)
    if not os.path.splitext(target)[1]:
        target += ".png"
    ext = os.path.splitext(target)[1].lower()
    _prepare_write(target)
    stamp = _stamp(target)
    t0 = time.time_ns()
    try:
        page.save_fig(target)
    except Exception as exc:            # noqa: BLE001
        raise OriginError("export_failed", "Origin 导出时报错：%s" % str(exc)[:140],
                          ["origin_view 看一眼这页是否完好", "换一个文件名/格式再试"])
    written, note = _written_or_mangled(target, since=stamp, not_before=t0)
    if not written:
        if os.path.isfile(target) and _stamp(target) == stamp:
            raise OriginError("export_unverified",
                              "矩阵图导出报成功但文件没有变化（疑似旧图）：%s" % target)
        raise OriginError("export_failed", "矩阵图导出没落盘：%s" % target)
    info = _verify_file(written, must_be_image=ext in IMAGE_MAGIC)
    if not info["ok"]:
        raise OriginError("export_suspect", "导出文件异常：%s" % info)
    if note:
        info["warnings"] = [note]
    rel = _rel_note(path)
    if rel:
        info["warnings"] = (info.get("warnings") or []) + [rel]
    return info


# ------------------------------------------------------------- page garbage

PAGE_KINDS = {"graph": ("GPage", "g"), "worksheet": ("WBook", "w"), "workbook": ("WBook", "w"),
              "matrix": ("MBook", "m"), "notes": ("Notes", "n")}


def close_pages(kind="graph", names=None, dry_run=False):
    """Close pages so a long dsh session does not choke Origin.

    Accumulated pages are what makes Origin's COM bridge start answering
    "无效指针"; this gives the model a way to reclaim them by name or by type.

    The proof is a fresh enumeration in its own COM call: is_open() only reports
    "not hidden/minimised", so it can never show that a page is gone.
    """
    from collections import Counter
    want = PAGE_KINDS.get(str(kind).lower())
    if kind and not want:
        raise OriginError("bad_kind", "kind 不认识：%r" % kind,
                          ["可用：%s" % ", ".join(sorted(PAGE_KINDS))])
    want_cls, want_letter = want or ("", "")
    # `names` omitted (None) means "every page of this kind"; an EXPLICIT empty list
    # means "I selected nothing". Both are falsy, and `not names` treated them the
    # same — so close_pages(names=[]) destroyed every page of that kind. Callers that
    # build the list from a filter hand over [] all the time (e.g. after clearing a
    # selection), which is a very quiet way to lose the whole project.
    if names is not None and not names:
        return sanitize({"closed": [], "asked": [], "would_close": [],
                         "note": "names 是空列表：一个页面都没选中（要关该类型的全部页面请省略 names）"})
    keep = None if names is None else [str(n) for n in names]

    def collect():
        op = origin()
        # op.pages() is a GENERATOR: iterating it twice silently yields nothing
        # the second time, which is how this first reported "no matching pages".
        pages_now = list(_safe(lambda: op.pages(want_letter), []) or [])
        counts = Counter(_safe(lambda p=p: p.name, "?") for p in pages_now)
        targets, matched_by = [], {}
        for p in pages_now:
            if want_cls and type(p).__name__ != want_cls:
                continue
            if keep:
                # `names` has to match what the OTHER tools hand out. A worksheet
                # handle reports ws.name ("Sheet1") while a page reports its BOOK name
                # ("Book14"), so close_pages(names=["Sheet1"]) answered "no matching
                # pages" and closed nothing. Match book name, long name AND every
                # sheet name inside the book, and remember which one matched.
                cands = [_safe(lambda p=p: p.name, ""), _safe(lambda p=p: p.lname, "")]
                if want_cls in ("WBook",):
                    cands += [_safe(lambda s=s: s.name, "")
                              for s in list(_safe(lambda p=p: list(p), []) or [])]
                hit = next((n for n in cands if n and n in keep), None)
                if hit is None:
                    continue
                matched_by[_safe(lambda p=p: p.name, "?")] = hit
            targets.append(p)
        return targets, counts, matched_by

    def destroy(targets):
        errors = {}
        for p in targets:
            try:
                p.destroy()
            except Exception as exc:
                errors[_safe(lambda p=p: p.name, "?")] = str(exc)[:160]
        return errors

    def enumerate_pages():
        op = origin()
        return [_safe(lambda p=p: p.name, "?")
                for p in list(_safe(lambda: op.pages(), []) or [])]

    targets, had, matched_by = call(collect)
    wanted = [_safe(lambda p=p: p.name, "?") for p in targets]
    if not targets:
        # Stable shape: a dry run always answers with would_close, empty or not.
        return sanitize({"closed": [], "asked": [], "would_close": [],
                         "note": "没有匹配的页面"})
    if dry_run:
        return sanitize({"would_close": wanted, "dry_run": True,
                         **({"matched_by": matched_by} if matched_by else {})})
    errors = call(destroy, targets)
    alive = call(enumerate_pages)
    for _ in range(10):
        now = Counter(alive)
        if all(now.get(n, 0) < had.get(n, 0) for n in wanted):
            break
        time.sleep(0.2)
        alive = call(enumerate_pages)
    now = Counter(alive)
    closed, expected = [], dict(had)
    for nm in wanted:
        if now.get(nm, 0) < expected.get(nm, 0):
            closed.append(nm)
            expected[nm] = now.get(nm, 0)
    for ref in [r for r, nm in _names.items() if nm and nm in closed]:
        _handles.pop(ref, None)
        _names.pop(ref, None)
    if closed:
        _reset_growth()
    return sanitize({"asked": wanted, "closed": closed,
                     "refused": [n for n in wanted if n not in closed],
                     **({"closed_matched_by": {n: matched_by[n] for n in closed
                                               if n in matched_by}}
                        if matched_by else {}),
                     "errors": errors,
                     "remaining_pages": alive,
                     "proof_level": "verified" if len(closed) == len(wanted) else
                                    ("partial" if closed else "unverified"),
                     "note": "以关闭后重新枚举的页面名单为证据"})


# ------------------------------------------------- scientific chart presets
#
# A preset's `default_plot_kind` is metadata, and Origin's own plot types are only
# line / scatter / line+symbol / column. Measured on the 40 shipped presets: 23 of
# them name a kind that has no drawable path here (bar, box, radar, sankey, matrix,
# 3d_line…), and the old code silently substituted "line" for every one of them — so
# asking for a histogram delivered a line chart, or an empty one, still marked
# proof_level "verified".
#
# Two honest outcomes instead, and nothing in between:
#   * _PRESET_KINDS has a genuinely close primitive -> draw it, and say what part of
#     the preset was NOT honoured (dual axis, error bars, log scale, stacking…);
#   * no close primitive -> refuse with `preset_kind_unsupported` and name the tool
#     that CAN draw it (origin_matrix for heatmap/3d, origin_layer+origin_plot for
#     dual axis, origin_fit for a fit overlay).
_PRESET_KINDS = {
    "line": ("line", ""),
    "log": ("line", "预设要对数 Y 轴：这条路径不设轴刻度，画完用 origin_style y_scale=log10"),
    "dual_y": ("line", "预设是双 Y 轴图：这里只画了单层第 0 层，第二列要 origin_layer(right) "
                       "+ origin_plot(layer=1) 再画一次"),
    "line+fit": ("line", "预设要拟合曲线叠加：这里只画了原始曲线，接着 origin_fit 再叠加拟合"),
    "line_error": ("line", "预设要误差棒：这条路径不画误差棒"),
    "step": ("line", "预设要阶梯线：这里画的是折线"),
    "scatter": ("scatter", ""),
    "bar": ("column", ""),
    "hist": ("column", "预设要直方图：这里把值按柱状画，分箱请用 Origin 自己的直方图或 origin_plot"),
    "stacked_bar": ("column", "预设要堆叠柱：这里画的是并列柱"),
    "percent_stacked_bar": ("column", "预设要百分比堆叠柱：这里画的是并列柱"),
    "horizontal_bar": ("horizontal_bar", ""),
    "box": ("box", ""),
    "scatter_arrow": ("scatter_arrow", ""),
    # Origin has no drawable violin here (measured 2026-12-21: ids 221-250 and every
    # `new_graph(template="violin")` gave a line-with-range or an empty page). A box
    # plot is a legitimate substitute for comparing distributions, but it hides the
    # shape, so the note is required — before this, the violin preset mapped straight
    # to "box" with no note and reported kind_faithful: true.
    "violin": ("box", "预设要小提琴图：Origin 这里没有可画的小提琴类型，"
                       "实际画的是箱线图（四分位/中位/须线），看不到分布形状"),
}
# Requested kinds these primitives draw EXACTLY (Origin calls a bar chart "column"),
# so a mapping with no note is only allowed for these. Enforced by
# test_evidence.test_plot_kind_tables, which is what makes this constant load-bearing
# instead of decoration.
_PRESET_FAITHFUL = {"line", "scatter", "bar", "box", "horizontal_bar", "scatter_arrow"}
_PRESET_KIND_HINT = {
    "box": "箱线图：origin_plot(template=…) 或用 Origin 自带箱线图模",
    "ridgeline": "山脊线：Origin 有自带模板，用 origin_plot template=",
    "matrix": "矩阵图：用 origin_matrix(template=heat_map/cmap/mesh)",
    "heatmap": "热力图：用 origin_matrix(template=heat_map)",
    "3d_line": "3D 曲线：用 origin_matrix(template=3d)",
    "bubble": "气泡图：Origin 需要第三列做大小映射，这条路径没有",
    "paired_line": "配对连线：需要两两分组的专用图模",
    "radar": "雷达图：Origin 有自带雷达图模，用 origin_plot template=",
    "sankey": "桑基图：Origin 有自带图模，用 origin_plot template=",
    "forest": "森林图：需要误差棒与参考线，没有通用路径",
}


def _norm_token(text):
    return re.sub(r"[^0-9a-z]+", "", str(text).lower())


def _column_tokens(text):
    return [t for t in re.split(r"[^0-9a-z]+", str(text).lower()) if t]


def _match_required(required, detected):
    """Which detected column stands for each required name.

    Substring matching on the whole name was too loose AND too strict in the same
    breath: 'x' matched 'index' and 'y' matched 'yield' (so a preset answered ok for
    data it could not use), while a perfectly good column named '2θ / °' could never
    match 'two_theta' (so a preset answered "missing column" for the right data).
    Exact normalized equality first, then a unique token prefix. Never a bare
    substring, and every result names the column it picked.
    """
    normed = [(c, _norm_token(c), _column_tokens(c)) for c in detected]
    out = {}
    for req in required:
        want = _norm_token(req)
        exact = [c for c, n, _t in normed if n == want]
        if exact:
            out[req] = exact[0]
            continue
        want_tokens = _column_tokens(req)
        if want_tokens:
            pref = [c for c, _n, toks in normed
                    if toks[:len(want_tokens)] == want_tokens]
            if len(pref) == 1:
                out[req] = pref[0]
                continue
        out[req] = None
    return out


def _data_shape_notes(data):
    """Problems with an inline data dict that would make rendering fail anyway."""
    notes = []
    lengths = {}
    for col, values in data.items():
        if not isinstance(values, (list, tuple)):
            notes.append("列 %r 的值不是列表（%s）" % (col, type(values).__name__))
            continue
        if not values:
            notes.append("列 %r 是空的（0 行）" % col)
            continue
        lengths[col] = len(values)
        bad = [v for v in values if v is not None and not isinstance(v, (int, float))]
        if bad:
            notes.append("列 %r 里有非数值项（例如 %r）：内联 columns 只收数值，"
                         "文本分类列要先编码，或改用 source 走文件导入"
                         % (col, bad[0]))
            continue
        # All-missing and all-NaN columns pass every check above and then die inside
        # the plot ("plot_empty_column"): measured 2026-12-02, chart_check answered ok
        # for a column of five NaNs.
        nums = [v for v in values if isinstance(v, (int, float))]
        if not nums:
            notes.append("列 %r 一个有效数值都没有（全是 null）：画不出图" % col)
        elif all(v != v for v in nums):
            notes.append("列 %r 全是 NaN：画不出图" % col)
    if len(set(lengths.values())) > 1:
        # Ragged columns die inside write_block with bad_arguments, so the dry run has
        # to say it: measured, xps with 3 vs 2 values answered "ok" here.
        notes.append("各列长度不一致（%s）：内联 columns 要求等长"
                     % ", ".join("%s=%d" % (c, n) for c, n in sorted(lengths.items())))
    return notes


def _preset_kind(requested):
    """Preset plot kind -> (drawable kind, note about what is NOT honoured)."""
    kind = str(requested or "line").strip().lower()
    if kind in _PRESET_KINDS:
        return _PRESET_KINDS[kind]
    hint = _PRESET_KIND_HINT.get(kind, "")
    raise OriginError(
        "preset_kind_unsupported",
        "这个预设的图类型 %r 没有可画的路径，不能假装画成折线糊过去" % kind,
        (["%s" % hint] if hint else []) +
        ["要折线/散点/柱状就显式传 plot_type=line/scatter/column",
         "只看预设的轴标题与建议拟合：origin_chart_preset"])


def _catalog():
    try:
        import templates_catalog
    except Exception as exc:
        raise OriginError("catalog_missing", "图表预设目录加载失败：%s" % exc)
    return templates_catalog


def chart_presets(category=""):
    cat = _catalog()
    known = sorted({t["category"] for t in cat.TEMPLATES})
    want = str(category or "").strip().lower()
    if want and want not in {c.lower() for c in known}:
        raise OriginError("bad_category", "没有这个图表预设分类：%r" % category,
                          ["可用分类：%s" % ", ".join(known)])
    items = cat.list_templates(want or None)
    return sanitize({"n_templates": len(items), "categories": known, "templates": items})


def chart_preset(name):
    cat = _catalog()
    # describe_template is case/space/hyphen-insensitive now: the category lookup
    # always was, so "XRD" / " xrd " / "uv-vis" answering not-found was an
    # inconsistency in this same tool family.
    tpl = cat.describe_template(name)
    if tpl is None:
        raise OriginError("preset_not_found", "没有这个图表预设：%r" % name,
                          ["名字是小写下划线写法，例如 xrd / tg_dtg / bland_altman",
                           "origin_chart_presets 看全部 %d 个" % len(cat.TEMPLATES)])
    return sanitize(tpl)


def chart_check(name, data=None, columns=None):
    """Dry-run a preset against real data without touching Origin.

    Says which detected column each required name matched, and separates "no data
    given" from "the names do not match" — both used to answer a bare `warning:
    缺少列`, which read as "your data is wrong" even when the caller had passed no
    data at all. Also checks the shape the renderer will actually receive: inline
    text columns and 0-row columns pass this check and then die inside
    write_columns, so they are reported here instead.
    """
    cat = _catalog()
    tpl = cat.describe_template(str(name or ""))
    if tpl is None:
        raise OriginError("preset_not_found", "没有这个图表预设：%r" % name,
                          ["预先名是小写的下划线写法，例如 xrd / tg_dtg / bland_altman",
                           "origin_chart_presets 看全部 %d 个" % len(cat.TEMPLATES)])
    shape_notes = []
    if data and not columns:
        # `data` is documented as a file path, but models hand us dicts and lists
        # here constantly; accept those as column sources instead of dying with a
        # raw TypeError, and say so when the value is neither.
        if isinstance(data, dict):
            columns = list(data)
            shape_notes = _data_shape_notes(data)
        elif isinstance(data, (list, tuple)):
            columns = [str(c) for c in data]
        elif isinstance(data, str):
            try:
                parsed = read_file(data)
            except OriginError:
                raise
            except Exception as exc:
                raise OriginError("bad_arguments",
                                  "data 要的是数据文件路径，或者列名列表/字典：%s" % exc,
                                  ["origin_chart_check 传 columns=[...] 更直接"]) from exc
            columns = [c["name"] for c in parsed["columns"]]
            if parsed.get("rows") == 0:
                shape_notes.append("文件里 0 行数据")
        else:
            raise OriginError("bad_arguments", "data 只能是文件路径字符串、列名字典或列表",
                              ["origin_chart_check 传 columns=[...] 更直接"])
    detected = [str(c) for c in (columns or [])]
    required = [str(r) for r in (tpl["required_columns"] or ())]
    if not detected:
        return sanitize({"status": "no_data", "template": tpl["name"],
                         "required_columns": required,
                         "optional_columns": tpl.get("optional_columns") or [],
                         "columns_detected": [], "matched": {}, "issues": ["还没有数据"],
                         "next_actions": ["给 data（文件路径）或 columns（列名），"
                                          "或者直接 origin_chart_render(source=…)"],
                         "suggested_fit": tpl.get("suggested_fit"),
                         "default_axis_titles": tpl.get("default_axis_titles"),
                         "default_plot_kind": tpl.get("default_plot_kind"),
                         "extra": tpl.get("extra", "")})
    matched = _match_required(required, detected)
    issues = []
    for req in required:
        if matched.get(req) is None:
            issues.append("这个预设要的列 %r 在你的数据里找不到（数据列：%s）"
                          % (req, ", ".join(detected) or "无"))
    issues.extend(shape_notes)
    # The dry run has to agree with the renderer: 13 of the 40 presets cannot be drawn
    # here at all (box/radar/sankey/3d...) and two need a second Y column. Answering
    # "ok" for them made this check worthless exactly where it was needed — measured
    # 2026-12-02, grouped_box answered ok and then chart_render refused by name.
    drawable, kind_note = None, ""
    try:
        drawable, kind_note = _preset_kind(tpl.get("default_plot_kind"))
    except OriginError as exc:
        issues.append("这个预设的图类型画不出来：%s" % exc.message)
    if len(required) > 2 and not tpl.get("value_column"):
        issues.append("这个预设要 %d 列（%s），但只声明了 X/Y 怎么取：渲染会只画前两列，"
                      "第三个值列不会被用到"
                      % (len(required), ", ".join(required)))
    if len(required) < 2:
        # A one-column preset (histogram / particle size) cannot be drawn by the
        # x/y path at all; the renderer refuses with preset_needs_two_columns and the
        # dry run used to answer "ok" right before that.
        issues.append("这个预设只要 %d 列（%s），x/y 画图至少要两列：渲染会拒绝，"
                      "改用 origin_plot / origin_matrix" % (len(required), ", ".join(required)))
    unmatched = [r for r in required if matched.get(r) is None]
    return sanitize({"status": "ok" if not issues else "warning", "template": tpl["name"],
                     "required_columns": required,
                     "optional_columns": tpl.get("optional_columns") or [],
                     "columns_detected": detected, "matched": matched, "issues": issues,
                     "suggested_fit": tpl.get("suggested_fit"),
                     "default_axis_titles": tpl.get("default_axis_titles"),
                     "default_plot_kind": tpl.get("default_plot_kind"),
                     "extra": tpl.get("extra", ""),
                     **({"next_actions": [
                         "列名对不上不代表数据不对：origin_chart_render 里用 x=/y= 显式指定列号，"
                         "或直接用 origin_figure / origin_plot",
                         "也可以先把列的长名改成预设要求的名字（见 required_columns）"]}
                        if unmatched else {})})


def chart_render(name, source="", columns=None, x=None, y=None, output_dir="",
                 x_title=None, y_title=None, title=None, plot_type=None,
                 with_legend=True, fmt="png", width=1600):
    """Render a scientific preset with the verified plot/style/legend path.

    Only the preset's metadata is taken from the catalog: axis titles, plot kind
    and the suggested fit. Its own render_template() calls op.new(), which would
    throw away whatever project the user has open in Origin.

    Honesty rules this function follows (each one is a measured defect from 0.4.21):
      * no data at all is `bad_arguments`, not "the columns do not match";
      * a preset kind with no drawable primitive is refused with a pointer to the
        tool that CAN draw it, never silently turned into a line chart;
      * x/y are resolved from the preset's required columns (so a file whose column
        order differs from the preset still plots the right pair) unless the caller
        gives them;
      * tga_dtg still says its dual axis, and a superimposed fit/step/log scale are
        named in warnings when the preset asked for them.
    """
    if not source and not columns:
        raise OriginError("bad_arguments",
                          "chart_render 需要 source（数据文件）或 columns（内联数据）",
                          ["origin_chart_check 只能空跑判列名；真的要画就得给数据"])
    if source:
        parsed = read_file(source)
        names = [c["name"] for c in parsed["columns"]]
        if not parsed.get("rows"):
            raise OriginError("import_empty", "文件里 0 行数据：%s" % source,
                              ["origin_read_file 先看文件结构"])
    elif isinstance(columns, dict):
        names = [str(c) for c in columns]
        notes = _data_shape_notes(columns)
        if notes:
            raise OriginError("bad_arguments", "；".join(notes[:2]),
                              ["内联 columns 只收数值列表；文本分类列请改成数字编码，"
                               "或把文件用 source 导入"])
    else:
        names = [str(c) for c in (columns or [])]
    preset = chart_preset(name)
    checked = chart_check(preset["name"], columns=names)
    kind, kind_note = _preset_kind(plot_type or preset.get("default_plot_kind"))
    required = [str(r) for r in (preset.get("required_columns") or ())]
    matched = checked.get("matched") or {}
    group_note = ""

    def position(which):
        if which is not None:
            return which
        if not required:
            return None
        req = required[0]
        col = matched.get(req)
        if col is None:
            return None
        return names.index(col) + 1

    if x is None:
        x = position(None)
    if x is None:
        raise OriginError(
            "preset_columns_mismatch",
            "%s 预设要求列 %s，在你的数据里找不到（数据列：%s）"
            % (name, required[0] if required else "?", ", ".join(names) or "无"),
            ["用 x=/y= 显式指定列号",
             "或先把列长名改成预设要求的名字（远端列名见 required_columns）",
             "换一个匹配数据的预设：origin_chart_presets"])
    if y is None:
        if len(required) < 2 or matched.get(required[1]) is None:
            raise OriginError(
                "preset_needs_two_columns",
                "%s 预设只给了 %d 个必需列，画图至少要 x 和 y 两列"
                % (name, len(required)),
                ["这个预设更像「单列分布图」（直方图/粒径/混淆矩阵），"
                 "origin_plot / origin_matrix 才是能画它的工具",
                 "或者 y= 指一列别的数值列"])
        # With three required columns (category/group/value) the SECOND one is the
        # grouping, not the thing being plotted: measured 2026-12-02, stacked_bar drew
        # the group codes 1,2,3,4 as the bar heights and labelled the legend "group"
        # while the caller's `value` column (100,200,300,400) was never used — and it
        # came back proof_level "verified". The value column is the LAST required one
        # unless the preset says otherwise.
        value_req = preset.get("value_column") or required[-1]
        if matched.get(value_req) is None:
            raise OriginError(
                "preset_columns_mismatch",
                "%s 预设要画的值列 %r 在数据里找不到（数据列：%s）"
                % (name, value_req, ", ".join(names) or "无"),
                ["用 y= 显式指定要画的值列",
                 "required_columns 见 origin_chart_presets"])
        y = names.index(matched[value_req]) + 1
        if len(required) > 2:
            # Say it: the grouping column shapes the layout in the preset's own picture
            # and this path draws a single series, so the caller must not think the
            # groups were honoured.
            grouping = [r for r in required[1:-1]]
            if grouping:
                group_note = ("预设还要求分组列 %s：这条路径画的是单序列，分组没有体现"
                              % ", ".join(grouping))
    titles = preset.get("default_axis_titles") or {}
    xt = x_title if x_title is not None else titles.get("x", "")
    yt = y_title if y_title is not None else titles.get("y", "")
    # A horizontal bar transposes the data onto the page: measured 2026-12-03, xlim was
    # 0.5..4.5 (the CATEGORY axis) and ylim 0..225 (the value axis), so the preset's
    # "x = category, y = value" titles land on the wrong axes. Swap them for that kind
    # instead of shipping a chart whose axis titles describe the other axis.
    if kind == "horizontal_bar":
        xt, yt = yt, xt
    out = figure(source=source, columns=columns, x=x, y=y, plot_type=kind,
                 title=title if title is not None else preset.get("description", "")[:60],
                 x_title=xt, y_title=yt, fmt=fmt, width=width,
                 output_dir=output_dir, legend=with_legend)
    notes = list(out.get("warnings") or [])
    if kind_note:
        notes.append("预设要求 %r，实际画的是 %r：%s"
                     % (preset.get("default_plot_kind"), kind, kind_note))
    if group_note:
        notes.append(group_note)
    for extra_key, label in (("y2", "第二 Y 轴"), ("z", "Z 轴")):
        if titles.get(extra_key):
            notes.append("预设还给了%s标题 %r，这条路径只设了单层的 X/Y 标题，那一项没有生效"
                         % (label, titles[extra_key]))
    if notes:
        out["warnings"] = notes
        out["next_actions"] = list(out.get("next_actions") or []) + ["origin_view 看看图对不对"]
    out["preset"] = {"name": preset["name"], "category": preset.get("category", ""),
                     "requested_plot_type": preset.get("default_plot_kind"),
                     "plot_type": kind, "kind_faithful": not bool(kind_note),
                     "x_title": xt, "y_title": yt, "x_column": x, "y_column": y}
    out["check"] = checked
    if not kind_note and not notes:
        out["proof_level"] = out.get("proof_level", "verified")
    if preset.get("suggested_fit"):
        # A hint that only names the fit function is not enough to act on: origin_fit
        # needs the worksheet HANDLE and column numbers, and a bare sheet name is
        # rejected with worksheet_not_found. Spell out the exact call.
        _fit = preset["suggested_fit"]
        _ws = (out.get("data") or {}).get("worksheet") or ""
        out["hint"] = ("这个预设建议拟合 %s：origin_fit(worksheet=%r, x=%s, y=%s, kind=%r)"
                       "（只给建议，不会自动拟合——拟合失败不该毁掉图）"
                       % (_fit, _ws, preset.get("x_column") or x,
                          preset.get("y_column") or y, _fit))
        out["suggested_fit"] = _fit
    if preset.get("extra"):
        out["preset_note"] = preset["extra"]
    return out
