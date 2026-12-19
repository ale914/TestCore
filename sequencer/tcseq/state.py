"""Kept values: the values of the "Keep between runs" variables, saved automatically.

At the end of a run the final value of every persistent FileVars / BenchVars variable is written to a
small JSON file, separate from the sequence files and from bench.json: those keep the declared
values (configuration), the state file keeps what changes run after run (last serial, counters).
On load the kept values become the start values of the next run.

Location: TCSEQ_STATE, otherwise state/kept_values.json next to the program.
"""

from __future__ import annotations

import json
import os

from .model import coerce

STATE_PATH = os.path.abspath(os.environ.get("TCSEQ_STATE") or
                             os.path.join(os.path.dirname(os.path.dirname(__file__)), "state",
                                          "kept_values.json"))


def _stores(ws):
    """(section, key, variables): one per sequence file and one for the bench."""
    out = [("files", f.name, f.globals) for f in ws.files()]
    out.append(("bench", ws.bench.name, ws.bench.variables))
    return out


def save(ws, path=None):
    """Write the kept values of the persistent variables. Returns the path."""
    path = path or STATE_PATH
    data = {"files": {}, "bench": {}}
    for section, key, variables in _stores(ws):
        kept = {v.name: v.kept for v in variables if v.persistent and v.kept is not None}
        if kept:
            data[section][key] = kept
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    return path


def load(ws, path=None):
    """Apply the saved kept values to the persistent variables. Returns the names applied."""
    path = path or STATE_PATH
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    applied = []
    for section, key, variables in _stores(ws):
        saved = data.get(section, {}).get(key, {})
        scope = "FileVars" if section == "files" else "BenchVars"
        for v in variables:
            if v.persistent and v.name in saved:
                try:
                    v.kept = coerce(v.type, saved[v.name])
                    applied.append(f"{scope}.{v.name}")
                except (TypeError, ValueError, SyntaxError):
                    pass                     # type changed since: keep the declared value
    return applied
