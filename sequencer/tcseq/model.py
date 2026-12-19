"""TCSeq data model: sequence files, sequences, steps, declared variables.

Everything here is plain Python (no Qt) so it can be reused by a real engine.
"""

from __future__ import annotations

import ast
import copy
import json
import re
import uuid
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Variables
# ---------------------------------------------------------------------------

SCOPES = ("Params", "Locals", "FileVars", "BenchVars")
# Read-only names of TestCore, set by TCSeq: the trip of a guard, until the sequence confirms it
# (BCLEAR) or the bench is released.
TC_NAMES = ("tripped", "trip")
VAR_TYPES = ("Number", "String", "Boolean", "List")
GROUPS = ("Setup", "Main", "Cleanup")


@dataclass
class Variable:
    scope: str           # Params | Locals | FileVars | BenchVars
    name: str
    type: str = "Number"
    value: object = 0.0  # initial value (declaration default)
    direction: str = "in"  # only meaningful for Params: in | out
    required: bool = False   # Params "in": the caller must bind it (no default used)
    description: str = ""    # Params: shown to the caller
    persistent: bool = False  # FileVars/BenchVars: kept between runs (state/kept_values.json)
    kept: object = field(default=None, compare=False, repr=False)   # value kept from the last run

    def to_dict(self):
        d = {"name": self.name, "type": self.type, "value": self.value}
        if self.scope == "Params":
            d["direction"] = self.direction
            d["required"] = self.required
            d["description"] = self.description
        if self.persistent and self.scope in ("FileVars", "BenchVars"):
            d["persistent"] = True
        return d

    @staticmethod
    def from_dict(scope, d):
        return Variable(scope, d["name"], d.get("type", "Number"),
                        d.get("value", default_value(d.get("type", "Number"))),
                        d.get("direction", "in"), bool(d.get("required", False)),
                        d.get("description", ""), bool(d.get("persistent", False)))


def start_value(v):
    """Value a variable starts a run with: the one kept from the last run, else the declared one."""
    return v.kept if v.persistent and v.kept is not None else v.value


def default_value(vtype):
    return {"Number": 0.0, "String": "", "Boolean": False, "List": []}[vtype]


def coerce(vtype, value):
    """Convert a value to the declared type. Raises ValueError."""
    if vtype == "Number":
        if isinstance(value, bool):
            return float(value)
        return float(value)
    if vtype == "String":
        return "" if value is None else str(value)
    if vtype == "Boolean":
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "si", "sì")
        return bool(value)
    if vtype == "List":
        if isinstance(value, str):
            value = ast.literal_eval(value)
        return list(value)
    raise ValueError(f"unknown type {vtype}")


def parse_value_text(vtype, text):
    """Parse user-typed text for a declared type."""
    text = text.strip()
    if vtype == "String":
        return text
    if vtype == "List":
        return coerce("List", text or "[]")
    if vtype == "Boolean":
        return coerce("Boolean", text)
    return float(ast.literal_eval(text)) if text else 0.0


def format_value(v):
    if isinstance(v, bool):
        return "True" if v else "False"
    if isinstance(v, (float, int)):
        v = float(v)
        if v != 0 and (abs(v) >= 1e5 or abs(v) < 1e-3):
            import math as _m
            e = int(_m.floor(_m.log10(abs(v)) / 3) * 3)
            return f"{v / 10 ** e:.6g}e{e}"
        return f"{v:.6g}"
    if isinstance(v, list):
        return "[" + ", ".join(format_value(x) for x in v) + "]"
    if isinstance(v, str):
        return v
    return str(v)


# ---------------------------------------------------------------------------
# Step types
# ---------------------------------------------------------------------------
# Field kinds: text, expr, var, var_opt, instr, resource, seq, hook,
#              choice:<a|b>, bool, params_map, outputs_map, fmt (text with {expr}),
#              corr (none or a correction of the bench), corr_at (the x of the correction)

