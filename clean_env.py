"""Pre-test cleanup: kill leftover Origin, drop a stale session lock, verify clean.

Run this before any suite. `test_lifecycle` probes the real process table, so a
leftover Origin64.exe from an earlier run makes its assertions fail intermittently —
which is exactly what happened while the real-machine suites were still holding an
instance.
"""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def kill_origin():
    ps = ("Get-Process -Name 'Origin64','OriginLab' -ErrorAction SilentlyContinue | "
          "ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                   capture_output=True, text=True)
    time.sleep(1.0)


def count_origin():
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "@(Get-Process -Name 'Origin64','OriginLab' -ErrorAction SilentlyContinue).Count"],
        capture_output=True, text=True)
    try:
        return int((out.stdout or "0").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return -1


def lock_path():
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "origin-bridge", "session.lock")


def main():
    before = count_origin()
    kill_origin()
    after = count_origin()
    lock = lock_path()
    removed = False
    if os.path.exists(lock):
        try:
            os.remove(lock)
            removed = True
        except OSError as exc:
            print("could not remove the lock: %s" % exc)
    print("origin before=%s after=%s lock_removed=%s" % (before, after, removed))
    if after != 0:
        print("STILL RUNNING: a leftover Origin will break test_lifecycle")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())