"""Corrections of measured values, declared once in the bench.

A correction is a formula with a name. `value` is the value read, `x` is what the step writes in
"Correction at" (the frequency for RF losses, the current for the drop on a cable, …):

    "corrections": {
      "sa_in":   "value - s21(x, 's2p/cable_B.s2p', 's2p/att_20dB.s2p', 's2p/preamp.s2p')",
      "vdd_sense": "value + 0.12 * x"
    }

The step chooses the correction (default none) and writes x: `Locals.f`, `2*Locals.f` for the
second harmonic. A list is corrected item by item (x: one value, or a list of the same length).

Functions for the formulas (usable in any expression too):
    s21(f, file, …)  sum of the S21 of the files at frequency f [Hz], in dB (a loss is negative)
    table(file, x)   a two-column text file (x y), linear interpolation
Files are read once and kept (reloaded if they change). A relative path is in the data folder
(TCSEQ_DATA, default data/). Out of the range of a file is an error, never an extrapolation.
"""

from __future__ import annotations

import ast
import bisect
import hashlib
import math
import os

DATA_DIR = os.path.abspath(os.environ.get("TCSEQ_DATA") or
                           os.path.join(os.path.dirname(os.path.dirname(__file__)), "data"))

_cache = {}          # full path -> (mtime, xs, ys)
FILE_FUNCS = ("s21", "table")


def data_path(path):
    return path if os.path.isabs(path) else os.path.join(DATA_DIR, path)


def _interp(path, xs, ys, x):
    x = float(x)
    if not xs:
        raise ValueError(f"{path}: no data")
    if x < xs[0] or x > xs[-1]:
        raise ValueError(f"{format(x, 'g')} outside {os.path.basename(path)} "
                         f"({format(xs[0], 'g')} … {format(xs[-1], 'g')})")
    i = bisect.bisect_left(xs, x)
    if xs[i] == x:
        return ys[i]
    x0, x1, y0, y1 = xs[i - 1], xs[i], ys[i - 1], ys[i]
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0)


def _load(path, parser):
    full = data_path(path)
    try:
        mt = os.path.getmtime(full)
    except OSError:
        raise ValueError(f"file not found: {path}")
    hit = _cache.get(full)
    if hit and hit[0] == mt:
        return hit[1], hit[2]
    with open(full, encoding="utf-8-sig") as fh:
        pts = parser(fh.read(), path)
    pts.sort()
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    _cache[full] = (mt, xs, ys)
    return xs, ys


_UNITS = {"HZ": 1.0, "KHZ": 1e3, "MHZ": 1e6, "GHZ": 1e9}


def parse_s2p(text, name="s2p"):
    """Touchstone v1, two ports: [(frequency Hz, S21 dB)]. Option line `# <unit> S <DB|MA|RI> R <z>`
    (default GHz MA); `!` starts a comment; the values of a frequency may span several lines."""
    unit, fmt = 1e9, "MA"
    nums = []
    for line in text.splitlines():
        line = line.split("!", 1)[0].strip()
        if not line:
            continue
        if line.startswith("#"):
            for w in line[1:].upper().split():
                if w in _UNITS:
                    unit = _UNITS[w]
                elif w in ("DB", "MA", "RI"):
                    fmt = w
            continue
        if line.startswith("["):
            raise ValueError(f"{name}: Touchstone v2 is not supported")
        try:
            nums += [float(w) for w in line.split()]
        except ValueError:
            raise ValueError(f"{name}: not a number in «{line}»")
    if len(nums) % 9:
        raise ValueError(f"{name}: a two-port file has 9 values per frequency")
    out = []
    for k in range(0, len(nums), 9):
        f, a, b = nums[k], nums[k + 3], nums[k + 4]          # f S11 S11 S21 S21 S12 S12 S22 S22
        if fmt == "DB":
            db = a
        else:
            mag = abs(a) if fmt == "MA" else math.hypot(a, b)
            if mag <= 0:
                raise ValueError(f"{name}: S21 = 0 at {f * unit:g} Hz")
            db = 20 * math.log10(mag)
        out.append((f * unit, db))
    return out


def parse_table(text, name="table"):
    """Two numbers per line (separated by spaces, tabs, ',' or ';'); '#' starts a comment."""
    out = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].replace(";", " ").replace(",", " ").strip()
        if not line:
            continue
        w = line.split()
        try:
            out.append((float(w[0]), float(w[1])))
        except (ValueError, IndexError):
            raise ValueError(f"{name}: expected two numbers in «{line}»")
    return out


def s21(f, *files):
    """Sum of the S21 [dB] of the files at frequency f [Hz]."""
    if not files:
        raise ValueError("s21(f, file, …): no file")
    return sum(_interp(p, *_load(p, parse_s2p), f) for p in files)


def table(path, x):
    """y at x from a two-column file, linear interpolation."""
    return _interp(path, *_load(path, parse_table), x)


# --- formulas -------------------------------------------------------------------------------

def formula_error(text, funcs):
    """An error message for a correction formula, or None."""
    if not (text or "").strip():
        return "empty formula"
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError as e:
        return f"syntax: {e.msg}"
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
                             ast.Attribute, ast.Subscript)):
            return "only value, x, numbers, strings and functions"
        if isinstance(node, ast.Call) and not (isinstance(node.func, ast.Name) and node.func.id in funcs):
            return "function call not allowed"
        if isinstance(node, ast.Name):
            if node.id in ("value", "x"):
                used.add(node.id)
            elif node.id not in funcs:
                return f"unknown name '{node.id}' (use value and x)"
    if "value" not in used:
        return "the formula does not use value"
    return None


def uses_x(text):
    try:
        return any(isinstance(n, ast.Name) and n.id == "x" for n in ast.walk(ast.parse(text.strip(), mode="eval")))
    except SyntaxError:
        return False


def files_of(text):
    """The files a formula reads (string arguments of s21 / table)."""
    out = []
    try:
        tree = ast.parse((text or "").strip(), mode="eval")
    except SyntaxError:
        return out
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in FILE_FUNCS:
            for a in n.args:
                if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value not in out:
                    out.append(a.value)
    return out


def file_sha1(path):
    try:
        with open(data_path(path), "rb") as fh:
            return hashlib.sha1(fh.read()).hexdigest()[:12]
    except OSError:
        return "missing"


def apply(formula, value, x, funcs):
    """The corrected value: a number, or a list corrected item by item."""
    code = compile(formula.strip(), "<correction>", "eval")
    one = lambda v, xx: float(eval(code, {"__builtins__": {}}, {**funcs, "value": float(v), "x": xx}))
    if isinstance(value, list):
        if isinstance(x, (list, tuple)):
            if len(x) != len(value):
                raise ValueError(f"{len(value)} values but {len(x)} values of x")
            return [one(v, xx) for v, xx in zip(value, x)]
        return [one(v, x) for v in value]
    if isinstance(x, (list, tuple)):
        raise ValueError("x is a list but the value is a single number")
    return one(value, x)
