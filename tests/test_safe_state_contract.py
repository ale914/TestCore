# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""safe_state() contract. Two kinds of instruments:

- Sources (power supplies, generators): the safe state matters for the bench. The driver sets
  SAFE_STATE_CRITICAL, uses dedicated commands (not *RST), has the instrument confirm, and raises
  DriverError if it could not be done: the exception is the only way the server can know the
  instrument was NOT made safe, and report FAULT instead of IDLE.
- Analysis instruments (oscilloscopes, analyzers): nothing dangerous to switch off. Best effort
  *RST, no confirmation and no waiting (a reset can take many seconds), never a fault.
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from testcore.base_driver import DriverError, ScpiDriver, TransportTimeout
from testcore.commands import handle_lock, handle_unlock, handle_instrument_init, handle_watch
from testcore.drivers.agilent33500 import Agilent33500Driver
from testcore.drivers.generic_scpi import GenericScpiDriver
from testcore.events import get_event_bus
from testcore.instruments import get_registry, InstrumentState
from testcore.store import get_store
from testcore.watch import get_watch_manager

CTX = {"session_id": 1}


class Transport:
    """Records what is sent; fails on the commands listed in `fail`, or on all if dead."""

    def __init__(self, idn="Agilent Technologies,33522A,MY1,2.05", fail=(), dead=False,
                 silent=False, timeout=5.0):
        self.sent, self.attempted = [], []
        self.idn, self.fail, self.dead = idn, set(fail), dead
        self.silent = silent            # commands are accepted, queries get no answer
        self.timeout = timeout
        self.timeout_at = {}            # command -> timeout in force when it was sent

    def get_timeout(self):
        return self.timeout

    def set_timeout(self, seconds):
        self.timeout = seconds

    def send(self, command):
        self.attempted.append(command)
        self.timeout_at[command] = self.timeout
        if self.dead or command in self.fail:
            raise OSError("connection lost")
        self.sent.append(command)

    def query(self, command):
        self.attempted.append(command)
        self.timeout_at[command] = self.timeout
        if self.dead:
            raise OSError("connection lost")
        if self.silent:
            raise TransportTimeout(f"no response to '{command}' within {self.timeout:g}s")
        return {"*IDN?": self.idn, "*TST?": "0", "*OPC?": "1"}.get(command, "0")

    def close(self):
        pass


@pytest.fixture(autouse=True)
def reset_all():
    registry = get_registry()
    for name in list(registry._instruments.keys()):
        try:
            registry.remove(name)
        except Exception:
            pass
    registry._instruments.clear()
    registry._driver_modules.clear()
    store = get_store()
    store._data.clear()
    store._meas.clear()
    wm = get_watch_manager()
    wm.stop_all()
    wm._watches.clear()
    import testcore.events as events_mod
    events_mod._event_bus = None


# ---------------------------------------------------------------------------
# Drivers
# ---------------------------------------------------------------------------

class Source(GenericScpiDriver):
    """A source instrument: critical safe state with a dedicated command."""
    SAFE_STATE_CRITICAL = True

    def safe_state(self):
        self._make_safe(["OUTP OFF"])


class TestBestEffortSafeState:
    """Default of ScpiDriver (and generic_scpi): for instruments that are not a risk."""

    def _driver(self, **kw):
        t = Transport(**kw)
        d = GenericScpiDriver()
        d.connect({"transport": t})
        return d, t

    def test_not_critical_by_default(self):
        assert ScpiDriver.SAFE_STATE_CRITICAL is False
        assert GenericScpiDriver.SAFE_STATE_CRITICAL is False

    def test_sends_rst_and_does_not_wait_for_a_confirmation(self):
        """A slow *RST must not block the release nor be taken for a failure."""
        d, t = self._driver()
        d.safe_state()
        assert t.attempted == ["*RST"]                   # no *OPC? after it

    def test_silent_instrument_is_not_a_fault(self):
        d, t = self._driver(silent=True)
        d.safe_state()                                   # does not raise, does not wait
        assert t.sent == ["*RST"]

    def test_unreachable_instrument_is_not_a_fault(self):
        d, t = self._driver(dead=True)
        d.safe_state()                                   # best effort: no exception
        assert t.attempted == ["*RST"]

    def test_not_connected_is_not_a_fault(self):
        d, t = self._driver()
        d.disconnect()
        d.safe_state()

    def test_send_is_bounded_by_the_short_timeout(self):
        d, t = self._driver(timeout=5.0)
        d.safe_state()
        assert t.timeout_at["*RST"] == 2.0
        assert t.timeout == 5.0                          # restored afterwards


