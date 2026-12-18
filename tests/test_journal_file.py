# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""The journal as the witness of a run: readable lines, the facts of the
server next to the commands, and the same lines appended to a file.

- it is the story of the control connection and of the server: what passes
  on the observation connections is not written;
- one line per entry: date and time a person can read, who, what, outcome;
- an error is written with its text, not just "error";
- what the server does on its own (bench lost, guard trip, instrument in
  FAULT, start and stop) is written too, with author "server";
- with --journal-file every line is on disk as soon as it is recorded, the
  file never grows past 5 MB (one previous file is kept), and a disk that
  fails does not stop the server.
"""

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time

import pytest

import testcore.journal as jmod
from testcore.base_driver import TransportTimeout
from testcore.commands import dispatcher, handle_journal, handle_bench_info
from testcore.instruments import get_registry
from testcore.journal import Journal, JournalEntry, get_journal
from testcore.protocol import RESPParser
from testcore.server import TestCoreServer

S1 = {"session_id": 1}
S2 = {"session_id": 2}
SETTLE = 0.35                      # three watch periods of 100 ms
TS = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}"


@pytest.fixture(autouse=True)
def journal():
    jmod._journal = None
    j = get_journal(maxlen=1000)
    dispatcher._dispatch_lock = None
    yield j
    j.close_file()
    jmod._journal = None


async def cmd(*words, ctx=S1) -> bytes:
    return await dispatcher.dispatch(list(words), dict(ctx))


def texts() -> list[str]:
    """The journal lines without date and time."""
    return [e.to_str()[24:] for e in get_journal().all()]


def file_lines(path) -> list[str]:
    with open(path, encoding="utf-8") as f:
        return f.read().splitlines()


async def bench_with(*names, source=()):
    assert (await cmd("BTAKE")).startswith(b"$")
    for name in names:
        assert (await cmd("IADD", name, "dryrun")) == b"+OK\r\n"
        if name in source:
            get_registry().get(name).driver.SAFE_STATE_CRITICAL = True


# ---------------------------------------------------------------------------
# One line per entry
# ---------------------------------------------------------------------------

class TestLine:

    def test_date_and_time_are_readable(self):
        e = JournalEntry(timestamp=time.mktime((2026, 12, 9, 3, 11, 58, 0, 0, -1)) + 0.402,
                         session_id=1, client_name="tsl",
                         command="IWRITE vsg CH1:FREQ 900e6", status="ok")
        assert e.to_str() == "2026-12-09 03:11:58.402 [tsl] IWRITE vsg CH1:FREQ 900e6 -> ok"

    def test_without_a_name_the_session_is_written(self):
        e = JournalEntry(timestamp=time.time(), session_id=42, client_name="",
                         command="KSET a 1", status="ok")
        assert re.fullmatch(TS + r" \[session:42\] KSET a 1 -> ok", e.to_str())

    def test_a_fact_of_the_server_has_no_outcome(self, journal):
        journal.fact("BENCH LOST: released; controller tsl (session 3); every instrument safe")
        line = journal.all()[-1].to_str()
        assert re.fullmatch(
            TS + r" \[server\] BENCH LOST: released; controller tsl \(session 3\); "
                 r"every instrument safe", line)

    @pytest.mark.asyncio
    async def test_an_error_is_written_with_its_text(self):
        await cmd("BTAKE")
        await cmd("KSET")                                   # arguments missing
        assert texts()[-1] == ("[session:1] KSET -> "
                               "ERR wrong number of arguments for 'KSET' command")

    @pytest.mark.asyncio
    async def test_a_refusal_says_why(self):
        await cmd("BTAKE")
        await cmd("IREAD", "ghost", "VOUT")
        assert texts()[-1] == ("[session:1] IREAD ghost VOUT -> "
                               "DRIVER instrument 'ghost' not found")

    def test_one_entry_is_one_line(self, journal):
        journal.record(1, "tsl", ["KSET", "note", "first\r\nsecond"], "ok")
        line = journal.all()[-1].to_str()
        assert "\n" not in line and "\r" not in line
        assert line.endswith(r"[tsl] KSET note first\r\nsecond -> ok")

    def test_a_very_long_command_is_cut(self, journal):
        journal.record(1, "tsl", ["KSET", "blob", "x" * 100_000], "ok")
        line = journal.all()[-1].to_str()
        assert len(line) < 1200
        assert line.endswith("-> ok")
        assert "more characters" in line

    @pytest.mark.asyncio
    async def test_journal_command_returns_the_same_lines(self, journal):
        journal.record(1, "", ["KSET", "a", "1"], "ok")
        journal.fact("SERVER START")
        result = RESPParser().feed(await handle_journal(["ALL"], {}))[0]
        assert result == [e.to_str() for e in journal.all()]
        assert re.fullmatch(TS + r" \[session:1\] KSET a 1 -> ok", result[0])
        assert re.fullmatch(TS + r" \[server\] SERVER START", result[1])

    @pytest.mark.asyncio
    async def test_relative_times_are_still_there(self, journal):
        journal.record(1, "tsl", ["KSET", "a", "1"], "ok")
        journal.fact("SERVER STOP")
        result = RESPParser().feed(await handle_journal(["ALL", "REL"], {}))[0]
        assert result[0] == "+0.000000 [tsl] KSET a 1 -> ok"
        assert re.fullmatch(r"\+\d+\.\d{6} \[server\] SERVER STOP", result[1])


# ---------------------------------------------------------------------------
# Who is written
# ---------------------------------------------------------------------------

class TestWhoIsWritten:
    """Everything the controller sends, nothing of what the observers send:
    an observer cannot touch an instrument, and a dashboard that asks twice a
    second would bury the lines that matter."""

    @pytest.mark.asyncio
    async def test_everything_the_controller_sends_is_written(self):
        await bench_with("psu")
        await cmd("KSET", "a", "1")
        await cmd("KGET", "a")
        await cmd("MGETALL")
        await cmd("BINFO")
        await cmd("IREAD", "psu", "VOUT")
        assert texts() == [
            "[session:1] BTAKE -> ok",
            "[session:1] IADD psu dryrun -> ok",
            "[session:1] KSET a 1 -> ok",
            "[session:1] KGET a -> ok",
            "[session:1] MGETALL -> ok",
            "[session:1] BINFO -> ok",
            "[session:1] IREAD psu VOUT -> ok",
        ]

    @pytest.mark.asyncio
    async def test_what_an_observer_sends_is_not_written(self):
        await bench_with("psu")
        before = texts()
        for words in (("BINFO",), ("MGETALL",), ("ILIST",), ("KGET", "a"),
                      ("KSET", "b", "2"),               # the KV is open to all
                      ("IREAD", "psu", "VOUT"),          # refused
                      ("BTAKE",)):                       # refused
            await cmd(*words, ctx=S2)
        assert texts() == before

    @pytest.mark.asyncio
    async def test_with_the_bench_free_nothing_is_written(self):
        await cmd("KSET", "a", "1")
        await cmd("IADD", "psu", "dryrun")               # refused: no controller
        await cmd("BINFO")
        assert texts() == []

    @pytest.mark.asyncio
    async def test_taking_and_releasing_are_written(self):
        """The command that makes a controller, and the one that ends it."""
        await cmd("BTAKE")
        await cmd("BRELEASE")
        lines = texts()
        assert lines[0] == "[session:1] BTAKE -> ok"
        assert lines[-1] == "[session:1] BRELEASE -> ok"

    @pytest.mark.asyncio
    async def test_the_next_controller_is_written_from_its_take(self):
        await cmd("BTAKE")
        await cmd("BRELEASE")
        await cmd("KSET", "x", "1", ctx=S2)              # still an observer
        await cmd("BTAKE", ctx=S2)
        await cmd("KSET", "x", "2", ctx=S2)
        lines = texts()
        assert "[session:2] KSET x 1 -> ok" not in lines
        assert "[session:2] BTAKE -> ok" in lines
        assert "[session:2] KSET x 2 -> ok" in lines

    @pytest.mark.asyncio
    async def test_ping_journal_and_command_list_are_left_out(self):
        """Decided on 2026-12-08: the sign of life of a night run and the
        questions about the server itself are not news about the bench."""
        await cmd("BTAKE")
        await cmd("PING")
        await cmd("JOURNAL")
        await cmd("JOURNAL", "5", "REL")
        await cmd("COMMAND", "LIST")
        await cmd("COMMAND", "LIST", "I*")
        await cmd("KGET", "k")
        assert texts() == ["[session:1] BTAKE -> ok",
                           "[session:1] KGET k -> ok"]


# ---------------------------------------------------------------------------
# What the server does on its own is written too
# ---------------------------------------------------------------------------

class TestFacts:

    @pytest.mark.asyncio
    async def test_bench_released(self):
        await bench_with("psu")
        assert (await cmd("BRELEASE")) == b"+OK\r\n"
        assert ("[server] BENCH LOST: released; controller session 1; "
                "every instrument safe") in texts()
        assert "[session:1] BRELEASE -> ok" in texts()

    @pytest.mark.asyncio
    async def test_bench_lost_with_an_instrument_not_safe(self):
        """The morning after, the file must name the instrument left on."""
        await bench_with("scope", "psu")

        def stuck():
            raise RuntimeError("output stage stuck")
        get_registry().get("psu").driver.safe_state = stuck

        r = await cmd("BRELEASE")
        assert r.startswith(b"-FAULT bench released, NOT safe")
        lines = texts()
        fault = [x for x in lines if x.startswith("[server] FAULT psu: ")]
        assert len(fault) == 1 and "output stage stuck" in fault[0]
        lost = ("[server] BENCH LOST: released; controller session 1; "
                "NOT safe: psu")
        assert lost in lines
        assert lines.index(fault[0]) < lines.index(lost)
        assert lines[-1].startswith(
            "[session:1] BRELEASE -> FAULT bench released, NOT safe: psu")

    @pytest.mark.asyncio
    async def test_bench_lost_because_the_connection_closed(self):
        from testcore.commands import release_bench
        await bench_with("psu")
        await release_bench("connection closed")
        assert ("[server] BENCH LOST: connection closed; controller session 1; "
                "every instrument safe") in texts()

    @pytest.mark.asyncio
    async def test_instrument_that_stops_answering(self):
        await bench_with("psu")

        def silent(resource):
            raise TransportTimeout("no response to 'VOLT?' within 5s")
        get_registry().get("psu").driver.read = silent

        r = await cmd("IREAD", "psu", "VOUT")
        assert r.startswith(b"-DRIVER")
        lines = texts()
        assert any(x.startswith("[server] FAULT psu: no answer") for x in lines)
        assert lines[-1].startswith("[session:1] IREAD psu VOUT -> DRIVER driver timeout")

    @pytest.mark.asyncio
    async def test_guard_trip_then_its_actions(self):
        await bench_with("pm", "sg", source=("sg",))
        get_registry().get("pm").driver._state["VOUT"] = "41.2"

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(SETTLE)

        lines = texts()
        trip = "[server] TRIP pm VOUT: 41.2 > MAX 40"
        action = "[guard:pm:VOUT] ISAFE sg -> ok"
        assert lines.count(trip) == 1                 # once, not at every reading
        assert lines.index(trip) < lines.index(action)

    @pytest.mark.asyncio
    async def test_guard_trip_whose_action_failed(self):
        await bench_with("pm", "sg", source=("sg",))
        get_registry().get("pm").driver._state["VOUT"] = "41.2"

        def stuck():
            raise RuntimeError("output stage stuck")
        get_registry().get("sg").driver.safe_state = stuck

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(SETTLE)

        failed = [x for x in texts()
                  if x.startswith("[server] TRIP pm VOUT: actions failed: ISAFE sg")]
        assert len(failed) == 1
        assert "output stage stuck" in failed[0]

    @pytest.mark.asyncio
    async def test_signal_only_guard(self):
        await bench_with("pa")
        get_registry().get("pa").driver._state["VOUT"] = "71"

        await cmd("IWATCH", "pa", "VOUT", "100", "MAX=70", "DO", "NONE")
        await asyncio.sleep(SETTLE)

        assert texts().count("[server] SIGNAL pa VOUT: 71 > MAX 70") == 1
        assert not any("TRIP" in x for x in texts())

    @pytest.mark.asyncio
    async def test_periodic_readings_are_not_written(self):
        """Only what happens: a watch at 10 readings per second would bury it."""
        await bench_with("psu")
        await cmd("IWATCH", "psu", "VOUT", "100")
        before = len(texts())
        await asyncio.sleep(SETTLE)
        assert len(texts()) == before

    @pytest.mark.asyncio
    async def test_server_start_and_stop(self):
        srv = TestCoreServer(host="127.0.0.1", port=0)
        task = asyncio.create_task(srv.start())
        await asyncio.sleep(0.1)
        port = srv.server.sockets[0].getsockname()[1]
        await srv.stop()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        lines = texts()
        start = [x for x in lines if x.startswith("[server] SERVER START")]
        assert len(start) == 1 and f"127.0.0.1:{port}" in start[0]
        assert lines[-1] == "[server] SERVER STOP"


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------

class TestFile:

    def test_without_a_file_nothing_is_written(self, journal, tmp_path):
        journal.record(1, "tsl", ["KSET", "a", "1"], "ok")
        assert journal.file_path is None
        assert list(tmp_path.iterdir()) == []

    def test_every_line_is_on_disk_at_once(self, journal, tmp_path):
        """Read while the server still has the file open: nothing waits in a
        buffer, so a server that dies loses at most the line in progress."""
        path = tmp_path / "journal.log"
        journal.open_file(str(path))
        journal.record(1, "tsl", ["IWRITE", "psu", "VOUT", "28"], "ok")
        journal.fact("BENCH LOST: released; controller tsl (session 1); every instrument safe")

        assert file_lines(path) == [e.to_str() for e in journal.all()]
        assert len(file_lines(path)) == 2

    def test_commands_left_out_of_the_journal_are_left_out_of_the_file(self, journal, tmp_path):
        path = tmp_path / "journal.log"
        journal.open_file(str(path))
        journal.record(1, "tsl", ["PING"], "ok")
        assert file_lines(path) == []

    def test_an_existing_file_is_continued(self, journal, tmp_path):
        path = tmp_path / "journal.log"
        path.write_text("the night before\n", encoding="utf-8")
        journal.open_file(str(path))
        journal.fact("SERVER START")
        lines = file_lines(path)
        assert lines[0] == "the night before"
        assert lines[1].endswith("[server] SERVER START")

    def test_a_file_that_cannot_be_opened_is_an_error(self, journal, tmp_path):
        """Whoever asked for the witness must not find out later it was not there."""
        with pytest.raises(OSError):
            journal.open_file(str(tmp_path / "no_such_folder" / "journal.log"))
        assert journal.file_path is None

    def test_the_limit_is_5_megabytes(self):
        assert Journal.FILE_MAX_BYTES == 5 * 1024 * 1024

    def test_at_the_limit_a_new_file_starts_and_one_old_file_is_kept(self, journal, tmp_path):
        path = tmp_path / "journal.log"
        journal.FILE_MAX_BYTES = 2000
        journal.open_file(str(path))
        for i in range(200):                              # about 12 kB of lines
            journal.record(1, "tsl", ["KSET", "key", f"value{i:04d}"], "ok")

        assert sorted(p.name for p in tmp_path.iterdir()) == ["journal.log", "journal.log.1"]
        assert path.stat().st_size <= 2000
        assert (tmp_path / "journal.log.1").stat().st_size <= 2000
        # The newest lines, in order, with none lost between the two files
        kept = file_lines(tmp_path / "journal.log.1") + file_lines(path)
        numbers = [int(x.split("value")[1][:4]) for x in kept]
        assert numbers == list(range(numbers[0], 200))
        assert journal.file_error is None and journal.file_lost == 0

    def test_the_file_of_a_previous_run_counts_for_the_limit(self, journal, tmp_path):
        path = tmp_path / "journal.log"
        path.write_text("x" * 1990 + "\n", encoding="utf-8")
        journal.FILE_MAX_BYTES = 2000
        journal.open_file(str(path))
        journal.fact("SERVER START")
        assert (tmp_path / "journal.log.1").read_text(encoding="utf-8").startswith("xxx")
        assert len(file_lines(path)) == 1

    def test_a_write_that_fails_does_not_stop_the_server(self, journal, tmp_path):
        """Disk full, folder removed: the command goes on, the journal in
        memory keeps the line, and the problem is visible."""
        path = tmp_path / "journal.log"
        journal.open_file(str(path))

        class Broken:
            def write(self, data):
                raise OSError(28, "No space left on device")

            def close(self):
                pass
        journal._file = Broken()

        journal.record(1, "tsl", ["IWRITE", "psu", "VOUT", "28"], "ok")   # must not raise

        assert "No space left on device" in journal.file_error
        assert journal.file_lost == 1
        in_memory = [e.to_str()[24:] for e in journal.all()]
        assert "[tsl] IWRITE psu VOUT 28 -> ok" in in_memory
        assert any(x.startswith("[server] JOURNAL FILE not written:") for x in in_memory)

    def test_writing_starts_again_when_the_disk_is_back(self, journal, tmp_path):
        path = tmp_path / "journal.log"
        journal.open_file(str(path))

        class Broken:
            def write(self, data):
                raise OSError(28, "No space left on device")

            def close(self):
                pass
        journal._file = Broken()
        journal.record(1, "tsl", ["KSET", "a", "1"], "ok")
        journal._file = Broken()                           # still no space
        journal.record(1, "tsl", ["KSET", "a", "2"], "ok")
        assert journal.file_lost == 2

        journal.record(1, "tsl", ["KSET", "a", "3"], "ok")   # the file opens again

        lines = [x[24:] for x in file_lines(path)]
        assert lines[0] == "[tsl] KSET a 3 -> ok"
        assert lines[1] == "[server] JOURNAL FILE written again: 2 lines missing"
        assert journal.file_error is None
        assert journal.file_lost == 2                      # stays, as a count

    def test_a_file_held_by_another_program_delays_the_new_file_only(
            self, journal, tmp_path, monkeypatch):
        """On Windows a file open in another program cannot be renamed: the
        lines go on in the same file, and the new one starts when it can."""
        path = tmp_path / "journal.log"
        journal.FILE_MAX_BYTES = 500
        journal.open_file(str(path))

        real_replace = os.replace

        def locked(src, dst):
            raise PermissionError(13, "The process cannot access the file")
        monkeypatch.setattr(os, "replace", locked)

        for i in range(30):
            journal.record(1, "tsl", ["KSET", "key", f"value{i:04d}"], "ok")
        assert len(file_lines(path)) == 30                 # nothing lost
        assert "cannot start a new file" in journal.file_error
        assert journal.file_lost == 0
        assert not (tmp_path / "journal.log.1").exists()

        monkeypatch.setattr(os, "replace", real_replace)
        journal.record(1, "tsl", ["KSET", "key", "last"], "ok")
        assert (tmp_path / "journal.log.1").exists()
        assert file_lines(path)[-1].endswith("[tsl] KSET key last -> ok")
        assert journal.file_error is None

    @pytest.mark.asyncio
    async def test_binfo_says_where_the_journal_is_written(self, journal, tmp_path):
        doc = json.loads((await handle_bench_info([], S1)).split(b"\r\n", 1)[1])
        assert doc["journal"] is None

        path = str(tmp_path / "journal.log")
        journal.open_file(path)
        doc = json.loads((await handle_bench_info([], S1)).split(b"\r\n", 1)[1])
        assert doc["journal"] == {"file": path, "error": None, "lost": 0}

    @pytest.mark.asyncio
    async def test_binfo_shows_a_journal_that_is_not_being_written(self, journal, tmp_path):
        journal.open_file(str(tmp_path / "journal.log"))

        class Broken:
            def write(self, data):
                raise OSError(28, "No space left on device")

            def close(self):
                pass
        journal._file = Broken()
        await cmd("BTAKE")

        doc = json.loads((await handle_bench_info([], S1)).split(b"\r\n", 1)[1])
        assert "No space left on device" in doc["journal"]["error"]
        assert doc["journal"]["lost"] == 1


# ---------------------------------------------------------------------------
# The server process, as it is started for a night run
# ---------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestServerProcess:

    def test_the_server_does_not_start_without_its_journal_file(self, tmp_path):
        missing = tmp_path / "no_such_folder" / "journal.log"
        p = subprocess.run(
            [sys.executable, "-m", "testcore", "--port", str(free_port()),
             "--journal-file", str(missing)],
            capture_output=True, text=True, timeout=8)
        assert p.returncode != 0
        assert "journal file" in p.stderr
        assert "no_such_folder" in p.stderr

    def test_the_file_tells_the_night_after_the_server_was_killed(self, tmp_path):
        from testcore_client import TestCore

        path = tmp_path / "journal.log"
        port = free_port()
        server = subprocess.Popen(
            [sys.executable, "-m", "testcore", "--port", str(port),
             "--loglevel", "error", "--journal-file", str(path)])
        try:
            tc = None
            for _ in range(60):
                try:
                    tc = TestCore(port=port, name="tsl")
                    break
                except OSError:
                    time.sleep(0.1)
            assert tc is not None, "server did not start"
            tc.btake()
            tc.iadd("psu", "dryrun")
            tc.iwrite("psu VOUT", 28)
            tc.close()                                 # the controller goes away
            time.sleep(0.5)
        finally:
            server.kill()                              # no clean shutdown
            server.wait(5)

        lines = [x[24:] for x in file_lines(path)]
        assert lines[0].startswith("[server] SERVER START")
        assert "[tsl] BTAKE -> ok" in lines
        assert "[tsl] IWRITE psu VOUT 28 -> ok" in lines
        assert lines[-1] == ("[server] BENCH LOST: connection closed; "
                             "controller tsl (session 1); every instrument safe")
        assert all(re.match(TS + " ", x) for x in file_lines(path))
