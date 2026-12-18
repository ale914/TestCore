"""The link between TCSeq and TestCore.

TCSeq reaches the instruments only through TestCore (TC), with two connections:

- the **control** connection, named `tcseq`: the engine and the console send their commands on
  it, one at a time. The run takes the bench on it (`BTAKE`); if TCSeq dies the connection
  closes and TC makes every instrument safe;
- the **observation** connection, on its own thread: it only receives the events of the
  channels `bench` and `instrument` (a guard that trips, the bench lost, an instrument in
  FAULT), at once, even in the middle of a long command.

If nothing answers on the port, TCSeq starts TC itself, with a bench file written from the
instruments of the station and a journal file, and stops it (`SHUTDOWN`) when TCSeq closes. A TC
that was already running (started by hand, or left by a TCSeq that crashed) is used as it is and
left running.

Configuration: TCSEQ_TC_PORT (default 6399), TCSEQ_TC_SRC (the folder of the TestCore sources,
default the root of the repository, the folder that holds sequencer/).
"""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time

TCSEQ_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TC_SRC = os.path.abspath(os.environ.get("TCSEQ_TC_SRC") or os.path.join(TCSEQ_ROOT, ".."))
if TC_SRC not in sys.path:
    sys.path.insert(0, TC_SRC)

from testcore_client import TestCore                       # noqa: E402
from testcore_client import exceptions as tce              # noqa: E402

HOST = "127.0.0.1"
# The client waits longer than the slowest TC command (60 s for IINIT, IWAIT, files)
CONTROL_TIMEOUT = 65.0
START_TIMEOUT = 15.0

# Prefix of a TC error reply, from the exception the client raises
_PREFIX = [(tce.TrippedError, "TRIPPED"), (tce.IdleError, "IDLE"), (tce.LockedError, "LOCKED"),
           (tce.FaultError, "FAULT"), (tce.DriverError, "DRIVER"), (tce.ReadOnlyError, "READONLY")]


class TcError(Exception):
    """An error answered by TC, or TC not reachable (prefix LINK). The text is the reply as it
    travels on the wire, without the leading '-'."""

    def __init__(self, prefix, message):
        self.prefix = prefix
        super().__init__(f"{prefix} {message}")


def _error(e: Exception) -> TcError:
    for cls, prefix in _PREFIX:
        if isinstance(e, cls):
            return TcError(prefix, str(e))
    return TcError("ERR", str(e))


def _as_list(reply) -> list:
    """A list reply of TC: nil is empty, a single item may come as a plain string."""
    if reply is None:
        return []
    return [reply] if isinstance(reply, str) else list(reply)


def driver_ref(driver: str) -> str:
    """What TC gets as driver: a TC driver name as it is, a file path made absolute. A path
    is anything with a slash or ending in .py; a relative path is relative to TCSeq."""
    if "/" in driver or "\\" in driver or driver.endswith(".py"):
        path = driver if os.path.isabs(driver) else os.path.join(TCSEQ_ROOT, driver)
        return os.path.normpath(path).replace("\\", "/")
    return driver


def bench_lines(bench) -> list[str]:
    """The bench file of TC: one line per instrument of the station, in the station order (it is
    the order in which TC makes the sources safe)."""
    lines = [f"# written by TCSeq for the station {bench.name}"]
    for name, inst in bench.instruments.items():
        words = [name, driver_ref(inst["driver"])]
        if inst.get("address"):
            words.append(str(inst["address"]))
        words += [f"{k}={v}" for k, v in (inst.get("options") or {}).items()]
        bad = [w for w in words if " " in w or not w]
        if bad:
            raise TcError("LINK", f"{name}: spaces are not allowed in the bench file: {bad[0]!r}")
        lines.append(" ".join(words))
    return lines


