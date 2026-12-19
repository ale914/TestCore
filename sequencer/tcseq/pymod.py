"""User Python code modules for the Python step.

Modules are plain .py files in the modules folder (default: <project>/modules, or the folder in
the TCSEQ_MODULES environment variable). They belong to the user, not to TCSeq: bench and product
logic (serial numbers, MES lookups, calculations) lives there and can be changed without touching
TCSeq. The functions run in a process of their own, with the interpreter of the bench (pyhost.py).
Here the files are only read, never executed: the editor does not need the packages they import.

Return convention for a function called by a Python step:
  - a dict      → each key can be mapped to a variable (Outputs)
  - other value → available as the output key "return"

TCSeq reads the function's interface from the file (describe()), so the Python step shows it and
pre-fills the bindings:
  - inputs: the parameters, with type hints (float/int → Number, str → String, bool → Boolean,
    list → List) and defaults (a parameter without default is required);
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
import os
import re
from dataclasses import dataclass, field

MODULES_DIR = os.path.abspath(os.environ.get("TCSEQ_MODULES") or
                              os.path.join(os.path.dirname(os.path.dirname(__file__)), "modules"))

_cache = {}     # name -> (mtime, {function: ast node} | ModuleError)


class ModuleError(Exception):
    pass


def path_of(name: str) -> str:
    return os.path.join(MODULES_DIR, f"{name}.py")


def list_modules() -> list[str]:
    if not os.path.isdir(MODULES_DIR):
        return []
    return sorted(f[:-3] for f in os.listdir(MODULES_DIR)
                  if f.endswith(".py") and not f.startswith("_"))


def load(name: str) -> dict:
    """The public functions of the module, {name: ast node}, read again if the file changed: the
    `def` at the top level of the file. The file is never executed here. Raises ModuleError."""
    name = (name or "").strip()
    if not name:
        raise ModuleError("no module")
    p = path_of(name)
    try:
        mtime = os.stat(p).st_mtime_ns
    except OSError:
        raise ModuleError(f"module '{name}' not found in {MODULES_DIR}")
    hit = _cache.get(name)
    if not hit or hit[0] != mtime:
        try:
            with open(p, "rb") as fh:
                tree = ast.parse(fh.read())
            hit = (mtime, {n.name: n for n in tree.body
                           if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")})
        except SyntaxError as e:
            hit = (mtime, ModuleError(f"{name}.py line {e.lineno}: {e.msg}"))
        except (OSError, ValueError) as e:
            hit = (mtime, ModuleError(f"{name}.py cannot be read: {e}"))
        _cache[name] = hit
    if isinstance(hit[1], ModuleError):
        raise hit[1]
    return hit[1]


def functions(name: str) -> dict:
    """Public functions defined in the module: {name: (signature, first doc line)}."""
    out = {}
    for n, fdef in load(name).items():
        doc = (ast.get_docstring(fdef) or "").strip().splitlines()
        ret = f" -> {ast.unparse(fdef.returns)}" if fdef.returns else ""
        out[n] = (f"{n}({ast.unparse(fdef.args)}){ret}", doc[0] if doc else "")
    return out


def get_function(module: str, function: str):
    fdef = load(module).get((function or "").strip())
    if fdef is None:
        raise ModuleError(f"{module}.{function} not found")
    return fdef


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


# ---------------------------------------------------------------------------
# Function interface, read from the source file
# ---------------------------------------------------------------------------

@dataclass
class Port:
    name: str
    type: str = ""            # TCSeq type (Number/String/Boolean/List) or "" = any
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
          "list": "List", "tuple": "List", "sequence": "List", "array": "List"}
_SECTIONS = {"args": "in", "arguments": "in", "parameters": "in", "params": "in", "inputs": "in",
             "returns": "out", "return": "out", "outputs": "out", "yields": "skip", "raises": "skip",
             "example": "skip", "examples": "skip", "note": "skip", "notes": "skip"}
_SECTION_RE = re.compile(r"^(\w+)\s*:\s*$")
_ENTRY_RE = re.compile(r"^(\w+)\s*(?:\(([^)]*)\))?\s*:\s*(.*)$")


class Source(str):
    """A default that is not a constant (e.g. math.pi): shown as it is written."""
    def __repr__(self):
        return str(self)


def ts_type(text) -> str:
    """TCSeq type of a type hint, or of the type written in a docstring."""
    s = (text or "").strip().strip("'\"").lower().replace("typing.", "")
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
        return "List"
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
    fdef = get_function(module, function)
    info = FuncInfo(module, function.strip(), line=fdef.lineno)
    summary, details, din, dout, out_text = _parse_doc(ast.get_docstring(fdef) or "")
    info.summary, info.details = summary, details
    docs_in = {n: (t, d) for n, t, d in din}
    a = fdef.args
    info.varargs = a.vararg is not None or a.kwarg is not None
    pos = a.posonlyargs + a.args
    defaults = [None] * (len(pos) - len(a.defaults)) + a.defaults + a.kw_defaults
    for arg, default in zip(pos + a.kwonlyargs, defaults):
        dt, dd = docs_in.get(arg.arg, ("", ""))
        value = None
        if default is not None:
            try:
                value = ast.literal_eval(default)
            except ValueError:
                value = Source(ast.unparse(default))
        typ = ts_type(ast.unparse(arg.annotation)) if arg.annotation else ""
        typ = typ or ts_type(dt) or ("" if isinstance(value, Source) else _type_of_value(value))
        info.inputs.append(Port(arg.arg, typ, dd, value, default is None))
    keys, plain = _returns(fdef)
    ret = ast.unparse(fdef.returns).strip("'\"") if fdef.returns else ""
    ret_is_dict = ret.lower().replace("typing.", "").startswith("dict")
    doc_keys = [(n, t, d) for n, t, d in dout if n.lower() not in _TYPES]
    if keys or ret_is_dict or (doc_keys and not plain):
        info.returns_dict = True
        docs_out = {n: (t, d) for n, t, d in dout}
        for k in keys + [n for n, _, _ in doc_keys if n not in keys]:
            t, d = docs_out.get(k, ("", ""))
            info.outputs.append(Port(k, ts_type(t), d))
    elif plain or dout or out_text or ret not in ("", "None"):
        typ = ts_type(ret)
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
