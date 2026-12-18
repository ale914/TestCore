# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""Tests for the instrument registry: the bench, the two states, driver calls."""

import time

import pytest
from testcore.instruments import (
    InstrumentRegistry, InstrumentState, LockedError, FaultError
)
from testcore.base_driver import DriverError, TransportTimeout

# Bundled driver short name
DRYRUN_PATH = "dryrun"

SESSION_1 = 1
SESSION_2 = 2


@pytest.fixture
def registry():
    """Create fresh instrument registry."""
    return InstrumentRegistry()


def _source(inst):
    """Make a dry-run instrument count as a source (it powers the bench)."""
    inst.driver.SAFE_STATE_CRITICAL = True
    return inst


def _break_safe_state(inst):
    def boom():
        raise DriverError("output stage stuck")
    inst.driver.safe_state = boom


class TestInstrumentAdd:
    """IADD: the instrument is connected, described and OK."""

    def test_add_basic(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ", "POWER"]})
        assert inst.name == "vsg"
        assert inst.state == InstrumentState.OK
        assert inst.fault_reason == ""

    def test_add_reads_the_resources(self, registry):
        """What IRESOURCES answers is read here, once."""
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ", "POWER"]})
        assert inst.resources == ["FREQ", "POWER"]

    def test_add_sends_nothing_nobody_asked_for(self, registry):
        """No identity query behind the back of the controller: an instrument
        that is off must not make IADD wait for a timeout."""
        cls = registry._load_driver_module(DRYRUN_PATH).driver_class

        def forbidden(self):
            raise AssertionError("IADD asked the instrument who it is")
        original, cls.info = cls.info, forbidden
        try:
            registry.add("vsg", DRYRUN_PATH)
        finally:
            cls.info = original

    def test_add_duplicate_name_error(self, registry):
        registry.add("vsg", DRYRUN_PATH)
        with pytest.raises(DriverError, match="already exists"):
            registry.add("vsg", DRYRUN_PATH)

    def test_add_shared_driver(self, registry):
        inst1 = registry.add("pm1", DRYRUN_PATH, config={"resources": ["POWER"]})
        inst2 = registry.add("pm2", DRYRUN_PATH, config={"resources": ["POWER"]})
        assert inst1.driver is not inst2.driver

    def test_add_invalid_path_error(self, registry):
        with pytest.raises(DriverError):
            registry.add("bad", "/nonexistent/driver.py")


class TestInstrumentRemove:
    """IREMOVE: safe state, disconnect, off the bench."""

    @pytest.mark.asyncio
    async def test_remove_basic(self, registry):
        registry.add("vsg", DRYRUN_PATH)
        await registry.remove("vsg")
        assert registry.list_instruments() == []

    @pytest.mark.asyncio
    async def test_remove_makes_safe_first(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH)
        calls = []
        inst.driver.safe_state = lambda: calls.append("safe")
        inst.driver.disconnect = lambda: calls.append("disconnect")
        await registry.remove("vsg")
        assert calls == ["safe", "disconnect"]

    @pytest.mark.asyncio
    async def test_remove_with_failed_safe_state_still_removes(self, registry):
        _break_safe_state(registry.add("vsg", DRYRUN_PATH))
        await registry.remove("vsg")
        assert registry.list_instruments() == []

    @pytest.mark.asyncio
    async def test_remove_nonexistent_error(self, registry):
        with pytest.raises(DriverError, match="not found"):
            await registry.remove("missing")


class TestBench:
    """One thing is taken: the whole bench."""

    def test_free_at_start(self, registry):
        assert registry.bench.owner is None
        assert registry.bench.last_loss is None

    def test_take(self, registry):
        before = time.time()
        registry.take(SESSION_1)
        assert registry.bench.owner == SESSION_1
        assert registry.bench.since >= before

    def test_take_twice_same_session_keeps_the_time(self, registry):
        registry.take(SESSION_1)
        since = registry.bench.since
        registry.take(SESSION_1)
        assert registry.bench.owner == SESSION_1
        assert registry.bench.since == since

    def test_take_refused_while_held(self, registry):
        registry.take(SESSION_1)
        with pytest.raises(LockedError, match="in use by session 1"):
            registry.take(SESSION_2)
        assert registry.bench.owner == SESSION_1

    @pytest.mark.asyncio
    async def test_lose_frees_the_bench(self, registry):
        registry.take(SESSION_1)
        assert await registry.lose_bench("released") == []
        assert registry.bench.owner is None
        registry.take(SESSION_2)

    @pytest.mark.asyncio
    async def test_lose_makes_every_instrument_safe(self, registry):
        """Sources and analysis instruments alike, in the order of the bench."""
        order = []
        for name in ("gate", "drain", "sa"):
            inst = registry.add(name, DRYRUN_PATH)
            inst.driver.safe_state = lambda n=name: order.append(n)
        _source(registry.get("gate"))
        registry.take(SESSION_1)
        await registry.lose_bench("released")
        assert order == ["gate", "drain", "sa"]

    @pytest.mark.asyncio
    async def test_lose_records_cause_and_time(self, registry):
        registry.take(SESSION_1)
        before = time.time()
        await registry.lose_bench("connection closed", "TCSeq")
        loss = registry.bench.last_loss
        assert loss["cause"] == "connection closed"
        assert loss["session"] == SESSION_1
        assert loss["name"] == "TCSeq"
        assert loss["ts"] >= before
        assert loss["not_safe"] == []

    @pytest.mark.asyncio
    async def test_failed_safe_state_does_not_keep_the_bench(self, registry):
        """The bench is free anyway; what is not safe is written down."""
        _break_safe_state(registry.add("psu", DRYRUN_PATH))
        others = []
        registry.add("sa", DRYRUN_PATH).driver.safe_state = \
            lambda: others.append("sa")
        registry.take(SESSION_1)

        failed = await registry.lose_bench("released")

        assert [name for name, _ in failed] == ["psu"]
        assert "output stage stuck" in failed[0][1]
        assert others == ["sa"]                    # the rest was still made safe
        assert registry.bench.owner is None
        assert registry.bench.last_loss["not_safe"] == ["psu"]
        inst = registry.get("psu")
        assert inst.state == InstrumentState.FAULT
        assert "safe state failed" in inst.fault_reason


class TestTwoStates:
    """OK, or FAULT with the reason. No state to go through before reading."""

    @pytest.mark.asyncio
    async def test_read_without_init(self, registry):
        registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})
        assert await registry.read("vsg", "FREQ") == "0.0"

    @pytest.mark.asyncio
    async def test_write_then_read(self, registry):
        registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})
        await registry.write("vsg", "FREQ", "900e6")
        assert await registry.read("vsg", "FREQ") == "900e6"

    @pytest.mark.asyncio
    async def test_passthrough(self, registry):
        registry.add("vsg", DRYRUN_PATH)
        assert "DRYRUN_ECHO" in await registry.passthrough("vsg", "*IDN?")

    @pytest.mark.asyncio
    async def test_error_from_the_instrument_leaves_it_ok(self, registry):
        """An unknown resource is an answer, not a broken instrument."""
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})
        with pytest.raises(DriverError, match="unknown resource"):
            await registry.read("vsg", "NONEXISTENT")
        assert inst.state == InstrumentState.OK
        assert inst.total_errors == 1

    @pytest.mark.asyncio
    async def test_watchdog_timeout_gives_fault(self):
        registry = InstrumentRegistry(driver_timeout=0.05)
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})
        inst.driver.read = lambda resource: time.sleep(0.3)
        with pytest.raises(DriverError, match="timeout"):
            await registry.read("vsg", "FREQ")
        assert inst.state == InstrumentState.FAULT
        assert "no answer" in inst.fault_reason

    @pytest.mark.asyncio
    async def test_transport_timeout_gives_fault(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})

        def silent(resource):
            raise TransportTimeout("no response within 1 s")
        inst.driver.read = silent
        with pytest.raises(DriverError, match="timeout"):
            await registry.read("vsg", "FREQ")
        assert inst.state == InstrumentState.FAULT

    @pytest.mark.asyncio
    async def test_unexpected_exception_gives_fault(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})

        def broken(resource):
            raise OSError("connection reset by peer")
        inst.driver.read = broken
        with pytest.raises(DriverError, match="connection reset"):
            await registry.read("vsg", "FREQ")
        assert inst.state == InstrumentState.FAULT
        assert inst.fault_reason == "connection reset by peer"

    @pytest.mark.asyncio
    async def test_fault_refuses_every_command_with_the_reason(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})
        registry._fault(inst, "no answer within 5 s (read)")
        for call in (registry.read("vsg", "FREQ"),
                     registry.write("vsg", "FREQ", "1"),
                     registry.passthrough("vsg", "*IDN?"),
                     registry.wait_complete("vsg"),
                     registry.init_instrument("vsg")):
            with pytest.raises(FaultError,
                               match="no answer within 5 s.*IRECONNECT"):
                await call


