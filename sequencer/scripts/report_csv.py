"""CSV report of one run, from the results database of TCSeq.

TCSeq runs it at the end of every run when the station names it (bench.json, "report"):

    python report_csv.py --db <results db> --run <run id> --out <folder>

It is an ordinary script, to be changed as needed: it only reads the database (tables run, tag,
result; see tcseq/db.py) and writes one file. What it prints goes to the TCSeq log.

The file: first the conditions of the test, one "key;value" per line (the run, then every Tag of
the run, then the instruments of the station, the corrections and the files they read), an empty line, then one line per measurement.
The separator is ";" (Excel with Italian settings); numbers keep the decimal point.
"""

import argparse
import csv
import json
import os
import re
import sqlite3

SEP = ";"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--run", type=int, required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    con = sqlite3.connect(a.db)
    con.row_factory = sqlite3.Row
    run = con.execute("SELECT * FROM run WHERE id = ?", (a.run,)).fetchone()
    if run is None:
        raise SystemExit(f"run {a.run} not found in {a.db}")
    meta = json.loads(run["meta"] or "{}")
    tags = con.execute("SELECT key, value FROM tag WHERE run_id = ? ORDER BY id", (a.run,)).fetchall()
    rows = con.execute("SELECT * FROM result WHERE run_id = ? ORDER BY id", (a.run,)).fetchall()

    # the loop context (f, iter, item …) becomes columns, in order of appearance
    ctx_keys = []
    ctxs = []
    for r in rows:
        c = json.loads(r["ctx"] or "{}")
        ctxs.append(c)
        for k in c:
            if k not in ctx_keys:
                ctx_keys.append(k)

    serial = re.sub(r"[^\w.-]", "_", run["serial"] or "noserial")
    day = (run["started"] or "")[:10]
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"{day}_run{a.run}_{serial}.csv")

    with open(path, "w", newline="", encoding="utf-8-sig") as fh:      # BOM: Excel reads UTF-8
        w = csv.writer(fh, delimiter=SEP)
        head = [("run", run["id"]), ("kind", run["kind"]), ("serial", run["serial"] or ""),
                ("station", run["station"]), ("operator", run["operator"]),
                ("started", run["started"]), ("ended", run["ended"]), ("outcome", run["outcome"]),
                ("pass", run["n_pass"]), ("fail", run["n_fail"]), ("error", run["n_error"]),
                ("entry", meta.get("entry", ""))]
        for name, f in (meta.get("files") or {}).items():
            head.append((f"file {name}", f.get("sha1", "")))
        for t in tags:                              # the same key twice: the last one counts
            head = [h for h in head if h[0] != t["key"]] + [(t["key"], t["value"])]
        for i in meta.get("instruments") or []:
            head.append((f"instrument {i['name']}", i.get("driver", "")))
        for name, formula in (meta.get("corrections") or {}).items():
            head.append((f"correction {name}", formula))
        for f, sha in (meta.get("correction_files") or {}).items():
            head.append((f"correction file {f}", sha))
        for k, v in head:
            w.writerow([k, "" if v is None else v])
        w.writerow([])
        w.writerow(ctx_keys + ["name", "value", "unit", "check", "low", "high", "nominal", "tol",
                               "expected", "status", "correction", "sequence", "step", "time"])
        for r, c in zip(rows, ctxs):
            value = r["value"] if r["value"] is not None else (r["text"] or "")
            w.writerow([c.get(k, "") for k in ctx_keys] +
                       [r["name"], value, r["unit"] or "", r["check_"] or "",
                        _n(r["low"]), _n(r["high"]), _n(r["nominal"]), _n(r["tol"]),
                        r["expected"] or "", r["status"], r["corr"] or "", r["seq"], r["step"], r["t"]])
    print(f"report: {path} ({len(rows)} measurements, {len(tags)} tags)")


def _n(v):
    return "" if v is None else v


if __name__ == "__main__":
    main()
