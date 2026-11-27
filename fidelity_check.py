"""Does a number actually SURVIVE the whole chain?

    python fidelity_check.py        # needs Origin

Every other suite checks that the bridge behaves. This one checks the one promise
that is easy to break silently and impossible to notice afterwards: the value the
user typed in their file is the value that ends up in Origin and in the CSV that
comes back out. A bridge that rounds 0.1234567890123457 to 0.123456789012346, or
turns a string column "007" into the number 7, still answers `ok` everywhere.

Three channels are compared per case, in this order:
    source text  ->  asciiio.parse (the bridge's own reading)
                 ->  origin_import -> worksheet
                 ->  origin_read_sheet (raw values, then the exported CSV text)

SKIP instead of failing when this machine has a foreground (user-driven) Origin:
attaching to somebody's open project to run a test suite is exactly what this
project promises never to do.
"""

import math
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 控制台代码页不是我们能选的：中文 Windows 默认 cp936，标签里有 µ 之类字符。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

import asciiio  # noqa: E402
import originlab as ol  # noqa: E402

PASSED = 0
FAILED = []
SKIPPED = []


def ok(label, cond, detail=""):
    global PASSED
    if cond:
        PASSED += 1
    else:
        FAILED.append("%s %s" % (label, detail))
    print("%s %s%s" % ("PASS" if cond else "FAIL", label,
                       (" | " + str(detail)[:110]) if detail and not cond else ""))


def same(a, b):
    """Exact double equality, with nan/None handled as one concept."""
    if a is None or (isinstance(a, float) and a != a):
        return b is None or (isinstance(b, float) and b != b)
    if b is None or (isinstance(b, float) and b != b):
        return False
    if isinstance(a, str) or isinstance(b, str):
        return str(a) == str(b)
    return float(a) == float(b)


# --------------------------------------------------------------------- fixtures
#
# (label, file body, expected values for column 2, warnings that must be present)
CASES = [
    ("17 significant digits", "x\tv\n1\t0.1234567890123457\n2\t1.5\n",
     [0.1234567890123457, 1.5], []),
    ("small exponent", "x\tv\n1\t1.234567890123456e-7\n2\t2\n",
     [1.234567890123456e-7, 2.0], []),
    ("denormal-ish small", "x\tv\n1\t1e-300\n2\t2\n", [1e-300, 2.0], []),
    ("very large", "x\tv\n1\t1e300\n2\t2\n", [1e300, 2.0], []),
    ("near double max", "x\tv\n1\t9.99e307\n2\t2\n", [9.99e307, 2.0], []),
    ("negative zero", "x\tv\n1\t-0.0\n2\t1\n", [0.0, 1.0],
     []),
    ("plain integer", "x\tv\n1\t42\n2\t43\n", [42.0, 43.0], []),
    ("NA is missing", "x\tv\n1\tNA\n2\t2.5\n", [None, 2.5], []),
    ("dash is missing", "x\tv\n1\t-\n2\t2.5\n", [None, 2.5], []),
    ("empty cell is missing", "x\tv\n1\t\n2\t2.5\n", [None, 2.5], []),
    ("overflow is missing", "x\tv\n1\t1e400\n2\t2.5\n", [None, 2.5], ["超出浮点范围"]),
    ("thousands separator", "x\tv\n1\t1,234.5\n2\t2\n", [1234.5, 2.0], ["千分位"]),
    ("detection limit", "x\tv\n1\t<0.001\n2\t2\n", [0.001, 2.0], ["检测限"]),
    ("plus-minus", "x\tv\n1\t2.5 +/- 0.1\n2\t2\n", [2.5, 2.0], ["± 写法"]),
    ("paren negative", "x\tv\n1\t(500)\n2\t2\n", [-500.0, 2.0], ["用括号表示负数"]),
    ("fortran exponent", "x\tv\n1\t1.5d+00\n2\t2\n", [1.5, 2.0], []),
]

TEXT_CASES = [
    ("zero-padded codes stay text", "x\tlot\n1\t007\n2\t0123\n", ["007", "0123"]),
]


def write_fixture(path, body, encoding="utf-8"):
    with open(path, "w", encoding=encoding, newline="\n") as fh:
        fh.write(body)
    return path


def csv_col(path, index=1):
    """Second column of the CSV the bridge exported, as raw text."""
    import csv as _csv
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(_csv.reader(fh))
    return [row[index] for row in rows[1:]]


