"""User Python code modules for the Python step.

Modules are plain .py files in the modules folder (default: <project>/modules, or the folder in
the TCSEQ_MODULES environment variable). They belong to the user, not to TCSeq: station and product
logic (serial numbers, MES lookups, calculations) lives there and can be changed without touching
TCSeq. A module is reloaded automatically when its file changes.

Return convention for a function called by a Python step:
  - a dict      → each key can be mapped to a variable (Outputs)
  - other value → available as the output key "return"

TCSeq reads the function's interface from the file (describe()), so the Python step shows it and
pre-fills the bindings:
  - inputs: the parameters, with type hints (float/int → Number, str → String, bool → Boolean,
    list → Array) and defaults (a parameter without default is required);
  - outputs: the keys of the dict literals in the `return` statements, or "return";
  - descriptions: the docstring, Google style:

        def ramp_step(target: float, measured: float) -> dict:
            '''Next VSG power for the closed-loop ramp.

            Args:
                target: target power at pm1 [dBm]
                measured: power measured at pm1 [dBm]

            Returns:
                next (float): next VSG power [dBm]
            '''
"""

from __future__ import annotations

import ast
import importlib.util
import inspect
import os
import re
import sys
from dataclasses import dataclass, field

MODULES_DIR = os.path.abspath(os.environ.get("TCSEQ_MODULES") or
                              os.path.join(os.path.dirname(os.path.dirname(__file__)), "modules"))

_cache = {}     # name -> (mtime, module | ModuleError)
_trees = {}     # name -> ast of the loaded source (interface analysis, no linecache staleness)


class ModuleError(Exception):
    pass


def path_of(name: str) -> str:
    return os.path.join(MODULES_DIR, f"{name}.py")


def list_modules() -> list[str]:
    if not os.path.isdir(MODULES_DIR):
        return []
    return sorted(f[:-3] for f in os.listdir(MODULES_DIR)
                  if f.endswith(".py") and not f.startswith("_"))


def load(name: str):
    """Return the module, (re)loading it if the file changed. Raises ModuleError."""
    name = (name or "").strip()
    if not name:
        raise ModuleError("no module")
    p = path_of(name)
    try:
        mtime = os.stat(p).st_mtime_ns
    except OSError:
        raise ModuleError(f"module '{name}' not found in {MODULES_DIR}")
    hit = _cache.get(name)
    if hit and hit[0] == mtime:
        if isinstance(hit[1], ModuleError):
            raise hit[1]
        return hit[1]
    if MODULES_DIR not in sys.path:            # modules may import each other
        sys.path.insert(0, MODULES_DIR)
    spec = importlib.util.spec_from_file_location(f"tcseq_user.{name}", p)
    mod = importlib.util.module_from_spec(spec)
    dwb = sys.dont_write_bytecode
    sys.dont_write_bytecode = True      # no __pycache__ in the user's folder (and no watcher noise)
    try:
        spec.loader.exec_module(mod)
    except SyntaxError as e:
        err = ModuleError(f"{name}.py line {e.lineno}: {e.msg}")
        _cache[name] = (mtime, err)
        raise err
    except Exception as e:
        err = ModuleError(f"{name}.py failed to load: {type(e).__name__}: {e}")
        _cache[name] = (mtime, err)
        raise err
    finally:
        sys.dont_write_bytecode = dwb
    _cache[name] = (mtime, mod)
    try:
        with open(p, encoding="utf-8") as fh:
            _trees[name] = ast.parse(fh.read())
    except Exception:
        _trees.pop(name, None)
    return mod


def functions(name: str) -> dict:
    """Public functions defined in the module: {name: (signature, first doc line)}."""
    mod = load(name)
    out = {}
    for n, obj in vars(mod).items():
        if n.startswith("_") or not inspect.isfunction(obj) or obj.__module__ != mod.__name__:
            continue
        doc = (inspect.getdoc(obj) or "").strip().splitlines()
        out[n] = (f"{n}{inspect.signature(obj)}", doc[0] if doc else "")
    return out


def get_function(module: str, function: str):
    mod = load(module)
    fn = getattr(mod, (function or "").strip(), None)
    if not callable(fn) or (function or "").startswith("_"):
        raise ModuleError(f"{module}.{function} not found")
    return fn


def error(module: str, function: str | None = None) -> str | None:
    """Validation message for a module (and function), or None if fine."""
    try:
        if function is None:
            load(module)
        else:
            get_function(module, function)
    except ModuleError as e:
        return str(e)
    return None


def call(module: str, function: str, args=(), kwargs=None) -> dict:
    out = get_function(module, function)(*args, **(kwargs or {}))
    return out if isinstance(out, dict) else {"return": out}


# ---------------------------------------------------------------------------
# Function interface, read from the source file
# ---------------------------------------------------------------------------

@dataclass
class Port:
    name: str
    type: str = ""            # TCSeq type (Number/String/Boolean/Array) or "" = any
    description: str = ""
    default: object = None
    required: bool = False


@dataclass
class FuncInfo:
    module: str
    name: str
    summary: str = ""
    details: str = ""
    inputs: list = field(default_factory=list)
    outputs: list = field(default_factory=list)
    returns_dict: bool = False
    varargs: bool = False
    line: int = 0


_TYPES = {"float": "Number", "int": "Number", "number": "Number", "complex": "Number",
          "str": "String", "string": "String", "bool": "Boolean", "boolean": "Boolean",
          "list": "Array", "tuple": "Array", "sequence": "Array", "array": "Array"}