class TestCriticalSafeState:
    """_make_safe(): dedicated commands, short timeout, the instrument must confirm."""

    def _driver(self, cls=Source, **kw):
        t = Transport(**kw)
        d = cls()
        d.connect({"transport": t})
        return d, t

    def test_default_safe_state_timeout_is_two_seconds(self):
        assert ScpiDriver.SAFE_STATE_TIMEOUT == 2.0

    def test_dedicated_command_then_confirmation(self):
        d, t = self._driver()
        d.safe_state()
        assert t.attempted == ["OUTP OFF", "*OPC?"]      # no *RST

    def test_short_timeout_only_during_safe_state(self):
        d, t = self._driver(timeout=5.0)
        d.safe_state()
        assert t.timeout_at["OUTP OFF"] == 2.0
        assert t.timeout_at["*OPC?"] == 2.0
        assert t.timeout == 5.0                          # restored afterwards

    def test_timeout_restored_when_safe_state_fails(self):
        d, t = self._driver(timeout=5.0, dead=True)
        with pytest.raises(DriverError):
            d.safe_state()
        assert t.timeout == 5.0

    def test_other_calls_keep_the_normal_timeout(self):
        d, t = self._driver(timeout=5.0)
        d.passthrough("*IDN?")
        assert t.timeout_at["*IDN?"] == 5.0

    def test_unreachable_instrument_raises(self):
        d, t = self._driver(dead=True)
        with pytest.raises(DriverError, match="OUTP OFF"):
            d.safe_state()

    def test_not_connected_raises(self):
        d, t = self._driver()
        d.disconnect()
        with pytest.raises(DriverError):
            d.safe_state()

    def test_silent_instrument_is_a_failure(self):
        """The command left, but nothing came back: the instrument is not known to be safe."""
        d, t = self._driver(silent=True)
        with pytest.raises(DriverError, match="no confirmation"):
            d.safe_state()

    def test_driver_can_set_its_own_safe_state_timeout(self):
        class Slow(Source):
            SAFE_STATE_TIMEOUT = 8.0
        d, t = self._driver(Slow, timeout=5.0)
        d.safe_state()
        assert t.timeout_at["OUTP OFF"] == 8.0 and t.timeout == 5.0

    def test_transport_without_timeout_support_still_works(self):
        class Bare:
            def __init__(self): self.sent = []
            def send(self, c): self.sent.append(c)
            def query(self, c): return "1"
            def close(self): pass
        d = Source()
        d.connect({"transport": Bare()})
        d.safe_state()