STEP_TYPES = {
    # TestCore session (usually in the flow: BenchSetup / BenchCleanup).
    # Take = BTAKE (this TCSeq becomes the controller of the whole bench), Release = BRELEASE
    # (every instrument safe, bench free). There is no per-instrument claim.
    "Take": {"cat": "hw", "fields": []},
    "Init": {"cat": "hw", "fields": [("instruments", "Instruments", "instr_list"),
                                       ("config", "Config file", "text")]},
    "Release": {"cat": "hw", "fields": []},
    # Any command line of TestCore, as typed in the console: arm a guard (IWATCH … DO …),
    # confirm a trip (BCLEAR), … The reply can go to a variable.
    "Command": {"cat": "hw", "fields": [("line", "Command line", "fmt"),
                                          ("target", "Store in", "var_opt")]},
    # hardware (TestCore)
    "Write": {"cat": "hw", "fields": [
        ("instrument", "Instrument", "instr"),
        ("resource", "Resource", "resource"),
        ("value", "Value", "expr")]},
    "Read": {"cat": "hw", "fields": [
        ("instrument", "Instrument", "instr"),
        ("resource", "Resource", "resource"),
        ("corr", "Correction", "corr"),
        ("corr_at", "Correction at", "corr_at"),
        ("target", "Store in", "var")]},
    "Raw": {"cat": "hw", "fields": [
        ("instrument", "Instrument", "instr"),
        ("command", "Raw command", "text"),
        ("target", "Store in", "var_opt")]},
    # Test: read a value, record it in the DB and, with a check, judge it (PASS / FAIL)
    "Test": {"cat": "meas", "fields": [
        ("result", "Measurement", "text"),
        ("mode", "Source", "choice:Resource|Raw|Expression"),
        ("instrument", "Instrument", "instr"),
        ("resource", "Resource", "resource"),
        ("command", "Raw command", "text"),
        ("expr", "Value", "expr"),
        ("corr", "Correction", "corr"),
        ("corr_at", "Correction at", "corr_at"),
        ("unit", "Unit", "text"),
        ("comp", "Check", "comp"),
        ("low", "Low limit", "expr_opt"),
        ("high", "High limit", "expr_opt"),
        ("nominal", "Nominal", "expr_opt"),
        ("tol", "Tolerance", "expr_opt"),
        ("expected", "Expected", "expr"),
        ("ignore_case", "Ignore case", "bool"),
        ("target", "Store in", "var_opt")]},
    # data / logic
    "Assign": {"cat": "data", "fields": [
        ("target", "Variable", "var"),
        ("expr", "Expression", "code")]},
    "Python": {"cat": "data", "fields": [
        ("module", "Module", "module"),
        ("function", "Function", "function"),
        ("inputs", "Inputs", "py_inputs"),
        ("outputs", "Outputs", "py_outputs"),
        ("timeout", "Timeout [s]", "expr_opt")]},
    # flow
    "For": {"cat": "flow", "fields": [
        ("var", "Variable", "var"),
        ("start", "From", "expr"),
        ("stop", "To", "expr"),
        ("step", "Increment", "expr")]},
    "ForEach": {"cat": "flow", "fields": [
        ("var", "Variable", "var"),
        ("items", "List", "expr")]},
    "While": {"cat": "flow", "fields": [("cond", "Condition", "code")]},
    "If": {"cat": "flow", "fields": [("cond", "Condition", "code")]},
    "Else": {"cat": "flow", "fields": []},
    "End": {"cat": "flow", "fields": []},
    "Exit Loop": {"cat": "flow", "fields": []},
    # calls
    "Sub Sequence": {"cat": "call", "fields": [
        ("sequence", "Sequence", "seq"),
        ("params", "Parameters", "params_map")]},
    "Hook": {"cat": "call", "flow_only": True, "fields": [
        ("hook", "Hook", "hook"),
        ("params", "Parameters", "params_map")]},
    # misc
    "Wait": {"cat": "misc", "fields": [("seconds", "Seconds", "expr")]},
    "Message": {"cat": "misc", "fields": [
        ("text", "Text", "fmt"),
        ("buttons", "Buttons", "choice:OK|OK/Cancel"),
        ("target", "Store in", "var_opt"),
        ("default", "Proposed input", "expr_opt")]},
    "Log": {"cat": "misc", "fields": [("text", "Text", "fmt")]},
    # A piece of information about the run, in the DB (table tag): operator, notes, ambient
    # temperature, firmware versions… Read by the report script.
    "Tag": {"cat": "misc", "fields": [("key", "Tag", "text"), ("value", "Value", "expr")]},
    # does nothing: a note in the sequence. The name is the comment.
    "Comment": {"cat": "misc", "fields": [("details", "Details", "text")]},
    "DB Open": {"cat": "db", "flow_only": True, "fields": [
        ("serial", "UUT serial", "expr")]},
    "DB Close": {"cat": "db", "flow_only": True, "fields": [
        ("status", "Run outcome", "expr")]},
}


BLOCK_START = ("For", "ForEach", "While", "If")
LOOPS = ("For", "ForEach", "While")
HOOKS = ("BenchSetup", "BeforeUUT", "Entry", "AfterUUT", "BenchCleanup")
LOOPABLE = ("Write", "Read", "Raw", "Test", "Assign", "Python", "Wait", "Log")
LOOP_MODES = ("None", "Fixed count", "Until pass", "Until fail")
# Run mode: Skip / Force Pass / Force Fail do not execute the step.
RUN_MODES = ("Normal", "Skip", "Force Pass", "Force Fail")
# What a step error does. Stop: the sequence's Cleanup runs and the error goes up to the caller,
# so by default an error ends the run (a FAIL is not an error). No dialog, ever.
ON_ERROR = ("Stop", "Continue")


def run_modes_for(stype):
    """Flow steps can only be skipped (a skipped For/If skips its block); Else/End follow their block."""
    if stype in ("Else", "End", "Comment"):
        return ("Normal",)
    if stype in BLOCK_START or stype == "Exit Loop":
        return ("Normal", "Skip")
    return RUN_MODES

COMMON_DEFAULTS = {"precondition": "", "on_error": "Stop", "comment": "",
                   "loop": "None", "loop_count": "10"}

TYPE_DEFAULTS = {
    "Init": {"instruments": "*", "config": ""},
    "Command": {"line": "", "target": ""},
    "Write": {"instrument": "", "resource": "", "value": "0"},
    "Read": {"instrument": "", "resource": "", "corr": "none", "corr_at": "", "target": ""},
    "Raw": {"instrument": "", "command": "*IDN?", "target": ""},
    "Test": {"result": "meas", "instrument": "", "mode": "Resource",
             "resource": "", "command": "", "expr": "", "corr": "none", "corr_at": "",
             "unit": "", "comp": "GELE",
             "low": "", "high": "", "nominal": "", "tol": "", "expected": '""',
             "ignore_case": False, "target": ""},
    "Assign": {"target": "", "expr": "0"},
    "Python": {"module": "rf_utils", "function": "", "inputs": {}, "outputs": {}, "timeout": ""},
    "For": {"var": "", "start": "0", "stop": "10", "step": "1"},
    "ForEach": {"var": "", "items": "[]"},
    "While": {"cond": "False"},
    "If": {"cond": "True"},
    "Sub Sequence": {"sequence": "", "params": {}},
    "Hook": {"hook": "Entry", "params": {}},
    "Wait": {"seconds": "1"},
    "Message": {"text": "", "buttons": "OK", "target": "", "default": ""},
    "Log": {"text": ""},
    "Tag": {"key": "", "value": '""'},
    "Comment": {"details": ""},
    "DB Open": {"serial": "FileVars.serial"},
    "DB Close": {"status": "uut_outcome()"},
}