class TestReconnect:
    """IRECONNECT: the only way out of FAULT."""

    @pytest.mark.asyncio
    async def test_reconnect_from_fault(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})
        registry._fault(inst, "no answer")
        await registry.reconnect("vsg")
        assert inst.state == InstrumentState.OK
        assert inst.fault_reason == ""
        assert await registry.read("vsg", "FREQ") == "0.0"

    @pytest.mark.asyncio
    async def test_reconnect_closes_and_reopens(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH)
        calls = []
        connect, disconnect = inst.driver.connect, inst.driver.disconnect
        inst.driver.disconnect = lambda: (calls.append("disconnect"), disconnect())
        inst.driver.connect = lambda cfg: (calls.append("connect"), connect(cfg))
        await registry.reconnect("vsg")
        assert calls == ["disconnect", "connect"]

    @pytest.mark.asyncio
    async def test_reconnect_on_ok_instrument_is_allowed(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH)
        await registry.reconnect("vsg")
        assert inst.state == InstrumentState.OK

    @pytest.mark.asyncio
    async def test_failed_reconnect_stays_fault(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH)
        registry._fault(inst, "no answer")

        def refused(cfg):
            raise DriverError("connection refused")
        inst.driver.connect = refused
        with pytest.raises(DriverError, match="reconnect failed"):
            await registry.reconnect("vsg")
        assert inst.state == InstrumentState.FAULT
        assert "connection refused" in inst.fault_reason

    @pytest.mark.asyncio
    async def test_reconnect_nonexistent_error(self, registry):
        with pytest.raises(DriverError, match="not found"):
            await registry.reconnect("missing")