class TcLink:
    def __init__(self, logs_dir, port=None):
        self.port = int(port or os.environ.get("TCSEQ_TC_PORT") or 6399)
        self.logs_dir = logs_dir
        self.control = None
        self.observer = None
        self.events = queue.Queue()      # (channel, payload) from the observation connection
        self.proc = None                 # the TC process started by TCSeq, if any
        self.started_here = False
        self._closing = False

    # --- state ------------------------------------------------------------------------------
    @property
    def connected(self):
        return self.control is not None

    def where(self):
        return f"{HOST}:{self.port}"

    def _answers(self):
        try:
            with socket.create_connection((HOST, self.port), timeout=0.3):
                return True
        except OSError:
            return False

    # --- start ------------------------------------------------------------------------------
    def connect(self, bench) -> list[str]:
        """Make sure TC runs and both connections are open. Returns notes for the operator
        (instruments that differ between the station and TC). Raises TcError."""
        notes = []
        if self.control is not None:
            try:
                self.control.ping()
                return notes
            except Exception:
                self._drop()
        if not self._answers():
            self._start(bench)
            notes.append(f"TestCore started on {self.where()} with the bench of {bench.name}")
        try:
            self.control = TestCore(HOST, self.port, timeout=CONTROL_TIMEOUT, name="tcseq")
        except OSError as e:
            raise TcError("LINK", f"TestCore not reachable on {self.where()}: {e}")
        self._observe()
        notes += self.sync(bench)
        return notes

    def _start(self, bench):
        os.makedirs(self.logs_dir, exist_ok=True)
        bench_file = os.path.join(self.logs_dir, "testcore_bench.cfg")
        with open(bench_file, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(bench_lines(bench)) + "\n")
        out = open(os.path.join(self.logs_dir, "testcore.out"), "a", encoding="utf-8")
        flags = 0
        if os.name == "nt":       # no console shared with TCSeq: TC must outlive it
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000      # CREATE_NO_WINDOW
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "testcore", "--port", str(self.port), "--loglevel", "warning",
             "--bench", bench_file,
             "--journal-file", os.path.join(self.logs_dir, "testcore_journal.log")],
            cwd=TC_SRC, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            creationflags=flags)
        out.close()
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise TcError("LINK", f"TestCore did not start (exit code {self.proc.returncode}): "
                                      f"see {os.path.join(self.logs_dir, 'testcore.out')}")
            if self._answers():
                self.started_here = True
                return
            time.sleep(0.1)
        raise TcError("LINK", f"TestCore did not answer within {START_TIMEOUT:g} s")

    def _observe(self):
        self._closing = False
        try:
            self.observer = TestCore(HOST, self.port, timeout=None, name="tcseq-observer")
        except OSError as e:
            raise TcError("LINK", f"observation connection: {e}")
        obs = self.observer

        def run():
            try:
                obs.subscribe("bench", "instrument",
                              callback=lambda ch, payload: self.events.put((ch, payload)))
            except Exception:
                pass
            if not self._closing and obs is self.observer:
                self.events.put(("link", {"type": "lost"}))

        threading.Thread(target=run, name="tcseq-observer", daemon=True).start()

    def sync(self, bench) -> list[str]:
        """Resources of every instrument as TC declares them; differences as notes."""
        notes = []
        on_tc = set(_as_list(self.command(["ILIST"])))
        for name, inst in bench.instruments.items():
            if name in on_tc:
                inst["resources"] = _as_list(self.command(["IRESOURCES", name]))
            else:
                notes.append(f"{name}: not on TestCore")
        extra = sorted(on_tc - set(bench.instruments))
        if extra:
            notes.append("on TestCore but not in the station: " + ", ".join(extra))
        return notes

    # --- commands ---------------------------------------------------------------------------
    def command(self, args):
        """Send one command on the control connection. Returns the reply; raises TcError."""
        if self.control is None:
            raise TcError("LINK", f"not connected to TestCore ({self.where()})")
        try:
            return self.control._cmd(*[str(a) for a in args])
        except tce.TestCoreError as e:
            raise _error(e)
        except (OSError, ConnectionError) as e:
            self._drop()
            raise TcError("LINK", f"connection to TestCore lost: {e}")

    def binfo(self) -> dict:
        return json.loads(self.command(["BINFO"]))

    def pending_events(self):
        out = []
        while True:
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                return out

    # --- end --------------------------------------------------------------------------------
    def _drop(self):
        self._closing = True
        for c in (self.control, self.observer):
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
        self.control = self.observer = None

    def close(self):
        """TCSeq closes. The TC started by TCSeq is stopped (SHUTDOWN: if the bench is still held,
        every instrument goes safe first); a TC found running is left running, and closing the
        control connection releases the bench if it was held."""
        if self.started_here and self.control is not None:
            try:
                self.command(["SHUTDOWN"])
            except TcError:
                pass
        self._drop()
        if self.started_here and self.proc is not None:
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