def new_id():
    return uuid.uuid4().hex[:8]


@dataclass
class Step:
    type: str
    name: str = ""
    props: dict = field(default_factory=dict)
    run_mode: str = "Normal"         # Normal | Skip | Force Pass | Force Fail
    breakpoint: bool = False
    id: str = field(default_factory=new_id)
    bp_cond: str = ""                # the breakpoint stops only when this expression is true

    @staticmethod
    def make(stype, name=None, **props):
        p = dict(COMMON_DEFAULTS)
        p.update(copy.deepcopy(TYPE_DEFAULTS.get(stype, {})))
        p.update(props)
        return Step(stype, name if name is not None else default_name(stype), p)

    def to_dict(self):
        d = {"id": self.id, "type": self.type, "name": self.name,
             "props": self.props}
        if self.run_mode != "Normal":
            d["run_mode"] = self.run_mode
        if self.breakpoint:
            d["breakpoint"] = True
        if self.bp_cond:
            d["bp_cond"] = self.bp_cond
        return d

    @staticmethod
    def from_dict(d):
        stype = d["type"]
        p = dict(COMMON_DEFAULTS)
        p.update(copy.deepcopy(TYPE_DEFAULTS.get(stype, {})))
        p.update(d.get("props", {}))
        return Step(stype, d.get("name", ""), p, d.get("run_mode", "Normal"),
                    d.get("breakpoint", False), d.get("id") or new_id(),
                    d.get("bp_cond", ""))


def default_name(stype):
    return {"Else": "Else", "End": "End", "Comment": "New comment"}.get(stype, stype)


@dataclass
class Sequence:
    name: str
    description: str = ""
    params: list = field(default_factory=list)   # [Variable]
    locals: list = field(default_factory=list)   # [Variable]
    groups: dict = field(default_factory=lambda: {g: [] for g in GROUPS})

    def to_dict(self):
        return {"name": self.name, "description": self.description,
                "params": [v.to_dict() for v in self.params],
                "locals": [v.to_dict() for v in self.locals],
                "steps": {g: [s.to_dict() for s in self.groups[g]]
                          for g in GROUPS}}

    @staticmethod
    def from_dict(d):
        s = Sequence(d["name"], d.get("description", ""))
        s.params = [Variable.from_dict("Params", v) for v in d.get("params", [])]
        s.locals = [Variable.from_dict("Locals", v) for v in d.get("locals", [])]
        for g in GROUPS:
            s.groups[g] = [Step.from_dict(x) for x in d.get("steps", {}).get(g, [])]
        return s

    def all_steps(self):
        for g in GROUPS:
            for s in self.groups[g]:
                yield g, s

    def var_list(self, scope):
        return self.params if scope == "Params" else self.locals


@dataclass
class SeqFile:
    name: str
    kind: str = "client"           # client = test sequence file | flow = flow
    globals: list = field(default_factory=list)  # [Variable] scope File
    sequences: list = field(default_factory=list)
    entry: str = ""                # flow entry point

    def seq(self, name):
        for s in self.sequences:
            if s.name == name:
                return s
        return None

    def to_dict(self):
        return {"format": "tcseq/0.1", "name": self.name, "kind": self.kind,
                "entry": self.entry,
                "globals": [v.to_dict() for v in self.globals],
                "sequences": [s.to_dict() for s in self.sequences]}

    @staticmethod
    def from_dict(d):
        f = SeqFile(d["name"], d.get("kind", "client"), entry=d.get("entry", ""))
        f.globals = [Variable.from_dict("FileVars", v) for v in d.get("globals", [])]
        f.sequences = [Sequence.from_dict(s) for s in d.get("sequences", [])]
        return f


@dataclass
class Bench:
    """Snapshot of the TestCore bench (what BENCH / IRESOURCES would return)."""
    name: str
    instruments: dict = field(default_factory=dict)  # name -> {driver, resources}
    variables: list = field(default_factory=list)    # [Variable] scope BenchVars
    # Python script run at the end of every run, in its own process (e.g. the CSV report):
    #   python <report> --db <results db> --run <run id> --out <logs folder>
    # A relative path is relative to TCSeq. Empty: nothing runs.
    report: str = ""
    # Corrections of measured values: name -> formula of value and x (see corr.py), e.g.
    #   "sa_in": "value - s21(x, 's2p/cable_B.s2p', 's2p/att_20dB.s2p')"
    # A Read or Test chooses one (default none) and gives x ("Correction at").
    corrections: dict = field(default_factory=dict)
    # Interpreter and time limit of the Python steps, required if there is one (see pyhost.py):
    #   {"interpreter": ".venv/Scripts/python.exe", "timeout_s": 10}
    python: dict = field(default_factory=dict)

    def to_dict(self):
        d = {"name": self.name, "instruments": self.instruments,
             "variables": [v.to_dict() for v in self.variables]}
        if self.report:
            d["report"] = self.report
        if self.corrections:
            d["corrections"] = self.corrections
        if self.python:
            d["python"] = self.python
        return d

    @staticmethod
    def from_dict(d):
        return Bench(d["name"], d.get("instruments", {}),
                     [Variable.from_dict("BenchVars", v) for v in d.get("variables", [])],
                     d.get("report", ""), dict(d.get("corrections") or {}), d.get("python") or {})


@dataclass
class Workspace:
    client: SeqFile
    flow: SeqFile
    bench: Bench

    def to_json(self):
        return json.dumps({"client": self.client.to_dict(),
                           "flow": self.flow.to_dict(),
                           "bench": self.bench.to_dict()})

    @staticmethod
    def from_json(text):
        d = json.loads(text)
        return Workspace(SeqFile.from_dict(d["client"]),
                         SeqFile.from_dict(d["flow"]),
                         Bench.from_dict(d["bench"]))

    def files(self):
        return (self.client, self.flow)

    def file_of(self, seq):
        for f in self.files():
            if any(s is seq for s in f.sequences):
                return f
        return None