class TestSafe:
    """safe(): one instrument; sources(): which ones power the bench."""

    @pytest.mark.asyncio
    async def test_safe_keeps_the_state(self, registry):
        inst = registry.add("psu", DRYRUN_PATH, config={"resources": ["VOUT"]})
        await registry.write("psu", "VOUT", "28")
        await registry.safe("psu")
        assert inst.state == InstrumentState.OK
        assert await registry.read("psu", "VOUT") == "0.0"

    @pytest.mark.asyncio
    async def test_failed_safe_is_fault(self, registry):
        inst = registry.add("psu", DRYRUN_PATH)
        _break_safe_state(inst)
        with pytest.raises(FaultError, match="output stage stuck"):
            await registry.safe("psu")
        assert inst.state == InstrumentState.FAULT

    @pytest.mark.asyncio
    async def test_safe_is_attempted_on_a_faulted_instrument(self, registry):
        """Losing the bench must try everything, whatever the state."""
        inst = registry.add("psu", DRYRUN_PATH)
        registry._fault(inst, "no answer")
        done = []
        inst.driver.safe_state = lambda: done.append(1)
        await registry.safe("psu")
        assert done == [1]
        assert inst.state == InstrumentState.FAULT     # only IRECONNECT clears it

    def test_sources_in_bench_order(self, registry):
        _source(registry.add("rf", DRYRUN_PATH))
        registry.add("sa", DRYRUN_PATH)
        _source(registry.add("drain", DRYRUN_PATH))
        assert registry.sources() == ["rf", "drain"]

    @pytest.mark.asyncio
    async def test_safe_sources_attempts_all(self, registry):
        _break_safe_state(_source(registry.add("rf", DRYRUN_PATH)))
        done = []
        _source(registry.add("drain", DRYRUN_PATH)).driver.safe_state = \
            lambda: done.append("drain")
        registry.add("sa", DRYRUN_PATH).driver.safe_state = \
            lambda: done.append("sa")
        failed = await registry.safe_sources()
        assert [name for name, _ in failed] == ["rf"]
        assert done == ["drain"]                   # the analyzer is not touched


