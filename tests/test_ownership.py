# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""Lock ownership on lifecycle commands, and recovery after a failed safe_state().

Only the lock holder may IINIT, IALIGN, IRESET and IUNWATCH an instrument, and IREMOVE is refused
while another session holds the lock. A failed safe_state() must never leave an instrument that
nobody can take back.
"""

import pytest

from testcore.commands import (
    handle_instrument_add, handle_instrument_remove, handle_instrument_init,
    handle_instrument_reset, handle_align, handle_lock, handle_unlock,
    handle_watch, handle_unwatch, handle_read,
)
from testcore.instruments import get_registry, InstrumentState
from testcore.store import get_store
from testcore.watch import get_watch_manager

DRYRUN = "dryrun"
OWNER = {"session_id": 1}
OTHER = {"session_id": 2}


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


async def _locked(name="sim"):
    """IADD + ILOCK by the owner → LOCKED."""
    await handle_instrument_add([name, DRYRUN], OWNER)
    assert await handle_lock([name], OWNER) == b"+OK\r\n"
    return get_registry().get(name)


async def _ready(name="sim"):
    """IADD + ILOCK + IINIT by the owner → READY."""
    inst = await _locked(name)
    assert await handle_instrument_init([name], OWNER) == b"+OK\r\n"
    return inst


def _break_safe_state(inst):
    def boom():
        raise RuntimeError("output stage stuck")
    inst.driver.safe_state = boom


def _repair_safe_state(inst):
    inst.driver.safe_state = lambda: None


# ---------------------------------------------------------------------------
# IINIT
# ---------------------------------------------------------------------------

class TestInitOwnership:

    @pytest.mark.asyncio
    async def test_init_by_other_session_refused(self):
        inst = await _locked()
        r = await handle_instrument_init(["sim"], OTHER)
        assert r.startswith(b"-LOCKED sim owned by session 1")
        assert inst.state == InstrumentState.LOCKED          # untouched

    @pytest.mark.asyncio
    async def test_reinit_ready_by_other_session_refused(self):
        inst = await _ready()
        inst.driver.write("VOUT", "5.0")
        r = await handle_instrument_init(["sim"], OTHER)
        assert r.startswith(b"-LOCKED")
        assert inst.driver.read("VOUT") == "5.0"             # not re-initialized

    @pytest.mark.asyncio
    async def test_init_unlocked_instrument_is_idle_error(self):
        await handle_instrument_add(["sim", DRYRUN], OWNER)
        r = await handle_instrument_init(["sim"], OWNER)
        assert r.startswith(b"-IDLE")

    @pytest.mark.asyncio
    async def test_init_by_owner_ok(self):
        inst = await _locked()
        assert await handle_instrument_init(["sim"], OWNER) == b"+OK\r\n"
        assert inst.state == InstrumentState.READY


# ---------------------------------------------------------------------------
# IALIGN
# ---------------------------------------------------------------------------

class TestAlignOwnership:

    @pytest.mark.asyncio
    async def test_align_by_other_session_refused(self):
        inst = await _locked()
        r = await handle_align(["sim"], OTHER)
        assert r.startswith(b"-LOCKED sim owned by session 1")
        assert inst.state == InstrumentState.LOCKED

    @pytest.mark.asyncio
    async def test_align_by_owner_ok(self):
        inst = await _locked()
        assert await handle_align(["sim"], OWNER) == b"+OK\r\n"
        assert inst.state == InstrumentState.READY

    @pytest.mark.asyncio
    async def test_align_several_checks_all_before_acting(self):
        """If one of the instruments is not owned, none is aligned."""
        a = await _locked("a")
        await handle_instrument_add(["b", DRYRUN], OWNER)
        await handle_lock(["b"], OTHER)
        r = await handle_align(["a", "b"], OWNER)
        assert r.startswith(b"-LOCKED b owned by session 2")
        assert a.state == InstrumentState.LOCKED

    @pytest.mark.asyncio
    async def test_handover_unlock_lock_align(self):
        """The designed handover still works: A unlocks, B locks, B aligns."""
        inst = await _ready()
        assert await handle_unlock(["sim"], OWNER) == b"+OK\r\n"
        assert await handle_lock(["sim"], OTHER) == b"+OK\r\n"
        assert await handle_align(["sim"], OTHER) == b"+OK\r\n"
        assert inst.state == InstrumentState.READY
        assert inst.lock_owner == 2


# ---------------------------------------------------------------------------
# IRESET
# ---------------------------------------------------------------------------

class TestResetOwnership:

    @pytest.mark.asyncio
    async def test_reset_by_other_session_refused(self):
        inst = await _ready()
        inst.state = InstrumentState.FAULT
        r = await handle_instrument_reset(["sim"], OTHER)
        assert r.startswith(b"-LOCKED sim owned by session 1")
        assert inst.state == InstrumentState.FAULT

    @pytest.mark.asyncio
    async def test_reset_by_owner_keeps_the_lock(self):
        inst = await _ready()
        inst.state = InstrumentState.FAULT
        assert await handle_instrument_reset(["sim"], OWNER) == b"+OK\r\n"
        assert inst.state == InstrumentState.LOCKED
        assert inst.lock_owner == 1

    @pytest.mark.asyncio
    async def test_reset_without_owner_asks_for_lock(self):
        """A faulted instrument nobody owns must be locked first."""
        await handle_instrument_add(["sim", DRYRUN], OWNER)
        inst = get_registry().get("sim")
        inst.state = InstrumentState.UNRESPONSIVE            # e.g. health ping while IDLE
        r = await handle_instrument_reset(["sim"], OWNER)
        assert r.startswith(b"-IDLE sim not locked")


# ---------------------------------------------------------------------------
# IUNWATCH
# ---------------------------------------------------------------------------

class TestUnwatchOwnership:

    @pytest.mark.asyncio
    async def test_unwatch_resource_by_other_session_refused(self):
        await _ready()
        await handle_watch(["sim", "VOUT", "500", "MAX=10", "DO", "NONE"], OWNER)
        r = await handle_unwatch(["sim", "VOUT"], OTHER)
        assert r.startswith(b"-LOCKED sim owned by session 1")
        assert get_watch_manager().has_watch("sim", "VOUT")

    @pytest.mark.asyncio
    async def test_unwatch_instrument_all_by_other_session_refused(self):
        await _ready()
        await handle_watch(["sim", "VOUT", "500"], OWNER)
        get_store().write_meas("sim", "FREQ", "1.0", "OK")
        r = await handle_unwatch(["sim", "ALL"], OTHER)
        assert r.startswith(b"-LOCKED")
        assert get_watch_manager().has_watch("sim", "VOUT")
        assert get_store().get_meas("sim", "FREQ").status == "OK"   # not invalidated

    @pytest.mark.asyncio
    async def test_unwatch_by_owner_ok(self):
        await _ready()
        await handle_watch(["sim", "VOUT", "500"], OWNER)
        assert await handle_unwatch(["sim", "VOUT"], OWNER) == b"+OK\r\n"
        assert not get_watch_manager().has_watch("sim", "VOUT")

    @pytest.mark.asyncio
    async def test_unwatch_all_touches_only_own_instruments(self):
        await _ready("mine")
        await handle_instrument_add(["theirs", DRYRUN], OTHER)
        await handle_lock(["theirs"], OTHER)
        await handle_instrument_init(["theirs"], OTHER)
        await handle_watch(["mine", "VOUT", "500"], OWNER)
        await handle_watch(["theirs", "VOUT", "500"], OTHER)
        assert await handle_unwatch(["ALL"], OWNER) == b"+OK\r\n"
        assert not get_watch_manager().has_watch("mine", "VOUT")
        assert get_watch_manager().has_watch("theirs", "VOUT")


# ---------------------------------------------------------------------------
# IREMOVE
# ---------------------------------------------------------------------------

class TestRemoveOwnership:

    @pytest.mark.asyncio
    async def test_remove_locked_by_other_session_refused(self):
        await _ready()
        r = await handle_instrument_remove(["sim"], OTHER)
        assert r.startswith(b"-LOCKED sim owned by session 1")
        assert "sim" in get_registry().list_instruments()

    @pytest.mark.asyncio
    async def test_remove_by_owner_ok(self):
        await _ready()
        assert await handle_instrument_remove(["sim"], OWNER) == b"+OK\r\n"
        assert "sim" not in get_registry().list_instruments()

    @pytest.mark.asyncio
    async def test_remove_unlocked_by_anyone_ok(self):
        await handle_instrument_add(["sim", DRYRUN], OWNER)
        assert await handle_instrument_remove(["sim"], OTHER) == b"+OK\r\n"
        assert "sim" not in get_registry().list_instruments()


# ---------------------------------------------------------------------------
# Failed safe_state(): the owner keeps the lock and can retry
# ---------------------------------------------------------------------------

class TestUnlockSafeStateFailure:

    @pytest.mark.asyncio
    async def test_failed_unlock_keeps_owner_in_fault(self):
        inst = await _ready()
        _break_safe_state(inst)
        r = await handle_unlock(["sim"], OWNER)
        assert r.startswith(b"-FAULT sim safe_state failed")
        assert inst.state == InstrumentState.FAULT
        assert inst.lock_owner == 1                          # still the owner's

    @pytest.mark.asyncio
    async def test_owner_recovers_and_retries(self):
        inst = await _ready()
        _break_safe_state(inst)
        await handle_unlock(["sim"], OWNER)
        _repair_safe_state(inst)
        assert await handle_instrument_reset(["sim"], OWNER) == b"+OK\r\n"
        assert inst.state == InstrumentState.LOCKED and inst.lock_owner == 1
        assert await handle_unlock(["sim"], OWNER) == b"+OK\r\n"
        assert inst.state == InstrumentState.IDLE and inst.lock_owner is None

    @pytest.mark.asyncio
    async def test_failed_unlock_keeps_watches_and_meas(self):
        """The lock was not released: guards stay registered, MEAS are not invalidated."""
        inst = await _ready()
        await handle_watch(["sim", "VOUT", "500"], OWNER)
        get_store().write_meas("sim", "VOUT", "3.3", "OK")
        _break_safe_state(inst)
        await handle_unlock(["sim"], OWNER)
        assert get_watch_manager().has_watch("sim", "VOUT")
        assert get_store().get_meas("sim", "VOUT").status == "OK"

    @pytest.mark.asyncio
    async def test_unlock_all_reports_failures_and_releases_the_rest(self):
        good = await _ready("good")
        bad = await _ready("bad")
        _break_safe_state(bad)
        r = await handle_unlock(["ALL"], OWNER)
        assert r.startswith(b"-FAULT") and b"bad" in r
        assert good.state == InstrumentState.IDLE and good.lock_owner is None
        assert bad.state == InstrumentState.FAULT and bad.lock_owner == 1

    @pytest.mark.asyncio
    async def test_other_session_cannot_take_it_meanwhile(self):
        inst = await _ready()
        _break_safe_state(inst)
        await handle_unlock(["sim"], OWNER)
        r = await handle_lock(["sim"], OTHER)
        assert r.startswith(b"-LOCKED sim owned by session 1")


# ---------------------------------------------------------------------------
# IUNLOCK a b c: every instrument gets its safe_state, whatever happens to the others
# ---------------------------------------------------------------------------

class TestUnlockSeveral:

    @pytest.mark.asyncio
    async def test_failure_on_one_does_not_skip_the_others(self):
        a = await _ready("a")
        b = await _ready("b")
        c = await _ready("c")
        _break_safe_state(a)
        r = await handle_unlock(["a", "b", "c"], OWNER)
        assert r.startswith(b"-FAULT a safe_state failed")
        assert a.state == InstrumentState.FAULT and a.lock_owner == 1
        assert b.state == InstrumentState.IDLE and b.lock_owner is None     # made safe
        assert c.state == InstrumentState.IDLE and c.lock_owner is None     # made safe

    @pytest.mark.asyncio
    async def test_several_failures_are_all_reported(self):
        a = await _ready("a")
        b = await _ready("b")
        c = await _ready("c")
        _break_safe_state(a)
        _break_safe_state(c)
        r = await handle_unlock(["a", "b", "c"], OWNER)
        assert r.startswith(b"-FAULT a c safe_state failed")
        assert b.state == InstrumentState.IDLE
        assert a.lock_owner == 1 and c.lock_owner == 1

    @pytest.mark.asyncio
    async def test_ownership_checked_before_touching_any(self):
        a = await _ready("a")
        await handle_instrument_add(["b", DRYRUN], OWNER)
        await handle_lock(["b"], OTHER)
        r = await handle_unlock(["a", "b"], OWNER)
        assert r.startswith(b"-LOCKED b owned by session 2")
        assert a.state == InstrumentState.READY and a.lock_owner == 1       # untouched

    @pytest.mark.asyncio
    async def test_unlocked_instrument_in_the_list_refuses_all(self):
        a = await _ready("a")
        await handle_instrument_add(["b", DRYRUN], OWNER)
        r = await handle_unlock(["a", "b"], OWNER)
        assert r.startswith(b"-IDLE b not locked")
        assert a.state == InstrumentState.READY and a.lock_owner == 1

    @pytest.mark.asyncio
    async def test_unknown_instrument_in_the_list_refuses_all(self):
        a = await _ready("a")
        r = await handle_unlock(["a", "nope"], OWNER)
        assert r.startswith(b"-DRIVER")
        assert a.state == InstrumentState.READY and a.lock_owner == 1

    @pytest.mark.asyncio
    async def test_same_name_twice(self):
        a = await _ready("a")
        assert await handle_unlock(["a", "a"], OWNER) == b"+OK\r\n"
        assert a.state == InstrumentState.IDLE


# ---------------------------------------------------------------------------
# A faulted instrument without owner can always be taken back
# ---------------------------------------------------------------------------

class TestOwnerlessFaultRecovery:

    @pytest.mark.asyncio
    async def test_lock_faulted_ownerless_instrument(self):
        """After a disconnect with a failed safe_state (or a health failure while IDLE)."""
        await handle_instrument_add(["sim", DRYRUN], OWNER)
        inst = get_registry().get("sim")
        inst.state = InstrumentState.FAULT
        assert await handle_lock(["sim"], OTHER) == b"+OK\r\n"
        assert inst.lock_owner == 2
        assert inst.state == InstrumentState.FAULT           # the lock does not hide the fault

    @pytest.mark.asyncio
    async def test_full_recovery_lock_reset_init(self):
        await handle_instrument_add(["sim", DRYRUN], OWNER)
        inst = get_registry().get("sim")
        inst.state = InstrumentState.UNRESPONSIVE
        assert await handle_lock(["sim"], OTHER) == b"+OK\r\n"
        assert await handle_instrument_reset(["sim"], OTHER) == b"+OK\r\n"
        assert await handle_instrument_init(["sim"], OTHER) == b"+OK\r\n"
        assert inst.state == InstrumentState.READY
        assert (await handle_read(["sim", "VOUT"], OTHER)).startswith(b"$")

    @pytest.mark.asyncio
    async def test_disconnect_with_failed_safe_state_is_recoverable(self):
        """Registry level: the session is gone, so the lock is released; state FAULT."""
        inst = await _ready()
        _break_safe_state(inst)
        registry = get_registry()
        with pytest.raises(Exception):
            registry.unlock("sim", 1, keep_owner_on_failure=False)
        assert inst.state == InstrumentState.FAULT
        assert inst.lock_owner is None
        _repair_safe_state(inst)
        assert await handle_lock(["sim"], OTHER) == b"+OK\r\n"
        assert await handle_instrument_reset(["sim"], OTHER) == b"+OK\r\n"
        assert inst.state == InstrumentState.LOCKED and inst.lock_owner == 2