# ---------------------------------------------------------------------------
# Block structure analysis (For/While/If ... End)
# ---------------------------------------------------------------------------

@dataclass
class BlockInfo:
    depth: list
    end_of: dict
    start_of: dict
    else_of: dict
    if_of_else: dict
    loop_of_break: dict
    errors: dict      # index -> message


def analyze_blocks(steps) -> BlockInfo:
    depth, end_of, start_of, else_of, if_of_else, brk = [], {}, {}, {}, {}, {}
    errors = {}
    stack = []
    for i, s in enumerate(steps):
        t = s.type
        if t in BLOCK_START:
            depth.append(len(stack))
            stack.append(i)
        elif t == "Else":
            if stack and steps[stack[-1]].type == "If" and stack[-1] not in else_of:
                else_of[stack[-1]] = i
                if_of_else[i] = stack[-1]
            else:
                errors[i] = "Else without matching If"
            depth.append(max(len(stack) - 1, 0))
        elif t == "End":
            if stack:
                st = stack.pop()
                end_of[st] = i
                start_of[i] = st
            else:
                errors[i] = "End without open block"
            depth.append(len(stack))
        elif t == "Exit Loop":
            loops = [j for j in stack if steps[j].type in LOOPS]
            if loops:
                brk[i] = loops[-1]
            else:
                errors[i] = "Exit Loop outside a loop"
            depth.append(len(stack))
        else:
            depth.append(len(stack))
    for j in stack:
        errors[j] = f"{steps[j].type} without End"
    return BlockInfo(depth, end_of, start_of, else_of, if_of_else, brk, errors)


# ---------------------------------------------------------------------------
# Expressions: restricted Python, validated statically against declarations
# ---------------------------------------------------------------------------

import math
import os

# Files read by expressions (read_list, s21, table): a relative path is in the data folder
from . import corr
from .corr import DATA_DIR


def read_list(path):
    """The values of a text file, one per line: a number is a number, anything else is text.
    Empty lines and what follows # are ignored. A relative path is in the data folder
    (TCSEQ_DATA, default data/). Usable in any expression, e.g. the list of a ForEach."""
    full = corr.data_path(path)
    out = []
    with open(full, encoding="utf-8-sig") as fh:
        for line in fh:
            t = line.split("#", 1)[0].strip()
            if not t:
                continue
            try:
                out.append(float(t))
            except ValueError:
                out.append(t)
    return out


FUNCS = {
    "uut_outcome": lambda: "Passed",   # replaced at run time: Passed | Failed | Error | Terminated
    "abs": abs, "min": min, "max": max, "round": round, "len": len,
    "int": int, "float": float, "str": str, "bool": bool, "sum": sum,
    "range": lambda *a: list(range(*a)), "list": list,
    "sqrt": math.sqrt, "log10": math.log10, "pow": pow,
    "pi": math.pi,
    "read_list": read_list,
    "s21": corr.s21, "table": corr.table,
}

CORR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def correction_formula(ws, step):
    """The formula of the step's correction, or None (none / not on the bench)."""
    name = step.props.get("corr", "none") or "none"
    return None if name == "none" else ws.bench.corrections.get(name)

_FORBIDDEN = (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp,
              ast.GeneratorExp, ast.Await, ast.Yield, ast.YieldFrom,
              ast.NamedExpr if hasattr(ast, "NamedExpr") else ast.Lambda)


def scope_names(ws: Workspace, seq: Sequence):
    """Declared names visible from a sequence: {scope: {name: Variable}}."""
    f = ws.file_of(seq)
    return {
        "Params": {v.name: v for v in seq.params},
        "Locals": {v.name: v for v in seq.locals},
        "FileVars": {v.name: v for v in (f.globals if f else [])},
        "BenchVars": {v.name: v for v in ws.bench.variables},
    }


def expr_source(text):
    """Expressions may span several lines (code editor): wrap them so newlines are allowed."""
    t = (text or "").strip()
    return f"({t}\n)" if "\n" in t else t


def expr_names(text):
    """Scope.name references in an expression, in order of appearance."""
    out = []
    for m in re.finditer(r"\b(Params|Locals|FileVars|BenchVars|TC)\.(\w+)", text or ""):
        if m.group(0) not in out:
            out.append(m.group(0))
    return out


def validate_expr(text, names, allow_empty=False):
    """Return an error message or None."""
    if not text or not text.strip():
        return None if allow_empty else "empty expression"
    try:
        tree = ast.parse(expr_source(text), mode="eval")
    except SyntaxError as e:
        where = f" (line {e.lineno})" if "\n" in text.strip() and e.lineno else ""
        return f"syntax{where}: {e.msg}"
    ok_names = set()
    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN):
            return "construct not allowed"
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                return "attribute not allowed"
            if isinstance(node.value, ast.Name) and node.value.id in SCOPES:
                ok_names.add(id(node.value))
                if node.attr not in names[node.value.id]:
                    return f"{node.value.id}.{node.attr} not declared"
            if isinstance(node.value, ast.Name) and node.value.id == "TC":
                ok_names.add(id(node.value))
                if node.attr not in TC_NAMES:
                    return f"TC.{node.attr} does not exist (TC.tripped, TC.trip)"
        if isinstance(node, ast.Call):
            if not (isinstance(node.func, ast.Name) and node.func.id in FUNCS):
                return "function call not allowed"
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if node.id in SCOPES or node.id == "TC":
                if id(node) not in ok_names:
                    return f"use {node.id}.<name>"
            elif node.id not in FUNCS and node.id not in ("True", "False", "None"):
                return f"unknown name '{node.id}'"
    return None


