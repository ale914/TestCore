"""The functions of the Python steps run in their own process, with the interpreter of the bench.

The bench declares it in bench.json (no default: without it a Python step is a validation error):

    "python": {"interpreter": ".venv/Scripts/python.exe", "timeout_s": 10}

  interpreter  absolute, or relative to TCSeq: it can have the packages the modules need (numpy, …)
  timeout_s    longest time of a function; a Python step can have its own (Timeout)

The process starts at the first Python step of a run and ends with the run: every run loads the
modules as they are on disk, and what a module keeps in memory lives for one run. A function that
does not answer in time, or a Stop, ends the process; the next Python step starts a new one.
pyhost_child.py is the other side (one JSON line per call).
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading

from . import pymod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHILD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pyhost_child.py")
LOAD_TIMEOUT = 60.0     # start of the interpreter, import of a module (numpy from a cold disk): not timeout_s
MAX_LINES = 1000        # lines printed by the modules shown for one process


class PythonError(Exception):
    """The call failed: the text is for the step, the traceback (or "") for the Output."""

    def __init__(self, text, traceback=""):
        super().__init__(text)
        self.traceback = traceback


class PythonStopped(Exception):
    """The call was ended by stop()."""


def interpreter_path(text):
    return os.path.normpath(os.path.join(ROOT, text))       # an absolute one stays as it is


def declaration_error(decl):
    """What is wrong with "python" of bench.json, or None."""
    example = '"python": {"interpreter": ".venv/Scripts/python.exe", "timeout_s": 10}'
    if not decl:
        return f"the bench does not declare its Python: add to bench.json  {example}"
    if not isinstance(decl, dict) or set(decl) != {"interpreter", "timeout_s"}:
        return f"bench.json: python must be like  {example}"
    path, sec = decl["interpreter"], decl["timeout_s"]
    if not isinstance(path, str) or not os.path.isfile(interpreter_path(path)):
        return f"bench.json: python interpreter {path!r} not found"
    if isinstance(sec, bool) or not isinstance(sec, (int, float)) or not 0 < sec < float("inf"):
        return f"bench.json: python timeout_s must be a number of seconds > 0, not {sec!r}"
    return None


class PyHost:
    """call() and close() from the engine (one thread); stop() from any thread."""

    def __init__(self, log):
        self.log = log                  # log(text, level), from any thread
        self.proc = None
        self._replies = None            # lines of the process; None at its end
        self._lock = threading.Lock()
        self._calling = False
        self._stopped = False

    def call(self, interpreter, module, function, args, timeout) -> dict:
        """The result of module.function(**args) as a dict. PythonError, or PythonStopped."""
        try:
            request = json.dumps({"module": module, "function": function, "args": args}).encode("ascii") + b"\n"
        except (TypeError, ValueError) as e:
            raise PythonError(f"{module}.{function}: an input cannot be passed: {e}")
        with self._lock:
            self._calling, self._stopped = True, False
        result = err = None
        try:
            result = self._exchange(interpreter, request, f"{module}.{function}", timeout)
        except PythonError as e:
            err = e
        finally:
            with self._lock:            # from here stop() answers False
                self._calling, stopped = False, self._stopped
        if stopped:
            self._kill()
            raise PythonStopped()
        if err is not None:
            raise err
        return result

    def stop(self):
        """End the call in progress, if there is one: True, and that call() raises PythonStopped."""
        with self._lock:
            if not self._calling:
                return False
            self._stopped = True
            if self.proc is not None:
                self.proc.kill()
            return True

    def close(self):
        """End of the run. The process exits by itself (atexit of the modules), or is ended."""
        proc = self.proc
        if proc is None:
            return
        try:
            proc.stdin.close()
            proc.wait(2)
        except (OSError, subprocess.TimeoutExpired):
            pass
        self._kill()

    # --- engine thread ----------------------------------------------------------------------
    def _exchange(self, interpreter, request, what, timeout):
        if self.proc is not None and self.proc.poll() is not None:
            self.log(f"[python] the process had ended (exit code {self._code()}): a new one starts", "warn")
            self._kill()
        if self.proc is None:
            self._start(interpreter_path(interpreter))
        try:
            self.proc.stdin.write(request)
            self.proc.stdin.flush()
        except OSError:
            pass                        # it has ended: the replies say so
        reply = self._reply(LOAD_TIMEOUT, f"{what}: the module did not load")
        if "loaded" in reply:
            reply = self._reply(timeout, f"{what}: no answer")
        if "error" in reply:
            raise PythonError(reply["error"], reply.get("traceback", ""))
        return reply["result"]

    def _start(self, path):
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        try:
            proc = subprocess.Popen([path, "-u", CHILD, pymod.MODULES_DIR], cwd=ROOT, env=env,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            raise PythonError(f"Python does not start ({path}): {e}")
        replies = queue.Queue()

        def read_replies():
            with proc.stdout:
                for line in proc.stdout:
                    replies.put(line)
            replies.put(None)

        def read_prints():
            with proc.stderr:
                for n, line in enumerate(proc.stderr):
                    if n < MAX_LINES:
                        self.log("[python] " + line.decode("utf-8", "replace").rstrip(), "info")
                    elif n == MAX_LINES:
                        self.log(f"[python] more than {MAX_LINES} lines: the rest is not shown", "warn")

        for fn in (read_replies, read_prints):
            threading.Thread(target=fn, name="tcseq-python", daemon=True).start()
        with self._lock:
            self.proc, self._replies = proc, replies
            if self._stopped:           # a Stop while it was starting
                proc.kill()
        ready = self._reply(LOAD_TIMEOUT, "Python did not start")
        self.log(f"[python] {ready['ready']} · {path}", "info")

    def _reply(self, timeout, what):
        try:
            line = self._replies.get(timeout=timeout)
        except queue.Empty:
            self._kill()
            raise PythonError(f"{what} within {timeout:g} s: the Python process was ended")
        if line is None:
            code = self._code()
            self._kill()
            raise PythonError(f"{what}: the Python process ended (exit code {code})")
        return json.loads(line.decode("ascii"))

    def _code(self):
        try:
            code = self.proc.wait(2)
        except subprocess.TimeoutExpired:
            return "?"
        return f"0x{code:08X}" if code > 0xFFFF else code      # Windows: 0xC0000005 is a crash

    def _kill(self):
        proc = self.proc
        if proc is None:
            return
        with self._lock:
            self.proc = None
        proc.kill()
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(2)
        except subprocess.TimeoutExpired:
            pass