class TestInstrumentInit:
    """IINIT: a command, not a state."""

    @pytest.mark.asyncio
    async def test_init_basic(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ", "POWER"]})
        await registry.init_instrument("vsg")
        assert inst.state == InstrumentState.OK
        assert inst.resources == ["FREQ", "POWER"]

    @pytest.mark.asyncio
    async def test_init_resets_values(self, registry):
        registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})
        await registry.write("vsg", "FREQ", "900e6")
        await registry.init_instrument("vsg")
        assert await registry.read("vsg", "FREQ") == "0.0"

    @pytest.mark.asyncio
    async def test_init_with_config_file(self, registry, tmp_path):
        config_file = tmp_path / "test.cfg"
        config_file.write_text("test config")
        registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ", "POWER"]})
        await registry.init_instrument("vsg", str(config_file))

    @pytest.mark.asyncio
    async def test_init_nonexistent_error(self, registry):
        with pytest.raises(DriverError, match="not found"):
            await registry.init_instrument("missing")


class TestInstrumentList:
    """Tests for ILIST and DRIVER LIST."""

    def test_list_instruments_empty(self, registry):
        assert registry.list_instruments() == []

    def test_list_instruments(self, registry):
        registry.add("vsg", DRYRUN_PATH)
        registry.add("sa", DRYRUN_PATH)
        registry.add("pm1", DRYRUN_PATH)
        assert registry.list_instruments() == ["pm1", "sa", "vsg"]

    def test_list_drivers(self, registry):
        registry.add("pm1", DRYRUN_PATH)
        registry.add("pm2", DRYRUN_PATH)
        drivers = registry.list_drivers()
        assert len(drivers) == 1


class TestInstrumentStats:
    """Tests for instrument call tracking."""

    @pytest.mark.asyncio
    async def test_total_calls_increments(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})
        assert inst.total_calls == 0

        await registry.read("vsg", "FREQ")
        assert inst.total_calls == 1

        await registry.write("vsg", "FREQ", "900e6")
        assert inst.total_calls == 2

    @pytest.mark.asyncio
    async def test_mean_response_time(self, registry):
        inst = registry.add("vsg", DRYRUN_PATH, config={"resources": ["FREQ"]})
        await registry.read("vsg", "FREQ")
        assert inst.mean_response_ms >= 0.0

    @pytest.mark.asyncio
    async def test_multi_instrument_same_driver(self, registry):
        """Instruments sharing a driver module keep independent values."""
        registry.add("pm1", DRYRUN_PATH, config={"resources": ["POWER"]})
        registry.add("pm2", DRYRUN_PATH, config={"resources": ["POWER"]})
        await registry.write("pm1", "POWER", "10.5")
        await registry.write("pm2", "POWER", "20.3")
        assert await registry.read("pm1", "POWER") == "10.5"
        assert await registry.read("pm2", "POWER") == "20.3"