def python_inputs(step, info=None):
    """Input bindings of a Python step {param: expression}."""
    return dict(step.props.get("inputs") or {})


def python_io_error(info, step, kind, names):
    """Validation of a Python step's bindings against the interface read from the file."""
    if kind == "py_inputs":
        binding = python_inputs(step, info)
        known = {p.name for p in info.inputs}
        for p in info.inputs:
            e = (binding.get(p.name) or "").strip()
            if e:
                err = validate_expr(e, names)
                if err:
                    return f"{p.name}: {err}"
            elif p.required:
                return f"required input '{p.name}' not bound"
        stale = [k for k in binding if k not in known]
        if stale and not info.varargs:
            return f"'{stale[0]}' is not a parameter of {info.name}()"
        return None
    outs = step.props.get("outputs") or {}
    known = {o.name: o for o in info.outputs}
    for k, t in outs.items():
        if not (t or "").strip():
            continue
        err = validate_target(t, names)
        if err:
            return f"{k}: {err}"
        if k not in known:
            return f"{info.name}() does not return '{k}'"
        sc, _, n = t.strip().partition(".")
        var = names.get(sc, {}).get(n)
        if known[k].type and var is not None and var.type != known[k].type:
            return f"{k}: output is {known[k].type} but {t.strip()} is {var.type}"
    return None


def validate_target(text, names, allow_empty=False):
    if not text or not text.strip():
        return None if allow_empty else "no variable specified"
    m = re.fullmatch(r"\s*(\w+)\.(\w+)\s*", text)
    if not m or m.group(1) not in SCOPES:
        return "expected format: Scope.name"
    if m.group(2) not in names[m.group(1)]:
        return f"{m.group(1)}.{m.group(2)} not declared"
    return None


FMT_RE = re.compile(r"\{([^{}]+)\}")


def validate_fmt(text, names):
    for m in FMT_RE.finditer(text or ""):
        err = validate_expr(m.group(1), names)
        if err:
            return f"{{{m.group(1)}}}: {err}"
    return None


def expr_candidates(names):
    out = []
    for sc in SCOPES:
        for n in names[sc]:
            out.append(f"{sc}.{n}")
    out += [f"TC.{n}" for n in TC_NAMES]
    out += [f for f in FUNCS if f != "pi"] + ["pi", "True", "False"]
    return out


# ---------------------------------------------------------------------------
# Test steps: comparisons and the fields a step actually uses
# ---------------------------------------------------------------------------

# code -> (label, group, fields it uses).
COMPARISONS = {
    "LOG": ("none: record only", "None", ("unit",)),
    "GELE": ("low ≤ x ≤ high", "Number", ("unit", "low", "high")),
    "GTLT": ("low < x < high", "Number", ("unit", "low", "high")),
    "GELT": ("low ≤ x < high", "Number", ("unit", "low", "high")),
    "GTLE": ("low < x ≤ high", "Number", ("unit", "low", "high")),
    "GE": ("x ≥ low", "Number", ("unit", "low")),
    "GT": ("x > low", "Number", ("unit", "low")),
    "LE": ("x ≤ high", "Number", ("unit", "high")),
    "LT": ("x < high", "Number", ("unit", "high")),
    "EQ": ("x = nominal ± tolerance", "Number", ("unit", "nominal", "tol")),
    "NE": ("x ≠ nominal ± tolerance", "Number", ("unit", "nominal", "tol")),
    "EQUALS": ("x equals expected", "String", ("expected", "ignore_case")),
    "CONTAINS": ("x contains expected", "String", ("expected", "ignore_case")),
    "STARTS": ("x starts with expected", "String", ("expected", "ignore_case")),
    "ENDS": ("x ends with expected", "String", ("expected", "ignore_case")),
    "REGEX": ("x matches the regex", "String", ("expected", "ignore_case")),
    "TRUE": ("x is true", "Boolean", ()),
    "FALSE": ("x is false", "Boolean", ()),
}
CHECK_FIELDS = ("unit", "low", "high", "nominal", "tol", "expected", "ignore_case")
SOURCE_FIELDS = {"instrument": ("Resource", "Raw"), "resource": ("Resource",),
                 "command": ("Raw",), "expr": ("Expression",)}
_TEXT_VERB = {"EQUALS": "equals", "CONTAINS": "contains", "STARTS": "starts with",
              "ENDS": "ends with", "REGEX": "matches"}


def check_group(comp):
    return COMPARISONS.get(comp, COMPARISONS["GELE"])[1]


def field_used(step, key):
    """False for the fields hidden by the source mode or the check (not validated, not run)."""
    if key == "corr_at":
        return (step.props.get("corr", "none") or "none") != "none"
    if step.type != "Test":
        return True
    p = step.props
    if key in SOURCE_FIELDS:
        return p.get("mode", "Resource") in SOURCE_FIELDS[key]
    if key in CHECK_FIELDS:
        return key in COMPARISONS.get(p.get("comp", "GELE"), COMPARISONS["GELE"])[2]
    return True


def required_limits(step):
    """Limit fields that cannot be empty. The ranges keep the old behaviour: an empty limit is
    open (no limit at all = Recorded); one-sided and equality checks need their value."""
    if step.type != "Test":
        return ()
    return {"GE": ("low",), "GT": ("low",), "LE": ("high",), "LT": ("high",),
            "EQ": ("nominal",), "NE": ("nominal",)}.get(step.props.get("comp", "GELE"), ())


def judge(comp, x, low=None, high=None, nominal=None, tol=None):
    """PASS / FAIL / Recorded for a numeric value. None = limit not given (open)."""
    if comp == "LOG":
        return "Recorded"
    if comp in ("EQ", "NE"):
        inside = abs(x - nominal) <= (abs(tol) if tol is not None else 0.0)
        return "PASS" if inside == (comp == "EQ") else "FAIL"
    if low is None and high is None:
        return "Recorded"                     # a range without limits: characterization datum
    lo_ok = low is None or (x >= low if comp in ("GELE", "GELT", "GE") else x > low)
    hi_ok = high is None or (x <= high if comp in ("GELE", "GTLE", "LE") else x < high)
    return "PASS" if lo_ok and hi_ok else "FAIL"