def main():
    tmp = tempfile.mkdtemp(prefix="origin_bridge_fidelity_")
    try:
        rows = ol._process_rows()
        if rows is None:
            print("SKIP  the process table is unavailable, so an Origin cannot be "
                  "checked safely here")
            return 0
        if any(r["window"] for r in rows):
            print("SKIP  this machine has a foreground Origin (yours). This suite will "
                  "not attach to it; close it or use another machine.")
            return 0

        # ------------------------------------------------------- numeric fidelity
        for label, body, want, want_warnings in CASES:
            src = write_fixture(os.path.join(tmp, "case.dat"), body)
            parsed = asciiio.parse(src)
            got = [v for v in parsed["columns"][1]["values"]]
            ok("asciiio reads %s" % label, len(got) == len(want) and
               all(same(a, b) for a, b in zip(got, want)), got)

            imported = ol.import_file(src)
            sheet = ol.read_sheet(imported["worksheet"], rows=10)
            values = sheet["sample"][sheet["columns"][1]["name"]]
            ok("Origin holds %s" % label,
               len(values) == len(want) and all(same(a, b) for a, b in zip(values, want)),
               (values, want))

            dest = os.path.join(tmp, "out.csv")
            exported = ol.read_sheet(imported["worksheet"], rows=1, path=dest)["exported"]
            text = csv_col(dest)
            ok("CSV round-trips %s" % label,
               exported["verified"] and len(text) == len(want)
               and all(same(float(t) if t else None, b) for t, b in zip(text, want)),
               (text, want))

            notes = " ".join(imported.get("warnings") or []) + " " + " ".join(
                sheet.get("warnings") or [])
            for needle in want_warnings:
                ok("import explains %s (%s)" % (label, needle), needle in notes,
                   imported.get("warnings"))

        # ---------------------------------------------------------- text fidelity
        for label, body, want in TEXT_CASES:
            src = write_fixture(os.path.join(tmp, "text.dat"), body)
            imported = ol.import_file(src)
            sheet = ol.read_sheet(imported["worksheet"], rows=10)
            values = sheet["sample"][sheet["columns"][1]["name"]]
            ok("%s" % label, [str(v) for v in values] == want, values)
            dest = os.path.join(tmp, "text.csv")
            ol.read_sheet(imported["worksheet"], rows=1, path=dest)
            ok("%s survives the CSV" % label, csv_col(dest) == want, csv_col(dest))

        # ------------------------------------------------------- encoding fidelity
        gbk = write_fixture(os.path.join(tmp, "gbk.dat"),
                            "温度\t电导\n1\t2\n3\t4\n", encoding="gbk")
        imported = ol.import_file(gbk)
        sheet = ol.read_sheet(imported["worksheet"], rows=5)
        ok("GBK column name reaches Origin intact",
           sheet["columns"][0]["name"] == "温度", sheet["columns"][0]["name"])
        ok("GBK units survive",
           sheet["columns"][1]["name"] == "电导", sheet["columns"][1]["name"])

        # ----------------------------------------------- long sweep, bit-for-bit
        n = 2000
        cols = {"i": [float(k) for k in range(n)],
                "f": [math.sin(k / 7.0) * 1e-3 for k in range(n)]}
        info = ol.write_columns(cols)
        sheet = ol.read_sheet(info["worksheet"], rows=0 if False else 1)
        # sample is bounded by `rows`, so read the whole column through the export
        dest = os.path.join(tmp, "sweep.csv")
        ol.read_sheet(info["worksheet"], rows=1, path=dest)
        text = csv_col(dest, 1)
        want = ["%.17g" % v for v in cols["f"]]
        exact = sum(1 for a, b in zip(text, want)
                    if float(a) == float(b))
        ok("%d-row double sweep: every value bit-identical" % n, exact == n,
           "%d/%d identical, first mismatch at %s" % (
               exact, n, next((i for i, (a, b) in enumerate(zip(text, want))
                               if float(a) != float(b)), "?")))
        ok("the 2000-row export reports its row count", sheet["rows"] == n, sheet["rows"])

        # ---------------------------------------------------- formula round-trip
        ws = ol.write_columns({"x": [1.0, 2.0, 3.0, 4.0]})
        ol.column_formula(ws["worksheet"], 2, "Col(1)*2.5+0.1", "derived", "u")
        got = ol.read_sheet(ws["worksheet"], rows=10)
        derived = got["sample"][got["columns"][1]["name"]]
        want = [1.0 * 2.5 + 0.1, 2.0 * 2.5 + 0.1, 3.0 * 2.5 + 0.1, 4.0 * 2.5 + 0.1]
        ok("a formula column holds exactly what LabTalk computed",
           all(same(a, b) for a, b in zip(derived, want)), (derived, want))
    finally:
        try:
            ol.exit_origin(force=True)
        except Exception:          # noqa: BLE001 - cleanup must not mask results
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILED:
        print("%d/%d fidelity checks passed" % (PASSED, PASSED + len(FAILED)))
        for f in FAILED:
            print("  FAILED:", f)
        return 1
    print("%d/%d fidelity checks passed" % (PASSED, PASSED))
    return 0


if __name__ == "__main__":
    sys.exit(main())