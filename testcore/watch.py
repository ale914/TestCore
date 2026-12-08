# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""Watch guard system — server-side surveillance of instrument resources.

IWATCH registers a background task that periodically reads a resource. With
MIN/MAX thresholds the watch is a guard: when the value goes out of range,
or the value can no longer be read, the server runs the actions declared with
the guard and latches the owner session.

This is the only activity that runs in parallel to the commands of the
controller, and the reason is safety: the reflex (read, compare, switch off)
is here; what to do next is the controller's business.

A threshold always says what it does: IWATCH refuses MIN/MAX without DO.
DO NONE is the explicit "tell and nothing else": the event GUARD_SIGNAL is
sent once per excursion, nothing is switched off and nobody is latched.

What happens on a trip (any other DO), in this order:
  1. the owner session is latched: its instrument commands are refused with
     the cause until it sends BCLEAR;
  2. the actions run, in the order they were written. If one fails, every
     source of the owner is switched off;
  3. the events are sent.
The guard that tripped stays disarmed until BCLEAR; the others stay armed.

Whoever observes must not be able to stop the surveillance: thresholds and
actions come before the events, events are sent from a separate task, and an
unexpected exception counts as a failed read instead of killing the task.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from .instruments import InstrumentState

logger = logging.getLogger(__name__)


@dataclass
class Trip:
    """A guard that fired. Kept until the owner session confirms (BCLEAR)."""
    instrument: str
    resource: str
    cause: str
    ts: float
    outcome: str = "ok"          # "ok", or what went wrong with the actions
    latched: bool = True         # False for a signal-only guard (DO NONE)

    def describe(self) -> str:
        at = time.strftime("%H:%M:%S", time.localtime(self.ts))
        text = f"{self.instrument} {self.resource}: {self.cause} at {at}"
        if self.outcome != "ok":
            text += f"; actions failed: {self.outcome}"
        return text


@dataclass
class WatchEntry:
    """A single periodic read, with its optional guard."""
    instrument: str
    resource: str
    interval_ms: int
    min_val: float | None
    max_val: float | None
    task: asyncio.Task | None = None
    actions: list[list[str]] = field(default_factory=list)
    owner: int | None = None     # session that declared it
    signal_only: bool = False    # DO NONE: send the event, nothing else
    # Disarmed: until the owner confirms (BCLEAR) or, for a signal-only
    # guard, until the value is back in range
    tripped: bool = False

    @property
    def guarded(self) -> bool:
        return self.min_val is not None or self.max_val is not None


