# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""SHUTDOWN: stop the server from a client (TCSeq closing the TestCore it started).

Rule (2026-12-18): the controller may stop the server, and so may anyone while
the bench is free. An observer cannot stop the run of another program. The
controller loses the bench as on every other cause: every instrument safe,
cause "shutdown" in the journal. The server stops after the reply is sent.
"""

import json
import socket
import subprocess
import sys
import time

import pytest

from testcore.commands import dispatcher
from testcore.instruments import get_registry

S1 = {"session_id": 1}
S2 = {"session_id": 2}


class Handler:
    """Stands for the connection: SHUTDOWN marks it, the server acts after
    the reply has been written."""
    name = ""
    _pending_shutdown = False


async def cmd(*words, session=1, handler=None):
    ctx = {"session_id": session}
    if handler is not None:
        ctx["client_handler"] = handler
    return await dispatcher.dispatch(list(words), ctx)


@pytest.fixture(autouse=True)
def fresh_queue():
    dispatcher._dispatch_lock = None


class TestWhoMayStopTheServer:

    @pytest.mark.asyncio
    async def test_anyone_while_the_bench_is_free(self):
        h = Handler()
        assert await cmd("SHUTDOWN", session=7, handler=h) == b"+OK\r\n"
        assert h._pending_shutdown

    @pytest.mark.asyncio
    async def test_not_an_observer_while_another_program_holds_the_bench(self):
        await cmd("BTAKE")
        await cmd("IADD", "psu", "dryrun")
        h = Handler()
        reply = await cmd("SHUTDOWN", session=2, handler=h)
        assert reply.startswith(b"-LOCKED bench in use by")
        assert not h._pending_shutdown
        assert get_registry().bench.owner == 1

    @pytest.mark.asyncio
    async def test_the_controller_loses_the_bench_first(self):
        await cmd("BTAKE")
        await cmd("IADD", "psu", "dryrun")
        await cmd("IWRITE", "psu", "VOUT", "28")
        h = Handler()
        assert await cmd("SHUTDOWN", handler=h) == b"+OK\r\n"
        assert h._pending_shutdown
        registry = get_registry()
        assert registry.bench.owner is None
        assert registry.bench.last_loss["cause"] == "shutdown"
        assert registry.get("psu").driver._state["VOUT"] == "0.0"

    @pytest.mark.asyncio
    async def test_no_arguments(self):
        h = Handler()
        reply = await cmd("SHUTDOWN", "NOW", handler=h)
        assert reply.startswith(b"-ERR")
        assert not h._pending_shutdown


# ---------------------------------------------------------------------------
# A real server process
# ---------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(tmp_path):
    port = free_port()
    journal = tmp_path / "journal.log"
    proc = subprocess.Popen(
        [sys.executable, "-m", "testcore", "--port", str(port),
         "--loglevel", "error", "--journal-file", str(journal)])
    return proc, port, journal


def connect(port, name):
    from testcore_client import TestCore
    for _ in range(60):
        try:
            return TestCore(port=port, name=name)
        except OSError:
            time.sleep(0.1)
    raise AssertionError("server did not start")


class TestServerProcess:

    def test_the_controller_stops_the_server(self, tmp_path):
        proc, port, journal = start_server(tmp_path)
        try:
            tc = connect(port, "tcseq")
            tc.btake()
            tc.iadd("psu", "dryrun")
            tc.iwrite("psu VOUT", 28)
            assert tc.shutdown() is True
            assert proc.wait(8) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)

        lines = [x[24:] for x in journal.read_text(encoding="utf-8").splitlines()]
        assert lines[-3:] == [
            "[server] BENCH LOST: shutdown; controller tcseq (session 1); "
            "every instrument safe",
            "[tcseq] SHUTDOWN -> ok",
            "[server] SERVER STOP",
        ]

    def test_an_observer_does_not_stop_it(self, tmp_path):
        from testcore_client.exceptions import LockedError
        proc, port, _ = start_server(tmp_path)
        try:
            tcseq = connect(port, "tcseq")
            tcseq.btake()
            cli = connect(port, "cli")
            with pytest.raises(LockedError):
                cli.shutdown()
            time.sleep(0.3)
            assert proc.poll() is None
            assert tcseq.ping() in (True, "PONG")
            assert json.loads(json.dumps(tcseq.binfo()))["owner"]["name"] == "tcseq"
        finally:
            proc.kill()
            proc.wait(5)
