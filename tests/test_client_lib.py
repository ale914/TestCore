# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""End-to-end tests for testcore_client library.

Spins up a real TestCoreServer and tests the Python client against it.
"""

import asyncio
import json
import re
import threading
import time
import pytest

from testcore.server import TestCoreServer
from testcore.store import get_store
from testcore.instruments import get_registry
from testcore.base_driver import TransportTimeout
from testcore_client import (
    TestCore,
    CommandError,
    ReadOnlyError,
    IdleError,
    LockedError,
    FaultError,
    TrippedError,
)
from testcore_client import DriverError as ClientDriverError


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def reset_state():
    """Reset the event bus before each test (the rest is in conftest)."""
    import testcore.events as events_mod
    events_mod._event_bus = None


@pytest.fixture
def server_port():
    """Start a real TestCoreServer and return its port."""
    loop = asyncio.new_event_loop()
    srv = TestCoreServer(host="127.0.0.1", port=0)

    def run():
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(srv.start())
        except (asyncio.CancelledError, RuntimeError):
            pass                                   # stopped by the teardown

    t = threading.Thread(target=run, daemon=True)
    t.start()
    time.sleep(0.3)

    # Get the port
    port = srv.server.sockets[0].getsockname()[1]
    yield port

    # Stop the server for real before the next test. Sessions are numbered
    # from 1 in every server and the registry is shared: a client handler
    # left half closed would release, whenever it is collected, the
    # instruments that session 1 of a later test has just locked.
    try:
        asyncio.run_coroutine_threadsafe(srv.stop(), loop).result(timeout=5)
    except Exception:
        pass
    loop.call_soon_threadsafe(loop.stop)
    t.join(timeout=2)


@pytest.fixture
def tc(server_port):
    """Connected TestCore client."""
    client = TestCore(host="127.0.0.1", port=server_port, timeout=3.0)
    yield client
    client.close()


# ---------------------------------------------------------------------------
# Server commands
# ---------------------------------------------------------------------------

class TestServerCommands:

    def test_ping(self, tc):
        assert tc.ping() is True

    def test_ping_message(self, tc):
        assert tc.ping("hello") == "hello"

    def test_time(self, tc):
        result = tc.time()
        assert isinstance(result, tuple)
        assert len(result) == 2
        assert isinstance(result[0], int)
        assert isinstance(result[1], int)
        assert result[0] > 0

    def test_client_id(self, tc):
        cid = tc.client_id()
        assert isinstance(cid, int)
        assert cid > 0

    def test_client_name(self, tc):
        assert tc.client_name("test_script") is True

    def test_client_name_via_constructor(self, server_port):
        client = TestCore(host="127.0.0.1", port=server_port, name="my_test")
        cid = client.client_id()
        assert cid > 0
        client.close()

    def test_client_list(self, tc):
        tc.client_name("test_client")
        clients = tc.client_list()
        assert isinstance(clients, list)
        assert len(clients) >= 1
        assert any(c.get("name") == "test_client" for c in clients)

    def test_command_list(self, tc):
        cmds = tc.command_list()
        assert isinstance(cmds, list)
        assert "PING" in cmds
        assert "KSET" in cmds

    def test_command_list_pattern(self, tc):
        cmds = tc.command_list("K*")
        assert all(c.startswith("K") for c in cmds)

    def test_info(self, tc):
        info = tc.info()
        assert isinstance(info, str)
        assert "version" in info


# ---------------------------------------------------------------------------
# KV commands
# ---------------------------------------------------------------------------

class TestKVCommands:

    def test_set_get(self, tc):
        assert tc.kset("key1", "value1") is True
        assert tc.kget("key1") == "value1"

    def test_get_missing(self, tc):
        assert tc.kget("nonexistent") is None

    def test_set_numeric(self, tc):
        assert tc.kset("num", 42) is True
        assert tc.kget("num") == "42"

    def test_set_float(self, tc):
        assert tc.kset("flt", 3.14) is True
        assert tc.kget("flt") == "3.14"

    def test_set_nx(self, tc):
        tc.kset("nx_key", "first")
        assert tc.kset("nx_key", "second", nx=True) is False
        assert tc.kget("nx_key") == "first"

    def test_set_xx(self, tc):
        assert tc.kset("xx_key", "val", xx=True) is False
        tc.kset("xx_key", "val")
        assert tc.kset("xx_key", "new", xx=True) is True
        assert tc.kget("xx_key") == "new"

    def test_mget(self, tc):
        tc.kset("a", "1")
        tc.kset("b", "2")
        result = tc.kmget("a", "b", "c")
        assert result == ["1", "2", None]

    def test_mset_dict(self, tc):
        assert tc.kmset({"x": "1", "y": "2"}) is True
        assert tc.kget("x") == "1"
        assert tc.kget("y") == "2"

    def test_mset_kwargs(self, tc):
        assert tc.kmset(p="10", q="20") is True
        assert tc.kget("p") == "10"

    def test_del(self, tc):
        tc.kset("d1", "v")
        tc.kset("d2", "v")
        assert tc.kdel("d1", "d2", "d3") == 2

    def test_exists(self, tc):
        tc.kset("e1", "v")
        assert tc.kexists("e1", "e2") == 1

    def test_keys(self, tc):
        tc.kset("meas:a", "1")
        tc.kset("meas:b", "2")
        tc.kset("other", "3")
        keys = tc.kkeys("meas:*")
        assert sorted(keys) == ["meas:a", "meas:b"]

    def test_keys_all(self, tc):
        tc.kset("k1", "v")
        tc.kset("k2", "v")
        keys = tc.kkeys()
        assert "k1" in keys and "k2" in keys

    def test_dbsize(self, tc):
        tc.kset("s1", "v")
        tc.kset("s2", "v")
        assert tc.kdbsize() >= 2

    def test_flush(self, tc):
        tc.kset("f1", "v")
        assert tc.kflush() is True
        assert tc.kdbsize() == 0

    def test_readonly_error(self, tc):
        with pytest.raises(ReadOnlyError):
            tc.kset("_sys:protected", "val")


# ---------------------------------------------------------------------------
# Instrument commands
# ---------------------------------------------------------------------------

class TestInstrumentCommands:

    def test_add_list_remove(self, tc):
        tc.btake()
        assert tc.iadd("dev1", "dryrun") is True
        instruments = tc.ilist()
        assert "dev1" in instruments
        assert tc.iremove("dev1") is True
        assert "dev1" not in tc.ilist()

    def test_init(self, tc):
        tc.btake()
        tc.iadd("inst2", "dryrun")
        assert tc.iinit("inst2") is True

    def test_read_write(self, tc):
        tc.btake()
        tc.iadd("gen", "dryrun")
        assert tc.iread("gen FREQ") == "0.0"           # no IINIT needed
        assert tc.iwrite("gen FREQ", "1e6") is True
        assert tc.iread("gen FREQ") == "1e6"

    def test_imread(self, tc):
        tc.btake()
        tc.iadd("m1", "dryrun")
        results = tc.imread("m1 FREQ", "m1 VOUT")
        assert results == ["0.0", "0.0"]

    def test_iraw(self, tc):
        tc.btake()
        tc.iadd("raw1", "dryrun")
        assert tc.iraw("raw1 *IDN?") == "DRYRUN_ECHO: *IDN?"

    def test_isave_screen(self, tc, tmp_path):
        tc.btake()
        tc.iadd("sv1", "dryrun")
        out_file = str(tmp_path / "screen.png")
        result = tc.isave("sv1 SCREEN", out_file)
        assert "bytes saved" in result
        # Verify file was actually created
        import os
        assert os.path.exists(out_file)
        assert os.path.getsize(out_file) > 0

    def test_isave_data(self, tc, tmp_path):
        tc.btake()
        tc.iadd("sv2", "dryrun")
        tc.iwrite("sv2 FREQ", "1e6")
        out_file = str(tmp_path / "data.csv")
        result = tc.isave("sv2 DATA", out_file)
        assert "rows saved" in result
        with open(out_file, "r") as f:
            content = f.read()
        assert "FREQ" in content

    def test_isave_unknown_target(self, tc, tmp_path):
        tc.btake()
        tc.iadd("sv3", "dryrun")
        with pytest.raises(ClientDriverError):
            tc.isave("sv3 UNKNOWN", str(tmp_path / "x.bin"))

    def test_iresources(self, tc):
        tc.btake()
        tc.iadd("res1", "dryrun")
        assert tc.iresources("res1") == ["CH1", "CH2", "VOUT", "FREQ"]

    def test_idle_error(self, tc):
        """Nobody holds the bench."""
        with pytest.raises(IdleError, match="BTAKE first"):
            tc.iread("idle1 FREQ")

    def test_driver_list(self, tc):
        tc.btake()
        tc.iadd("drv1", "dryrun")
        assert tc.driver_list() == ["dryrun"]


# ---------------------------------------------------------------------------
# The bench, end to end: two programs, one server
# ---------------------------------------------------------------------------

class TestBench:
    """What TCSeq and a dashboard (or a console) see of each other."""

    @pytest.fixture
    def controller(self, server_port):
        client = TestCore(host="127.0.0.1", port=server_port, timeout=3.0,
                          name="TCSeq")
        yield client
        client.close()

    @pytest.fixture
    def observer(self, server_port):
        client = TestCore(host="127.0.0.1", port=server_port, timeout=3.0,
                          name="dashboard")
        yield client
        client.close()

    @staticmethod
    def _station(controller):
        """The controller takes the bench: a supply, a generator, a power
        meter and an analyzer. The first two are sources."""
        controller.btake()
        for name in ("psu", "sg", "pm", "sa"):
            controller.iadd(name, "dryrun")
        registry = get_registry()
        for name in ("psu", "sg"):
            registry.get(name).driver.SAFE_STATE_CRITICAL = True
        return registry

    def test_take_answers_with_the_bench(self, controller):
        doc = controller.btake()
        assert doc["owner"]["name"] == "TCSeq"
        assert doc["trip"] is None and doc["last_loss"] is None
        assert doc["instruments"] == {}
        assert controller.binfo() == doc

    def test_second_program_is_refused_with_who_and_since(
            self, controller, observer):
        controller.btake()
        with pytest.raises(LockedError) as refusal:
            observer.btake()
        assert re.fullmatch(
            r"bench in use by TCSeq \(session \d+\) since \d\d:\d\d:\d\d",
            str(refusal.value))

    def test_observer_looks_and_does_not_touch(self, controller, observer):
        registry = self._station(controller)
        controller.iwrite("psu VOUT", "28")
        controller.iread("pm CH1", meas=True)
        controller.iwatch("psu CH2", 100)
        controller.kset("run:serial", "SN042")
        calls = registry.get("pm").total_calls

        # Looking: none of this reaches an instrument
        doc = observer.binfo()
        assert doc["owner"]["name"] == "TCSeq"
        assert list(doc["instruments"]) == ["psu", "sg", "pm", "sa"]
        assert doc["instruments"]["psu"]["source"] is True
        assert doc["instruments"]["psu"]["watches"] == 1
        assert observer.ilist() == ["pm", "psu", "sa", "sg"]
        assert "CH1" in observer.iresources("pm")
        assert observer.mget("pm CH1")["value"] == "0.0"
        assert observer.iwatches() == ["psu:CH2:100"]
        assert observer.kget("run:serial") == "SN042"
        assert registry.get("pm").total_calls == calls

        # Touching: refused, with who holds the bench
        for attempt in (lambda: observer.iread("pm CH1"),
                        lambda: observer.iwrite("psu VOUT", "0"),
                        lambda: observer.iraw("sa *RST"),
                        lambda: observer.isafe("psu"),
                        lambda: observer.bsafe(),
                        lambda: observer.bclear(),
                        lambda: observer.brelease(),
                        lambda: observer.iunwatch("psu", "CH2"),
                        lambda: observer.iadd("mine", "dryrun"),
                        lambda: observer.iremove("psu")):
            with pytest.raises(LockedError, match="in use by TCSeq"):
                attempt()
        assert registry.get("psu").driver.read("VOUT") == "28"
        assert controller.iwatches() == ["psu:CH2:100"]

    def test_release_makes_safe_and_frees(self, controller, observer):
        registry = self._station(controller)
        controller.iwrite("psu VOUT", "28")
        controller.iwrite("sa FREQ", "1e9")
        controller.iwatch("pm CH1", 100)

        assert controller.brelease() is True

        assert registry.get("psu").driver.read("VOUT") == "0.0"
        assert registry.get("sa").driver.read("FREQ") == "0.0"
        with pytest.raises(IdleError):
            controller.iread("psu VOUT")               # must take it again

        doc = observer.btake()
        assert doc["owner"]["name"] == "dashboard"
        assert doc["last_loss"]["cause"] == "released"
        assert doc["last_loss"]["name"] == "TCSeq"
        assert doc["last_loss"]["not_safe"] == []
        assert observer.iwatches() == []
        assert observer.iread("psu VOUT") == "0.0"

    def test_controller_crash_makes_safe_and_frees(self, controller, observer):
        """TCSeq dies with the supply on: the server switches it off."""
        registry = self._station(controller)
        controller.iwrite("psu VOUT", "28")
        controller.iwatch("pm CH1", 100)

        controller.close()
        time.sleep(0.3)

        assert registry.get("psu").driver.read("VOUT") == "0.0"
        doc = observer.binfo()
        assert doc["owner"] is None
        assert doc["last_loss"]["cause"] == "connection closed"
        assert doc["last_loss"]["name"] == "TCSeq"
        assert doc["last_loss"]["not_safe"] == []
        assert observer.iwatches() == []
        assert observer.btake()["owner"]["name"] == "dashboard"

    def test_supply_that_cannot_be_switched_off_is_reported(
            self, controller, observer):
        registry = self._station(controller)

        def stuck():
            raise RuntimeError("OUTP OFF: no confirmation")
        registry.get("psu").driver.safe_state = stuck

        with pytest.raises(FaultError, match="NOT safe: psu"):
            controller.brelease()

        # Released anyway, and whoever comes next is told before starting
        doc = observer.btake()
        assert doc["last_loss"]["not_safe"] == ["psu"]
        assert doc["instruments"]["psu"]["state"] == "FAULT"
        assert "no confirmation" in doc["instruments"]["psu"]["reason"]
        assert doc["instruments"]["sg"]["state"] == "OK"

    def test_instrument_that_stops_answering_and_comes_back(self, controller):
        registry = self._station(controller)
        sa = registry.get("sa")
        good_read = sa.driver.read

        def silent(resource):
            raise TransportTimeout("no response to 'FREQ?' within 5s")
        sa.driver.read = silent

        with pytest.raises(ClientDriverError, match="timeout"):
            controller.iread("sa FREQ")
        # From here on every command says why, until the reconnection
        with pytest.raises(FaultError, match="no answer.*IRECONNECT"):
            controller.iwrite("sa FREQ", "1e9")
        assert controller.binfo()["instruments"]["sa"]["state"] == "FAULT"
        assert controller.iread("pm CH1") == "0.0"     # the others go on

        sa.driver.read = good_read                     # cable plugged back
        assert controller.ireconnect("sa") is True
        assert controller.binfo()["instruments"]["sa"]["state"] == "OK"
        assert controller.iread("sa FREQ") == "0.0"

    def test_trip_seen_by_both(self, controller, observer):
        """The guard switches the sources off; the controller is refused at
        its next command, the observer reads the trip in the bench state."""
        registry = self._station(controller)
        controller.iwrite("psu VOUT", "28")
        controller.iwrite("sg CH1", "10")
        controller.iwrite("pm CH1", "41.2")            # output power, too high
        controller.iwatch("pm CH1", 100, max=40, do=["BSAFE"])
        time.sleep(0.35)

        assert registry.get("psu").driver.read("VOUT") == "0.0"
        assert registry.get("sg").driver.read("CH1") == "0.0"

        with pytest.raises(TrippedError, match="pm CH1: 41.2 > MAX 40"):
            controller.iwrite("psu VOUT", "28")
        trip = observer.binfo()["trip"]
        assert trip["instrument"] == "pm" and trip["cause"] == "41.2 > MAX 40"
        assert observer.iwatches() == ["pm:CH1:100:MAX=40.0:DO=1:TRIPPED"]

        registry.get("pm").driver._state["CH1"] = "10.0"
        assert controller.bclear() is True
        assert observer.binfo()["trip"] is None
        assert controller.iwrite("psu VOUT", "28") is True

    def test_observer_is_told_by_events(self, controller, server_port):
        watcher = TestCore(host="127.0.0.1", port=server_port, timeout=3.0)
        received = []

        def listener():
            for channel, payload in watcher.listen("bench"):
                received.append(payload)
                if len(received) >= 2:
                    break

        t = threading.Thread(target=listener, daemon=True)
        t.start()
        time.sleep(0.2)

        controller.btake()
        controller.brelease()
        t.join(timeout=3)
        watcher.close()

        assert [e["type"] for e in received] == ["taken", "lost"]
        assert received[0]["name"] == "TCSeq"
        assert received[1]["cause"] == "released"
        assert received[1]["not_safe"] == []


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

class TestEvents:

    def test_listen_kv_event(self, server_port):
        """Subscriber receives KSET events via listen()."""
        tc_cmd = TestCore(host="127.0.0.1", port=server_port)
        tc_sub = TestCore(host="127.0.0.1", port=server_port, timeout=2.0)

        received = []

        def listener():
            for channel, payload in tc_sub.listen("kv"):
                received.append((channel, payload))
                if len(received) >= 2:
                    break

        t = threading.Thread(target=listener, daemon=True)
        t.start()
        time.sleep(0.2)

        tc_cmd.kset("meas:power", "23.4")
        tc_cmd.kset("meas:freq", "900e6")

        t.join(timeout=3)

        assert len(received) == 2
        assert received[0][0] == "kv"
        assert received[0][1]["key"] == "meas:power"
        assert received[0][1]["value"] == "23.4"
        assert received[1][1]["key"] == "meas:freq"

        tc_cmd.close()
        tc_sub.close()

    def test_subscribe_callback(self, server_port):
        """Subscriber receives events via callback."""
        tc_cmd = TestCore(host="127.0.0.1", port=server_port)
        tc_sub = TestCore(host="127.0.0.1", port=server_port, timeout=2.0)

        events = []

        def on_event(channel, payload):
            events.append(payload)
            if len(events) >= 1:
                tc_sub.close()  # Force exit from subscribe loop

        t = threading.Thread(
            target=tc_sub.subscribe,
            args=("kv",),
            kwargs={"callback": on_event},
            daemon=True,
        )
        t.start()
        time.sleep(0.2)

        tc_cmd.kset("alert:stop", "emergency")
        t.join(timeout=3)

        assert len(events) >= 1
        assert events[0]["key"] == "alert:stop"

        tc_cmd.close()

    def test_listen_filtered(self, server_port):
        """Filtered subscription only receives matching keys."""
        tc_cmd = TestCore(host="127.0.0.1", port=server_port)
        tc_sub = TestCore(host="127.0.0.1", port=server_port, timeout=2.0)

        received = []

        def listener():
            for channel, payload in tc_sub.listen("kv:alert:*"):
                received.append(payload)
                if len(received) >= 1:
                    break

        t = threading.Thread(target=listener, daemon=True)
        t.start()
        time.sleep(0.2)

        tc_cmd.kset("meas:power", "1")       # should NOT be received
        tc_cmd.kset("alert:fire", "stop")     # should be received

        t.join(timeout=3)

        assert len(received) == 1
        assert received[0]["key"] == "alert:fire"

        tc_cmd.close()
        tc_sub.close()


# ---------------------------------------------------------------------------
# Connection management
# ---------------------------------------------------------------------------

class TestConnection:

    def test_context_manager(self, server_port):
        with TestCore(host="127.0.0.1", port=server_port) as tc:
            assert tc.ping() is True

    def test_reconnect(self, server_port):
        tc = TestCore(host="127.0.0.1", port=server_port, name="recon")
        id1 = tc.client_id()
        tc.reconnect()
        id2 = tc.client_id()
        assert id2 > id1
        tc.close()

    def test_connection_refused(self):
        with pytest.raises(ConnectionError):
            TestCore(host="127.0.0.1", port=1)  # unlikely to be open


# ---------------------------------------------------------------------------
# Real-world workflow
# ---------------------------------------------------------------------------

class TestWorkflow:

    def test_typical_test_script(self, tc):
        """Simulate a simplified test script workflow."""
        # Setup (dryrun has CH1, CH2, VOUT, FREQ)
        tc.btake()
        tc.iadd("gen", "dryrun")
        tc.iadd("meas", "dryrun")
        tc.iinit("gen")
        tc.iinit("meas")

        # Configure
        tc.iwrite("gen FREQ", "900e6")
        tc.iwrite("gen VOUT", "1.5")

        # Read measurement
        reading = tc.iread("meas CH1")
        assert reading is not None

        # Store result
        tc.kset("meas:900MHz:ch1", reading)
        stored = tc.kget("meas:900MHz:ch1")
        assert stored == reading

        # Batch store
        tc.kmset({
            "meas:900MHz:freq": "900e6",
            "meas:900MHz:status": "pass",
        })

        # Verify
        results = tc.kmget("meas:900MHz:ch1", "meas:900MHz:freq",
                           "meas:900MHz:status")
        assert len(results) == 3
        assert results[2] == "pass"

        # Cleanup
        tc.brelease()



# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

class TestPipeline:

    def test_pipeline_kv_batch(self, tc):
        """Pipeline batches multiple KV operations."""
        with tc.pipeline() as pipe:
            pipe.kset("p1", "val1")
            pipe.kset("p2", "val2")
            pipe.kset("p3", "val3")
            pipe.kget("p1")
            pipe.kget("p2")
            pipe.kget("p3")
            results = pipe.execute()

        assert results[0] is True
        assert results[1] is True
        assert results[2] is True
        assert results[3] == "val1"
        assert results[4] == "val2"
        assert results[5] == "val3"

    def test_pipeline_empty(self, tc):
        """Empty pipeline returns empty list."""
        with tc.pipeline() as pipe:
            results = pipe.execute()
        assert results == []

    def test_pipeline_len(self, tc):
        """Pipeline tracks buffered command count."""
        pipe = tc.pipeline()
        assert len(pipe) == 0
        pipe.kset("a", "1")
        pipe.kget("a")
        assert len(pipe) == 2
        pipe.execute()
        assert len(pipe) == 0

    def test_pipeline_reset(self, tc):
        """Reset discards buffered commands."""
        pipe = tc.pipeline()
        pipe.kset("a", "1")
        pipe.kset("b", "2")
        pipe.reset()
        assert len(pipe) == 0
        results = pipe.execute()
        assert results == []

    def test_pipeline_chaining(self, tc):
        """Pipeline methods support chaining."""
        pipe = tc.pipeline()
        pipe.kset("c1", "1").kset("c2", "2").kget("c1")
        results = pipe.execute()
        assert results == [True, True, "1"]

    def test_pipeline_mixed_commands(self, tc):
        """Pipeline mixes different command types."""
        with tc.pipeline() as pipe:
            pipe.ping()
            pipe.kset("mix", "hello")
            pipe.kget("mix")
            pipe.kdbsize()
            results = pipe.execute()

        assert results[0] is True      # PING → True
        assert results[1] is True      # KSET → True
        assert results[2] == "hello"   # KGET
        assert results[3] >= 1         # KDBSIZE

    def test_pipeline_error_in_batch(self, tc):
        """Errors in pipeline appear as exceptions in results list."""
        with tc.pipeline() as pipe:
            pipe.kset("good", "val")
            pipe.kset("_sys:bad", "val")  # READONLY error
            pipe.kget("good")
            results = pipe.execute()

        assert results[0] is True
        assert isinstance(results[1], Exception)  # ReadOnlyError
        assert results[2] == "val"

    def test_pipeline_instrument_workflow(self, tc):
        """Pipeline for instrument setup."""
        with tc.pipeline() as pipe:
            pipe.btake()
            pipe.iadd("pgen", "dryrun")
            pipe.iinit("pgen")
            results = pipe.execute()

        assert results[0]["owner"]["session"] >= 1
        assert results[1:] == [True, True]

        # Read/write via pipeline
        with tc.pipeline() as pipe:
            pipe.iwrite("pgen FREQ", "1e6")
            pipe.iwrite("pgen VOUT", "2.0")
            pipe.iread("pgen FREQ")
            results = pipe.execute()

        assert results[0] is True
        assert results[1] is True
        assert results[2] == "1e6"

        with tc.pipeline() as pipe:
            pipe.brelease()
            assert pipe.execute() == [True]

    def test_pipeline_multiple_execute(self, tc):
        """Pipeline can be reused after execute."""
        pipe = tc.pipeline()
        pipe.kset("re1", "a")
        r1 = pipe.execute()
        assert r1 == [True]

        pipe.kset("re2", "b")
        pipe.kget("re1")
        r2 = pipe.execute()
        assert r2 == [True, "a"]
        pipe.reset()


class TestGuard:
    """Guard actions, the trip latch and the safe commands, from the client."""

    def _bench(self, tc):
        tc.btake()
        for name in ("pm", "sg"):
            tc.iadd(name, "dryrun")
        registry = get_registry()
        registry.get("sg").driver.SAFE_STATE_CRITICAL = True
        return registry.get("pm"), registry.get("sg")

    def test_trip_refusal_and_clear(self, tc):
        pm, sg = self._bench(tc)
        tc.iwrite("sg CH1", "10")
        tc.iwrite("pm VOUT", "41.2")

        assert tc.iwatch("pm VOUT", 100, max=40, do=["ISAFE sg"]) is True
        assert tc.iwatches() == ["pm:VOUT:100:MAX=40.0:DO=1"]
        time.sleep(0.35)

        with pytest.raises(TrippedError) as refusal:
            tc.iread("sg CH1")
        assert "41.2 > MAX 40" in str(refusal.value)
        assert sg.driver._state["CH1"] == "0.0"

        pm.driver._state["VOUT"] = "10.0"
        assert tc.bclear() is True
        assert tc.iread("sg CH1") == "0.0"

    def test_isafe_and_bsafe(self, tc):
        _, sg = self._bench(tc)
        tc.iwrite("sg CH1", "10")
        assert tc.isafe("sg") is True
        assert sg.driver._state["CH1"] == "0.0"

        tc.iwrite("sg CH1", "10")
        assert tc.bsafe() is True
        assert sg.driver._state["CH1"] == "0.0"

    def test_bsafe_failure_raises(self, tc):
        _, sg = self._bench(tc)

        def stuck():
            raise RuntimeError("no confirmation")
        sg.driver.safe_state = stuck

        with pytest.raises(FaultError):
            tc.bsafe()