class WatchManager:
    """Singleton managing per-resource watch tasks and the trip latch."""

    def __init__(self):
        # {instrument_name: {resource_name: WatchEntry}}
        self._watches: dict[str, dict[str, WatchEntry]] = {}
        # {session_id: [Trip, ...]} — not empty means the session is latched
        self._trips: dict[int, list[Trip]] = {}
        # Event tasks in flight (a reference keeps them from being collected)
        self._sending: set[asyncio.Task] = set()

    def start(self, inst, resource: str, interval_ms: int,
              min_val: float | None, max_val: float | None,
              actions: list[list[str]] | None = None,
              owner: int | None = None,
              signal_only: bool = False) -> None:
        """Start (or replace) a watch for instrument:resource."""
        # Cancel existing watch on same resource
        self.stop(inst.name, resource)

        entry = WatchEntry(
            instrument=inst.name,
            resource=resource,
            interval_ms=interval_ms,
            min_val=min_val,
            max_val=max_val,
            actions=list(actions or []),
            owner=owner,
            signal_only=signal_only,
        )
        entry.task = asyncio.create_task(
            self._watch_loop(inst, entry),
            name=f"watch:{inst.name}:{resource}")
        self._watches.setdefault(inst.name, {})[resource] = entry

    def stop(self, instrument: str, resource: str) -> bool:
        """Stop a single watch. Returns True if it existed."""
        entry = self._watches.get(instrument, {}).pop(resource, None)
        if entry:
            entry.task.cancel()
            if not self._watches.get(instrument):
                self._watches.pop(instrument, None)
            return True
        return False

    def stop_instrument(self, instrument: str) -> None:
        """Stop all watches on an instrument (called before IUNLOCK/IREMOVE)."""
        entries = self._watches.pop(instrument, {})
        for entry in entries.values():
            entry.task.cancel()

    def stop_all(self) -> None:
        """Cancel all watch tasks and drop every latch (server shutdown)."""
        for entries in self._watches.values():
            for entry in entries.values():
                entry.task.cancel()
        self._watches.clear()
        self._trips.clear()

    def has_watch(self, instrument: str, resource: str) -> bool:
        return resource in self._watches.get(instrument, {})

    def list_watches(self, instrument: str | None = None) -> list[str]:
        """Return 'inst:res:interval_ms[:MIN=val][:MAX=val][:DO=n|NONE][:TRIPPED]'."""
        result = []
        for inst_name, entries in self._watches.items():
            if instrument and inst_name != instrument:
                continue
            for res, entry in entries.items():
                parts = [inst_name, res, str(entry.interval_ms)]
                if entry.min_val is not None:
                    parts.append(f"MIN={entry.min_val}")
                if entry.max_val is not None:
                    parts.append(f"MAX={entry.max_val}")
                if entry.signal_only:
                    parts.append("DO=NONE")
                elif entry.actions:
                    parts.append(f"DO={len(entry.actions)}")
                if entry.tripped and not entry.signal_only:
                    parts.append("TRIPPED")
                result.append(":".join(parts))
        return result

    # -- Trip latch ----------------------------------------------------

    def trip_for(self, session_id: int | None) -> Trip | None:
        """The first unconfirmed trip of a session, or None."""
        trips = self._trips.get(session_id)
        return trips[0] if trips else None

    def clear(self, session_id: int | None) -> int:
        """Confirm the trips of a session (BCLEAR): commands reopen and its
        guards are armed again. Returns how many trips were confirmed."""
        count = len(self._trips.pop(session_id, []))
        for entries in self._watches.values():
            for entry in entries.values():
                if entry.owner == session_id and not entry.signal_only:
                    entry.tripped = False
        return count

    def forget_session(self, session_id: int | None) -> None:
        """The session is gone: nobody is left to confirm its trips."""
        self._trips.pop(session_id, None)

    # ------------------------------------------------------------------

    async def _watch_loop(self, inst, entry: WatchEntry) -> None:
        """Per-resource loop: read, check, act, then tell."""
        try:
            while True:
                await asyncio.sleep(entry.interval_ms / 1000)
                try:
                    await self._cycle(inst, entry)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Nothing may kill the surveillance in silence
                    logger.exception(
                        f"Watch {inst.name}:{entry.resource}: cycle failed")
        except asyncio.CancelledError:
            pass

    async def _cycle(self, inst, entry: WatchEntry) -> None:
        from .instruments import get_registry, DriverError
        from .store import get_store

        registry = get_registry()
        store = get_store()
        resource = entry.resource
        value = None
        cause = None            # why the guard must fire, if it must

        if inst.state != InstrumentState.READY:
            # A watch without guard just waits for the instrument to come
            # back. A guard that cannot read is blind: same as over the limit
            if not entry.guarded or entry.tripped:
                return
            cause = f"read failed: instrument is {inst.state.value}"
        else:
            try:
                value = await registry._call_driver(
                    inst, inst.driver.read, resource)
                inst.total_calls += 1
            except asyncio.CancelledError:
                raise
            except DriverError as e:
                # A timeout has already set inst → UNRESPONSIVE in _call_driver
                cause = f"read failed: {e}"
            except Exception as e:
                logger.error(
                    f"Watch {inst.name}:{resource}: unexpected driver error: {e}")
                cause = f"read failed: {e}"

        if value is None:
            status = "ERROR"
        else:
            status = "OK"
            if entry.guarded:
                cause = self._violation(entry, value)
                if cause is not None:
                    status = "GUARD_FAULT"

        store.write_meas(inst.name, resource, value, status)

        trip = None
        if cause is not None and entry.guarded:
            if not entry.tripped:
                trip = await self._guard_trip(inst, entry, value, cause)
        elif entry.signal_only:
            # Back in range: the next excursion is signalled again
            entry.tripped = False

        # Events last, and from another task: a client that does not read
        # must not delay the next reading
        self._send_later(self._publish(inst.name, entry, value, status, trip))

    @staticmethod
    def _violation(entry: WatchEntry, value: str) -> str | None:
        """Return the cause if the value is out of range, else None."""
        try:
            fval = float(value)
        except (TypeError, ValueError):
            return f"value is not a number: {value!r}"
        if entry.max_val is not None and fval > entry.max_val:
            return f"{value} > MAX {entry.max_val:g}"
        if entry.min_val is not None and fval < entry.min_val:
            return f"{value} < MIN {entry.min_val:g}"
        return None

    async def _guard_trip(self, inst, entry: WatchEntry,
                          value: str | None, cause: str) -> Trip:
        """The reflex: latch the owner, run the actions, switch off on failure."""
        from .commands import dispatcher

        trip = Trip(inst.name, entry.resource, cause, time.time())
        entry.tripped = True
        if entry.signal_only:
            trip.latched = False
            logger.warning(f"Guard signal: {trip.describe()}")
            return trip

        # Latch first: from now on the controller cannot go on unaware
        self._trips.setdefault(entry.owner, []).append(trip)

        logger.error(f"Guard trip: {trip.describe()}")

        author = f"guard:{inst.name}:{entry.resource}"
        for action in entry.actions:
            response = await dispatcher.run_action(action, entry.owner, author)
            if response[:1] == b"-":
                # A protection run halfway is not a state anybody chose:
                # stop here and switch off every source instead
                trip.outcome = (f"{' '.join(action)}: "
                                f"{response[1:].decode().strip()}")
                if action[0] != "BSAFE":
                    trip.outcome += "; " + await self._switch_off_sources(entry.owner)
                logger.error(f"Guard {author}: {trip.outcome}")
                break
        return trip

    @staticmethod
    async def _switch_off_sources(session_id: int | None) -> str:
        """Fallback of a failed action. Returns what happened, for the record."""
        from .instruments import get_registry
        registry = get_registry()
        if not registry.sources_of(session_id):
            return "no source instrument to switch off"
        failed = await registry.safe_sources(session_id)
        if failed:
            return "; ".join(error for _, error in failed)
        return "every source switched off instead"

    async def _publish(self, instrument: str, entry: WatchEntry,
                       value: str | None, status: str,
                       trip: Trip | None) -> None:
        from .events import publish_meas_event, publish_instrument_event

        await publish_meas_event(
            instrument, entry.resource, value, time.time(), status)
        if trip is not None:
            await publish_instrument_event(
                "GUARD_FAULT" if trip.latched else "GUARD_SIGNAL", instrument,
                resource=entry.resource,
                value=str(value) if value is not None else None,
                min=str(entry.min_val) if entry.min_val is not None else None,
                max=str(entry.max_val) if entry.max_val is not None else None,
                cause=trip.cause,
                actions=[" ".join(a) for a in entry.actions],
                safe_state=trip.outcome,
                session=entry.owner,
            )

    def _send_later(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._sending.add(task)
        task.add_done_callback(self._sending.discard)


# Global singleton
_watch_manager: WatchManager | None = None


def get_watch_manager() -> WatchManager:
    global _watch_manager
    if _watch_manager is None:
        _watch_manager = WatchManager()
    return _watch_manager