def string_match(comp, value, expected, ignore_case=False):
    """True if the text matches. REGEX: the pattern is searched in the text (^…$ = whole text)."""
    a, b = str(value), str(expected)
    if comp == "REGEX":
        return re.search(b, a, re.IGNORECASE if ignore_case else 0) is not None
    if ignore_case:
        a, b = a.casefold(), b.casefold()
    return {"EQUALS": a == b, "CONTAINS": b in a, "STARTS": a.startswith(b),
            "ENDS": a.endswith(b)}[comp]


def check_text(comp, x="x", low="", high="", nominal="", tol="", expected="", ignore_case=False,
               unit="", values=False):
    """The applied check in a few characters: `acpr ≤ -40 dBc`, `-1 ≤ x < 2`, `vdd = 28 ± 0.5 V`,
    `idn starts with "FAKE"`, `ok is true`. Limits are expressions (summary) or, with values=True,
    evaluated values (DB: the expected text is quoted).
    Returns "" when nothing is judged."""
    f = lambda v: "" if v is None else (v if isinstance(v, str) else format_value(v))
    low, high, nominal, tol, expected = (f(v).strip() for v in (low, high, nominal, tol, expected))
    u = f" {unit}" if unit else ""
    group = check_group(comp)
    if group == "None":
        return ""
    if group == "Boolean":
        return f"{x} is {'true' if comp == 'TRUE' else 'false'}"
    if group == "String":
        q = f"'{expected}'" if values else expected      # values: quoted as is (no escaping)
        return f"{x} {_TEXT_VERB[comp]} {q}" + (" (any case)" if ignore_case else "")
    if comp in ("EQ", "NE"):
        return f"{x} {'=' if comp == 'EQ' else '≠'} {nominal}" + (f" ± {tol}" if tol else "") + u
    lo_op = "≤" if comp in ("GELE", "GELT", "GE") else "<"
    hi_op = "≤" if comp in ("GELE", "GTLE", "LE") else "<"
    if comp in ("GE", "GT"):
        high = ""
    if comp in ("LE", "LT"):
        low = ""
    if low and high:
        return f"{low} {lo_op} {x} {hi_op} {high}{u}"
    if low:
        return f"{x} {'≥' if lo_op == '≤' else '>'} {low}{u}"
    if high:
        return f"{x} {hi_op} {high}{u}"
    return ""


# ---------------------------------------------------------------------------
# Static validation of the whole workspace
# ---------------------------------------------------------------------------

@dataclass
class Issue:
    file: str
    seq: str
    group: str
    step_id: str
    field: str
    message: str

    def where(self):
        return f"{self.file} › {self.seq}" + (f" › {self.group}" if self.group else "")


def step_field_error(ws, f, seq, step, key, kind, names):
    v = step.props.get(key, "")
    if not field_used(step, key):
        return None                          # hidden by the source mode / check
    if kind == "expr_opt" and key in required_limits(step):
        err = validate_expr(v, names)
        return f"required by the check {COMPARISONS[step.props.get('comp')][0]}" if not v.strip() else err
    if kind == "comp":
        return None if v in COMPARISONS else f"unknown check '{v}'"
    if kind == "corr":
        if (v or "none") == "none":
            return None
        if v not in ws.bench.corrections:
            return f"'{v}' is not a correction of the bench"
        if step.type == "Test" and check_group(step.props.get("comp", "GELE")) in ("String", "Boolean"):
            return "a correction needs a numeric value (a Number check, or none)"
        return None
    if kind == "corr_at":
        formula = correction_formula(ws, step)
        if formula is None:
            return None                      # reported on the correction
        if corr.uses_x(formula):
            return validate_expr(v, names) if (v or "").strip() else \
                f"required: the correction {step.props['corr']} uses x"
        return validate_expr(v, names, allow_empty=True)
    if kind in ("expr", "code"):
        return validate_expr(v, names)
    if kind == "expr_opt":
        return validate_expr(v, names, allow_empty=True)
    if kind == "expr_list":
        return validate_expr(f"({v},)" if v.strip() else "()", names) if v.strip() else None
    if kind == "var":
        return validate_target(v, names)
    if kind == "var_opt":
        return validate_target(v, names, allow_empty=True)
    if kind == "fmt":
        if step.type == "Command" and not (v or "").strip():
            return "empty command line"
        return validate_fmt(v, names)
    if kind == "module":
        from . import pyhost, pymod
        return pymod.error(v) or pyhost.declaration_error(ws.bench.python)
    if kind == "function":
        from . import pymod
        mod = step.props.get("module", "")
        if pymod.error(mod):
            return None                      # reported on the module field
        return pymod.error(mod, v)
    if kind in ("py_inputs", "py_outputs"):
        from . import pymod
        info = pymod.try_describe(step.props.get("module", ""), step.props.get("function", ""))
        if info is None:
            return None                      # reported on module / function
        return python_io_error(info, step, kind, names)
    if kind == "instr_list":
        names_ = (v or "").split()
        if not names_:
            return "no instrument (use * for the whole bench)"
        if names_ != ["*"]:
            bad = [n for n in names_ if n not in ws.bench.instruments]
            if bad:
                return f"not on the bench: {', '.join(bad)}"
    if kind == "instr":
        if v not in ws.bench.instruments:
            return f"instrument '{v}' not on the bench" if v else "no instrument selected"
    if kind == "resource":
        inst = ws.bench.instruments.get(step.props.get("instrument", ""))
        if inst is not None and v not in inst["resources"]:
            return f"resource '{v}' not exposed by {step.props.get('instrument')}"
    if kind == "text" and key == "key" and step.type == "Tag":
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", v or ""):
            return "tag: letters, digits, _ . - (no spaces)"
    if kind == "text" and key == "command" and step.type == "Test":
        if not v.strip():
            return "empty raw command"
    if kind == "seq":
        if not f.seq(v):
            return f"sequence '{v}' not found in {f.name}"
    if kind == "params_map":
        target = None
        if step.type == "Sub Sequence":
            target = f.seq(step.props.get("sequence", ""))
        targets = [target] if target else []
        if step.type == "Hook":
            cb = step.props.get("hook", "")
            targets = [s for s in (ws.client.seq(cb), ws.flow.seq(cb)) if s]
        declared = {}
        for t in targets:
            declared.update({p.name: p for p in t.params})
        for pname, expr in (v or {}).items():
            if targets and pname not in declared:
                return f"'{pname}' is no longer a parameter of the called sequence"
            p = declared.get(pname)
            if p is not None and p.direction == "out":
                err = validate_target(expr, names, allow_empty=True)
                if not err and expr.strip():
                    sc, _, n = expr.strip().partition(".")
                    tv = names.get(sc, {}).get(n)
                    if tv is not None and tv.type != p.type:
                        err = f"output is {p.type} but {expr.strip()} is {tv.type}"
            else:
                err = validate_expr(expr, names, allow_empty=True)
            if err:
                return f"{pname}: {err}"
        for pname, p in declared.items():
            if p.direction == "in" and p.required and not (v or {}).get(pname, "").strip():
                return f"required input '{pname}' not bound"
    if kind == "outputs_map":
        for k, tgt in (v or {}).items():
            err = validate_target(tgt, names)
            if err:
                return f"output '{k}': {err}"
    if kind == "hook":
        if v not in HOOKS:
            return "unknown hook"
        if not ws.client.seq(v) and not ws.flow.seq(v):
            return f"no implementation of {v}"
    return None


