"""Sequence engine of TCSeq. The instruments are reached through TestCore (tcseq/tc.py).

The engine is a generator-based interpreter: each step yields once *before*
it executes, which gives the UI a pause point (highlight, breakpoints,
single-step). Every command to TestCore goes through `_tc`, which also writes
it in the trace (`Engine.trace`) as it goes on the wire.

Each executed step leaves:
  step_result[step.id] = (value, status)   status: PASS FAIL Recorded Done Error Skipped Running Stopped
  step_time[step.id]   = seconds           real time

TestCore answers with strings; the Test step converts them (numbers, lists).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import time

from . import corr, pyhost
from .model import (BLOCK_START, LOOPABLE, LOOPS, FUNCS, FMT_RE, Sequence, analyze_blocks,
                    check_group, check_text, coerce, expr_names, expr_source, field_used,
                    format_value, judge, python_inputs, start_value, string_match)
from .tc import TcError

CALL_TYPES = ("Sub Sequence", "Hook")


class DriverError(Exception):
    """A command refused or failed on TestCore: the text is the reply."""


class Tripped(DriverError):
    """TestCore refused an instrument command: a guard tripped and nobody confirmed it yet."""


class StepError(Exception):
    """An error of a step: a command refused or failed on TestCore, an expression, a Python
    function. A FAIL is not an error. What happens next is the step's On error: Stop (default:
    the sequence's Cleanup runs and the error goes to the caller, up to the end of the run) or
    Continue. There is no dialog: a run never waits for somebody to answer an error."""


class TerminateRun(Exception):
    """Stop requested (user or TC event): unwind running Cleanup groups."""


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

class NS:
    """Read-only attribute view over a dict (Locals.x in expressions)."""
    __slots__ = ("_d",)

    def __init__(self, d):
        object.__setattr__(self, "_d", d)

    def __getattr__(self, k):
        try:
            return self._d[k]
        except KeyError:
            raise NameError(k)


class Frame:
    def __init__(self, seq: Sequence, file, params: dict):
        self.seq = seq
        self.file = file
        self.locals = {v.name: coerce(v.type, v.value) for v in seq.locals}
        self.params = {v.name: coerce(v.type, v.value) for v in seq.params}
        for k, val in params.items():
            if k in self.params:
                decl = next(v for v in seq.params if v.name == k)
                self.params[k] = coerce(decl.type, val)
        self.group = "Setup"
        self.pc = 0
        self.step = None
        self.loop_vars = []   # targets of active For/ForEach (for result context)
        self.loops = {}       # pc of an active For/ForEach/While -> [name, iteration, total or None]
        self.iteration = None  # (k, n) while a step loop runs
        self.jump = None      # index of the step set as next in a pause (Next step here)


class Engine:
    def __init__(self, ws, link, log, ask):
        self.ws = ws
        self.link = link        # tc.TcLink: the control connection and the events of TestCore
        self.log = log          # log(text, level)
        self.python = pyhost.PyHost(log)    # the process of the Python steps
        self.ask = ask          # ask(text, buttons, want_input) -> (ok, value)
        self.frames = []
        self.file_globals = {}
        self.bench_vars = {}
        self.results = []        # rows of the Results table (also written to the DB)
        self.messages = []       # Log steps, errors, interactive actions, steps not executed
        self.recorder = None     # db.Recorder, or None (no database)
        self.step_result = {}   # step.id -> (value, status)
        self.step_time = {}     # step.id -> seconds
        self.last_step = None
        self.run_id = 0
        self.exec_id = 0         # one per start(): groups the DB rows of an execution
        self.run_info = None
        self.gen = None
        self.finished = True
        self.terminating = False
        self.outcome = ""
        self.trace = []          # TC session trace: dicts(t, kind, depth, text, resp)
        self.last_values = {}    # (file, seq) -> {"Params": {...}, "Locals": {...}} at last exit
        self.has_run = False
        self.t_start = None      # real time of the run
        self.t_end = None
        self.resume_at = None    # a Wait holds the run until this perf_counter() time
        self.in_step = False     # True while the run waits inside a step (not a pause point)
        self.holding = False     # this TCSeq holds the bench (BTAKE answered, no BRELEASE yet)
        self.stop_cause = None   # set by a TestCore event: the run must terminate
        self.seen = {}           # instrument -> {resource: last value read or written}
        self.inst_state = {}     # instrument -> (state, reason): from BINFO / BTAKE, then events
        # The trip of a guard, as TestCore latched it (text), until BCLEAR or the bench is
        # released. The sequence reads it as TC.tripped / TC.trip and decides what to do.
        self.trip = None
        self.serial = ""
        self.auto_session = False
        self.uut = self._new_uut()
        # Run selected while paused: the selected rows run in the context of the paused frame,
        # then the run is paused again where it was. Recorded (results and messages marked
        # Interactive), not counted in the UUT outcome.
        self.inter = None
        self.bp_note = ""        # why the last breakpoint stopped (its condition, a watch)
        self.watch_last = {}     # watch id -> last value seen (the watches are in the GUI)

    @staticmethod
    def _new_uut():
        return {"PASS": 0, "FAIL": 0, "Recorded": 0, "Error": 0, "Tripped": 0, "forced": 0,
                "interactive": 0, "term": False}

    def _tally(self, key):
        """Count into the UUT outcome; what runs interactively is recorded, not counted."""
        if self.inter is None:
            self.uut[key] += 1

    def uut_outcome(self):
        u = self.uut
        if u["term"]:
            return "Terminated"
        if u["Error"]:
            return "Error"
        if u["FAIL"]:
            return "Failed"
        return "Passed"

    @property
    def elapsed(self):
        """Seconds since the start of the run (frozen at its end)."""
        if self.t_start is None:
            return 0.0
        return (self.t_end or time.perf_counter()) - self.t_start

    def _res(self, s, value="", status="Done"):
        self.step_result[s.id] = (value, status)

    # --- TC session trace -------------------------------------------------------
    def _depth(self):
        return max(0, len(self.frames) - 1)

    def label(self, text, kind="label"):
        """Readable marker in the TC trace (loop start, sub sequence call, …)."""
        self.trace.append({"t": self.elapsed, "kind": kind, "depth": self._depth(), "text": text, "resp": ""})
        if len(self.trace) > 20000:
            del self.trace[:5000]

    @staticmethod
    def resp_cmd(args):
        parts = [f"*{len(args)}"]
        for a in args:
            parts += [f"${len(a.encode())}", a]
        return "\\r\\n".join(parts) + "\\r\\n"

    @staticmethod
    def _reply_text(val):
        """A reply of TestCore as text, for the trace and the console."""
        if val is None:
            return "(nil)"
        if isinstance(val, (list, tuple)):
            return "[" + ", ".join(Engine._reply_text(v) for v in val) + "]"
        return str(val)

    def _tc(self, args):
        """Send one command to TestCore on the control connection: trace request and reply."""
        args = [str(a) for a in args]
        cmd = args[0].upper() if args else ""
        if cmd == "BRELEASE":
            self.holding = False        # released even when a safe state fails (-FAULT)
        d = self._depth()
        self.trace.append({"t": self.elapsed, "kind": "tx", "depth": d, "text": " ".join(args),
                           "resp": self.resp_cmd(args)})
        try:
            val = self.link.command(args)
        except TcError as e:
            self.trace.append({"t": self.elapsed, "kind": "err", "depth": d, "text": f"-{e}",
                               "resp": f"-{e}\\r\\n"})
            if e.prefix == "TRIPPED":
                # the command came before the event of the trip: same information
                if self.trip is None:       # "<inst> <res>: <cause> at HH:MM:SS; confirm with BCLEAR"
                    self.trip = str(e)[len("TRIPPED "):].split("; confirm with BCLEAR")[0]
                raise Tripped(str(e))
            raise DriverError(str(e))
        text = self._reply_text(val)
        resp = "+OK\\r\\n" if val == "OK" else f"${len(text.encode())}\\r\\n{text}\\r\\n"
        self.trace.append({"t": self.elapsed, "kind": "rx", "depth": d,
                           "text": "+OK" if val == "OK" else f'"{text}"', "resp": resp})
        if cmd == "BTAKE":
            self.holding = True
            doc = json.loads(val)
            self.bench_state(doc)
            t = doc.get("trip")
            self.trip = f"{t['instrument']} {t['resource']}: {t['cause']}" if t else None
        elif cmd in ("BCLEAR", "BRELEASE"):
            self.trip = None
        if cmd in ("IREAD", "IWRITE") and len(args) >= 3:
            value = val if cmd == "IREAD" else args[3] if len(args) > 3 else ""
            self.seen.setdefault(args[1], {})[args[2]] = value
        return val

    def _insts(self, spec):
        spec = (spec or "").strip()
        return list(self.ws.bench.instruments) if spec in ("", "*") else spec.split()

    def connect(self):
        """Make sure TestCore runs and is connected. Returns notes; raises TcError."""
        notes = self.link.connect(self.ws.bench)
        for n in notes:
            self.log(f"[TC] {n}", "warn" if "not" in n else "info")
        return notes

    def _take(self):
        """BTAKE: this TCSeq becomes the controller. The reply is the state of the bench."""
        doc = json.loads(self._tc(["BTAKE"]))
        bad = [f"{n} ({i.get('reason') or i['state']})" for n, i in doc.get("instruments", {}).items()
               if i.get("state") != "OK"]
        if bad:
            self.log("[TC] instruments in FAULT: " + ", ".join(bad) + " (IRECONNECT)", "warn")
            self._msg("warn", "instruments in FAULT at BTAKE: " + ", ".join(bad))
        last = doc.get("last_loss") or {}
        if last.get("not_safe"):
            text = (f"the last time the bench was lost ({last.get('cause')}) these instruments were "
                    f"NOT made safe: {', '.join(last['not_safe'])}")
            self.log(f"[TC] {text}", "error")
            self._msg("error", text)
        return doc

    def bench_state(self, doc):
        """The state of the instruments from a bench document (BINFO, or the reply to BTAKE)."""
        self.inst_state = {n: (i.get("state", "?"), i.get("reason") or "")
                           for n, i in doc.get("instruments", {}).items()}

    def refresh_state(self):
        """BINFO, outside a run (the journal records every command of the controller: the GUI
        does not poll during a run, the events keep the state up to date)."""
        doc = self.link.binfo()
        self.bench_state(doc)
        return doc

    def _release(self):
        """BRELEASE: every instrument safe, bench free. A FAULT reply names what is NOT safe."""
        self._tc(["BRELEASE"])

    def _session_open(self, auto):
        self.label(f"session · bench {self.ws.bench.name} · TestCore {self.link.where()}", "session")
        self.auto_session = auto

    def _session_close(self):
        if self.holding:
            self.label("end of run: the bench is still taken → BRELEASE (every instrument safe)", "stop")
            try:
                self._release()
            except DriverError as e:
                self.log(f"[TC] BRELEASE: {e}", "error")
                self._msg("error", f"bench released at the end of the run: {e}")
        self.label(f"session closed · {self.outcome}", "session")

    # --- events of TestCore (observation connection) -----------------------------------------
    def drain_events(self):
        """Read the events of TestCore and return them. The trip of a guard only sets self.trip:
        TestCore has already done the safety, the sequence decides the rest. Losing the bench or
        the connection ends the run (stop_cause): without them it cannot go on."""
        events = self.link.pending_events()
        for channel, p in events:
            kind = p.get("type", "")
            inst = p.get("instrument", "")
            self.trace.append({"t": self.elapsed, "kind": "push", "depth": self._depth(),
                               "text": f"event {channel} {kind} {inst}".rstrip(),
                               "resp": json.dumps(p)})
            running = not self.finished
            if channel == "link":
                self.holding = False
                self.log("[TC] connection to TestCore lost", "error")
                if running:
                    self.stop_cause = "connection to TestCore lost"
            elif channel == "bench" and kind == "lost":
                not_safe = p.get("not_safe") or []
                if not_safe:
                    self.log(f"[TC] bench lost ({p.get('cause')}): NOT safe: {', '.join(not_safe)}", "error")
                self.trip = None            # the latch goes with the bench
                if self.holding:            # not our own BRELEASE: somebody else ended it
                    self.holding = False
                    self.log(f"[TC] bench lost: {p.get('cause')}", "error")
                    if running:
                        self.stop_cause = f"bench lost: {p.get('cause')}"
            elif channel == "instrument" and kind == "GUARD_FAULT":
                where = f"{inst} {p.get('resource', '')}".strip()
                at = time.strftime("%H:%M:%S", time.localtime((p.get("timestamp") or 0) / 1e6))
                self.trip = f"{where}: {p.get('cause', '')} at {at}"     # as in the -TRIPPED reply
                if p.get("safe_state") not in (None, "", "ok"):
                    self.trip += f"; actions failed: {p.get('safe_state')}"
                actions = "; ".join(p.get("actions") or [])
                self.log(f"[TC] GUARD_FAULT {self.trip} → {actions} → TC.tripped", "event")
                if running:
                    self._msg("error", f"GUARD_FAULT {self.trip} (TestCore: {actions})")
            elif channel == "instrument" and kind == "GUARD_SIGNAL":
                text = f"GUARD_SIGNAL {inst} {p.get('resource', '')}: {p.get('cause', '')}"
                self.log(f"[TC] {text}", "warn")
                if running:
                    self._msg("warn", text)
            elif channel == "instrument" and kind == "FAULT":
                self.inst_state[inst] = ("FAULT", p.get("reason", ""))
                self.log(f"[TC] {inst} → FAULT ({p.get('reason', '')})", "error")
            elif channel == "instrument" and kind == "RECONNECT":
                self.inst_state[inst] = ("OK", "")
                self.log(f"[TC] {inst} reconnected → OK", "event")
        return events

    # --- variables ------------------------------------------------------------
    def _decl(self, frame, scope, name):
        lst = {"Params": frame.seq.params, "Locals": frame.seq.locals,
               "FileVars": frame.file.globals}.get(scope, self.ws.bench.variables)
        for v in lst:
            if v.name == name:
                return v
        raise StepError(f"{scope}.{name} not declared")

    def _store(self, frame, scope):
        if scope == "Params":
            return frame.params
        if scope == "Locals":
            return frame.locals
        if scope == "FileVars":
            return self.file_globals[frame.file.name]
        return self.bench_vars

    def set_var(self, frame, target, value):
        scope, _, name = target.strip().partition(".")
        decl = self._decl(frame, scope, name)
        try:
            self._store(frame, scope)[name] = coerce(decl.type, value)
        except (ValueError, TypeError, SyntaxError):
            raise StepError(f"value {value!r} not compatible with {target} ({decl.type})")

    def get_var(self, frame, target):
        scope, _, name = target.strip().partition(".")
        return self._store(frame, scope)[name]

    def namespace(self, frame):
        ns = dict(FUNCS)
        ns.update({"Params": NS(frame.params), "Locals": NS(frame.locals),
                   "FileVars": NS(self.file_globals[frame.file.name]),
                   "BenchVars": NS(self.bench_vars), "uut_outcome": self.uut_outcome,
                   "TC": NS({"tripped": self.trip is not None, "trip": self.trip or ""}),
                   "True": True, "False": False, "None": None})
        return ns

    def preview(self, expr, seq, file, frame=None):
        """Evaluate an expression outside a run (Check button): with the paused frame's values if
        given, otherwise with the declared initial values. Returns (value, {name: value})."""
        if frame is not None:
            ns = self.namespace(frame)
        else:
            init = lambda vs: {v.name: coerce(v.type, start_value(v)) for v in vs}
            ns = dict(FUNCS)
            ns.update({"Params": NS(init(seq.params)), "Locals": NS(init(seq.locals)),
                       "FileVars": NS(init(file.globals)), "BenchVars": NS(init(self.ws.bench.variables)),
                       "uut_outcome": lambda: "Passed", "TC": NS({"tripped": False, "trip": ""}),
                       "True": True, "False": False, "None": None})
        used = {}
        for ref in expr_names(expr):
            sc, _, n = ref.partition(".")
            try:
                used[ref] = getattr(ns[sc], n)
            except Exception:
                pass
        val = eval(compile(expr_source(expr), "<expr>", "eval"), {"__builtins__": {}}, ns)
        return val, used

    def eval(self, frame, expr):
        try:
            return eval(compile(expr_source(expr), "<expr>", "eval"),
                        {"__builtins__": {}}, self.namespace(frame))
        except StepError:
            raise
        except Exception as e:
            raise StepError(f"error in «{expr}»: {e}")

    def fmt(self, frame, text):
        return FMT_RE.sub(lambda m: format_value(self.eval(frame, m.group(1))), text or "")

    # --- lifecycle --------------------------------------------------------------
    def start(self, seq, file, use_flow, steps_subset=None):
        """Prepare a run. TestCore must answer: raises TcError (nothing started) if it does not."""
        if not self.link.connected:
            self.connect()
        self.exec_id += 1
        self.frames = []
        self.file_globals = {f.name: {v.name: coerce(v.type, start_value(v)) for v in f.globals}
                             for f in self.ws.files()}
        self.bench_vars = {v.name: coerce(v.type, start_value(v)) for v in self.ws.bench.variables}
        self.step_result = {}
        self.step_time = {}
        self.last_step = None
        self.terminating = False
        self.outcome = ""
        self.uut = self._new_uut()
        self.t_start = time.perf_counter()
        self.t_end = None
        self.tags = {}                      # Tag steps of this run (also in the DB)
        self.resume_at = None
        self.in_step = False
        self.stop_cause = None
        self.inter = None
        self.watch_last = {}
        self.link.pending_events()          # what happened before this run is not about it
        self.serial = ""            # UUT serial of this run (set by DB Open)
        self.db_outcome = None      # set by DB Close
        kind = "steps" if steps_subset is not None else "uut" if use_flow else "sequence"
        entry = f"{self.ws.flow.name} › {self.ws.flow.entry}" if use_flow else f"{file.name} › {seq.name}"
        self._begin_run(kind, entry)
        self._session_open(auto=not use_flow)
        if steps_subset is not None:
            tmp = Sequence(seq.name, params=seq.params, locals=seq.locals)
            tmp.groups["Main"] = steps_subset
            self.gen = self._auto_take(self._run_sequence(tmp, file, {}))
        elif use_flow:
            self.gen = self._run_sequence(self.ws.flow.seq(self.ws.flow.entry), self.ws.flow, {})
        else:
            self.gen = self._auto_take(self._run_sequence(seq, file, {}))
        self.finished = False

    def _auto_take(self, gen):
        """Without the flow the engine takes the bench (its Take step is not there); the
        end of the run releases it. A refusal (bench in use by another program) is the error of
        the run."""
        self.label("no flow → the engine takes the bench", "session")
        try:
            self._take()
        except DriverError as e:
            raise StepError(f"BTAKE: {e}")
        yield from gen

    def advance(self):
        """Run until the next pause point. Returns False when the run is over."""
        if self.finished:
            return False
        try:
            self.drain_events()
            if self.stop_cause and not self.terminating:
                cause, self.stop_cause = self.stop_cause, None
                self._stopping(cause)
                self._throw(TerminateRun(cause))
            elif self.resume_at is not None and time.perf_counter() < self.resume_at:
                return True                 # a Wait step: the run stays on it, the GUI goes on
            elif self.inter is not None:
                try:
                    next(self.inter)
                except StopIteration:
                    self.inter = None
                except TerminateRun as e:   # a stop during the interactive rows: now the run
                    self.inter = None
                    self.gen.throw(e)
            else:
                next(self.gen)
            return True
        except StopIteration:
            self.finished = True
            self.outcome = self.outcome or self.uut_outcome()
        except TerminateRun as e:
            self.finished = True
            self.outcome = f"Terminated ({e})"
        except StepError as e:
            self.finished = True
            self.outcome = f"Error: {e}"
        self.frames = []
        self._end()
        return False

    def _throw(self, exc):
        """A stop goes first to the interactive rows (their calls run their Cleanup), then to the run."""
        if self.inter is not None:
            try:
                self.inter.throw(exc)
                return                      # a Cleanup row of a call: advance() goes on with it
            except StopIteration:
                pass
            except TerminateRun as e:
                exc = e
            self.inter = None
        self.gen.throw(exc)

    # --- debugging while paused ---------------------------------------------------
    def break_here(self):
        """At a pause point: True when the breakpoint of the row stops the run. With a condition,
        only when it is true; a condition that cannot be evaluated stops, and says why (bp_note)."""
        self.bp_note = ""
        fr = self.frames[-1] if self.frames else None
        s = fr.step if fr is not None else None
        if s is None or not s.breakpoint:
            return False
        cond = s.bp_cond.strip()
        if cond:
            try:
                if not self.eval(fr, cond):
                    return False
            except StepError as e:
                self.bp_note = f"condition not evaluated: {e}"
                return True
        if cond:
            self.bp_note = f"{cond} is true"
        return True

    # Watches: expressions the GUI shows at every pause; one can stop the run when its value
    # changes or when it becomes true. A watch is a dict: id, expr, brk ("none", "change",
    # "true"), file and seq (the sequence or file whose variables it reads, or None).
    def _watch_frame(self, w):
        """The innermost frame where the watch can be read, or None (its sequence is not running)."""
        for f in reversed(self.frames):
            if (w.get("file") is None or f.file.name == w["file"]) and (w.get("seq") is None or f.seq.name == w["seq"]):
                return f
        return None

    def watch_value(self, w):
        """(True, value) or (False, why not)."""
        fr = self._watch_frame(w)
        if fr is None:
            return False, "not running" if self.frames else "no run"
        try:
            return True, self.eval(fr, w["expr"])
        except StepError as e:
            return False, str(e)

    def check_watches(self, watches):
        """At a pause point, after a step: the text of the watches that stop the run, or "".
        A value read for the first time (the run started, its sequence was called) is the
        starting point, not a change; "true" stops when the value goes from false to true."""
        hits = []
        for w in watches:
            ok, v = self.watch_value(w)
            if not ok:
                self.watch_last.pop(w["id"], None)
                continue
            had, prev = w["id"] in self.watch_last, self.watch_last.get(w["id"])
            self.watch_last[w["id"]] = v
            if not had:
                continue
            if w["brk"] == "change" and v != prev:
                hits.append(f"{w['expr']}: {format_value(prev)} → {format_value(v)}")
            elif w["brk"] == "true" and bool(v) and not bool(prev):
                hits.append(f"{w['expr']} became true")
        return "; ".join(hits)

    def run_interactive(self, group, steps):
        """Run selected while paused: `steps` (rows of the paused sequence, whole blocks) run in
        the context of the paused frame; advance() runs them, then the run is where it was."""
        fr = self.frames[-1]
        self.uut["interactive"] += 1
        names = ", ".join(s.name for s in steps if s.type not in ("Else", "End"))
        self._msg("warn", f"run interactively while paused: {names}", fr, run_mode="Interactive")
        self.inter = self._interactive(fr, group, steps)

    def _interactive(self, frame, group, steps):
        saved = (frame.group, frame.pc, frame.step, frame.iteration, frame.loops, list(frame.loop_vars),
                 self.last_step)
        frame.loops = {}                # the loops of the selected rows, not those of the run
        frame.iteration = None
        self.label(f"▷ run selected while paused: {len(steps)} step(s) of {frame.seq.name}", "flow")
        try:
            yield from self._run_group(frame, group, steps=steps)
        except StepError:
            pass                        # already in the log and in the messages
        finally:
            frame.group, frame.pc, frame.step, frame.iteration, frame.loops = saved[:5]
            frame.loop_vars[:] = saved[5]
            self.last_step = saved[6]
            self.label(f"▷ back to {frame.seq.name} › {frame.step.name if frame.step else ''}", "flow")

    def jump_refusal(self, group, pc):
        """Why the row group[pc] cannot be the next of the paused sequence, or None. Same
        sequence and group, same blocks (not into or out of a For, While or If), not End or Else,
        not between the iterations of a step with a loop or inside a Wait."""
        fr = self.frames[-1]
        if self.inter is not None:
            return "the selected steps are still running"
        if self.in_step or fr.iteration is not None:
            return "the run is inside a step (a Wait, a step with a loop): go to the next step first"
        if group != fr.group:
            return f"the run is in {fr.group}, not in {group}"
        steps = fr.seq.groups[group]
        if steps[pc].type in ("End", "Else"):
            return f"{steps[pc].type} is not a step to stop on"
        info = analyze_blocks(steps)

        def blocks(i):
            return sorted(a for a, b in info.end_of.items() if a < i <= b)
        if blocks(pc) != blocks(fr.pc):
            return "the step is in another block: only steps of the same block (not into or out of a For, While or If)"
        return None

    def set_next(self, pc):
        """Next step here: the paused frame goes on from row pc (advance() moves it there,
        nothing runs). Written in the messages: the record says what the operator did."""
        fr = self.frames[-1]
        target = fr.seq.groups[fr.group][pc]
        self.uut["interactive"] += 1
        self._msg("warn", f"next step set in the pause: {fr.step.name} → {target.name}", fr,
                  run_mode="Interactive")
        self.label(f"↷ next step set in the pause: {target.name}", "flow")
        fr.jump = pc

    def _stopping(self, cause):
        """The bench or the connection to TestCore was lost: the run terminates and its Cleanup
        groups run (their instrument commands fail: TestCore has already made the bench safe)."""
        self.label(f"■ {cause} → terminate, run Cleanup", "stop")
        self._msg("error", f"run terminated: {cause}")
        self.terminating = True
        self.uut["term"] = True

    def _end(self):
        self.t_end = time.perf_counter()
        self.resume_at = None
        self.has_run = True
        self._keep_persistent()
        self._session_close()
        self.python.close()
        if self.recorder is not None:
            self.recorder.end(self.run_id, self.db_outcome or self.uut_outcome(), self.uut)

    def _begin_run(self, kind, entry):
        """The run record: who, where, which file versions, which configuration, which instruments."""
        sha = lambda d: hashlib.sha1(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()[:12]
        meta = {
            "entry": entry,
            "files": {f.name: {"kind": "flow" if f.kind == "flow" else "test sequence",
                               "sha1": sha(f.to_dict())} for f in self.ws.files()},
            "bench": {"name": self.ws.bench.name, "sha1": sha(self.ws.bench.to_dict())},
            "config": {"BenchVars": self.bench_vars, "FileVars": self.file_globals},
            "instruments": [{"name": n, "driver": d.get("driver", "")}
                            for n, d in self.ws.bench.instruments.items()],
        }
        if self.ws.bench.corrections:
            # the formulas and the files they read (sha1): the measurements can be traced back
            meta["corrections"] = dict(self.ws.bench.corrections)
            meta["correction_files"] = {f: corr.file_sha1(f) for fm in self.ws.bench.corrections.values()
                                        for f in corr.files_of(fm)}
        if self.recorder is not None:
            self.run_id = self.recorder.begin(kind, self.ws.bench.name,
                                              os.environ.get("USERNAME") or os.environ.get("USER") or "",
                                              meta)
        else:
            self.run_id += 1
        self.run_meta = meta

    def _ctx(self, frame, item=""):
        """Loop context of a row: text for the table, dict for the DB."""
        d = {}
        for fr in self.frames:
            for lv in fr.loop_vars:
                d[lv.split(".")[-1]] = self.get_var(fr, lv)
        if frame is not None and frame.iteration:
            d["iter"] = frame.iteration[0]
        text = " ".join(f"{k}={format_value(v)}" for k, v in d.items())
        if frame is not None and frame.iteration:
            text = text.replace(f"iter={frame.iteration[0]}", f"iter={frame.iteration[0]}/{frame.iteration[1]}")
        if item:
            d["item"] = int(item.split("=")[1].split("/")[0])
            text = f"{text} {item}".strip()
        return text, d

    def _msg(self, level, text, frame=None, s=None, run_mode="Normal"):
        """A message of the run (Log tab + DB)."""
        ctx, ctx_d = self._ctx(frame) if frame is not None else ("", {})
        if self.inter is not None:
            run_mode = "Interactive"
        m = {"run": self.run_id, "exec": self.exec_id, "serial": self.serial or "-",
             "seq": frame.seq.name if frame is not None else "", "step": s.name if s is not None else "",
             "sid": s.id if s is not None else "", "level": level, "text": text, "run_mode": run_mode,
             "ctx": ctx, "ctx_d": ctx_d, "time": time.strftime("%H:%M:%S")}
        self.messages.append(m)
        if self.recorder is not None:
            self.recorder.message(self.run_id, m)

    def _keep_persistent(self):
        """Persistent FileVars/BenchVars variables: the run's final value is kept as the start value
        of the next run (state/kept_values.json); the declared value in the files does not change."""
        self.kept = []
        stores = [("FileVars", f.globals, self.file_globals.get(f.name, {})) for f in self.ws.files()]
        stores.append(("BenchVars", self.ws.bench.variables, self.bench_vars))
        for scope, decls, store in stores:
            for v in decls:
                if v.persistent and v.name in store and store[v.name] != start_value(v):
                    v.kept = store[v.name]
                    self.kept.append(f"{scope}.{v.name}")
                    self.label(f"kept {scope}.{v.name} = {format_value(v.kept)}", "db")

    def _user_stop(self):
        self.terminating = True
        self.uut["term"] = True
        self.log("Stop requested → running Cleanup", "warn")
        self._msg("warn", "stop requested: running Cleanup")
        self.label("■ stop requested → run Cleanup", "stop")

    def terminate(self):
        if self.finished:
            return
        self.uut["term"] = True
        if self.terminating:
            self.log("Second stop: cleanup skipped", "error")
            self._msg("error", "second stop: cleanup skipped")
            self.label("■ second stop: cleanup skipped", "stop")
            if self.inter is not None:
                self.inter.close()
                self.inter = None
            self.gen.close()
            self.finished = True
            self.outcome = "Terminated (cleanup skipped)"
            self.frames = []
            self._end()
            return
        self._user_stop()
        try:
            self._throw(TerminateRun("user stop"))
        except StopIteration:
            self.finished = True
            self.outcome = self.outcome or "Terminated (user stop)"
            self.frames = []
            self._end()
        except TerminateRun as e:
            self.finished = True
            self.outcome = f"Terminated ({e})"
            self.frames = []
            self._end()

    # --- interpreter ----------------------------------------------------------
    def _run_sequence(self, seq, file, params, out_map=None, caller=None):
        frame = Frame(seq, file, params)
        self.frames.append(frame)
        if caller is None:
            self.label(f"▶ {file.name} › {seq.name}", "call")
        try:
            try:
                yield from self._run_group(frame, "Setup")
                yield from self._run_group(frame, "Main")
            except (TerminateRun, StepError):
                yield from self._run_group(frame, "Cleanup", cleanup=True)
                raise
            yield from self._run_group(frame, "Cleanup", cleanup=True)
            returned = {}
            if out_map and caller is not None:
                for pname, target in out_map.items():
                    self.set_var(caller, target, frame.params[pname])
                    returned[target] = frame.params[pname]
            return returned
        finally:
            self.last_values[(file.name, seq.name)] = {"Params": dict(frame.params),
                                                      "Locals": dict(frame.locals)}
            self.frames.pop()

    def _count(self, s):
        """Count the final status of a step into the UUT outcome."""
        st = self.step_result.get(s.id, ("", ""))[1]
        if st in self.uut:
            self._tally(st)

    def _not_executed(self, frame, s, status):
        """Run mode Skip / Force: a Test leaves its DB row (no value), any other step a message."""
        if s.type == "Test":
            p = s.props
            self._db_row(frame, s, None, p.get("unit", "") if field_used(s, "unit") else "", status,
                         p.get("comp", ""), "", run_mode=s.run_mode)
        else:
            self._msg("warn", f"not executed (run mode {s.run_mode})", frame, s, s.run_mode)

    def _count_error(self, step_type):
        if step_type not in CALL_TYPES:          # the failing inner step was already counted
            self._tally("Error")

    def _run_group(self, frame, group, cleanup=False, steps=None):
        """The rows of a group (or `steps`, the steps run interactively while paused)."""
        steps = frame.seq.groups[group] if steps is None else steps
        if steps:
            self.label(f"{frame.seq.name} · {group}", "group")
        info = analyze_blocks(steps)
        loop_state = {}
        loop_t0 = {}
        pc = 0
        while pc < len(steps):
            s = steps[pc]
            frame.group, frame.pc, frame.step = group, pc, s
            yield frame
            if frame.jump is not None:          # Next step here: go on from that row
                pc, frame.jump = frame.jump, None
                continue
            t = s.type
            t0 = self.elapsed
            skip_to = info.end_of.get(pc, pc) + 1 if t in BLOCK_START else pc + 1
            if t == "Comment":                  # a note: no action, no status, no time
                pc += 1
                continue
            if s.run_mode == "Skip" and t not in ("Else", "End"):
                self._res(s, "", "Skipped")
                self.label(f"S {s.name}: run mode Skip", "flow")
                self._not_executed(frame, s, "SKIPPED")
                pc = skip_to
                continue
            if s.run_mode in ("Force Pass", "Force Fail"):       # not executed: status set directly
                st = "PASS" if s.run_mode == "Force Pass" else "FAIL"
                self._res(s, "", st)
                self._tally(st)
                self._tally("forced")
                self.label(f"{'P' if st == 'PASS' else 'F'} {s.name}: run mode {s.run_mode} (not executed)", "flow")
                self._not_executed(frame, s, st)
                self.step_time[s.id] = 0.0
                self.last_step = s
                pc += 1
                continue
            try:
                pre = s.props.get("precondition", "").strip()
                if pre and not self.eval(frame, pre):
                    self._res(s, "", "Skipped")
                    self.last_step = s
                    pc = skip_to
                    continue
                if t in LOOPS and pc not in loop_state:
                    loop_t0[pc] = self.elapsed
                if t == "For":
                    p = s.props
                    if pc not in loop_state:
                        v = float(self.eval(frame, p["start"]))
                        loop_state[pc] = (float(self.eval(frame, p["stop"])),
                                          float(self.eval(frame, p["step"])))
                        frame.loop_vars.append(p["var"])
                        stop, inc = loop_state[pc]
                        total = max(0, int((stop - v) / inc + 1e-9) + 1) if inc else None
                        frame.loops[pc] = [s.name, 1, total]
                    else:
                        v = float(self.get_var(frame, p["var"])) + loop_state[pc][1]
                        frame.loops[pc][1] += 1
                    stop, inc = loop_state[pc]
                    if (inc >= 0 and v > stop + 1e-12) or (inc < 0 and v < stop - 1e-12):
                        del loop_state[pc]
                        frame.loops.pop(pc, None)
                        frame.loop_vars.remove(p["var"])
                        self._res(s, "", "")
                        self.step_time[s.id] = self.elapsed - loop_t0.pop(pc, self.elapsed)
                        pc = info.end_of[pc] + 1
                    else:
                        self.set_var(frame, p["var"], v)
                        self._res(s, format_value(v), "")
                        self.label(f"↻ {s.name}: {p['var']} = {format_value(v)}", "loop")
                        pc += 1
                elif t == "ForEach":
                    p = s.props
                    if pc not in loop_state:
                        loop_state[pc] = [list(self.eval(frame, p["items"])), 0]
                        frame.loop_vars.append(p["var"])
                    else:
                        loop_state[pc][1] += 1
                    items, idx = loop_state[pc]
                    frame.loops[pc] = [s.name, idx + 1, len(items)]
                    if idx >= len(items):
                        del loop_state[pc]
                        frame.loops.pop(pc, None)
                        frame.loop_vars.remove(p["var"])
                        self._res(s, "", "")
                        self.step_time[s.id] = self.elapsed - loop_t0.pop(pc, self.elapsed)
                        pc = info.end_of[pc] + 1
                    else:
                        self.set_var(frame, p["var"], items[idx])
                        self._res(s, format_value(items[idx]), "")
                        self.label(f"↻ {s.name} {idx + 1}/{len(items)}: {p['var']} = "
                                   f"{format_value(items[idx])}", "loop")
                        pc += 1
                elif t == "While":
                    ok = bool(self.eval(frame, s.props["cond"]))
                    self._res(s, format_value(ok), "")
                    self.label(f"⟳ {s.name}: {'true' if ok else 'false → exit'}", "loop")
                    if ok:
                        loop_state[pc] = True
                        frame.loops[pc] = [s.name, frame.loops[pc][1] + 1 if pc in frame.loops else 1, None]
                        pc += 1
                    else:
                        loop_state.pop(pc, None)
                        frame.loops.pop(pc, None)
                        self.step_time[s.id] = self.elapsed - loop_t0.pop(pc, self.elapsed)
                        pc = info.end_of[pc] + 1
                elif t == "If":
                    ok = bool(self.eval(frame, s.props["cond"]))
                    self._res(s, format_value(ok), "")
                    self.label(f"◇ {s.name}: {'true' if ok else 'false'}", "flow")
                    if ok:
                        pc += 1
                    elif pc in info.else_of:
                        pc = info.else_of[pc] + 1
                    else:
                        pc = info.end_of[pc] + 1
                elif t == "Else":
                    pc = info.end_of[info.if_of_else[pc]] + 1
                elif t == "End":
                    st = info.start_of[pc]
                    pc = st if steps[st].type in LOOPS else pc + 1
                elif t == "Exit Loop":
                    lp = info.loop_of_break[pc]
                    loop_state.pop(lp, None)
                    frame.loops.pop(lp, None)
                    lv = steps[lp].props.get("var")
                    if lv in frame.loop_vars:
                        frame.loop_vars.remove(lv)
                    self.step_time[steps[lp].id] = self.elapsed - loop_t0.pop(lp, self.elapsed)
                    pc = info.end_of[lp] + 1
                elif t == "Sub Sequence":
                    target = frame.file.seq(s.props["sequence"])
                    yield from self._call(frame, s, target, frame.file)
                    self.step_time[s.id] = self.elapsed - t0
                    pc += 1
                elif t == "Hook":
                    cb = s.props["hook"]
                    target, tfile = self.ws.client.seq(cb), self.ws.client
                    if target is None:
                        target, tfile = self.ws.flow.seq(cb), self.ws.flow
                    yield from self._call(frame, s, target, tfile)
                    self.step_time[s.id] = self.elapsed - t0
                    pc += 1
                elif t in LOOPABLE and s.props.get("loop", "None") != "None":
                    yield from self._looped(frame, s)
                    self.step_time[s.id] = self.elapsed - t0
                    self._count(s)
                    pc += 1
                else:
                    yield from self._do(frame, s)
                    self.step_time[s.id] = self.elapsed - t0
                    self._count(s)
                    pc += 1
                self.last_step = s
            except StepError as e:
                self.last_step = s
                self.step_time[s.id] = self.elapsed - t0
                frame.iteration = None
                self._res(s, str(e)[:60], "Error")
                self.log(f"{frame.seq.name} › {s.name}: {e}", "error")
                self._msg("error", str(e), frame, s)
                mode = s.props.get("on_error", "Stop")
                if cleanup:
                    mode = "Continue"            # Cleanup always goes on
                self.label(f"✖ {s.name}: {e}", "stop")
                self._count_error(t)
                if mode == "Continue":
                    pc = skip_to
                    continue
                raise

    def _do(self, frame, s):
        """One execution of a step. A Wait really waits: advance() holds the run on it until the
        time is up, and the GUI goes on meanwhile (the wait is inside the step, not a pause point)."""
        if s.type != "Wait":
            self._action(frame, s)
            return
        try:
            sec = float(self.eval(frame, s.props["seconds"]))
        except (TypeError, ValueError) as e:
            raise StepError(f"seconds: {e}")
        self._res(s, format_value(sec), "Running")
        self.resume_at = time.perf_counter() + sec
        self.in_step = True
        try:
            yield frame
        finally:
            self.in_step = False
            self.resume_at = None
        self._res(s, format_value(sec))

    def _looped(self, frame, s):
        """Step looping: Fixed count | Until pass | Until fail (max N)."""
        p = s.props
        mode = p.get("loop")
        n = max(1, int(float(self.eval(frame, p.get("loop_count", "1")))))
        stats, shown, last = [], [], ""
        for k in range(n):
            if k:
                yield frame                       # pause point between iterations
            frame.iteration = (k + 1, n)
            self.label(f"⟲ {s.name} iteration {k + 1}/{n}", "loop")
            yield from self._do(frame, s)
            last, st = self.step_result[s.id]
            stats.append(st)
            if last:
                shown.append(last)
            if mode == "Until pass" and st == "PASS":
                break
            if mode == "Until fail" and st == "FAIL":
                break
        frame.iteration = None
        done = len(stats)
        if mode == "Until pass":
            status = "PASS" if stats[-1] == "PASS" else "FAIL"
        elif "FAIL" in stats:
            status = "FAIL"
        elif "PASS" in stats:
            status = "PASS"
        else:
            status = stats[-1]
        value = ", ".join(shown) if s.type == "Test" else last
        self._res(s, value, status)
        self.label(f"⟲ {s.name}: {done} iterations → {status}", "loop")

    def _call(self, frame, s, target, tfile):
        if target is None:
            raise StepError("sequence to call not found")
        # inputs: bound expression, else the declared default (required ones are validated)
        # outputs: start from the declared default, copied back to the bound variable at return
        args, outs = {}, {}
        for p in target.params:
            expr = (s.props.get("params") or {}).get(p.name, "").strip()
            if not expr:
                continue
            if p.direction == "out":
                outs[p.name] = expr
            else:
                args[p.name] = self.eval(frame, expr)
        where = "" if tfile is frame.file else f" [{tfile.name}]"
        self._res(s, "", "Running")
        self.log(f"→ sub sequence {target.name}{where}", "call")
        a = ", ".join(f"{k}={format_value(v)}" for k, v in args.items())
        self.label(f"→ {s.name}: {target.name}({a}){where}", "call")
        try:
            returned = yield from self._run_sequence(target, tfile, args, outs, frame)
        except StepError as e:
            self._res(s, "", "Error")
            raise StepError(f"{target.name} failed: {e}")
        except TerminateRun:
            self._res(s, "", "Stopped")
            raise
        ret = ", ".join(f"{k} ← {format_value(v)}" for k, v in (returned or {}).items())
        self.label(f"↩ {target.name}" + (f": {ret}" if ret else ""), "call")
        self._res(s, ", ".join(format_value(v) for v in (returned or {}).values()), "Done")

    def _source(self, frame, p):
        """Value judged by a test step: a driver resource, a raw query or an expression."""
        mode = p.get("mode", "Resource")
        if mode == "Expression":
            return self.eval(frame, p["expr"])
        if mode == "Raw":
            return self._tc(["IRAW", p["instrument"], p["command"]])
        return self._tc(["IREAD", p["instrument"], p["resource"]])

    def _limit(self, frame, p, key):
        text = (p.get(key) or "").strip()
        if not text:
            return None
        v = self.eval(frame, text)
        try:
            return float(v)
        except (TypeError, ValueError):
            raise StepError(f"{key} limit {format_value(v)!r} is not a number")

    @staticmethod
    def _items(val, group):
        """The values a Test judges: a list gives one value per item. A numeric reply with commas
        (SCPI, e.g. "-41.2,-40.8,-42.0") is split; a text is never split (*IDN? has commas)."""
        if isinstance(val, (list, tuple)):
            return list(val)
        if group in ("Number", "None") and isinstance(val, str):
            try:                            # TestCore answers with text: a number is a number
                return [float(x) for x in val.split(",")] if "," in val else float(val)
            except ValueError:
                pass
        return val

    @staticmethod
    def _judge_one(comp, group, v, lim, expected, ignore_case):
        if group == "None":
            return "Recorded"
        if group == "Number":
            try:
                x = float(v)
            except (TypeError, ValueError):
                raise StepError(f"value {format_value(v)!r} is not a number: use a String check")
            return judge(comp, x, **lim)
        if group == "String":
            try:
                ok = string_match(comp, v if isinstance(v, str) else format_value(v), expected, ignore_case)
            except re.error as e:
                raise StepError(f"invalid regular expression {expected!r}: {e}")
            return "PASS" if ok else "FAIL"
        if isinstance(v, bool) or isinstance(v, (int, float)):
            b = bool(v)
        elif isinstance(v, str) and v.strip().lower() in ("true", "1", "on", "yes", "pass"):
            b = True
        elif isinstance(v, str) and v.strip().lower() in ("false", "0", "off", "no", "fail"):
            b = False
        else:
            raise StepError(f"value {format_value(v)!r} is not a boolean")
        return "PASS" if b == (comp == "TRUE") else "FAIL"

    def _test(self, frame, s):
        """Test: read the value, write one DB row per value and judge it with the check."""
        p = s.props
        comp = p.get("comp", "GELE")
        group = check_group(comp)
        val = self._source(frame, p)
        val, note = self._correct(frame, p, val)
        lim, expected = {}, ""
        if group == "Number":
            lim = {k: self._limit(frame, p, k) for k in ("low", "high", "nominal", "tol") if field_used(s, k)}
            if all(v is None for v in lim.values()):
                group = "None"                   # a range without limits: characterization datum
        elif group == "String":
            e = self.eval(frame, p["expected"])
            expected = e if isinstance(e, str) else format_value(e)
        items = self._items(val, group)
        is_list = isinstance(items, list)
        values = items if is_list else [items]
        if is_list and not values and group != "None":
            raise StepError("the value is an empty list: nothing to test")
        unit = p.get("unit", "") if field_used(s, "unit") else ""
        ic = bool(p.get("ignore_case"))
        limits = "" if group == "None" else check_text(comp, "x", expected=expected, ignore_case=ic,
                                                       values=True, **lim)
        stats = []
        for k, v in enumerate(values):
            st = self._judge_one(comp, group, v, lim, expected, ic)
            stats.append(st)
            self._db_row(frame, s, v, unit, st, comp if group != "None" else "", limits,
                         f"item={k + 1}/{len(values)}" if is_list else "", lim,
                         expected if group == "String" else None, corr=note.strip(" ()"))
        status = "FAIL" if "FAIL" in stats else "PASS" if "PASS" in stats else "Recorded"
        if p.get("target"):
            self.set_var(frame, p["target"], items)
        shown = ", ".join(format_value(v) for v in values) if is_list else format_value(items)
        self._res(s, shown, status)
        tgt = f" → {p['target']}" if p.get("target") else ""
        lim_t = f"  ({limits})" if limits else ""
        self.label(f"◉ {s.name}: {p['result']} = {shown} {unit}{note}{lim_t} "
                   f"{status if status != 'Recorded' else 'recorded'} → DB{tgt}", "meas")

    def _correct(self, frame, p, val):
        """The value with the step's correction applied, and a note for the log: (value, " (sa_in)").
        Without a correction the value is returned as read."""
        name = p.get("corr", "none") or "none"
        if name == "none":
            return val, ""
        formula = self.ws.bench.corrections.get(name)
        if formula is None:
            raise StepError(f"correction {name} is not defined in the bench")
        at = (p.get("corr_at") or "").strip()
        x = self.eval(frame, at) if at else None
        items = self._items(val, "Number")
        try:
            out = corr.apply(formula, items, x, FUNCS)
        except Exception as e:
            raise StepError(f"correction {name}: {e}")
        where = f" @ {format_value(x)}" if at else ""
        return out, f" ({name}{where})"

    def _db_row(self, frame, s, val, unit, status, comp, limits, item="", lim=None, expected=None,
                run_mode="Normal", corr=""):
        """One DB row per judged value, with the loop context (and the item of a list)."""
        p = s.props
        ctx, ctx_d = self._ctx(frame, item)
        if self.inter is not None:
            run_mode = "Interactive"
        row = {
            "run": self.run_id, "serial": self.serial or "-",
            "seq": frame.seq.name, "step": s.name, "sid": s.id, "exec": self.exec_id, "name": p["result"],
            "value": val, "unit": unit, "comp": comp, "limits": limits,
            "status": status if status != "Recorded" else "—", "run_mode": run_mode,
            "ctx": ctx, "ctx_d": ctx_d, "ts": time.time(), "expected": expected, "corr": corr}
        row.update({k: v for k, v in (lim or {}).items() if v is not None})
        self.results.append(row)
        if self.recorder is not None:
            self.recorder.result(self.run_id, row)

    def _python(self, frame, s, mod, fn, kwargs):
        """The function of a Python step, in the process of the interpreter of the bench."""
        decl = self.ws.bench.python
        err = pyhost.declaration_error(decl)
        if err:
            raise StepError(err)
        sec = decl["timeout_s"]
        own = (s.props.get("timeout") or "").strip()
        if own:
            sec = self.eval(frame, own)
            if isinstance(sec, bool) or not isinstance(sec, (int, float)) or not 0 < sec < float("inf"):
                raise StepError(f"timeout must be a number of seconds > 0, not {format_value(sec)}")
        try:
            return self.python.call(decl["interpreter"], mod, fn, kwargs, sec)
        except pyhost.PythonError as e:
            for line in e.traceback.splitlines():
                self.log(f"  {line}", "error")
            raise StepError(str(e))
        except pyhost.PythonStopped:
            self._res(s, "", "Stopped")
            if self.terminating:            # a second Stop, during the Cleanup
                raise StepError(f"{mod}.{fn}: ended by Stop")
            self._user_stop()
            raise TerminateRun("user stop")

    def _action(self, frame, s):
        p, t = s.props, s.type
        try:
            if t == "Take":
                doc = self._take()
                self._res(s, f"{len(doc.get('instruments', {}))} instruments")
            elif t == "Init":
                insts = self._insts(p.get("instruments"))
                cfg = (p.get("config") or "").strip()
                for i in insts:
                    self._tc(["IINIT", i] + ([cfg] if cfg else []))
                self._res(s)
            elif t == "Release":
                self._release()
                self._res(s)
            elif t == "Command":
                line = self.fmt(frame, p["line"]).strip()
                try:
                    words = shlex.split(line, posix=True)
                except ValueError as e:
                    raise StepError(f"command line: {e}")
                if not words:
                    raise StepError("empty command line")
                val = self._tc(words)
                if p.get("target"):
                    self.set_var(frame, p["target"], val)
                self._res(s, format_value(self._reply_text(val)))
            elif t == "Write":
                val = self.eval(frame, p["value"])
                self._tc(["IWRITE", p["instrument"], p["resource"], format_value(val)])
                self._res(s, format_value(val))
            elif t == "Read":
                val = self._tc(["IREAD", p["instrument"], p["resource"]])
                val, note = self._correct(frame, p, val)
                self.set_var(frame, p["target"], val)
                self._res(s, format_value(val) + note)
            elif t == "Raw":
                val = self._tc(["IRAW", p["instrument"], p["command"]])
                if p.get("target"):
                    self.set_var(frame, p["target"], val)
                self._res(s, format_value(val))
            elif t == "Test":
                self._test(frame, s)
            elif t == "Assign":
                val = self.eval(frame, p["expr"])
                self.set_var(frame, p["target"], val)
                self._res(s, format_value(val))
            elif t == "Python":
                mod, fn = p["module"].strip(), p["function"].strip()
                kwargs = {k: self.eval(frame, x) for k, x in (p.get("inputs") or {}).items() if (x or "").strip()}
                out = self._python(frame, s, mod, fn, kwargs)
                for k, tgt in (p.get("outputs") or {}).items():
                    if not (tgt or "").strip():
                        continue
                    if k not in out:
                        raise StepError(f"function did not return '{k}'")
                    self.set_var(frame, tgt, out[k])
                bound = [k for k, tgt in (p.get("outputs") or {}).items() if (tgt or "").strip()]
                self._res(s, ", ".join(format_value(out[k]) for k in (bound or list(out))))
            elif t == "Message":
                text = self.fmt(frame, p["text"])
                want = bool(p.get("target"))
                proposed = ""
                if want and (p.get("default") or "").strip():
                    proposed = format_value(self.eval(frame, p["default"]))
                ok, value = self.ask(text, p.get("buttons", "OK"), want, proposed)
                if not ok:
                    raise TerminateRun("cancelled by operator")
                if want:
                    self.set_var(frame, p["target"], value)
                    self._msg("info", f"operator input: {p['target']} = {format_value(value)}", frame, s)
                self._res(s, format_value(value) if want else "")
            elif t == "Tag":
                key = p["key"].strip()
                text = format_value(self.eval(frame, p["value"]))
                self.tags[key] = text
                if self.recorder is not None:
                    self.recorder.tag(self.run_id, key, text)
                self.label(f"# {key} = {text}", "db")
                self._res(s, text)
            elif t == "Log":
                text = self.fmt(frame, p["text"])
                self.log(text, "info")
                self._msg("info", text, frame, s)
                self._res(s)
            elif t == "DB Open":
                serial = format_value(self.eval(frame, p["serial"]))
                if self.recorder is not None:
                    self.recorder.set_serial(self.run_id, serial)
                self.run_info = {"id": self.run_id, "serial": serial, "t0": self.elapsed}
                self.serial = serial
                self.log(f"[DB] run #{self.run_id} opened, UUT {serial}", "db")
                self.label(f"DB run #{self.run_id} opened · UUT {serial}", "db")
                self._res(s, str(self.run_id))
            elif t == "DB Close":
                if self.run_info is None:
                    self._res(s, "no run open", "Skipped")
                    return
                status = format_value(self.eval(frame, p["status"]))
                rid = self.run_info["id"]
                u = self.uut
                counts = f"{u['PASS']} pass · {u['FAIL']} fail · {u['Error']} error · {u['Recorded']} recorded"
                self.log(f"[DB] run #{rid} closed: {status} ({counts})", "db")
                self.label(f"DB run #{rid} closed · {status} · {counts}", "db")
                self.outcome = status
                self.db_outcome = status
                self.run_info = None
                self._res(s, status)
        except Tripped:
            # not executed: TestCore keeps the instruments still until the sequence confirms the
            # trip (BCLEAR). Not an error: the sequence reads TC.tripped and decides.
            self._res(s, "", "Tripped")
            self.label(f"⊘ {s.name}: refused, trip not confirmed ({self.trip})", "stop")
        except DriverError as e:
            raise StepError(str(e))

    # --- console: command lines to TestCore on the run's connection ---------------------------
    def console(self, line):
        """A line typed in the console. "? expr" evaluates an expression in the paused frame;
        anything else is a TestCore command line, sent as it is on the control connection (the
        same one as the run: TCSeq sees every command)."""
        text = line.strip()
        if not text:
            return ""
        try:
            if text[0] in "?=":
                frame = self.frames[-1] if self.frames else None
                if frame is None:
                    return "no active run: expressions need a frame"
                return format_value(self.eval(frame, text[1:]))
            try:
                words = shlex.split(text, posix=True)
            except ValueError as e:
                return f"-{e}"
            if not self.link.connected:
                self.connect()
            self.label(f"console › {text}", "console")
            cmd = words[0].upper()
            val = self._tc(words)
            if cmd == "BTAKE":
                doc = json.loads(val)
                return "\n".join(f"{n} {i['state']} {i.get('reason', '')}".rstrip()
                                 for n, i in doc.get("instruments", {}).items()) or "bench taken"
            if isinstance(val, (list, tuple)):
                return "\n".join(self._reply_text(v) for v in val)
            return self._reply_text(val)
        except (DriverError, StepError, TcError) as e:
            return f"-{e}"
