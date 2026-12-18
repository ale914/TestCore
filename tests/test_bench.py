# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""The bench: one thing is taken and released, by one connection.

Whoever holds the bench is the controller and commands the instruments.
Everybody else observes: last values, bench state, KV, never an instrument.
"""

import json

import pytest

from testcore.base_driver import DriverError
from testcore.commands import dispatcher, release_bench
from testcore.instruments import get_registry, InstrumentState
from testcore.server import load_bench_config
from testcore.store import get_store
from testcore.watch import get_watch_manager

DRYRUN = "dryrun"
CTRL = {"session_id": 1}        # the controller
OTHER = {"session_id": 2}       # anybody else


async def cmd(*words, ctx=CTRL):
    return await dispatcher.dispatch(list(words), ctx)


async def binfo(ctx=OTHER):
    r = await cmd("BINFO", ctx=ctx)
    return json.loads(r.split(b"\r\n", 1)[1])


async def bench(*names, sources=()):
    """BTAKE by the controller and IADD of the named dry-run instruments."""
    assert (await cmd("BTAKE")).startswith(b"$")
    for name in names:
        assert await cmd("IADD", name, DRYRUN) == b"+OK\r\n"
        if name in sources:
            get_registry().get(name).driver.SAFE_STATE_CRITICAL = True


def break_safe_state(name):
    def boom():
        raise DriverError("output stage stuck")
    get_registry().get(name).driver.safe_state = boom


# ---------------------------------------------------------------------------
# BTAKE
# ---------------------------------------------------------------------------

class TestTake:

    @pytest.mark.asyncio
    async def test_take_free_bench(self):
        r = await cmd("BTAKE")
        assert r.startswith(b"$")
        assert get_registry().bench.owner == 1

    @pytest.mark.asyncio
    async def test_take_answers_with_the_bench_state(self):
        """Same document as BINFO: the taker sees what it is taking."""
        await bench("psu")
        r = await cmd("BTAKE")
        doc = json.loads(r.split(b"\r\n", 1)[1])
        assert doc == await binfo()
        assert doc["owner"]["session"] == 1
        assert doc["instruments"]["psu"]["state"] == "OK"

    @pytest.mark.asyncio
    async def test_second_session_is_refused_with_who_and_since(self):
        await cmd("BTAKE")
        r = await cmd("BTAKE", ctx=OTHER)
        assert r.startswith(b"-LOCKED bench in use by session 1 since ")
        assert get_registry().bench.owner == 1

    @pytest.mark.asyncio
    async def test_take_again_by_the_controller_changes_nothing(self):
        await cmd("BTAKE")
        since = get_registry().bench.since
        assert (await cmd("BTAKE")).startswith(b"$")
        assert get_registry().bench.since == since

    @pytest.mark.asyncio
    async def test_take_takes_no_arguments(self):
        assert (await cmd("BTAKE", "now")).startswith(b"-ERR")
        assert get_registry().bench.owner is None

    @pytest.mark.asyncio
    async def test_first_to_connect_is_not_the_controller(self):
        """The role comes from BTAKE, not from the order of arrival."""
        await cmd("PING", ctx=OTHER)
        await cmd("BINFO", ctx=OTHER)
        assert get_registry().bench.owner is None
        assert (await cmd("BTAKE")).startswith(b"$")


# ---------------------------------------------------------------------------
# Who may do what
# ---------------------------------------------------------------------------

# Every command that acts on an instrument or on the bench
CONTROL_COMMANDS = [
    ("IADD", "x", DRYRUN),
    ("IREMOVE", "sim"),
    ("IINIT", "sim"),
    ("IRECONNECT", "sim"),
    ("ISAFE", "sim"),
    ("IREAD", "sim", "VOUT"),
    ("IREAD", "sim:VOUT"),
    ("IWRITE", "sim", "VOUT", "1"),
    ("IRAW", "sim", "*IDN?"),
    ("IMREAD", "sim:VOUT"),
    ("IWAIT", "sim"),
    ("ILOAD", "sim", "CH1", "file.csv"),
    ("ISAVE", "sim", "DATA", "file.csv"),
    ("IWATCH", "sim", "VOUT", "200"),
    ("IUNWATCH", "sim", "VOUT"),
    ("IUNWATCH", "ALL"),
    ("BRELEASE",),
    ("BSAFE",),
    ("BCLEAR",),
]

# What an observer may use: none of these reaches an instrument
OBSERVER_COMMANDS = [
    ("BINFO",), ("ILIST",), ("IRESOURCES", "sim"), ("IWATCHES",),
    ("MGET", "sim", "VOUT"), ("MGETALL",), ("KGET", "k"), ("KKEYS", "*"),
    ("JOURNAL",), ("INFO",), ("PING",),
]


class TestOnlyTheControllerCommands:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("words", CONTROL_COMMANDS,
                             ids=lambda w: " ".join(w))
    async def test_refused_to_another_session(self, words):
        await bench("sim")
        r = await cmd(*words, ctx=OTHER)
        assert r.startswith(b"-LOCKED bench in use by session 1"), r
        # and nothing happened
        assert get_registry().list_instruments() == ["sim"]
        assert get_registry().bench.owner == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("words", CONTROL_COMMANDS,
                             ids=lambda w: " ".join(w))
    async def test_refused_when_nobody_holds_the_bench(self, words):
        r = await cmd(*words)
        assert r == b"-IDLE bench not taken: BTAKE first\r\n", r

    @pytest.mark.asyncio
    @pytest.mark.parametrize("words", OBSERVER_COMMANDS,
                             ids=lambda w: " ".join(w))
    async def test_observer_commands_are_for_anyone(self, words):
        await bench("sim")
        r = await cmd(*words, ctx=OTHER)
        assert not r.startswith(b"-"), r

    @pytest.mark.asyncio
    @pytest.mark.parametrize("words", OBSERVER_COMMANDS,
                             ids=lambda w: " ".join(w))
    async def test_observer_commands_never_call_the_driver(self, words):
        await bench("sim")
        driver = get_registry().get("sim").driver
        called = []
        for method in ("read", "write", "passthrough", "discover", "info",
                       "safe_state", "init", "wait_complete", "load", "save"):
            setattr(driver, method,
                    lambda *a, m=method: called.append(m))
        await cmd(*words, ctx=OTHER)
        assert called == []

    def test_observer_commands_do_not_wait_in_the_queue(self):
        for words in OBSERVER_COMMANDS:
            assert words[0] in dispatcher._NO_QUEUE, words[0]

    @pytest.mark.asyncio
    async def test_controller_reads_without_iinit(self):
        """IINIT is a command, not a state to go through."""
        await bench("sim")
        assert await cmd("IREAD", "sim", "VOUT") == b"$3\r\n0.0\r\n"

    @pytest.mark.asyncio
    async def test_kv_is_open_to_everybody(self):
        await bench("sim")
        assert await cmd("KSET", "k", "v", ctx=OTHER) == b"+OK\r\n"
        assert await cmd("KGET", "k") == b"$1\r\nv\r\n"


# ---------------------------------------------------------------------------
# BRELEASE and the loss of the bench
# ---------------------------------------------------------------------------

class TestRelease:

    @pytest.mark.asyncio
    async def test_release_frees_the_bench(self):
        await bench("sim")
        assert await cmd("BRELEASE") == b"+OK\r\n"
        assert get_registry().bench.owner is None
        assert (await cmd("BTAKE", ctx=OTHER)).startswith(b"$")

    @pytest.mark.asyncio
    async def test_release_makes_every_instrument_safe(self):
        await bench("psu", "sa", sources=("psu",))
        await cmd("IWRITE", "psu", "VOUT", "28")
        await cmd("IWRITE", "sa", "FREQ", "1e9")
        await cmd("BRELEASE")
        registry = get_registry()
        assert registry.get("psu").driver.read("VOUT") == "0.0"
        assert registry.get("sa").driver.read("FREQ") == "0.0"

    @pytest.mark.asyncio
    async def test_release_stops_watches_and_drops_the_latch(self):
        await bench("psu", "pm", sources=("psu",))
        await cmd("IWATCH", "pm", "CH1", "100", "MAX=10", "DO", "BSAFE")
        get_watch_manager()._trips.append(object())
        await cmd("BRELEASE")
        assert await cmd("IWATCHES") == b"*0\r\n"
        assert get_watch_manager().trip() is None

    @pytest.mark.asyncio
    async def test_release_marks_last_values_stale(self):
        await bench("pm")
        await cmd("IREAD", "pm", "CH1", "MEAS")
        await cmd("BRELEASE")
        assert get_store().get_meas("pm", "CH1").status == "STALE"

    @pytest.mark.asyncio
    async def test_instruments_stay_on_the_bench(self):
        """The bench belongs to the station: releasing does not empty it."""
        await bench("psu", "sa")
        await cmd("BRELEASE")
        assert get_registry().list_instruments() == ["psu", "sa"]

    @pytest.mark.asyncio
    async def test_after_release_the_old_controller_is_refused(self):
        await bench("sim")
        await cmd("BRELEASE")
        r = await cmd("IREAD", "sim", "VOUT")
        assert r == b"-IDLE bench not taken: BTAKE first\r\n"

    @pytest.mark.asyncio
    async def test_failed_safe_state_releases_anyway_and_says_it(self):
        await bench("psu", "sa", sources=("psu",))
        await cmd("IWRITE", "sa", "FREQ", "1e9")
        break_safe_state("psu")

        r = await cmd("BRELEASE")

        assert r.startswith(b"-FAULT bench released, NOT safe: psu")
        assert b"output stage stuck" in r
        registry = get_registry()
        assert registry.bench.owner is None
        assert registry.get("psu").state == InstrumentState.FAULT
        assert registry.get("sa").driver.read("FREQ") == "0.0"   # still done

    @pytest.mark.asyncio
    async def test_next_taker_sees_what_was_not_made_safe(self):
        await bench("psu", sources=("psu",))
        break_safe_state("psu")
        await cmd("BRELEASE")

        r = await cmd("BTAKE", ctx=OTHER)
        doc = json.loads(r.split(b"\r\n", 1)[1])
        assert doc["last_loss"]["cause"] == "released"
        assert doc["last_loss"]["session"] == 1
        assert doc["last_loss"]["not_safe"] == ["psu"]
        assert doc["instruments"]["psu"]["state"] == "FAULT"
        assert "safe state failed" in doc["instruments"]["psu"]["reason"]

    @pytest.mark.asyncio
    async def test_new_controller_recovers_with_ireconnect(self):
        """Never an instrument that nobody can take back."""
        await bench("psu", sources=("psu",))
        break_safe_state("psu")
        await cmd("BRELEASE")

        await cmd("BTAKE", ctx=OTHER)
        assert (await cmd("IREAD", "psu", "VOUT", ctx=OTHER)
                ).startswith(b"-FAULT")
        assert await cmd("IRECONNECT", "psu", ctx=OTHER) == b"+OK\r\n"
        assert await cmd("IREAD", "psu", "VOUT", ctx=OTHER) == b"$3\r\n0.0\r\n"

    @pytest.mark.asyncio
    async def test_any_cause_same_effect(self):
        """release_bench() is the one path: here with the cause of a
        connection that dropped."""
        await bench("psu", sources=("psu",))
        await cmd("IWRITE", "psu", "VOUT", "28")
        await cmd("IWATCH", "psu", "VOUT", "100")

        assert await release_bench("connection closed") == []

        registry = get_registry()
        assert registry.bench.owner is None
        assert registry.bench.last_loss["cause"] == "connection closed"
        assert registry.get("psu").driver.read("VOUT") == "0.0"
        assert await cmd("IWATCHES") == b"*0\r\n"


# ---------------------------------------------------------------------------
# BINFO
# ---------------------------------------------------------------------------

class TestInfo:

    @pytest.mark.asyncio
    async def test_empty_free_bench(self):
        assert await binfo() == {
            "owner": None, "trip": None, "last_loss": None, "instruments": {},
            "journal": None}

    @pytest.mark.asyncio
    async def test_owner(self):
        await cmd("BTAKE")
        owner = (await binfo())["owner"]
        assert owner["session"] == 1
        assert owner["since"] == get_registry().bench.since

    @pytest.mark.asyncio
    async def test_instruments_in_bench_order(self):
        """The order of the bench is the shutdown order of the sources."""
        await bench("rf", "drain", "gate", "analyzer")
        assert list((await binfo())["instruments"]) == \
            ["rf", "drain", "gate", "analyzer"]

    @pytest.mark.asyncio
    async def test_instrument_entry(self):
        await bench("psu", "sa", sources=("psu",))
        await cmd("IREAD", "psu", "VOUT")
        await cmd("IWATCH", "sa", "FREQ", "200")
        doc = await binfo()
        psu, sa = doc["instruments"]["psu"], doc["instruments"]["sa"]
        assert psu["driver"] == DRYRUN
        assert psu["state"] == "OK" and psu["reason"] == ""
        assert psu["source"] is True and sa["source"] is False
        assert psu["calls"] == 1 and psu["errors"] == 0
        assert psu["watches"] == 0 and sa["watches"] == 1

    @pytest.mark.asyncio
    async def test_fault_with_reason(self):
        await bench("sa")
        registry = get_registry()
        registry._fault(registry.get("sa"), "no answer within 5 s (read)")
        sa = (await binfo())["instruments"]["sa"]
        assert sa["state"] == "FAULT"
        assert sa["reason"] == "no answer within 5 s (read)"

    @pytest.mark.asyncio
    async def test_trip(self):
        await bench("psu", "pm", sources=("psu",))
        get_registry().get("pm").driver.read = lambda resource: "41.2"
        await cmd("IWATCH", "pm", "CH1", "100", "MAX=40", "DO", "BSAFE")
        wm = get_watch_manager()
        await wm._cycle(get_registry().get("pm"), wm._watches["pm"]["CH1"])

        trip = (await binfo())["trip"]
        assert trip["instrument"] == "pm" and trip["resource"] == "CH1"
        assert trip["cause"] == "41.2 > MAX 40"
        assert trip["outcome"] == "ok"

        await cmd("BCLEAR")
        assert (await binfo())["trip"] is None

    @pytest.mark.asyncio
    async def test_takes_no_arguments(self):
        assert (await cmd("BINFO", "psu")).startswith(b"-ERR")


# ---------------------------------------------------------------------------
# The trip latch belongs to the bench
# ---------------------------------------------------------------------------

class TestLatchAndRoles:

    async def _tripped(self):
        await bench("psu", "pm", sources=("psu",))
        get_registry().get("pm").driver.read = lambda resource: "41.2"
        await cmd("IWATCH", "pm", "CH1", "100", "MAX=40", "DO", "BSAFE")
        wm = get_watch_manager()
        await wm._cycle(get_registry().get("pm"), wm._watches["pm"]["CH1"])

    @pytest.mark.asyncio
    async def test_controller_gets_the_trip(self):
        await self._tripped()
        r = await cmd("IREAD", "psu", "VOUT")
        assert r.startswith(b"-TRIPPED pm CH1: 41.2 > MAX 40")

    @pytest.mark.asyncio
    async def test_observer_gets_the_bench_refusal_not_the_trip(self):
        await self._tripped()
        r = await cmd("IREAD", "psu", "VOUT", ctx=OTHER)
        assert r.startswith(b"-LOCKED bench in use")

    @pytest.mark.asyncio
    async def test_only_the_controller_confirms(self):
        await self._tripped()
        assert (await cmd("BCLEAR", ctx=OTHER)).startswith(b"-LOCKED")
        assert get_watch_manager().trip() is not None
        assert await cmd("BCLEAR") == b"+OK\r\n"
        assert get_watch_manager().trip() is None

    @pytest.mark.asyncio
    async def test_release_is_open_during_a_trip(self):
        await self._tripped()
        assert await cmd("BRELEASE") == b"+OK\r\n"
        assert get_watch_manager().trip() is None

    @pytest.mark.asyncio
    async def test_new_controller_does_not_inherit_the_latch(self):
        await self._tripped()
        await cmd("BRELEASE")
        await cmd("BTAKE", ctx=OTHER)
        assert await cmd("IREAD", "psu", "VOUT", ctx=OTHER) == b"$3\r\n0.0\r\n"


# ---------------------------------------------------------------------------
# IRESOURCES, IRECONNECT, IREMOVE
# ---------------------------------------------------------------------------

class TestInstrumentCommands:

    @pytest.mark.asyncio
    async def test_iresources_known_from_iadd(self):
        await bench("sim")
        r = await cmd("IRESOURCES", "sim", ctx=OTHER)
        assert r.startswith(b"*4\r\n") and b"VOUT" in r

    @pytest.mark.asyncio
    async def test_ireconnect_clears_fault(self):
        await bench("sim")
        registry = get_registry()
        registry._fault(registry.get("sim"), "no answer")
        assert (await cmd("IREAD", "sim", "VOUT")).startswith(
            b"-FAULT sim is FAULT (no answer): use IRECONNECT")
        assert await cmd("IRECONNECT", "sim") == b"+OK\r\n"
        assert await cmd("IREAD", "sim", "VOUT") == b"$3\r\n0.0\r\n"

    @pytest.mark.asyncio
    async def test_ireconnect_failure_is_reported(self):
        await bench("sim")

        def refused(cfg):
            raise DriverError("connection refused")
        get_registry().get("sim").driver.connect = refused
        r = await cmd("IRECONNECT", "sim")
        assert r.startswith(b"-DRIVER sim reconnect failed: connection refused")
        assert get_registry().get("sim").state == InstrumentState.FAULT

    @pytest.mark.asyncio
    async def test_ireconnect_unknown_instrument(self):
        await cmd("BTAKE")
        assert (await cmd("IRECONNECT", "missing")).startswith(b"-DRIVER")

    @pytest.mark.asyncio
    async def test_iremove_stops_watches_and_makes_safe(self):
        await bench("psu")
        done = []
        get_registry().get("psu").driver.safe_state = lambda: done.append(1)
        await cmd("IWATCH", "psu", "VOUT", "100")
        assert await cmd("IREMOVE", "psu") == b"+OK\r\n"
        assert done == [1]
        assert await cmd("IWATCHES") == b"*0\r\n"
        assert get_registry().list_instruments() == []

    @pytest.mark.asyncio
    async def test_removed_commands_are_gone(self):
        for name in ("ILOCK", "IUNLOCK", "ILOCKED", "IALIGN", "IRESET",
                     "IPING", "IINFO", "BENCH", "DUMP"):
            r = await cmd(name, "sim")
            assert r.startswith(b"-ERR unknown command"), name


# ---------------------------------------------------------------------------
# Bench file
# ---------------------------------------------------------------------------

class TestBenchFile:

    @staticmethod
    def _file(tmp_path, text):
        path = tmp_path / "bench.cfg"
        path.write_text(text)
        return str(path)

    @pytest.mark.asyncio
    async def test_load_instruments(self, tmp_path):
        await load_bench_config(self._file(tmp_path, "awg dryrun\npsu dryrun\n"))
        assert list(get_registry()._instruments) == ["awg", "psu"]

    @pytest.mark.asyncio
    async def test_bench_is_free_after_loading(self, tmp_path):
        """The server adds the instruments; the first BTAKE gets the bench."""
        await load_bench_config(self._file(tmp_path, "sim dryrun\n"))
        assert get_registry().bench.owner is None
        assert get_registry().bench.last_loss is None
        assert (await cmd("BTAKE")).startswith(b"$")
        assert await cmd("IREAD", "sim", "VOUT") == b"$3\r\n0.0\r\n"

    @pytest.mark.asyncio
    async def test_comments_and_blank_lines_skipped(self, tmp_path):
        await load_bench_config(
            self._file(tmp_path, "# this is a comment\n\nsim dryrun\n\n"))
        assert get_registry().list_instruments() == ["sim"]

    @pytest.mark.asyncio
    async def test_bad_line_skipped_others_loaded(self, tmp_path):
        await load_bench_config(
            self._file(tmp_path, "onlyone\nbad nodriver\nsim dryrun\n"))
        assert get_registry().list_instruments() == ["sim"]
        assert get_registry().bench.owner is None

    @pytest.mark.asyncio
    async def test_missing_file_does_not_raise(self):
        await load_bench_config("/nonexistent/path/bench.cfg")
        assert get_registry().bench.owner is None


# ---------------------------------------------------------------------------
# One exchange at a time on an instrument, also while the bench is lost
# ---------------------------------------------------------------------------

class TestReleaseDoesNotOverlapARead:

    @pytest.mark.asyncio
    async def test_safe_state_waits_for_the_watch_read_in_progress(self):
        """Stopping a watch cancels its task, not the exchange its thread has
        on the wire: the safe state must come after it, or the two would mix
        their answers on the same connection."""
        import asyncio
        import time

        await bench("psu", sources=("psu",))
        driver = get_registry().get("psu").driver
        order = []

        def slow_read(resource):
            order.append("read starts")
            time.sleep(0.3)
            order.append("read ends")
            return "1.25"
        driver.read = slow_read
        driver.safe_state = lambda: order.append("safe")

        await cmd("IWATCH", "psu", "CH2", "100")
        await asyncio.sleep(0.2)                   # the periodic read is on the wire
        assert order == ["read starts"]

        assert await cmd("BRELEASE") == b"+OK\r\n"

        assert order == ["read starts", "read ends", "safe"]