def validate_workspace(ws: Workspace):
    issues = []
    for f in ws.files():
        seen = set()
        for seq in f.sequences:
            if seq.name in seen:
                issues.append(Issue(f.name, seq.name, "", "", "", "duplicate sequence name"))
            seen.add(seq.name)
            names = scope_names(ws, seq)
            for sc in ("Params", "Locals"):
                dup = [v.name for v in seq.var_list(sc)]
                for n in set(dup):
                    if dup.count(n) > 1:
                        issues.append(Issue(f.name, seq.name, "", "", "", f"{sc}.{n} declared twice"))
            for g in GROUPS:
                steps = seq.groups[g]
                info = analyze_blocks(steps)
                for i, msg in info.errors.items():
                    issues.append(Issue(f.name, seq.name, g, steps[i].id, "", msg))
                for s in steps:
                    spec = STEP_TYPES.get(s.type)
                    if spec is None:
                        issues.append(Issue(f.name, seq.name, g, s.id, "", f"unknown step type '{s.type}'"))
                        continue
                    if spec.get("flow_only") and f.kind != "flow":
                        issues.append(Issue(f.name, seq.name, g, s.id, "", f"{s.type} is allowed only in the flow"))
                    err = validate_expr(s.props.get("precondition", ""), names, allow_empty=True)
                    if err:
                        issues.append(Issue(f.name, seq.name, g, s.id, "precondition", f"Precondition: {err}"))
                    err = validate_expr(s.bp_cond, names, allow_empty=True)
                    if err:
                        issues.append(Issue(f.name, seq.name, g, s.id, "bp_cond", f"Breakpoint condition: {err}"))
                    if s.type in LOOPABLE and s.props.get("loop", "None") != "None":
                        err = validate_expr(s.props.get("loop_count", ""), names)
                        if err:
                            issues.append(Issue(f.name, seq.name, g, s.id, "loop_count", f"Loop count: {err}"))
                    for key, label, kind in spec["fields"]:
                        err = step_field_error(ws, f, seq, s, key, kind, names)
                        if err:
                            issues.append(Issue(f.name, seq.name, g, s.id, key, f"{label}: {err}"))
    for name, formula in ws.bench.corrections.items():
        err = None if CORR_NAME.fullmatch(name) and name != "none" else "name: letters, digits, _"
        err = err or corr.formula_error(formula, FUNCS)
        if err:
            issues.append(Issue("bench", "corrections", "", "", "", f"correction {name}: {err}"))
    if ws.flow.entry and not ws.flow.seq(ws.flow.entry):
        issues.append(Issue(ws.flow.name, ws.flow.entry, "", "", "", "flow entry point missing"))
    return issues


# ---------------------------------------------------------------------------
# Human-readable one-line summary for the step grid
# ---------------------------------------------------------------------------

def _src(p):
    mode = p.get("mode", "Resource")
    if mode == "Raw":
        return f"{p['instrument']} «{p['command']}»"
    if mode == "Expression":
        return p.get("expr", "")
    return f"{p['instrument']}:{p['resource']}"


def called_params(ws, f, step):
    """{name: Variable} declared by the sequence a call step targets (None if not a call)."""
    if step.type == "Sub Sequence":
        targets = [f.seq(step.props.get("sequence", ""))]
    elif step.type == "Hook":
        cb = step.props.get("hook", "")
        targets = [ws.flow.seq(cb), ws.client.seq(cb)]   # client override wins
    else:
        return None
    decl = {}
    for t in targets:
        if t is not None:
            decl.update({p.name: p for p in t.params})
    return decl