class TestAgilentSafeState:

    def _driver(self, **kw):
        t = Transport(**kw)
        d = Agilent33500Driver()
        d.connect({"transport": t})
        return d, t

    def test_is_critical(self):
        assert Agilent33500Driver.SAFE_STATE_CRITICAL is True

    def test_ok_turns_both_outputs_off(self):
        d, t = self._driver()
        d.safe_state()
        assert "*RST" not in t.attempted                 # dedicated commands, not a reset
        assert t.sent[-2:] == ["OUTP1 OFF", "OUTP2 OFF"]
        assert t.attempted[-1] == "*OPC?"                # then asks for confirmation
        assert t.timeout_at["OUTP1 OFF"] == 2.0 and t.timeout == 5.0

    def test_no_confirmation_asked_when_a_command_already_failed(self):
        """It already failed: do not wait another timeout for nothing."""
        d, t = self._driver(fail={"OUTP2 OFF"})
        with pytest.raises(DriverError, match="OUTP2 OFF"):
            d.safe_state()
        assert t.attempted[-1] == "OUTP2 OFF"

    def test_silent_instrument_is_a_failure(self):
        d, t = self._driver()
        t.silent = True
        with pytest.raises(DriverError, match="no confirmation"):
            d.safe_state()

    def test_second_output_attempted_when_the_first_fails(self):
        """Every step is attempted: a failure on channel 1 must not leave channel 2 on."""
        d, t = self._driver(fail={"OUTP1 OFF"})
        with pytest.raises(DriverError, match="OUTP1 OFF"):
            d.safe_state()
        assert "OUTP2 OFF" in t.sent

    def test_all_failures_are_reported(self):
        d, t = self._driver()
        t.dead = True
        with pytest.raises(DriverError) as exc:
            d.safe_state()
        assert "OUTP1 OFF" in str(exc.value) and "OUTP2 OFF" in str(exc.value)
        assert t.attempted[-2:] == ["OUTP1 OFF", "OUTP2 OFF"]


# ---------------------------------------------------------------------------
# Server: the failure is no longer hidden
# ---------------------------------------------------------------------------

async def _ready(name, driver, **transport_kw):
    t = Transport(**transport_kw)
    get_registry().add(name, driver, config={"transport": t})
    assert await handle_lock([name], CTX) == b"+OK\r\n"
    assert await handle_instrument_init([name], CTX) == b"+OK\r\n"
    return get_registry().get(name), t


class TestServerSeesTheFailure:

    @pytest.mark.asyncio
    async def test_unreachable_source_is_a_fault(self):
        """A generator that cannot be switched off is not safe: FAULT, lock kept."""
        inst, t = await _ready("awg", "agilent33500")
        t.dead = True                                   # cable unplugged
        r = await handle_unlock(["awg"], CTX)
        assert r.startswith(b"-FAULT awg safe_state failed")
        assert inst.state == InstrumentState.FAULT       # not IDLE: it was not made safe
        assert inst.lock_owner == 1

    @pytest.mark.asyncio
    async def test_reachable_source_released(self):
        inst, t = await _ready("awg", "agilent33500")
        assert await handle_unlock(["awg"], CTX) == b"+OK\r\n"
        assert inst.state == InstrumentState.IDLE
        assert t.sent[-2:] == ["OUTP1 OFF", "OUTP2 OFF"]

    @pytest.mark.asyncio
    async def test_unreachable_analysis_instrument_is_released_anyway(self):
        """An oscilloscope that does not answer is not a risk for the bench: no fault."""
        inst, t = await _ready("scope", "generic_scpi")
        t.dead = True
        assert await handle_unlock(["scope"], CTX) == b"+OK\r\n"
        assert inst.state == InstrumentState.IDLE and inst.lock_owner is None

    @pytest.mark.asyncio
    async def test_iinfo_tells_which_kind(self):
        from testcore.commands import handle_instrument_info
        await _ready("awg", "agilent33500")
        await _ready("scope", "generic_scpi")
        assert b"safe_state:critical" in await handle_instrument_info(["awg"], CTX)
        assert b"safe_state:best_effort" in await handle_instrument_info(["scope"], CTX)


