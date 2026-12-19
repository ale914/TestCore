"""Results database: one SQLite file per bench, three tables, the same for every kind of test.

    run      one row per execution (UUT run with the flow, or a debug run of a sequence)
    result   one row per value recorded by a Test step (a list gives one row per item); the value
             is the corrected one when the step has a correction (column corr says which)
    message  Log steps, step errors, interactive actions, steps not executed because of the run mode
    tag      Tag steps: key = value about the run (operator, notes, ambient temperature, FW …)

The kind of test is just the `check_` column of a result: there is no table per test type.
Loop context and run metadata are JSON (the loop variables differ from sequence to sequence):
    SELECT name, value, json_extract(ctx, '$.f') AS f FROM result WHERE status = 'FAIL'

Location: TCSEQ_DB, otherwise data/tcseq.db next to the program. Rows are committed as they are
written, so a crash keeps everything recorded up to that point.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import sqlite3

DB_PATH = os.path.abspath(os.environ.get("TCSEQ_DB") or
                          os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "tcseq.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS run (
  id         INTEGER PRIMARY KEY,
  kind       TEXT,      -- uut | sequence | steps
  serial     TEXT,      -- NULL for debug runs
  bench      TEXT,
  operator   TEXT,
  started    TEXT,
  ended      TEXT,
  outcome    TEXT,      -- Passed | Failed | Error | Terminated
  n_pass     INTEGER, n_fail INTEGER, n_error INTEGER, n_recorded INTEGER, n_forced INTEGER,
  meta       TEXT       -- JSON: file versions, configuration, instruments, entry point
);
CREATE TABLE IF NOT EXISTS result (
  id         INTEGER PRIMARY KEY,
  run_id     INTEGER REFERENCES run(id),
  seq        TEXT, step TEXT, step_id TEXT,
  name       TEXT,      -- measurement name
  value      REAL,      -- numbers (booleans as 0/1)
  text       TEXT,      -- non numeric values
  unit       TEXT,
  check_     TEXT,      -- GELE, LE, EQ, CONTAINS, TRUE, LOG, ...
  low REAL, high REAL, nominal REAL, tol REAL, expected TEXT,
  status     TEXT,      -- PASS | FAIL | RECORDED | SKIPPED
  run_mode   TEXT,      -- Normal | Skip | Force Pass | Force Fail | Interactive (run while paused)
  ctx        TEXT,      -- JSON: loop variables, iter, item
  t          TEXT,
  corr       TEXT       -- correction applied to value, e.g. "sa_in @ 900000000" (NULL: none)
);
CREATE TABLE IF NOT EXISTS message (
  id         INTEGER PRIMARY KEY,
  run_id     INTEGER REFERENCES run(id),
  seq        TEXT, step TEXT, step_id TEXT,
  level      TEXT,      -- info | warn | error
  text       TEXT,
  run_mode   TEXT,
  ctx        TEXT,
  t          TEXT
);
CREATE TABLE IF NOT EXISTS tag (
  id         INTEGER PRIMARY KEY,
  run_id     INTEGER REFERENCES run(id),
  key        TEXT,      -- the same key twice: two rows, the last one counts
  value      TEXT,
  t          TEXT
);
CREATE INDEX IF NOT EXISTS tag_run ON tag(run_id);
CREATE INDEX IF NOT EXISTS result_run ON result(run_id);
CREATE INDEX IF NOT EXISTS message_run ON message(run_id);
"""


def now():
    return _dt.datetime.now().isoformat(timespec="milliseconds")


def _json(v):
    return json.dumps(v, ensure_ascii=False, default=str) if v else None


class Recorder:
    """Writes runs, results and messages. The engine calls it; it knows nothing about Qt."""

    def __init__(self, path=None):
        self.path = path or DB_PATH
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        # used by the thread of the engine (worker.py), one thread at a time
        self.con = sqlite3.connect(self.path, check_same_thread=False)
        self.con.executescript(SCHEMA)
        self.con.commit()

    def begin(self, kind, bench, operator, meta):
        cur = self.con.execute(
            "INSERT INTO run(kind, bench, operator, started, meta) VALUES (?,?,?,?,?)",
            (kind, bench, operator, now(), _json(meta)))
        self.con.commit()
        return cur.lastrowid

    def set_serial(self, run_id, serial):
        self.con.execute("UPDATE run SET serial = ? WHERE id = ?", (serial, run_id))
        self.con.commit()

    def end(self, run_id, outcome, uut):
        self.con.execute(
            "UPDATE run SET ended=?, outcome=?, n_pass=?, n_fail=?, n_error=?, n_recorded=?, n_forced=? "
            "WHERE id=?", (now(), outcome, uut["PASS"], uut["FAIL"], uut["Error"], uut["Recorded"],
                           uut["forced"], run_id))
        self.con.commit()

    def result(self, run_id, r):
        v = r.get("value")
        num = float(v) if isinstance(v, (int, float)) else None          # bool is an int: 0/1
        text = None if num is not None or v is None else str(v)
        self.con.execute(
            "INSERT INTO result(run_id, seq, step, step_id, name, value, text, unit, check_, low, high,"
            " nominal, tol, expected, status, run_mode, ctx, t, corr)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, r["seq"], r["step"], r["sid"], r["name"], num, text, r.get("unit") or None,
             r.get("comp") or None, r.get("low"), r.get("high"), r.get("nominal"), r.get("tol"),
             r.get("expected"), "RECORDED" if r["status"] == "—" else r["status"],
             r.get("run_mode", "Normal"), _json(r.get("ctx_d")), now(), r.get("corr") or None))
        self.con.commit()

    def message(self, run_id, m):
        self.con.execute(
            "INSERT INTO message(run_id, seq, step, step_id, level, text, run_mode, ctx, t)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, m.get("seq"), m.get("step"), m.get("sid"), m["level"], m["text"],
             m.get("run_mode", "Normal"), _json(m.get("ctx_d")), now()))
        self.con.commit()

    def tag(self, run_id, key, value):
        self.con.execute("INSERT INTO tag(run_id, key, value, t) VALUES (?,?,?,?)",
                         (run_id, key, value, now()))
        self.con.commit()

    def close(self):
        self.con.close()
