# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""Tests for the guard reflex: threshold -> actions, trip latch, ISAFE/BSAFE/BCLEAR.

The reflex lives in the server and runs in parallel to the commands of the
controller. The controller learns of a trip from the event and, at the latest,
from the refusal of its next instrument command.
"""

import asyncio
import time

import pytest
from unittest.mock import MagicMock, AsyncMock

from testcore.base_driver import DriverError
from testcore.commands import dispatcher
from testcore.events import get_event_bus
from testcore.instruments import get_registry, InstrumentState
from testcore.journal import get_journal
from testcore.store import get_store
from testcore.watch import get_watch_manager

DRYRUN = "dryrun"
S1 = {"session_id": 1}
S2 = {"session_id": 2}

# One watch period is 100 ms (the minimum): three periods are enough for a trip
SETTLE = 0.35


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
    wm._trips.clear()

    bus = get_event_bus()
    bus._subscriptions.clear()

    get_journal().clear()
    dispatcher._dispatch_lock = None
    yield
    wm.stop_all()


async def cmd(*words, ctx=S1) -> bytes:
    """Send a command through the dispatcher, as a client would."""
    return await dispatcher.dispatch(list(words), dict(ctx))


async def ready(name, ctx=S1, source=False):
    """IADD + ILOCK + IINIT. source=True marks the instrument as a source."""
    assert (await cmd("IADD", name, DRYRUN, ctx=ctx)) == b"+OK\r\n"
    assert (await cmd("ILOCK", name, ctx=ctx)) == b"+OK\r\n"
    assert (await cmd("IINIT", name, ctx=ctx)) == b"+OK\r\n"
    inst = get_registry().get(name)
    if source:
        inst.driver.SAFE_STATE_CRITICAL = True
    return inst


def switched_off(inst) -> bool:
    """The dry-run safe state sets every resource to 0.0."""
    return all(v == "0.0" for v in inst.driver._state.values())


def journal_lines() -> list[str]:
    return [e.to_str() for e in get_journal().all()]


# ---------------------------------------------------------------------------
# IWATCH ... DO: validation
# ---------------------------------------------------------------------------

class TestActionValidation:

    @pytest.mark.asyncio
    async def test_do_needs_a_threshold(self):
        await ready("pm")
        await ready("sg")
        r = await cmd("IWATCH", "pm", "VOUT", "100", "DO", "ISAFE sg")
        assert r.startswith(b"-") and b"MIN" in r

    @pytest.mark.asyncio
    async def test_threshold_needs_do(self):
        """No implicit behaviour: whoever sets a threshold says what it does."""
        await ready("pm")
        r = await cmd("IWATCH", "pm", "VOUT", "100", "MAX=10")
        assert r.startswith(b"-") and b"DO" in r
        assert not get_watch_manager().has_watch("pm", "VOUT")

    @pytest.mark.asyncio
    async def test_periodic_read_needs_nothing(self):
        await ready("pm")
        assert (await cmd("IWATCH", "pm", "VOUT", "100")) == b"+OK\r\n"

    @pytest.mark.asyncio
    async def test_do_none_is_accepted_and_listed(self):
        await ready("pm")
        assert (await cmd("IWATCH", "pm", "VOUT", "100", "MAX=10", "DO", "none")) == b"+OK\r\n"
        assert b"pm:VOUT:100:MAX=10.0:DO=NONE" in (await cmd("IWATCHES"))

    @pytest.mark.asyncio
    async def test_none_cannot_be_mixed_with_actions(self):
        await ready("pm")
        await ready("sg")
        r = await cmd("IWATCH", "pm", "VOUT", "100", "MAX=10", "DO", "NONE", "ISAFE sg")
        assert r.startswith(b"-") and b"NONE" in r

    @pytest.mark.asyncio
    async def test_bsafe_action_needs_a_source_on_the_bench(self):
        """A mistake must come out when the guard is declared."""
        await ready("pm")
        await ready("psu")                             # not a source driver
        r = await cmd("IWATCH", "pm", "VOUT", "100", "MAX=10", "DO", "BSAFE")
        assert r.startswith(b"-") and b"source" in r

    @pytest.mark.asyncio
    async def test_do_needs_an_action(self):
        await ready("pm")
        r = await cmd("IWATCH", "pm", "VOUT", "100", "MAX=10", "DO")
        assert r.startswith(b"-")

    @pytest.mark.asyncio
    async def test_unknown_action_command(self):
        await ready("pm")
        r = await cmd("IWATCH", "pm", "VOUT", "100", "MAX=10", "DO", "KFLUSH")
        assert r.startswith(b"-") and b"KFLUSH" in r

    @pytest.mark.asyncio
    async def test_action_on_unknown_instrument(self):
        await ready("pm")
        r = await cmd("IWATCH", "pm", "VOUT", "100", "MAX=10", "DO", "ISAFE nope")
        assert r.startswith(b"-") and b"nope" in r

    @pytest.mark.asyncio
    async def test_action_on_instrument_of_another_session(self):
        await ready("pm")
        await ready("sg", ctx=S2)
        r = await cmd("IWATCH", "pm", "VOUT", "100", "MAX=10", "DO", "ISAFE sg")
        assert r.startswith(b"-LOCKED")

    @pytest.mark.asyncio
    async def test_action_with_wrong_arguments(self):
        await ready("pm")
        await ready("sg")
        r = await cmd("IWATCH", "pm", "VOUT", "100", "MAX=10", "DO", "IWRITE sg CH1")
        assert r.startswith(b"-")

    @pytest.mark.asyncio
    async def test_valid_actions_are_accepted_and_listed(self):
        await ready("pm")
        await ready("sg")
        r = await cmd("IWATCH", "pm", "VOUT", "100", "MAX=10",
                      "DO", "ISAFE sg", "IWRITE sg CH1 -80")
        assert r == b"+OK\r\n"
        listed = await cmd("IWATCHES")
        assert b"pm:VOUT:100:MAX=10.0:DO=2" in listed


# ---------------------------------------------------------------------------
# The reflex: what the server does when a threshold trips
# ---------------------------------------------------------------------------

class TestReflex:

    @pytest.mark.asyncio
    async def test_action_switches_off_another_instrument(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sa = await ready("sa")
        sg.driver._state["CH1"] = "10.0"
        sa.driver._state["FREQ"] = "2.4e9"
        pm.driver._state["VOUT"] = "41.2"

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(SETTLE)

        assert switched_off(sg)
        # The instrument that was read and the analysis instruments are left alone
        assert pm.driver._state["VOUT"] == "41.2"
        assert pm.state == InstrumentState.READY
        assert sa.driver._state["FREQ"] == "2.4e9"

    @pytest.mark.asyncio
    async def test_any_driver_command_can_be_an_action(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "10.0"
        sg.driver._state["CH2"] = "3.0"
        pm.driver._state["VOUT"] = "41.2"

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40",
                  "DO", "IWRITE sg CH1 -80", "IRAW sg OUTP OFF")
        await asyncio.sleep(SETTLE)

        assert sg.driver._state["CH1"] == "-80"
        assert sg.driver._state["CH2"] == "3.0"      # only what was asked

    @pytest.mark.asyncio
    async def test_actions_run_in_the_written_order_and_are_journaled(self):
        pm = await ready("pm")
        await ready("sg", source=True)
        await ready("psu", source=True)
        pm.driver._state["VOUT"] = "41.2"

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40",
                  "DO", "ISAFE sg", "IWRITE psu CH1 0", "IWRITE psu CH2 0")
        await asyncio.sleep(SETTLE)

        actions = [line for line in journal_lines() if "guard:pm:VOUT" in line]
        assert len(actions) == 3
        assert "ISAFE" in actions[0]
        assert "CH1" in actions[1]
        assert "CH2" in actions[2]

    @pytest.mark.asyncio
    async def test_bsafe_action_switches_off_every_source(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        psu = await ready("psu", source=True)
        sa = await ready("sa")
        for inst in (sg, psu, sa):
            inst.driver._state["CH1"] = "5.0"
        pm.driver._state["VOUT"] = "41.2"

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "BSAFE")
        await asyncio.sleep(SETTLE)

        assert switched_off(sg) and switched_off(psu)
        assert sa.driver._state["CH1"] == "5.0"       # analysis: untouched

    @pytest.mark.asyncio
    async def test_nothing_to_switch_off_is_said(self):
        """An instrument that matters for safety has its own driver, declared
        as a source. If the action fails and there is no source to fall back
        on, the trip must not look protected."""
        pm = await ready("pm")
        psu = await ready("psu")                       # e.g. driven by generic_scpi
        psu.driver._state["CH1"] = "28.0"
        pm.driver._state["VOUT"] = "41.2"

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "IWRITE psu CH1 0")
        def broken_write(resource, value):
            raise DriverError("instrument error -222")
        psu.driver.write = broken_write
        await asyncio.sleep(SETTLE)

        trip = get_watch_manager().trip_for(1)
        assert "no source instrument to switch off" in trip.outcome
        assert psu.driver._state["CH1"] == "28.0"
        refusal = await cmd("IREAD", "psu", "CH1")
        assert b"actions failed" in refusal and b"no source instrument" in refusal

    @pytest.mark.asyncio
    async def test_failed_action_switches_off_every_source(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        psu = await ready("psu", source=True)
        sg.driver._state["CH1"] = "5.0"
        psu.driver._state["CH1"] = "28.0"
        pm.driver._state["VOUT"] = "41.2"

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40",
                  "DO", "IWRITE sg CH1 -80")
        # The action is valid when declared and fails when it runs
        def broken_write(resource, value):
            raise DriverError("instrument error -222")
        sg.driver.write = broken_write
        await asyncio.sleep(SETTLE)

        assert switched_off(sg) and switched_off(psu)

    @pytest.mark.asyncio
    async def test_trips_once_until_cleared(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        pm.driver._state["VOUT"] = "41.2"
        calls = []
        real = sg.driver.safe_state
        sg.driver.safe_state = lambda: (calls.append(1), real())[1]

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(0.55)                      # five periods out of range

        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_min_threshold(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "5.0"
        pm.driver._state["VOUT"] = "1.0"

        await cmd("IWATCH", "pm", "VOUT", "100", "MIN=3.2", "DO", "ISAFE sg")
        await asyncio.sleep(SETTLE)

        assert switched_off(sg)

    @pytest.mark.asyncio
    async def test_reflex_runs_during_a_long_command_of_the_controller(self):
        """The reason the reflex lives in the server."""
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sa = await ready("sa")
        sg.driver._state["CH1"] = "10.0"
        pm.driver._state["VOUT"] = "41.2"

        def slow_sweep(resource):
            time.sleep(0.8)
            return "1.0"
        sa.driver.read = slow_sweep

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        sweep = asyncio.create_task(cmd("IREAD", "sa", "FREQ"))
        await asyncio.sleep(0.4)

        assert not sweep.done()                        # the controller is still waiting
        assert switched_off(sg)                        # and the source is already off
        await sweep


# ---------------------------------------------------------------------------
# DO NONE: tell, and nothing else
# ---------------------------------------------------------------------------

class TestSignalOnly:

    def _listener(self):
        handler = MagicMock()
        handler.client_id = 98
        handler._write = AsyncMock()
        get_event_bus().subscribe(handler, "instrument")
        return handler

    @staticmethod
    def _signals(handler):
        import json
        found = []
        for call in handler._write.call_args_list:
            data = call[0][0].decode()
            if "GUARD_SIGNAL" in data:
                found.append(json.loads(data[data.index("{"):data.rindex("}") + 1]))
        return found

    @pytest.mark.asyncio
    async def test_signals_without_blocking_or_switching_off(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "10.0"
        pm.driver._state["VOUT"] = "41.2"
        listener = self._listener()

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "NONE")
        await asyncio.sleep(SETTLE)

        signals = self._signals(listener)
        assert len(signals) == 1                       # once, not at every reading
        assert signals[0]["instrument"] == "pm"
        assert signals[0]["cause"] == "41.2 > MAX 40"
        assert sg.driver._state["CH1"] == "10.0"       # nothing switched off
        assert get_watch_manager().trip_for(1) is None  # the bench is not blocked
        assert (await cmd("IWRITE", "sg", "CH1", "5")) == b"+OK\r\n"

    @pytest.mark.asyncio
    async def test_signals_again_at_the_next_excursion(self):
        pm = await ready("pm")
        pm.driver._state["VOUT"] = "41.2"
        listener = self._listener()

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "NONE")
        await asyncio.sleep(SETTLE)
        pm.driver._state["VOUT"] = "10.0"              # back in range
        await asyncio.sleep(0.25)
        pm.driver._state["VOUT"] = "45.0"              # out again
        await asyncio.sleep(SETTLE)

        causes = [s["cause"] for s in self._signals(listener)]
        assert causes == ["41.2 > MAX 40", "45.0 > MAX 40"]

    @pytest.mark.asyncio
    async def test_a_lost_reading_is_signalled_too(self):
        pm = await ready("pm")
        listener = self._listener()

        def no_answer(resource):
            raise DriverError("no answer")
        pm.driver.read = no_answer

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "NONE")
        await asyncio.sleep(SETTLE)

        signals = self._signals(listener)
        assert len(signals) == 1 and "read failed" in signals[0]["cause"]
        assert get_watch_manager().trip_for(1) is None


# ---------------------------------------------------------------------------
# Losing the safety measurement counts as exceeding the limit
# ---------------------------------------------------------------------------

class TestBlindGuard:

    @pytest.mark.asyncio
    async def test_failed_read_trips(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "5.0"

        def no_answer(resource):
            raise DriverError("no answer")
        pm.driver.read = no_answer

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(SETTLE)

        assert switched_off(sg)
        trip = get_watch_manager().trip_for(1)
        assert trip is not None and "read failed" in trip.cause

    @pytest.mark.asyncio
    async def test_non_numeric_value_trips(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "5.0"
        pm.driver._state["VOUT"] = "OVERLOAD"

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(SETTLE)

        assert switched_off(sg)
        assert "not a number" in get_watch_manager().trip_for(1).cause

    @pytest.mark.asyncio
    async def test_unexpected_driver_exception_trips_and_the_task_survives(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "5.0"

        def bug(resource):
            raise RuntimeError("bug in the driver")
        pm.driver.read = bug

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(SETTLE)

        assert switched_off(sg)
        entry = get_watch_manager()._watches["pm"]["VOUT"]
        assert not entry.task.done()

    @pytest.mark.asyncio
    async def test_instrument_no_longer_ready_trips(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "5.0"
        pm.driver._state["VOUT"] = "10.0"

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(0.15)
        assert not switched_off(sg)

        pm.state = InstrumentState.UNRESPONSIVE       # e.g. a command timed out
        await asyncio.sleep(SETTLE)

        assert switched_off(sg)

    @pytest.mark.asyncio
    async def test_watch_without_threshold_survives_an_unexpected_exception(self):
        pm = await ready("pm")
        good = pm.driver.read
        state = {"broken": True}

        def flaky(resource):
            if state["broken"]:
                raise RuntimeError("bug in the driver")
            return good(resource)
        pm.driver.read = flaky
        pm.driver._state["VOUT"] = "7.0"

        await cmd("IWATCH", "pm", "VOUT", "100")
        await asyncio.sleep(0.25)
        assert get_store().get_meas("pm", "VOUT").status == "ERROR"
        assert get_watch_manager().trip_for(1) is None      # no threshold, no trip

        pm.state = InstrumentState.READY               # an unexpected error may set FAULT
        state["broken"] = False
        await asyncio.sleep(0.25)

        meas = get_store().get_meas("pm", "VOUT")
        assert meas.status == "OK" and meas.value == "7.0"


# ---------------------------------------------------------------------------
# The latch: instrument commands are refused until the controller confirms
# ---------------------------------------------------------------------------

class TestLatch:

    async def _tripped(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        pm.driver._state["VOUT"] = "41.2"
        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(SETTLE)
        return pm, sg

    @pytest.mark.asyncio
    async def test_instrument_commands_are_refused_with_the_cause(self):
        await self._tripped()
        for words in (("IREAD", "sg", "CH1"), ("IWRITE", "sg", "CH1", "5"),
                      ("IRAW", "sg", "OUTP ON"), ("IMREAD", "sg:CH1"),
                      ("IWAIT", "sg")):
            r = await cmd(*words)
            assert r.startswith(b"-TRIPPED"), words
            assert b"pm" in r and b"VOUT" in r and b"41.2" in r and b"40" in r

    @pytest.mark.asyncio
    async def test_refused_commands_do_not_reach_the_instrument(self):
        _, sg = await self._tripped()
        await cmd("IWRITE", "sg", "CH1", "5")
        assert sg.driver._state["CH1"] == "0.0"

    @pytest.mark.asyncio
    async def test_other_commands_still_work(self):
        await self._tripped()
        assert (await cmd("PING")) == b"+PONG\r\n"
        assert (await cmd("KSET", "k", "v")) == b"+OK\r\n"
        assert not (await cmd("MGET", "pm", "VOUT")).startswith(b"-")
        assert not (await cmd("IWATCHES")).startswith(b"-")
        assert (await cmd("ISAFE", "sg")) == b"+OK\r\n"
        assert (await cmd("BSAFE")) == b"+OK\r\n"
        assert (await cmd("IUNLOCK", "sg")) == b"+OK\r\n"

    @pytest.mark.asyncio
    async def test_another_session_is_not_latched(self):
        await self._tripped()
        await ready("other", ctx=S2)
        assert not (await cmd("IREAD", "other", "CH1", ctx=S2)).startswith(b"-")

    @pytest.mark.asyncio
    async def test_bclear_reopens_the_commands(self):
        pm, _ = await self._tripped()
        pm.driver._state["VOUT"] = "10.0"              # back in range
        assert (await cmd("BCLEAR")) == b"+OK\r\n"
        assert (await cmd("IWRITE", "sg", "CH1", "5")) == b"+OK\r\n"
        assert get_watch_manager().trip_for(1) is None

    @pytest.mark.asyncio
    async def test_bclear_rearms_the_guard(self):
        _, sg = await self._tripped()
        await cmd("BCLEAR")                            # still out of range
        sg.driver._state["CH1"] = "5.0"
        await asyncio.sleep(SETTLE)

        assert switched_off(sg)
        assert (await cmd("IREAD", "sg", "CH1")).startswith(b"-TRIPPED")

    @pytest.mark.asyncio
    async def test_bclear_with_nothing_to_clear(self):
        await ready("pm")
        assert (await cmd("BCLEAR")) == b"+OK\r\n"

    @pytest.mark.asyncio
    async def test_other_guards_stay_armed_while_latched(self):
        """A bench safe must still fire while a sequence safe is latched."""
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        psu = await ready("psu", source=True)
        psu.driver._state["CH1"] = "28.0"
        psu.driver._state["CH2"] = "1.0"               # drain current, in range
        pm.driver._state["VOUT"] = "41.2"

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await cmd("IWATCH", "psu", "CH2", "100", "MAX=2.0", "DO", "BSAFE")
        await asyncio.sleep(SETTLE)
        assert switched_off(sg) and not switched_off(psu)

        psu.driver._state["CH2"] = "2.5"               # now the supply goes over
        await asyncio.sleep(SETTLE)

        assert switched_off(psu)
        assert len(get_watch_manager()._trips[1]) == 2

    @pytest.mark.asyncio
    async def test_tripped_guard_is_shown_by_iwatches(self):
        await self._tripped()
        assert b"TRIPPED" in (await cmd("IWATCHES"))
        await cmd("IWRITE", "pm", "VOUT", "1")         # refused, value unchanged
        await cmd("BCLEAR")
        get_registry().get("pm").driver._state["VOUT"] = "1.0"
        assert b"TRIPPED" not in (await cmd("IWATCHES"))

    @pytest.mark.asyncio
    async def test_latch_is_dropped_with_the_session(self):
        await self._tripped()
        get_watch_manager().forget_session(1)
        assert get_watch_manager().trip_for(1) is None

    @pytest.mark.asyncio
    async def test_meas_keeps_the_value_that_tripped(self):
        await self._tripped()
        meas = get_store().get_meas("pm", "VOUT")
        assert meas.value == "41.2" and meas.status == "GUARD_FAULT"


# ---------------------------------------------------------------------------
# ISAFE / BSAFE as commands
# ---------------------------------------------------------------------------

class TestSafeCommands:

    @pytest.mark.asyncio
    async def test_isafe_requires_the_lock(self):
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "5.0"
        assert (await cmd("ISAFE", "sg", ctx=S2)).startswith(b"-LOCKED")
        assert sg.driver._state["CH1"] == "5.0"

    @pytest.mark.asyncio
    async def test_isafe_keeps_lock_and_state(self):
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "5.0"
        assert (await cmd("ISAFE", "sg")) == b"+OK\r\n"
        assert switched_off(sg)
        assert sg.lock_owner == 1 and sg.state == InstrumentState.READY

    @pytest.mark.asyncio
    async def test_isafe_failure_is_reported(self):
        sg = await ready("sg", source=True)

        def stuck():
            raise DriverError("OUTP1 OFF: no confirmation")
        sg.driver.safe_state = stuck

        r = await cmd("ISAFE", "sg")
        assert r.startswith(b"-FAULT") and b"no confirmation" in r
        assert sg.state == InstrumentState.FAULT

    @pytest.mark.asyncio
    async def test_isafe_waits_for_the_command_in_progress_on_that_instrument(self):
        """The transport is not thread safe: one exchange at a time."""
        sg = await ready("sg", source=True)
        order = []

        def slow_read(resource):
            time.sleep(0.3)
            order.append("read done")
            return "1.0"
        real = sg.driver.safe_state
        sg.driver.read = slow_read
        sg.driver.safe_state = lambda: (order.append("safe"), real())[1]

        read = asyncio.create_task(get_registry().read("sg", "CH1"))
        await asyncio.sleep(0.05)
        await get_registry().safe("sg")
        await read

        assert order == ["read done", "safe"]

    @pytest.mark.asyncio
    async def test_bsafe_switches_off_only_the_sources_of_the_session(self):
        sg = await ready("sg", source=True)
        sa = await ready("sa")
        theirs = await ready("theirs", ctx=S2, source=True)
        for inst in (sg, sa, theirs):
            inst.driver._state["CH1"] = "5.0"

        assert (await cmd("BSAFE")) == b"+OK\r\n"

        assert switched_off(sg)
        assert sa.driver._state["CH1"] == "5.0"
        assert theirs.driver._state["CH1"] == "5.0"

    @pytest.mark.asyncio
    async def test_bsafe_with_no_source_says_so(self):
        await ready("sa")
        r = await cmd("BSAFE")
        assert r.startswith(b"-") and b"no source" in r

    @pytest.mark.asyncio
    async def test_bsafe_follows_the_order_of_the_bench(self):
        order = []
        for name in ("rf", "drain", "gate"):           # added in shutdown order
            inst = await ready(name, source=True)
            inst.driver.safe_state = lambda n=name: order.append(n)

        await cmd("BSAFE")

        assert order == ["rf", "drain", "gate"]

    @pytest.mark.asyncio
    async def test_bsafe_tries_every_source_and_reports_the_failures(self):
        sg = await ready("sg", source=True)
        psu = await ready("psu", source=True)
        psu.driver._state["CH1"] = "28.0"

        def stuck():
            raise DriverError("no confirmation")
        sg.driver.safe_state = stuck

        r = await cmd("BSAFE")

        assert r.startswith(b"-FAULT") and b"sg" in r
        assert switched_off(psu)


# ---------------------------------------------------------------------------
# Whoever observes must not be able to stop the surveillance
# ---------------------------------------------------------------------------

def subscriber(write):
    handler = MagicMock()
    handler.client_id = 99
    handler._write = write
    return handler


class TestObserversCannotBlock:

    @pytest.mark.asyncio
    async def test_actions_run_before_the_event_is_sent(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "5.0"
        pm.driver._state["VOUT"] = "41.2"
        seen = []

        async def write(data):
            if b"41.2" in data:
                seen.append(switched_off(sg))
        bus = get_event_bus()
        bus.subscribe(subscriber(write), "meas")
        bus.subscribe(subscriber(write), "instrument")

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(SETTLE)

        assert seen and all(seen)

    @pytest.mark.asyncio
    async def test_subscriber_that_stops_reading_does_not_stop_the_guard(self):
        pm = await ready("pm")
        sg = await ready("sg", source=True)
        sg.driver._state["CH1"] = "5.0"
        pm.driver._state["VOUT"] = "10.0"

        async def never_returns(data):
            await asyncio.sleep(3600)
        stuck = subscriber(never_returns)
        get_event_bus().subscribe(stuck, "meas")

        await cmd("IWATCH", "pm", "VOUT", "100", "MAX=40", "DO", "ISAFE sg")
        await asyncio.sleep(0.25)                      # the subscriber is stuck by now
        pm.driver._state["VOUT"] = "41.2"
        await asyncio.sleep(SETTLE)

        assert switched_off(sg)

    @pytest.mark.asyncio
    async def test_subscriber_that_stops_reading_is_dropped(self, monkeypatch):
        import testcore.events as events
        monkeypatch.setattr(events, "SLOW_CLIENT_TIMEOUT", 0.1)

        async def never_returns(data):
            await asyncio.sleep(3600)
        stuck = subscriber(never_returns)
        ok = subscriber(AsyncMock())
        bus = get_event_bus()
        bus.subscribe(stuck, "meas")
        bus.subscribe(stuck, "instrument")
        bus.subscribe(ok, "meas")

        delivered = await bus.publish("meas", {"type": "meas"})

        assert delivered == 1
        assert bus.subscriber_channels(stuck) == []    # from every channel
        stuck.drop.assert_called_once()
        assert bus.subscriber_count("meas") == 1


# ---------------------------------------------------------------------------
# Passive reads do not wait for a long instrument command
# ---------------------------------------------------------------------------

class TestPassiveReadsDoNotQueue:

    async def _long_command(self, duration=0.6):
        sa = await ready("sa")
        await ready("pm", ctx=S2)

        def slow_sweep(resource):
            time.sleep(duration)
            return "1.0"
        sa.driver.read = slow_sweep
        get_store().write_meas("psu", "IOUT", "1.25", "OK")
        await cmd("KSET", "run", "42")
        task = asyncio.create_task(cmd("IREAD", "sa", "FREQ"))
        await asyncio.sleep(0.05)
        return task

    @pytest.mark.asyncio
    @pytest.mark.parametrize("words", [
        ("PING",), ("MGET", "psu", "IOUT"), ("MGETALL",), ("KGET", "run"),
        ("KGETALL",), ("ILIST",), ("IWATCHES",), ("ILOCKED",), ("JOURNAL",),
    ])
    async def test_answered_while_the_sweep_is_running(self, words):
        sweep = await self._long_command()

        t0 = time.perf_counter()
        r = await cmd(*words, ctx=S2)
        elapsed = time.perf_counter() - t0

        assert not r.startswith(b"-")
        assert elapsed < 0.2
        assert not sweep.done()
        await sweep

    @pytest.mark.asyncio
    async def test_instrument_commands_still_go_one_at_a_time(self):
        sweep = await self._long_command()

        r = await cmd("IREAD", "pm", "CH1", ctx=S2)

        assert not r.startswith(b"-")
        assert sweep.done()                            # it waited its turn
        await sweep