class TestGuardTripReportsSafeState:

    def _subscriber(self):
        handler = MagicMock()
        handler._write = AsyncMock()
        get_event_bus().subscribe(handler, "instrument")
        return handler

    def _guard_event(self, handler):
        for call in handler._write.call_args_list:
            data = call[0][0].decode()
            if "GUARD_FAULT" in data:
                return json.loads(data[data.index("{"):data.rindex("}") + 1])
        return None

    async def _trip(self, break_safe_state):
        from testcore.commands import handle_instrument_add
        await handle_instrument_add(["sim", "dryrun"], CTX)
        await handle_lock(["sim"], CTX)
        await handle_instrument_init(["sim"], CTX)
        inst = get_registry().get("sim")
        # A guard without actions switches off the sources: make this one
        inst.driver.SAFE_STATE_CRITICAL = True
        inst.driver._state["VOUT"] = "15.0"
        if break_safe_state:
            def boom():
                raise DriverError("OUTP OFF: connection lost")
            inst.driver.safe_state = boom
        handler = self._subscriber()
        await handle_watch(["sim", "VOUT", "100", "MAX=10.0", "DO", "BSAFE"], CTX)
        import asyncio
        await asyncio.sleep(0.35)
        return inst, self._guard_event(handler)

    @pytest.mark.asyncio
    async def test_event_says_safe_state_ok(self):
        inst, ev = await self._trip(break_safe_state=False)
        # Switched off and still usable: a trip is not a fault of the instrument
        assert inst.state == InstrumentState.READY
        assert inst.driver._state["CH1"] == "0.0"
        assert ev is not None and ev["safe_state"] == "ok"
        assert ev["cause"] == "15.0 > MAX 10"

    @pytest.mark.asyncio
    async def test_event_says_safe_state_failed(self):
        """The guard tripped but could not shut the instrument down: this must be visible."""
        inst, ev = await self._trip(break_safe_state=True)
        assert inst.state == InstrumentState.FAULT
        assert ev is not None and "safe_state failed" in ev["safe_state"]
        assert "connection lost" in ev["safe_state"]


class TestSilentInstrumentEndToEnd:
    """Real sockets: an instrument that stops answering at release time."""

    @pytest.mark.asyncio
    async def test_silent_source_is_reported_in_about_two_seconds(self):
        import time
        from tests.test_transport import FakeInstrument
        fake = FakeInstrument(answers=1)                 # answers *IDN? at connect, then silent
        try:
            get_registry().add("awg", "agilent33500", f"127.0.0.1:{fake.port}")
            inst = get_registry().get("awg")
            transport = inst.connect_config["transport"]
            await handle_lock(["awg"], CTX)
            inst.state = InstrumentState.READY           # skip IINIT: it would need answers
            assert transport.get_timeout() == 5.0

            t0 = time.monotonic()
            r = await handle_unlock(["awg"], CTX)
            elapsed = time.monotonic() - t0

            assert r.startswith(b"-FAULT awg safe_state failed")
            assert b"no confirmation" in r
            assert 1.5 < elapsed < 3.5, elapsed          # 2 s, not 5 s and not forever
            assert inst.state == InstrumentState.FAULT and inst.lock_owner == 1
            assert "OUTP1 OFF" in fake.received          # the command was sent
            assert transport.get_timeout() == 5.0        # restored
        finally:
            fake.close()

    @pytest.mark.asyncio
    async def test_silent_analysis_instrument_is_released_at_once(self):
        import time
        from tests.test_transport import FakeInstrument
        fake = FakeInstrument(answers=0)                 # accepts commands, never answers
        try:
            get_registry().add("scope", "generic_scpi", f"127.0.0.1:{fake.port}")
            inst = get_registry().get("scope")
            await handle_lock(["scope"], CTX)
            inst.state = InstrumentState.READY

            t0 = time.monotonic()
            r = await handle_unlock(["scope"], CTX)
            elapsed = time.monotonic() - t0

            assert r == b"+OK\r\n"
            assert elapsed < 0.5, elapsed                # no waiting for a reset to complete
            assert inst.state == InstrumentState.IDLE
            time.sleep(0.2)
            assert "*RST" in fake.received
            assert "*OPC?" not in fake.received
        finally:
            fake.close()
