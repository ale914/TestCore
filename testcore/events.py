# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""Event notification system (spec §5.3).

Minimal pub/sub for server-generated events only (no client-to-client).
Clients subscribe via SUBSCRIBE command; the connection enters subscriber
mode and can only receive events + issue SUBSCRIBE/UNSUBSCRIBE/PING.

Event channels:
    watch       — Watch guard triggers
    instrument  — State changes (ADD, REMOVE, INIT, FAULT, etc.)
    bench       — Bench taken / lost (with the cause)
    session     — Client connect / disconnect
    kv          — KV store changes (KSET), supports glob key filter
                  e.g. kv:alert:* receives only keys matching alert:*
    meas        — MEAS updates, supports instrument:resource filter
                  e.g. meas:vsg:CH1:FREQ
"""
from __future__ import annotations
import asyncio

import fnmatch
import json
import logging
import time
from typing import TYPE_CHECKING

from .protocol import RESPSerializer

if TYPE_CHECKING:
    from .server import ClientHandler

logger = logging.getLogger(__name__)

# Valid event channel bases
VALID_CHANNELS = frozenset({
    "watch",
    "instrument",
    "bench",
    "session",
    "kv",
    "meas",
})


def _parse_channel(channel: str) -> tuple[str, str | None]:
    """Parse channel into (base_channel, filter_pattern).

    For any valid channel, a suffix after the base becomes a glob filter:
        'kv'             → ('kv', None)
        'kv:alert:*'     → ('kv', 'alert:*')
        'meas:sensor1:*' → ('meas', 'sensor1:*')
        'instrument'     → ('instrument', None)
    """
    for base in VALID_CHANNELS:
        if channel == base:
            return base, None
        if channel.startswith(base + ":"):
            return base, channel[len(base) + 1:]
    return channel, None


def is_valid_channel(channel: str) -> bool:
    """Check if channel (with optional kv filter) is valid."""
    base, _ = _parse_channel(channel)
    return base in VALID_CHANNELS


# How long an event (or a MONITOR line) may wait for one client. A client that
# stops reading fills its buffers; without a limit the publisher would wait
# for it forever, and the publisher can be a watch guard.
SLOW_CLIENT_TIMEOUT = 1.0


async def send_or_drop(handler, data: bytes) -> bool:
    """Send data to a client that must not be able to hold the server.

    Returns False if the client is gone or does not take the data within
    SLOW_CLIENT_TIMEOUT: the caller must then drop it.
    """
    try:
        write = asyncio.ensure_future(handler._write(data))
    except Exception:
        return False
    # asyncio.wait, not asyncio.wait_for: see _in_thread() in instruments.py
    try:
        done, _ = await asyncio.wait({write}, timeout=SLOW_CLIENT_TIMEOUT)
    except asyncio.CancelledError:
        write.cancel()
        raise
    if not done:
        write.cancel()
        return False
    return not write.cancelled() and write.exception() is None


def _drop(handler, reason: str) -> None:
    """Close the connection of a client that was dropped."""
    drop = getattr(handler, "drop", None)
    if callable(drop):
        try:
            drop(reason)
        except Exception:
            pass


class _Subscription:
    """A single subscription: handler + optional key filter."""
    __slots__ = ("handler", "pattern", "channel_spec")

    def __init__(self, handler: ClientHandler, pattern: str | None,
                 channel_spec: str):
        self.handler = handler
        self.pattern = pattern  # glob filter for kv keys, None = all
        self.channel_spec = channel_spec  # original channel string

    def __eq__(self, other):
        if isinstance(other, _Subscription):
            return (self.handler is other.handler
                    and self.channel_spec == other.channel_spec)
        return NotImplemented

    def __hash__(self):
        return hash((id(self.handler), self.channel_spec))


class EventBus:
    """Server-side event pub/sub bus.

    Subscribers are ClientHandler instances. Each handler tracks which
    channels it is subscribed to. The bus maintains channel → set[_Subscription]
    mappings for efficient broadcast.

    kv supports optional glob key filters:
        kv           — all KSET events
        kv:alert:*   — only keys matching alert:*
        kv:result    — only the exact key "result"
    """

    def __init__(self):
        self._subscriptions: dict[str, set[_Subscription]] = {}

    def subscribe(self, handler: ClientHandler, channel: str) -> bool:
        """Subscribe handler to channel. Returns True if newly subscribed."""
        base, pattern = _parse_channel(channel)
        if base not in VALID_CHANNELS:
            return False
        if base not in self._subscriptions:
            self._subscriptions[base] = set()
        sub = _Subscription(handler, pattern, channel)
        subs = self._subscriptions[base]
        if sub in subs:
            return False
        subs.add(sub)
        return True

    def unsubscribe(self, handler: ClientHandler, channel: str) -> bool:
        """Unsubscribe handler from channel. Returns True if was subscribed."""
        base, pattern = _parse_channel(channel)
        subs = self._subscriptions.get(base)
        if not subs:
            return False
        sub = _Subscription(handler, pattern, channel)
        if sub in subs:
            subs.discard(sub)
            return True
        return False

    def unsubscribe_all(self, handler: ClientHandler) -> list[str]:
        """Unsubscribe handler from all channels. Returns list of channels removed."""
        removed = []
        for base, subs in self._subscriptions.items():
            to_remove = [s for s in subs if s.handler is handler]
            for s in to_remove:
                subs.discard(s)
                removed.append(s.channel_spec)
        return removed

    def subscriber_channels(self, handler: ClientHandler) -> list[str]:
        """Return list of channels handler is subscribed to."""
        result = []
        for base, subs in self._subscriptions.items():
            for s in subs:
                if s.handler is handler:
                    result.append(s.channel_spec)
        return result

    def subscriber_count(self, channel: str) -> int:
        """Return number of subscribers for a channel base."""
        base, _ = _parse_channel(channel)
        return len(self._subscriptions.get(base, set()))

    async def publish(self, channel: str, payload: dict,
                      filter_key: str | None = None) -> int:
        """Publish event to all subscribers of channel.

        Message format (RESP array): ["event", "<channel>", "<json_payload>"]

        Pass filter_key to enable glob filtering on channels that support it.
        Subscribers with a pattern only receive events where the key matches.

        Returns number of clients that received the message.
        """
        subs = self._subscriptions.get(channel)
        if not subs:
            return 0

        json_payload = json.dumps(payload, separators=(',', ':'))
        message = RESPSerializer.array(["event", channel, json_payload])

        delivered = 0
        # A copy: dropping a subscriber changes the set while we walk it
        for sub in list(subs):
            # Apply filter
            if sub.pattern is not None and filter_key is not None:
                if not fnmatch.fnmatch(filter_key, sub.pattern):
                    continue

            if await send_or_drop(sub.handler, message):
                delivered += 1
            else:
                # Dead or not reading: remove it from every channel, so that
                # the next event does not wait for it again, and close it
                self.unsubscribe_all(sub.handler)
                _drop(sub.handler, "event not delivered")

        return delivered


# Global event bus singleton
_event_bus: EventBus | None = None


def get_event_bus() -> EventBus:
    """Get global event bus instance."""
    global _event_bus
    if _event_bus is None:
        _event_bus = EventBus()
    return _event_bus


# Helper functions for publishing common events

async def publish_instrument_event(event_type: str, instrument: str, **kwargs):
    """Publish an instrument state change event."""
    bus = get_event_bus()
    payload = {
        "type": event_type,
        "instrument": instrument,
        "timestamp": int(time.time() * 1_000_000),
        **kwargs,
    }
    await bus.publish("instrument", payload)


async def publish_bench_event(event_type: str, session_id: int | None, **kwargs):
    """Publish a bench event: "taken", or "lost" with the cause."""
    bus = get_event_bus()
    payload = {
        "type": event_type,
        "session_id": session_id,
        "timestamp": int(time.time() * 1_000_000),
        **kwargs,
    }
    await bus.publish("bench", payload)


async def publish_session_event(event_type: str, session_id: int, **kwargs):
    """Publish a session event."""
    bus = get_event_bus()
    payload = {
        "type": event_type,
        "session_id": session_id,
        "timestamp": int(time.time() * 1_000_000),
        **kwargs,
    }
    await bus.publish("session", payload)


async def publish_kv_event(key: str, value: str, session_id: int | None = None):
    """Publish a KV set event with key-based filtering."""
    bus = get_event_bus()
    payload = {
        "type": "set",
        "key": key,
        "value": value,
        "timestamp": int(time.time() * 1_000_000),
    }
    if session_id is not None:
        payload["session_id"] = session_id
    await bus.publish("kv", payload, filter_key=key)


async def publish_meas_event(instrument: str, resource: str,
                              value: str | None, ts: float, status: str):
    """Publish a MEAS event on meas channel with instrument:resource filtering."""
    bus = get_event_bus()
    payload = {
        "type": "meas",
        "instrument": instrument,
        "resource": resource,
        "value": value,
        "ts": ts,
        "status": status,
    }
    await bus.publish("meas", payload,
                      filter_key=f"{instrument}:{resource}")
