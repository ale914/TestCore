"""The thread of the engine: what the engine does on TestCore never runs in the thread of the GUI.

One worker thread. The GUI submits jobs (advance the run, stop it, a console line, a command of
the bench panel, BINFO, the connection at startup) and they run one at a time, in order: the
control connection to TestCore stays one sequence of commands, as TestCore wants.

At most one job is in the thread. The others wait in the GUI thread and go one by one, each
after the callback of the previous one. So:
- a job's callback (then) runs while the thread is idle: it may read and change the engine;
- elsewhere the GUI touches the engine only when `executing` is False;
- `busy` (a job executing or waiting) tells the run loop to leave the turn to what is waiting
  (a Stop, a console line) before advancing again.

The other way round, the engine running in the worker reaches the GUI through post() (log lines,
without waiting) and call() (the dialog of a Message step: the worker waits for the answer).
"""

from __future__ import annotations

import queue
import threading
import traceback
from collections import deque

from PySide6.QtCore import QObject, Signal


class Worker(QObject):
    _done = Signal(object)      # (then, result, exception, traceback text): delivered in the GUI
    _gui = Signal(object)       # (fn, args, box or None): run in the GUI

    def __init__(self):
        super().__init__()
        self._q = queue.Queue()
        self._waiting = deque()                 # GUI thread only: jobs not yet in the thread
        self._executing = False                 # GUI thread only: a job is in the thread
        self._done.connect(self._deliver)
        self._gui.connect(self._run_gui)
        self.current = ""                       # what the worker is doing (for the status bar)
        self._t = threading.Thread(target=self._loop, name="tcseq-engine", daemon=True)
        self._t.start()

    @property
    def executing(self):
        return self._executing

    @property
    def busy(self):
        return self._executing or bool(self._waiting)

    def submit(self, fn, then=None, what=""):
        """Run fn() in the worker; then(result, error) in the GUI thread when it is done.
        error is None, or the exception (its traceback text is in error.tcseq_traceback)."""
        self._waiting.append((fn, then, what))
        self._next()

    def _next(self):
        if self._waiting and not self._executing:
            self._executing = True
            self._q.put(self._waiting.popleft())

    def stop(self):
        self._q.put(None)

    # --- worker thread ----------------------------------------------------------------------
    def _loop(self):
        while True:
            job = self._q.get()
            if job is None:
                return
            fn, then, what = job
            self.current = what
            try:
                res, err, tb = fn(), None, ""
            except BaseException as e:            # delivered to the GUI, never lost in the thread
                res, err, tb = None, e, traceback.format_exc()
            self.current = ""
            self._done.emit((then, res, err, tb))

    def post(self, fn, *args):
        """From any thread: fn(*args) in the GUI thread, without waiting."""
        if threading.current_thread() is threading.main_thread():
            fn(*args)
        else:
            self._gui.emit((fn, args, None))

    def call(self, fn, *args):
        """From the worker: fn(*args) in the GUI thread, and wait for its result."""
        if threading.current_thread() is threading.main_thread():
            return fn(*args)
        box = {"ev": threading.Event()}
        self._gui.emit((fn, args, box))
        box["ev"].wait()
        if "err" in box:
            raise box["err"]
        return box["res"]

    # --- GUI thread -------------------------------------------------------------------------
    def _deliver(self, item):
        then, res, err, tb = item
        self._executing = False
        if err is not None:
            try:
                err.tcseq_traceback = tb
            except Exception:
                pass
        try:
            if then is not None:
                then(res, err)
            elif err is not None:
                raise err
        finally:
            self._next()

    @staticmethod
    def _run_gui(item):
        fn, args, box = item
        if box is None:
            fn(*args)
            return
        try:
            box["res"] = fn(*args)
        except BaseException as e:
            box["err"] = e
        finally:
            box["ev"].set()