_SECTIONS = {"args": "in", "arguments": "in", "parameters": "in", "params": "in", "inputs": "in",
             "returns": "out", "return": "out", "outputs": "out", "yields": "skip", "raises": "skip",
             "example": "skip", "examples": "skip", "note": "skip", "notes": "skip"}
_SECTION_RE = re.compile(r"^(\w+)\s*:\s*$")
_ENTRY_RE = re.compile(r"^(\w+)\s*(?:\(([^)]*)\))?\s*:\s*(.*)$")


def ts_type(ann) -> str:
    if ann is None or ann is inspect.Parameter.empty:
        return ""
    s = ann if isinstance(ann, str) else getattr(ann, "__name__", str(ann))
    s = s.strip().lower().replace("typing.", "")
    s = re.split(r"[\[|]", s)[0].strip()
    return _TYPES.get(s, "")


def _type_of_value(v) -> str:
    if isinstance(v, bool):
        return "Boolean"
    if isinstance(v, (int, float)):
        return "Number"
    if isinstance(v, str):
        return "String"
    if isinstance(v, (list, tuple)):
        return "Array"
    return ""


def _parse_doc(doc: str):
    """Google-style docstring → (summary, details, {in: [(name, type, desc)]}, {out: …}, out_text)."""
    lines = (doc or "").splitlines()
    head, sections, cur, base = [], {"in": [], "out": []}, None, None
    out_text = []
    for raw in lines:
        m = _SECTION_RE.match(raw.strip())
        if m and m.group(1).lower() in _SECTIONS and (raw[:1] not in (" ", "\t")):
            cur, base = _SECTIONS[m.group(1).lower()], None
            continue
        if cur is None:
            head.append(raw)
            continue
        if cur == "skip" or not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip())
        e = _ENTRY_RE.match(raw.strip())
        if e and (base is None or indent <= base):
            base = indent if base is None else base
            sections[cur].append([e.group(1), (e.group(2) or "").strip(), e.group(3).strip()])
        elif sections[cur]:
            sections[cur][-1][2] = (sections[cur][-1][2] + " " + raw.strip()).strip()
        if cur == "out":
            out_text.append(raw.strip())
    text = "\n".join(head).strip()
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    summary = " ".join(paras[0].split()) if paras else ""
    details = "\n\n".join(" ".join(p.split()) for p in paras[1:])
    return summary, details, sections["in"], sections["out"], " ".join(out_text)


def _returns(fdef):
    """Keys of dict literals returned (outside nested defs), and whether a plain value is returned."""
    keys, plain = [], False

    def walk(node):
        nonlocal plain
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            if isinstance(ch, ast.Return) and ch.value is not None:
                v = ch.value
                if isinstance(v, ast.Dict):
                    for k in v.keys:
                        if isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value not in keys:
                            keys.append(k.value)
                elif not (isinstance(v, ast.Constant) and v.value is None):
                    plain = True
            walk(ch)
    walk(fdef)
    return keys, plain


def describe(module: str, function: str) -> FuncInfo:
    """Interface of module.function read from the file (signature, hints, docstring, returns)."""
    fn = get_function(module, function)
    function = function.strip()
    info = FuncInfo(module, function)
    summary, details, din, dout, out_text = _parse_doc(inspect.getdoc(fn) or "")
    info.summary, info.details = summary, details
    docs_in = {n: (t, d) for n, t, d in din}
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        for prm in sig.parameters.values():
            if prm.kind in (prm.VAR_POSITIONAL, prm.VAR_KEYWORD):
                info.varargs = True
                continue
            dt, dd = docs_in.get(prm.name, ("", ""))
            has_def = prm.default is not inspect.Parameter.empty
            typ = ts_type(prm.annotation) or ts_type(dt) or (_type_of_value(prm.default) if has_def else "")
            info.inputs.append(Port(prm.name, typ, dd, prm.default if has_def else None, not has_def))
    fdef = None
    tree = _trees.get(module.strip())
    if tree is not None:
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function:
                fdef = node
    keys, plain = _returns(fdef) if fdef is not None else ([], False)
    info.line = fdef.lineno if fdef is not None else 0
    ret_ann = sig.return_annotation if sig is not None else inspect.Signature.empty
    ret_is_dict = (ret_ann if isinstance(ret_ann, str) else getattr(ret_ann, "__name__", "")).lower() \
        .startswith("dict")
    doc_keys = [(n, t, d) for n, t, d in dout if n.lower() not in _TYPES]
    if keys or ret_is_dict or (doc_keys and not plain):
        info.returns_dict = True
        docs_out = {n: (t, d) for n, t, d in dout}
        for k in keys + [n for n, _, _ in doc_keys if n not in keys]:
            t, d = docs_out.get(k, ("", ""))
            info.outputs.append(Port(k, ts_type(t), d))
    elif plain or dout or out_text or (ret_ann not in (inspect.Signature.empty, None, "None")):
        typ = ts_type(ret_ann)
        desc = out_text
        if dout and dout[0][0].lower() in _TYPES:          # "str: the serial"
            typ = typ or _TYPES[dout[0][0].lower()]
            desc = dout[0][2]
        info.outputs.append(Port("return", typ, desc))
    return info


def try_describe(module: str, function: str):
    try:
        return describe(module, function)
    except ModuleError:
        return None