def call_signature_text(name, binding, decl):
    """`Ramp(target = FileVars.x)  ⇒  Locals.p ← p_reached` from bindings + declared params."""
    ins = [f"{n} = {binding[n]}" for n, p in decl.items()
           if p.direction == "in" and binding.get(n, "").strip()]
    outs = [f"{binding[n]} ← {n}" for n, p in decl.items()
            if p.direction == "out" and binding.get(n, "").strip()]
    return f"{name}({', '.join(ins)})" + (f"  ⇒  {', '.join(outs)}" if outs else "")


def signature(seq) -> str:
    """`Ramp(target: Number) → p_reached: Number`."""
    ins = [f"{p.name}: {p.type}" + ("" if p.required else f" = {format_value(p.value)}")
           for p in seq.params if p.direction == "in"]
    outs = [f"{p.name}: {p.type}" for p in seq.params if p.direction == "out"]
    return f"{seq.name}({', '.join(ins)})" + (f" → {', '.join(outs)}" if outs else "")


def summary(step: Step, decl=None) -> str:
    """decl: {name: Variable} params of the called sequence (Sub Sequence / Hook)."""
    text = _summary(step, decl)
    lp = step.props.get("loop", "None")
    if step.type in LOOPABLE and lp != "None":
        n = step.props.get("loop_count", "")
        text += f"   ⟲ {n}×" if lp == "Fixed count" else f"   ⟲ {lp.lower()} (max {n})"
    return text


def corr_text(p):
    """` · sa_in @ Locals.f` (nothing without a correction)."""
    name = p.get("corr", "none") or "none"
    if name == "none":
        return ""
    at = (p.get("corr_at") or "").strip()
    return f"  · {name}" + (f" @ {at}" if at else "")


def _summary(step: Step, decl=None) -> str:
    p, t = step.props, step.type
    if t in ("Take", "Release"):
        return "whole bench"
    if t == "Command":
        return p.get("line", "") + (f"  →  {p['target']}" if p.get("target") else "")
    if t == "Init":
        who = "whole bench" if p.get("instruments", "").strip() == "*" else p.get("instruments", "")
        cfg = f"  «{p['config']}»" if p.get("config") else ""
        return f"{who}{cfg}"
    if t == "Write":
        return f"{p['instrument']}:{p['resource']}  ←  {p['value']}"
    if t == "Read":
        return f"{p['instrument']}:{p['resource']}{corr_text(p)}  →  {p['target']}"
    if t == "Raw":
        tgt = f"  →  {p['target']}" if p.get("target") else ""
        return f"{p['instrument']}  «{p['command']}»{tgt}"
    if t == "Test":
        chk = check_text(p.get("comp", "GELE"), p["result"], p.get("low", ""), p.get("high", ""),
                         p.get("nominal", ""), p.get("tol", ""), p.get("expected", ""),
                         p.get("ignore_case"), p.get("unit", ""))
        if not chk:                          # recorded only
            chk = p["result"] + (f" [{p['unit']}]" if p.get("unit") else "")
        return f"{chk}  ⇐  {_src(p)}{corr_text(p)}"
    if t == "Assign":
        return f"{p['target']} = {p['expr']}"
    if t == "Python":
        ins = p.get("inputs") or {}
        args = ", ".join(f"{k}={v}" for k, v in ins.items())
        outs = ", ".join(f"{v} ← {k}" for k, v in (p.get("outputs") or {}).items() if v)
        return f"{p['module']}.{p['function']}({args})" + (f"  ⇒  {outs}" if outs else "")
    if t == "For":
        return f"{p['var']} = {p['start']} … {p['stop']}  increment {p['step']}"
    if t == "ForEach":
        return f"{p['var']}  in  {p['items']}"
    if t in ("While", "If"):
        return p["cond"]
    if t in ("Sub Sequence", "Hook"):
        name = p["sequence"] if t == "Sub Sequence" else f"hook › {p['hook']}"
        if decl is None:
            args = ", ".join(f"{k}={v}" for k, v in (p.get("params") or {}).items())
            return f"{name}({args})"
        return call_signature_text(name, p.get("params") or {}, decl)
    if t == "Wait":
        return f"{p['seconds']} s"
    if t == "Message":
        tgt = f"  →  {p['target']}" if p.get("target") else ""
        if p.get("target") and p.get("default"):
            tgt += f"  (proposed: {p['default']})"
        return f"“{p['text']}”{tgt}"
    if t == "Tag":
        return f"{p.get('key', '')} = {p.get('value', '')}"
    if t == "Log":
        return p["text"]
    if t == "Comment":
        return p.get("details", "")
    if t == "DB Open":
        return f"open run, serial = {p['serial']}"
    if t == "DB Close":
        return f"close run, outcome = {p['status']}"
    return ""


def rename_variable(ws: Workspace, seq: Sequence | None, scope: str, old: str, new: str):
    """Rename references Scope.old -> Scope.new in all affected expressions."""
    pat = re.compile(rf"\b{scope}\.{re.escape(old)}\b")
    repl = f"{scope}.{new}"
    if scope in ("Params", "Locals"):
        seqs = [seq]
    elif scope == "FileVars":
        f = ws.file_of(seq)
        seqs = list(f.sequences) if f else []
    else:
        seqs = [s for f in ws.files() for s in f.sequences]

    def fix(v):
        if isinstance(v, str):
            return pat.sub(repl, v)
        if isinstance(v, dict):
            return {k: fix(x) for k, x in v.items()}
        return v

    for s in seqs:
        for _, st in s.all_steps():
            st.props = {k: fix(v) for k, v in st.props.items()}
    # Callers mapping parameter names (Params rename changes the key)
    if scope == "Params" and seq is not None:
        for f in ws.files():
            for s in f.sequences:
                for _, st in s.all_steps():
                    if st.type == "Sub Sequence" and st.props.get("sequence") == seq.name \
                            or st.type == "Hook" and st.props.get("hook") == seq.name:
                        m = st.props.get("params") or {}
                        if old in m:
                            st.props["params"] = {(new if k == old else k): v for k, v in m.items()}
