# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""Command dispatch system."""

from __future__ import annotations
import asyncio
import fnmatch
import json
import logging
import time
from typing import Callable, Awaitable
from .protocol import RESPSerializer
from .store import get_store
from .instruments import (
    get_registry, InstrumentState, IdleError, FaultError, LockedError
)
from .base_driver import DriverError
from .events import (
    publish_kv_event, publish_instrument_event, publish_bench_event,
    publish_meas_event, get_event_bus, VALID_CHANNELS, is_valid_channel,
)
from .journal import get_journal
from . import __version__ as VERSION

# Type alias for command handlers (context carries session_id etc.)
CommandHandler = Callable[[list[str], dict], Awaitable[bytes]]


class CommandDispatcher:
    """Command dispatch table.

    Commands that act on the bench run one at a time, through a single
    asyncio.Lock (Redis model): the controller is a sequencer, and nothing is
    gained by making its commands parallel.

    Two things do not wait in that queue:
      - passive reads (_NO_QUEUE): they never touch an instrument and never
        wait for anything, so an observer gets its answer during a long
        instrument command too;
      - the actions of a watch guard (run_action): the reflex must act while
        the controller is busy.
    Transport-level concurrency (watch, IMREAD, guard actions) is handled by
    the per-instrument lock in _call_driver().
    """

    def __init__(self):
        self._handlers: dict[str, CommandHandler] = {}
        self._dispatch_lock: asyncio.Lock | None = None
        self._get_server = None  # cached lazy import

    def register(self, name: str, handler: CommandHandler):
        """Register a command handler."""
        self._handlers[name.upper()] = handler

    # Root words that take a subcommand (e.g. CLIENT ID, COMMAND LIST)
    _SUBCOMMAND_ROOTS: set[str] = {"CLIENT", "COMMAND", "DRIVER"}

    # Commands allowed in subscriber mode (spec §5.3)
    _SUBSCRIBER_ALLOWED: frozenset = frozenset({"SUBSCRIBE", "UNSUBSCRIBE", "PING"})

    # Passive commands: answered at once, outside the queue of the commands
    # that act on the bench. A command may be listed here ONLY if its handler
    # never awaits and never calls a driver. They are what an observer uses.
    _NO_QUEUE: frozenset = frozenset({
        "PING", "TIME", "INFO", "COMMAND LIST", "DRIVER LIST", "JOURNAL",
        "CLIENT ID", "CLIENT LIST", "CLIENT NAME",
        "MONITOR", "SUBSCRIBE", "UNSUBSCRIBE",
        "KGET", "KMGET", "KEXISTS", "KKEYS", "KDBSIZE", "KGETALL",
        "BINFO", "ILIST", "IRESOURCES", "IWATCHES",
        "MGET", "MGETALL", "MKEYS",
    })

    # Refused to the controller while a guard has tripped and was not
    # confirmed with BCLEAR: the commands a sequence would go on measuring
    # with. Recovery stays open: ISAFE, BSAFE, IRECONNECT, IINIT, IUNWATCH,
    # BRELEASE.
    _TRIP_BLOCKED: frozenset = frozenset({
        "IREAD", "IWRITE", "IRAW", "IMREAD", "IWAIT", "ILOAD", "ISAVE",
    })

    # What a guard may do when it trips: anything the driver can do, plus the
    # safe states. No waits and no conditions: a list of commands, not a program.
    ACTION_COMMANDS: frozenset = frozenset({"ISAFE", "BSAFE", "IWRITE", "IRAW"})

    async def dispatch(self, command: list[str], context: dict | None = None) -> bytes:
        """Dispatch command to registered handler.

        Supports both single-word commands (PING, KSET) and multi-word
        subcommands (CLIENT ID, COMMAND LIST, DRIVER LIST).
        """
        if not command:
            return RESPSerializer.error("empty command")

        if context is None:
            context = {}

        cmd_name = command[0].upper()
        args = command[1:]

        # Try multi-word subcommand (e.g. CLIENT ID → "CLIENT ID")
        if cmd_name in self._SUBCOMMAND_ROOTS and args:
            compound = f"{cmd_name} {args[0].upper()}"
            if compound in self._handlers:
                cmd_name = compound
                args = args[1:]

        handler = self._handlers.get(cmd_name)

        if handler is None:
            return RESPSerializer.error(f"unknown command '{cmd_name}'")

        # Subscriber mode check
        client_handler = context.get("client_handler")
        if (client_handler is not None
                and getattr(client_handler, "subscribing", False)
                and cmd_name not in self._SUBSCRIBER_ALLOWED):
            return RESPSerializer.error(
                "only SUBSCRIBE, UNSUBSCRIBE, PING allowed in subscriber mode")

        session_id = context.get("session_id", 0)
        client_name = (getattr(client_handler, "name", "") or ""
                       ) if client_handler is not None else ""

        # The journal is the story of the control connection: a command is
        # written if its session holds the bench before or after it (BTAKE
        # makes a controller, BRELEASE ends one). Observers are not written
        bench = get_registry().bench
        controller = bench.owner == session_id

        if cmd_name in self._NO_QUEUE:
            response = await self._run(handler, args, context)
        else:
            if self._dispatch_lock is None:
                self._dispatch_lock = asyncio.Lock()
            async with self._dispatch_lock:
                # Checked inside the queue: a guard may have tripped while
                # this command was waiting for the one before it
                trip = None
                if (cmd_name in self._TRIP_BLOCKED
                        and get_registry().bench.owner == session_id):
                    from .watch import get_watch_manager
                    trip = get_watch_manager().trip()
                if trip is not None:
                    response = (f"-TRIPPED {trip.describe()}; "
                                f"confirm with BCLEAR\r\n").encode()
                else:
                    response = await self._run(handler, args, context)

        await self._record(session_id, client_name, cmd_name, command, response,
                           journal=controller or bench.owner == session_id)
        return response

    async def run_action(self, command: list[str], author: str) -> bytes:
        """Run one action of a watch guard, on behalf of the controller.

        Outside the queue and the trip latch: the guard acts while the
        controller is in the middle of a command, and after the latch is set.
        The per-instrument lock still applies, so an action on an instrument
        that is executing something waits for that exchange only.
        """
        session_id = get_registry().bench.owner
        cmd_name = command[0].upper() if command else ""
        handler = self._handlers.get(cmd_name)
        if handler is None or cmd_name not in self.ACTION_COMMANDS:
            response = RESPSerializer.error(
                f"'{cmd_name}' cannot be a guard action")
        else:
            response = await self._run(
                handler, command[1:], {"session_id": session_id})
        await self._record(session_id, author, cmd_name, command, response)
        return response

    @staticmethod
    async def _run(handler: CommandHandler, args: list[str],
                   context: dict) -> bytes:
        try:
            return await handler(args, context)
        except Exception as e:
            return RESPSerializer.error(f"command execution failed: {e}")

    async def _record(self, session_id, client_name: str, cmd_name: str,
                      command: list[str], response: bytes,
                      journal: bool = True) -> None:
        """Journal the command and show it to MONITOR clients.

        MONITOR shows every command of every client; the journal only those
        of the controller (and the actions of the guards, which act for it).
        """
        if journal:
            # An error is written with its text: the journal is read
            # afterwards, by somebody who was not there
            status = (response[1:].decode(errors="replace").strip()
                      if response[:1] == b"-" else "ok")
            get_journal().record(session_id, client_name, command, status)

        if cmd_name != "MONITOR":
            if self._get_server is None:
                from .server import get_server
                self._get_server = get_server
            server = self._get_server()
            if server and server.monitors:
                label = f"{client_name}#{session_id}" if client_name \
                    else f"#{session_id}"
                cmd_str = " ".join(f'"{c}"' for c in command)
                msg = f"+{time.time():.6f} [{label}] {cmd_str}\r\n"
                await server.broadcast_monitors(msg.encode())


# Command Handlers

_OK_RESPONSE = b"+OK\r\n"
_PONG_RESPONSE = b"+PONG\r\n"

logger = logging.getLogger(__name__)


def _session_id(context: dict | None) -> int | None:
    return (context or {}).get("session_id")


# What a handler turns into a refusal with its prefix (see _state_error)
_REFUSALS = (IdleError, LockedError, FaultError, DriverError)


def _client_name(session_id: int | None) -> str:
    """The name a session gave itself with CLIENT NAME, or ''."""
    from .server import get_server
    server = get_server()
    handler = server.client_handlers.get(session_id) if server else None
    return (getattr(handler, "name", "") or "") if handler else ""


def _holder() -> str:
    """Who holds the bench, for a refusal: 'TCSeq (session 3) since 09:12:05'."""
    bench = get_registry().bench
    name = _client_name(bench.owner)
    who = f"{name} (session {bench.owner})" if name else f"session {bench.owner}"
    since = time.strftime("%H:%M:%S", time.localtime(bench.since))
    return f"{who} since {since}"


def _require_bench(context: dict | None) -> None:
    """Raise unless the caller is the controller: the session holding the bench.

    Every command that acts on an instrument or on the bench starts here.
    """
    owner = get_registry().bench.owner
    if owner is None:
        raise IdleError("bench not taken: BTAKE first")
    if owner != _session_id(context):
        raise LockedError(f"bench in use by {_holder()}")


async def handle_ping(args: list[str], context: dict = None) -> bytes:
    """
    Handle PING [message] command (spec §6.1).

    PING           → +PONG\r\n
    PING hello     → $5\r\nhello\r\n
    """
    if args:
        # Echo the message as bulk string
        return RESPSerializer.bulk_string(args[0])
    return _PONG_RESPONSE


async def handle_command(args: list[str], context: dict = None) -> bytes:
    """
    Handle COMMAND LIST [pattern] command (spec §6.1).

    COMMAND LIST          → *N\r\n...
    COMMAND LIST I*       → Filtered list
    """
    pattern = args[0] if args else None

    # Get all commands
    commands = list(dispatcher._handlers.keys())

    # Apply pattern filter if provided
    if pattern:
        commands = [cmd for cmd in commands if fnmatch.fnmatch(cmd, pattern)]

    # Sort alphabetically
    commands.sort()

    return RESPSerializer.array(commands)


# Key-Value Command Handlers (spec §6.2)

async def handle_set(args: list[str], context: dict = None) -> bytes:
    """
    Handle SET key value [NX|XX] command.

    SET key value     → +OK\r\n
    SET key value NX  → +OK\r\n or $-1\r\n (if exists)
    SET key value XX  → +OK\r\n or $-1\r\n (if not exists)
    """
    if len(args) < 2:
        return RESPSerializer.error("wrong number of arguments for 'KSET' command")

    key, value = args[0], args[1]
    nx = xx = ro = False
    for a in args[2:]:
        f = a.upper()
        if f == 'NX':
            nx = True
        elif f == 'XX':
            xx = True
        elif f == 'RO':
            ro = True

    session_id = _session_id(context)
    store = get_store()
    try:
        success = store.set(key, value, nx=nx, xx=xx, ro=ro,
                            session_id=session_id)
        if success:
            await publish_kv_event(key, value, session_id)
            return _OK_RESPONSE
        return RESPSerializer.null()
    except ValueError as e:
        return RESPSerializer.error(str(e))


async def handle_get(args: list[str], context: dict = None) -> bytes:
    """
    Handle GET key command.

    GET key  → $N\r\nvalue\r\n or $-1\r\n (nil)
    """
    if len(args) < 1:
        return RESPSerializer.error("wrong number of arguments for 'KGET' command")

    key = args[0]
    store = get_store()
    value = store.get(key)

    if value is None:
        return RESPSerializer.null()
    return RESPSerializer.bulk_string(value)


async def handle_kmget(args: list[str], context: dict = None) -> bytes:
    """
    Handle MGET key [key ...] command.

    MGET k1 k2 k3  → *3\r\n$V1\r\nval1\r\n$-1\r\n$V3\r\nval3\r\n
    """
    if len(args) < 1:
        return RESPSerializer.error("wrong number of arguments for 'KMGET' command")

    store = get_store()
    values = store.mget(args)
    return RESPSerializer.array(values)


async def handle_mset(args: list[str], context: dict = None) -> bytes:
    """
    Handle MSET key value [key value ...] command.

    MSET k1 v1 k2 v2  → +OK\r\n
    """
    if len(args) < 2 or len(args) % 2 != 0:
        return RESPSerializer.error("wrong number of arguments for 'KMSET' command")

    # Parse key-value pairs
    pairs = [(args[i], args[i+1]) for i in range(0, len(args), 2)]

    session_id = _session_id(context)
    store = get_store()
    try:
        store.mset(pairs, session_id=session_id)
        return RESPSerializer.simple_string("OK")
    except ValueError as e:
        return RESPSerializer.error(str(e))


async def handle_del(args: list[str], context: dict = None) -> bytes:
    """
    Handle DEL key [key ...] command.

    DEL k1 k2 k3  → :2\r\n (count of deleted keys)
    """
    if len(args) < 1:
        return RESPSerializer.error("wrong number of arguments for 'KDEL' command")

    session_id = _session_id(context)
    store = get_store()
    try:
        count = store.delete(args, session_id=session_id)
        return RESPSerializer.integer(count)
    except ValueError as e:
        return RESPSerializer.error(str(e))


async def handle_exists(args: list[str], context: dict = None) -> bytes:
    """
    Handle EXISTS key [key ...] command.

    EXISTS k1 k2 k3  → :2\r\n (count of existing keys)
    """
    if len(args) < 1:
        return RESPSerializer.error("wrong number of arguments for 'KEXISTS' command")

    store = get_store()
    count = store.exists(args)
    return RESPSerializer.integer(count)


async def handle_keys(args: list[str], context: dict = None) -> bytes:
    """
    Handle KEYS pattern command.

    KEYS *       → *N\r\n...
    KEYS meas:*  → *N\r\n...
    """
    pattern = args[0] if args else '*'

    store = get_store()
    keys = store.keys(pattern)
    return RESPSerializer.array(keys)


async def handle_dbsize(args: list[str], context: dict = None) -> bytes:
    """
    Handle DBSIZE command.

    DBSIZE  → :42\r\n (count of client keys)
    """
    store = get_store()
    size = store.dbsize()
    return RESPSerializer.integer(size)


async def handle_flushdb(args: list[str], context: dict = None) -> bytes:
    """
    Handle FLUSHDB command.

    FLUSHDB  → +OK\r\n
    """
    session_id = _session_id(context)
    store = get_store()
    store.flushdb(session_id=session_id)
    return RESPSerializer.simple_string("OK")



# Bench Command Handlers

async def release_bench(cause: str) -> list[tuple[str, str]]:
    """The bench is lost: one rule, whatever the cause (BRELEASE, or the
    connection of the controller closed).

    Guards stopped, every instrument made safe, last values marked stale,
    bench free, and an event for whoever observes. Returns [(name, error)]
    for the instruments that could not be made safe.
    """
    from .watch import get_watch_manager
    registry = get_registry()
    store = get_store()
    session = registry.bench.owner
    name = _client_name(session)

    # Guards first: they must not fire on a bench that is being switched off
    get_watch_manager().stop_all()
    failed = await registry.lose_bench(cause, name)

    for inst_name in registry.list_instruments():
        for _, resource, meas in store.invalidate_meas(inst_name):
            await publish_meas_event(
                inst_name, resource, meas.value, meas.ts, meas.status)
    who = f"{name} (session {session})" if name else f"session {session}"
    get_journal().fact(
        f"BENCH LOST: {cause}; controller {who}; "
        + ("NOT safe: " + ", ".join(n for n, _ in failed) if failed
           else "every instrument safe"))
    await publish_bench_event(
        "lost", session, name=name, cause=cause,
        not_safe=[n for n, _ in failed])
    return failed


def _bench_document() -> str:
    """The state of the bench, as JSON (BINFO, and the answer to BTAKE)."""
    from .watch import get_watch_manager
    registry = get_registry()
    wm = get_watch_manager()
    bench = registry.bench

    owner = None
    if bench.owner is not None:
        owner = {"session": bench.owner,
                 "name": _client_name(bench.owner),
                 "since": bench.since}
    trip = wm.trip()
    if trip is not None:
        trip = {"instrument": trip.instrument, "resource": trip.resource,
                "cause": trip.cause, "ts": trip.ts, "outcome": trip.outcome}

    instruments = {}
    for name, inst in registry._instruments.items():     # bench order
        instruments[name] = {
            "driver": inst.driver_path,
            "state": inst.state.value,
            "reason": inst.fault_reason,
            "source": inst.is_source,
            "watches": len(wm._watches.get(name, {})),
            "calls": inst.total_calls,
            "errors": inst.total_errors,
            "mean_response_ms": round(inst.mean_response_ms, 3),
        }
    journal = get_journal()
    return json.dumps({
        "owner": owner,
        "trip": trip,
        "last_loss": bench.last_loss,
        "instruments": instruments,
        # Where the journal is written; "error" is set while the file is not
        # as it should be, "lost" counts the lines that are not in it
        "journal": None if journal.file_path is None else {
            "file": journal.file_path,
            "error": journal.file_error,
            "lost": journal.file_lost,
        },
    }, indent=2)


async def handle_bench_info(args: list[str], context: dict = None) -> bytes:
    """Handle BINFO — who holds the bench, the state of every instrument,
    the guard that tripped, how the bench was lost the last time. For anyone.
    """
    if args:
        return RESPSerializer.error(
            "wrong number of arguments for 'BINFO' command")
    return RESPSerializer.bulk_string(_bench_document())


async def handle_bench_take(args: list[str], context: dict = None) -> bytes:
    """Handle BTAKE — take the bench: this connection becomes the controller.

    Refused while another session holds it. Answers with the state of the
    bench (same as BINFO): whoever takes it sees at once an instrument in
    FAULT or a bench that was not made safe the last time.
    """
    if args:
        return RESPSerializer.error(
            "wrong number of arguments for 'BTAKE' command")
    session_id = _session_id(context)
    if session_id is None:
        return RESPSerializer.error("no session context")

    registry = get_registry()
    owner = registry.bench.owner
    if owner is not None and owner != session_id:
        return _state_error(LockedError(f"bench in use by {_holder()}"))
    if owner is None:
        registry.take(session_id)
        await publish_bench_event(
            "taken", session_id, name=_client_name(session_id))
    return RESPSerializer.bulk_string(_bench_document())


async def handle_bench_release(args: list[str], context: dict = None) -> bytes:
    """Handle BRELEASE — make every instrument safe and free the bench.

    The bench is freed even if an instrument could not be made safe: the
    answer says which, and BINFO keeps it for whoever comes next.
    """
    if args:
        return RESPSerializer.error(
            "wrong number of arguments for 'BRELEASE' command")
    try:
        _require_bench(context)
    except _REFUSALS as e:
        return _state_error(e)

    failed = await release_bench("released")
    if failed:
        return _state_error(FaultError(
            "bench released, NOT safe: "
            + "; ".join(error for _, error in failed)))
    return RESPSerializer.simple_string("OK")


async def handle_bench_safe(args: list[str], context: dict = None) -> bytes:
    """Handle BSAFE — switch off every source, keep the bench.

    Only source instruments (SAFE_STATE_CRITICAL), in the order they were
    added to the bench. Analysis instruments keep their configuration.
    Every source is attempted; the answer lists those that are not safe.
    """
    if args:
        return RESPSerializer.error(
            "wrong number of arguments for 'BSAFE' command")

    registry = get_registry()
    try:
        _require_bench(context)
    except _REFUSALS as e:
        return _state_error(e)
    if not registry.sources():
        # Saying OK would let the caller believe something was switched off
        return RESPSerializer.error(
            "ERR no source instrument to switch off "
            "(only drivers declared as sources are)")
    failed = await registry.safe_sources()
    if failed:
        return _state_error(FaultError(
            "not safe: " + "; ".join(error for _, error in failed)))
    return RESPSerializer.simple_string("OK")


async def handle_bench_clear(args: list[str], context: dict = None) -> bytes:
    """Handle BCLEAR — "I have seen the trip, go on".

    Reopens the instrument commands and arms the guards again.
    """
    if args:
        return RESPSerializer.error(
            "wrong number of arguments for 'BCLEAR' command")
    try:
        _require_bench(context)
    except _REFUSALS as e:
        return _state_error(e)

    from .watch import get_watch_manager
    get_watch_manager().clear()
    return RESPSerializer.simple_string("OK")


# Instrument Command Handlers

async def handle_instrument_add(args: list[str], context: dict = None) -> bytes:
    """Handle IADD name driver [address] [key=value ...].

    key=value options go to the transport and to the driver's connect config.

    IADD awg agilent33500 TCPIP0::192.168.1.50::inst0::INSTR
    IADD pm keysight_u2000 COM3 baudrate=115200 timeout=10000
    IADD sim dryrun
    """
    if len(args) < 2:
        return RESPSerializer.error(
            "wrong number of arguments for 'IADD' command")

    name, driver_name = args[0], args[1]
    if " " in name:
        return RESPSerializer.error(
            "instrument name must not contain spaces")
    address = None
    transport_opts = {}

    for arg in args[2:]:
        if "=" in arg:
            key, _, val = arg.partition("=")
            # Auto-convert numeric values
            try:
                val = int(val)
            except ValueError:
                try:
                    val = float(val)
                except ValueError:
                    pass
            transport_opts[key] = val
        elif address is None:
            address = arg
        else:
            return RESPSerializer.error(
                "unexpected argument, use key=value for transport options")

    registry = get_registry()
    try:
        _require_bench(context)
        # The options are the driver's settings and the transport's: an
        # instrument without an address is told what it is the same way
        registry.add(name, driver_name, address,
                     config=dict(transport_opts) or None,
                     transport_opts=transport_opts or None)
        await publish_instrument_event("ADD", name, driver=driver_name)
        return RESPSerializer.simple_string("OK")
    except _REFUSALS as e:
        return _state_error(e)


async def handle_instrument_remove(args: list[str], context: dict = None) -> bytes:
    """Handle IREMOVE name — safe state, disconnect, off the bench."""
    if len(args) != 1:
        return RESPSerializer.error(
            "wrong number of arguments for 'IREMOVE' command")

    name = args[0]
    registry = get_registry()
    try:
        _require_bench(context)
        registry.get(name)
        from .watch import get_watch_manager
        get_watch_manager().stop_instrument(name)
        await registry.remove(name)
        await publish_instrument_event("REMOVE", name)
        return RESPSerializer.simple_string("OK")
    except _REFUSALS as e:
        return _state_error(e)


async def handle_instrument_init(args: list[str], context: dict = None) -> bytes:
    """Handle IINIT name [config_file_path] [TST]."""
    if len(args) < 1:
        return RESPSerializer.error(
            "wrong number of arguments for 'IINIT' command")

    name = args[0]
    config_path = None
    selftest = False
    for arg in args[1:]:
        if arg.upper() == "TST":
            selftest = True
        elif config_path is None:
            config_path = arg

    registry = get_registry()
    try:
        _require_bench(context)
        await registry.init_instrument(name, config_path, selftest=selftest)
        await publish_instrument_event("INIT", name)
        return RESPSerializer.simple_string("OK")
    except _REFUSALS as e:
        return _state_error(e)


async def handle_instrument_reconnect(args: list[str], context: dict = None) -> bytes:
    """Handle IRECONNECT name — close and reopen the connection.

    The only way out of FAULT. Settings are not restored: after a
    reconnection the instrument is as it answers, and the controller decides
    what to send again.
    """
    if len(args) != 1:
        return RESPSerializer.error(
            "wrong number of arguments for 'IRECONNECT' command")

    name = args[0]
    registry = get_registry()
    try:
        _require_bench(context)
        await registry.reconnect(name)
        await publish_instrument_event("RECONNECT", name)
        return RESPSerializer.simple_string("OK")
    except _REFUSALS as e:
        return _state_error(e)


async def handle_instrument_list(args: list[str], context: dict = None) -> bytes:
    """Handle ILIST."""
    registry = get_registry()
    instruments = registry.list_instruments()
    return RESPSerializer.array(instruments)


async def handle_instrument_resources(args: list[str], context: dict = None) -> bytes:
    """Handle IRESOURCES name — the parameters of an instrument, for anyone.

    Answers from what was read when the instrument was connected or
    initialised: the instrument is not asked.
    """
    if len(args) < 1:
        return RESPSerializer.error(
            "wrong number of arguments for 'IRESOURCES' command")

    registry = get_registry()
    try:
        return RESPSerializer.array(list(registry.get(args[0]).resources))
    except DriverError as e:
        return RESPSerializer.error(f"NORESOURCE {e}")


async def handle_instrument_wait(args: list[str], context: dict = None) -> bytes:
    """Handle IWAIT name — wait for pending operations to complete (*OPC?)."""
    if len(args) < 1:
        return RESPSerializer.error(
            "wrong number of arguments for 'IWAIT' command")

    registry = get_registry()
    try:
        _require_bench(context)
        await registry.wait_complete(args[0])
        return RESPSerializer.simple_string("OK")
    except _REFUSALS as e:
        return _state_error(e)


def _check_actions(raw: list[str]) -> list[list[str]]:
    """Parse and check the actions of a guard (the strings after DO).

    DO NONE (signal only) is handled by the caller: NONE is not an action.

    A mistake must come out when the guard is declared, not when it trips.
    Raises ValueError with the message for the client, or DriverError if an
    action names an instrument that is not on the bench.
    """
    registry = get_registry()
    actions = []
    for text in raw:
        words = text.split()
        if not words:
            raise ValueError("empty action")
        name = words[0].upper()
        if name not in CommandDispatcher.ACTION_COMMANDS:
            raise ValueError(
                f"'{name}' cannot be a guard action, use: "
                f"{', '.join(sorted(CommandDispatcher.ACTION_COMMANDS))}")
        rest = words[1:]
        if name == "BSAFE":
            if rest:
                raise ValueError("BSAFE takes no arguments")
            if not registry.sources():
                raise ValueError(
                    "action 'BSAFE': the bench has no source instrument "
                    "(only drivers declared as sources are switched off)")
        else:
            if not rest:
                raise ValueError(f"action '{text}': instrument missing")
            registry.get(rest[0].split(":", 1)[0])
            wanted = {"ISAFE": 1, "IRAW": 2,
                      "IWRITE": 2 if ":" in rest[0] else 3}[name]
            if len(rest) < wanted or (name == "ISAFE" and len(rest) != 1):
                raise ValueError(f"action '{text}': wrong number of arguments")
        actions.append([name] + rest)
    return actions


async def handle_watch(args: list[str], context: dict = None) -> bytes:
    """Handle IWATCH name resource interval_ms [MIN=val] [MAX=val] [DO action ...].

    Without MIN/MAX it is a periodic read and takes no DO. With MIN/MAX the
    DO is mandatory: a threshold always says what it does.
      - DO action ...: each action is one string holding a command (ISAFE
        name, BSAFE, IWRITE name resource value, IRAW name command). They run
        in the written order when the threshold trips or the value cannot be
        read, and the bench is latched until BCLEAR.
      - DO NONE: signal only. The event GUARD_SIGNAL is sent; nothing is
        switched off and the bench is not latched.
    """
    if len(args) < 3:
        return RESPSerializer.error(
            "wrong number of arguments for 'IWATCH' command")

    name = args[0]
    resource = args[1]

    try:
        interval_ms = int(args[2])
    except ValueError:
        return RESPSerializer.error("interval_ms must be an integer")
    if interval_ms < 100:
        return RESPSerializer.error("ERR interval too short (minimum 100ms)")

    min_val: float | None = None
    max_val: float | None = None
    raw_actions: list[str] | None = None
    for i, arg in enumerate(args[3:], start=3):
        upper = arg.upper()
        if upper == "DO":
            raw_actions = args[i + 1:]
            break
        if upper.startswith("MIN="):
            try:
                min_val = float(arg[4:])
            except ValueError:
                return RESPSerializer.error("ERR invalid threshold MIN")
        elif upper.startswith("MAX="):
            try:
                max_val = float(arg[4:])
            except ValueError:
                return RESPSerializer.error("ERR invalid threshold MAX")
        else:
            return RESPSerializer.error(f"ERR unknown parameter '{arg}'")

    guarded = min_val is not None or max_val is not None
    if raw_actions is not None and not guarded:
        return RESPSerializer.error("ERR DO requires MIN or MAX")
    if guarded and raw_actions is None:
        return RESPSerializer.error(
            "ERR a threshold requires DO: the actions to run, "
            "or DO NONE to signal only")
    if raw_actions is not None and not raw_actions:
        return RESPSerializer.error("ERR DO requires at least one action, or NONE")

    signal_only = bool(raw_actions) and \
        [a.strip().upper() for a in raw_actions] == ["NONE"]
    if signal_only:
        raw_actions = []

    registry = get_registry()
    try:
        _require_bench(context)
        inst = registry.get(name)
        registry._check_ok(inst)
        if resource not in inst.resources:
            return RESPSerializer.error(f"NORESOURCE unknown resource: {resource}")
        actions = _check_actions(raw_actions or [])
    except ValueError as e:
        return RESPSerializer.error(f"ERR {e}")
    except _REFUSALS as e:
        return _state_error(e)

    from .watch import get_watch_manager
    get_watch_manager().start(inst, resource, interval_ms, min_val, max_val,
                              actions=actions, signal_only=signal_only)
    return RESPSerializer.simple_string("OK")


async def handle_instrument_safe(args: list[str], context: dict = None) -> bytes:
    """Handle ISAFE name — safe state of one instrument, bench kept."""
    if len(args) != 1:
        return RESPSerializer.error(
            "wrong number of arguments for 'ISAFE' command")

    registry = get_registry()
    try:
        _require_bench(context)
        await registry.safe(args[0])
        return RESPSerializer.simple_string("OK")
    except _REFUSALS as e:
        return _state_error(e)


async def handle_unwatch(args: list[str], context: dict = None) -> bytes:
    """Handle IUNWATCH name resource | name ALL | ALL."""
    if len(args) < 1:
        return RESPSerializer.error(
            "wrong number of arguments for 'IUNWATCH' command")

    from .watch import get_watch_manager
    wm = get_watch_manager()
    store = get_store()
    registry = get_registry()

    try:
        _require_bench(context)
        if args[0].upper() == "ALL":
            names = registry.list_instruments()
        else:
            registry.get(args[0])
            names = [args[0]]
    except _REFUSALS as e:
        return _state_error(e)

    # IUNWATCH ALL, IUNWATCH name ALL
    if args[0].upper() == "ALL" or (len(args) >= 2 and args[1].upper() == "ALL"):
        for name in names:
            wm.stop_instrument(name)
            store.invalidate_meas(name)
        return RESPSerializer.simple_string("OK")

    # IUNWATCH name resource
    if len(args) < 2:
        return RESPSerializer.error(
            "wrong number of arguments for 'IUNWATCH' command")

    name, resource = args[0], args[1]
    if not wm.stop(name, resource):
        return RESPSerializer.error("ERR watch not found")

    # Mark the specific MEAS entry STALE
    meas = store.get_meas(name, resource)
    if meas is not None:
        store.write_meas(name, resource, meas.value, "STALE")
        await publish_meas_event(name, resource, meas.value, meas.ts, "STALE")

    return RESPSerializer.simple_string("OK")


async def handle_watches(args: list[str], context: dict = None) -> bytes:
    """Handle IWATCHES [instrument]."""
    from .watch import get_watch_manager
    instrument = args[0] if args else None
    watches = get_watch_manager().list_watches(instrument)
    return RESPSerializer.array(watches)


async def handle_driver_list(args: list[str], context: dict = None) -> bytes:
    """Handle DRIVER LIST (list registered driver modules)."""
    registry = get_registry()
    drivers = registry.list_drivers()
    return RESPSerializer.array(drivers)


# Helpers

def _parse_resource_address(addr: str) -> tuple[str, str]:
    """Parse 'instrument:resource' → (instrument, resource). Raises ValueError."""
    parts = addr.split(":", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"invalid resource address '{addr}', expected instrument:resource")
    return parts[0], parts[1]


def _state_error(exc: Exception) -> bytes:
    """Convert state exception to RESP error with proper prefix."""
    if isinstance(exc, IdleError):
        return f"-IDLE {exc}\r\n".encode()
    if isinstance(exc, LockedError):
        return f"-LOCKED {exc}\r\n".encode()
    if isinstance(exc, FaultError):
        return f"-FAULT {exc}\r\n".encode()
    if isinstance(exc, DriverError):
        return f"-DRIVER {exc}\r\n".encode()
    return RESPSerializer.error(str(exc))


# Resource Command Handlers (spec §6.4)

async def _write_meas(inst_name: str, resource: str,
                      value: str | None, error: Exception | None):
    """Write MEAS entry and publish event. Called when MEAS flag is set."""
    store = get_store()
    if error is None:
        status = "OK"
    elif "timeout" in str(error).lower():
        status = "TIMEOUT"
    else:
        status = f"ERROR {error}"
        value = None
    store.write_meas(inst_name, resource, value, status)
    meas = store.get_meas(inst_name, resource)
    await publish_meas_event(inst_name, resource, meas.value, meas.ts, meas.status)


async def handle_read(args: list[str], context: dict = None) -> bytes:
    """Handle READ instrument resource [MEAS] or READ instrument:resource [MEAS]."""
    if len(args) < 1:
        return RESPSerializer.error(
            "wrong number of arguments for 'IREAD' command")


    # Detect MEAS flag (last arg, case-insensitive)
    meas_flag = False
    work_args = list(args)
    if work_args and work_args[-1].upper() == "MEAS":
        meas_flag = True
        work_args.pop()

    # Accept both "instrument:resource" and "instrument resource"
    if not work_args:
        return RESPSerializer.error(
            "wrong number of arguments for 'IREAD' command")

    if ":" in work_args[0]:
        try:
            inst_name, resource = _parse_resource_address(work_args[0])
        except ValueError as e:
            return RESPSerializer.error(str(e))
    elif len(work_args) >= 2:
        inst_name, resource = work_args[0], work_args[1]
    else:
        return RESPSerializer.error(
            "wrong number of arguments for 'IREAD' command")

    registry = get_registry()
    try:
        _require_bench(context)
        result = await registry.read(inst_name, resource)
        if meas_flag:
            await _write_meas(inst_name, resource, result, None)
        return RESPSerializer.bulk_string(result)
    except _REFUSALS as e:
        if meas_flag and not isinstance(e, (IdleError, LockedError)):
            await _write_meas(inst_name, resource, None, e)
        return _state_error(e)


async def handle_write(args: list[str], context: dict = None) -> bytes:
    """Handle WRITE instrument:resource value or WRITE instrument resource value."""
    if len(args) < 2:
        return RESPSerializer.error(
            "wrong number of arguments for 'IWRITE' command")


    # Accept both "instrument:resource value" and "instrument resource value"
    if ":" in args[0]:
        try:
            inst_name, resource = _parse_resource_address(args[0])
        except ValueError as e:
            return RESPSerializer.error(str(e))
        value = args[1]
    elif len(args) >= 3:
        inst_name, resource, value = args[0], args[1], args[2]
    else:
        return RESPSerializer.error(
            "wrong number of arguments for 'IWRITE' command")

    registry = get_registry()
    try:
        _require_bench(context)
        await registry.write(inst_name, resource, value)
        return RESPSerializer.simple_string("OK")
    except _REFUSALS as e:
        return _state_error(e)


async def handle_raw(args: list[str], context: dict = None) -> bytes:
    """Handle RAW instrument command_string."""
    if len(args) < 2:
        return RESPSerializer.error(
            "wrong number of arguments for 'IRAW' command")


    inst_name = args[0]
    command_str = " ".join(args[1:])

    registry = get_registry()
    try:
        _require_bench(context)
        result = await registry.passthrough(inst_name, command_str)
        return RESPSerializer.bulk_string(result)
    except _REFUSALS as e:
        return _state_error(e)


async def handle_readmulti(args: list[str], context: dict = None) -> bytes:
    """Handle IMREAD instrument:resource [instrument:resource ...].

    Reads all resources concurrently using asyncio.gather. Each read is
    serialized at the transport level by the per-instrument lock in
    _call_driver(), so concurrent reads on different instruments are safe.
    Reads on the same instrument are naturally serialized by that lock.
    """
    if len(args) < 1:
        return RESPSerializer.error(
            "wrong number of arguments for 'IMREAD' command")


    registry = get_registry()

    # Parse and validate all addresses first
    targets = []
    for addr in args:
        try:
            inst_name, resource = _parse_resource_address(addr)
        except ValueError as e:
            return RESPSerializer.error(str(e))
        try:
            _require_bench(context)
            registry.get(inst_name)
        except _REFUSALS as e:
            return _state_error(e)
        targets.append((inst_name, resource))

    # Read all concurrently — inst._lock in _call_driver() serializes per instrument
    async def _read_one(inst_name, resource):
        return await registry.read(inst_name, resource)

    results = await asyncio.gather(
        *[_read_one(n, r) for n, r in targets],
        return_exceptions=True,
    )

    # If any read raised, return the first error
    for r in results:
        if isinstance(r, Exception):
            return _state_error(r) if isinstance(
                r, _REFUSALS
            ) else RESPSerializer.error(str(r))

    return RESPSerializer.array(list(results))


async def handle_save(args: list[str], context: dict = None) -> bytes:
    """Handle SAVE instrument target file_path.

    Generic file saving: driver retrieves data from the instrument
    and writes it to the local filesystem.

    Examples:
        ISAVE scope SCREEN /data/screenshot.png
        ISAVE sa    TRACE1 /data/trace.csv
        ISAVE meas  DATA   /data/results.csv
    """
    if len(args) < 3:
        return RESPSerializer.error(
            "wrong number of arguments for 'ISAVE' command")


    inst_name = args[0]
    target = args[1]
    file_path = args[2]

    registry = get_registry()
    try:
        _require_bench(context)
        result = await registry.save(inst_name, target, file_path)
        return RESPSerializer.bulk_string(result)
    except _REFUSALS as e:
        return _state_error(e)


async def handle_load(args: list[str], context: dict = None) -> bytes:
    """Handle LOAD instrument target file_path.

    Generic file loading: driver interprets the file and loads data
    into the instrument. What 'load' means is driver-specific.

    Examples:
        ILOAD awg CH1:MyPulse /data/pulse.csv
        ILOAD sa  corrections /data/corr.csv
    """
    if len(args) < 3:
        return RESPSerializer.error(
            "wrong number of arguments for 'ILOAD' command")


    inst_name = args[0]
    target = args[1]
    file_path = args[2]

    registry = get_registry()
    try:
        _require_bench(context)
        result = await registry.load(inst_name, target, file_path)
        return RESPSerializer.bulk_string(result)
    except _REFUSALS as e:
        return _state_error(e)


# Server Introspection Command Handlers (spec §6.1)

async def handle_info(args: list[str], context: dict = None) -> bytes:
    """Handle INFO [section] — server introspection."""
    from .server import get_server

    section = args[0].lower() if args else None
    valid_sections = ("server", "clients", "store", "instruments", "health")

    if section and section not in valid_sections:
        return RESPSerializer.error(
            f"invalid INFO section '{section}', "
            f"valid: {', '.join(valid_sections)}")

    lines = []
    server = get_server()
    store = get_store()
    registry = get_registry()

    if section is None or section == "server":
        lines.append("# Server")
        lines.append(f"version:{VERSION}")
        if server:
            uptime = time.time() - server.start_time
            lines.append(f"uptime_seconds:{uptime:.0f}")
            lines.append(f"host:{server.host}")
            lines.append(f"port:{server.port}")
            lines.append(f"max_clients:{server.max_clients}")
            lines.append(f"connected_clients:{len(server.client_handlers)}")
            lines.append(f"driver_timeout:{registry._driver_timeout}")
        else:
            lines.append("uptime_seconds:0")
            lines.append("connected_clients:0")

    if section is None or section == "clients":
        if lines:
            lines.append("")
        lines.append("# Clients")
        if server:
            lines.append(f"connected_clients:{len(server.client_handlers)}")
            lines.append(f"total_connections:{server.total_connections}")
            lines.append(f"rejected_connections:{server.rejected_connections}")
            lines.append(f"total_commands_processed:{server.total_commands}")
        else:
            lines.append("connected_clients:0")
            lines.append("total_commands_processed:0")

    if section is None or section == "store":
        if lines:
            lines.append("")
        lines.append("# Store")
        lines.append(f"keys:{store.dbsize()}")
        reserved = sum(
            1 for k in store._data if k.startswith(
                ('_sys:', '_drv:', '_inst:', '_sess:', '_lock:', '_watch:')))
        lines.append(f"reserved_keys:{reserved}")
        if server:
            lines.append(f"monitor_clients:{len(server.monitors)}")

    if section is None or section == "instruments":
        if lines:
            lines.append("")
        lines.append("# Instruments")
        instruments = registry.list_instruments()
        lines.append(f"instrument_count:{len(instruments)}")
        fault = total_calls = total_errors = 0
        for name in instruments:
            inst = registry.get(name)
            if inst.state == InstrumentState.FAULT:
                fault += 1
            total_calls += inst.total_calls
            total_errors += inst.total_errors
        lines.append(f"fault_count:{fault}")
        lines.append(f"total_driver_calls:{total_calls}")
        lines.append(f"total_driver_errors:{total_errors}")

    if section is None or section == "health":
        if lines:
            lines.append("")
        lines.append("# Health")
        # Overall health status
        instruments = registry.list_instruments()
        fault_names = []
        for name in instruments:
            inst = registry.get(name)
            if inst.state == InstrumentState.FAULT:
                fault_names.append(name)
        if server:
            uptime = time.time() - server.start_time
            lines.append(f"uptime_seconds:{uptime:.0f}")
        lines.append(f"status:{'DEGRADED' if fault_names else 'OK'}")
        lines.append(f"faulted_instruments:{len(fault_names)}")
        if fault_names:
            lines.append(f"faulted_list:{','.join(fault_names)}")

    return RESPSerializer.bulk_string("\r\n".join(lines))


async def handle_time(args: list[str], context: dict = None) -> bytes:
    """Handle TIME — return server time as [unix_seconds, microseconds]."""
    now = time.time()
    seconds = int(now)
    microseconds = int((now - seconds) * 1_000_000)
    return RESPSerializer.array([str(seconds), str(microseconds)])


async def handle_clientid(args: list[str], context: dict = None) -> bytes:
    """Handle CLIENT ID — return current session ID."""
    session_id = _session_id(context)
    if session_id is None:
        return RESPSerializer.error("no session context")
    return RESPSerializer.integer(session_id)


async def handle_clientlist(args: list[str], context: dict = None) -> bytes:
    """Handle CLIENT LIST — list all connected clients."""
    from .server import get_server

    server = get_server()
    if not server:
        return RESPSerializer.bulk_string("")

    now = time.time()
    lines = []
    for cid, handler in sorted(server.client_handlers.items()):
        age = int(now - handler.connect_time)
        name = handler.name or ""
        lines.append(
            f"id={cid} addr={handler.address} name={name} "
            f"age={age} cmd={handler.cmd_count}")

    return RESPSerializer.bulk_string("\n".join(lines))


async def handle_clientname(args: list[str], context: dict = None) -> bytes:
    """Handle CLIENT NAME [name] — get or set client name."""
    handler = (context or {}).get("client_handler")
    if handler is None:
        return RESPSerializer.error("no session context")

    if not args:
        # Get name
        if handler.name is None:
            return RESPSerializer.null()
        return RESPSerializer.bulk_string(handler.name)

    # Set name
    handler.name = args[0]
    return RESPSerializer.simple_string("OK")


async def handle_shutdown(args: list[str], context: dict = None) -> bytes:
    """Handle SHUTDOWN — stop the server (TCSeq closing the TestCore it started).

    The controller may do it, and so may anyone while the bench is free: an
    observer cannot stop the run of another program. The controller loses the
    bench first, as on every other cause (cause "shutdown"). The server stops
    after this reply has been written (ClientHandler._process_message).
    """
    if args:
        return RESPSerializer.error(
            "wrong number of arguments for 'SHUTDOWN' command")
    owner = get_registry().bench.owner
    failed = []
    if owner is not None:
        try:
            _require_bench(context)
        except _REFUSALS as e:
            return _state_error(e)
        failed = await release_bench("shutdown")

    client_handler = (context or {}).get("client_handler")
    if client_handler is not None:
        client_handler._pending_shutdown = True
    if failed:
        return _state_error(FaultError(
            "bench released, NOT safe: "
            + "; ".join(error for _, error in failed)))
    return RESPSerializer.simple_string("OK")


async def handle_monitor(args: list[str], context: dict = None) -> bytes:
    """Handle MONITOR — enter monitor mode, streams all commands in real-time.

    Sets _pending_monitor flag; actual registration happens in
    _process_message AFTER the +OK response is sent to the client,
    avoiding a race where monitor broadcasts arrive before +OK.
    """
    client_handler = (context or {}).get("client_handler")
    if client_handler is None:
        return RESPSerializer.error("no session context")

    if getattr(client_handler, "subscribing", False):
        return RESPSerializer.error(
            "cannot enter MONITOR while in subscriber mode")

    from .server import get_server
    server = get_server()
    if server is None:
        return RESPSerializer.error("server not available")

    # Deferred: actual registration in _process_message after response is sent
    client_handler._pending_monitor = True
    return RESPSerializer.simple_string("OK")


async def handle_subscribe(args: list[str], context: dict = None) -> bytes:
    """Handle SUBSCRIBE channel [channel ...] — enter subscriber mode.

    Response per channel (Redis format):
        *3\r\n$9\r\nsubscribe\r\n$N\r\nchannel\r\n:count\r\n
    """
    client_handler = (context or {}).get("client_handler")
    if client_handler is None:
        return RESPSerializer.error("no session context")

    if getattr(client_handler, "monitoring", False):
        return RESPSerializer.error(
            "cannot SUBSCRIBE while in monitor mode")

    if len(args) < 1:
        return RESPSerializer.error(
            "wrong number of arguments for 'SUBSCRIBE' command")

    bus = get_event_bus()

    # Build combined response for all channels
    response = b""
    for channel in args:
        if not is_valid_channel(channel):
            return RESPSerializer.error(
                f"invalid channel '{channel}', "
                f"valid: {', '.join(sorted(VALID_CHANNELS))} "
                f"(supports glob filter, e.g. kv:alert:*)")
        bus.subscribe(client_handler, channel)
        # Redis SUBSCRIBE response: ["subscribe", channel, sub_count]
        total = len(bus.subscriber_channels(client_handler))
        response += RESPSerializer.array(["subscribe", channel, total])

    # Enter subscriber mode
    client_handler.subscribing = True
    return response


async def handle_unsubscribe(args: list[str], context: dict = None) -> bytes:
    """Handle UNSUBSCRIBE [channel ...] — unsubscribe from channels.

    Without arguments, unsubscribes from all channels.
    If no subscriptions remain, exits subscriber mode.
    """
    client_handler = (context or {}).get("client_handler")
    if client_handler is None:
        return RESPSerializer.error("no session context")

    bus = get_event_bus()

    response = b""

    if not args:
        # Unsubscribe from all
        channels = bus.subscriber_channels(client_handler)
        if not channels:
            # Already unsubscribed from everything
            response = RESPSerializer.array(["unsubscribe", None, 0])
        else:
            for channel in channels:
                bus.unsubscribe(client_handler, channel)
                remaining = len(bus.subscriber_channels(client_handler))
                response += RESPSerializer.array(
                    ["unsubscribe", channel, remaining])
    else:
        for channel in args:
            bus.unsubscribe(client_handler, channel)
            remaining = len(bus.subscriber_channels(client_handler))
            response += RESPSerializer.array(
                ["unsubscribe", channel, remaining])

    # Exit subscriber mode if no subscriptions remain
    if not bus.subscriber_channels(client_handler):
        client_handler.subscribing = False

    return response


# Alias System (spec §6.6)




# -- JOURNAL command (spec §6.1) --

async def handle_journal(args: list[str], context: dict = None) -> bytes:
    """Handle JOURNAL [count | +offset [count] | ALL | CLEAR] [REL].

    JOURNAL           → last 10 entries
    JOURNAL 50        → last 50 entries
    JOURNAL +1        → from first entry to end (0-based: +1 = offset 0)
    JOURNAL +20       → from 20th entry to end
    JOURNAL +1 10     → first 10 entries
    JOURNAL ALL       → all entries
    JOURNAL CLEAR     → clear journal, return count cleared
    JOURNAL 20 REL    → last 20 with relative timestamps (delta between commands)
    """
    journal = get_journal()

    # Check for REL flag (last argument)
    rel = False
    if args and args[-1].upper() == "REL":
        rel = True
        args = args[:-1]

    if not args:
        entries = journal.tail(10)
    elif args[0].upper() == "ALL":
        entries = journal.all()
    elif args[0].upper() == "CLEAR":
        count = journal.clear()
        return RESPSerializer.integer(count)
    elif args[0].startswith("+"):
        # tail -n +N style: from position N (1-based, like tail)
        try:
            offset = int(args[0][1:]) - 1  # convert 1-based to 0-based
            if offset < 0:
                offset = 0
        except ValueError:
            return RESPSerializer.error("invalid offset")
        count = None
        if len(args) > 1:
            try:
                count = int(args[1])
                if count < 0:
                    return RESPSerializer.error("count must be positive")
            except ValueError:
                return RESPSerializer.error("invalid count")
        entries = journal.head(offset, count)
    else:
        try:
            count = int(args[0])
            if count < 0:
                return RESPSerializer.error("count must be positive")
        except ValueError:
            return RESPSerializer.error(
                "usage: JOURNAL [count | +offset [count] | ALL | CLEAR] [REL]")
        entries = journal.tail(count)

    # Format output
    if rel and entries:
        result = [entries[0].to_str_rel(entries[0].timestamp)]
        for i in range(1, len(entries)):
            result.append(entries[i].to_str_rel(entries[i - 1].timestamp))
        return RESPSerializer.array(result)
    return RESPSerializer.array([e.to_str() for e in entries])


# -- KGETALL command --

async def handle_getall(args: list[str], context: dict = None) -> bytes:
    """Handle KGETALL [prefix] — get all key-value pairs.

    KGETALL            → all client keys (excludes reserved)
    KGETALL alert:     → keys starting with 'alert:'

    Returns flat array [key1, val1, key2, val2, ...] like Redis HGETALL.
    """
    store = get_store()
    prefix = args[0] if args else None

    result = []
    for k, v in store._data.items():
        if store._is_reserved(k):
            continue
        if prefix and not k.startswith(prefix):
            continue
        result.append(k)
        result.append(v)

    return RESPSerializer.array(result)


# -- MEAS commands --

def _meas_to_json(meas) -> str:
    """Serialize MeasValue to JSON string."""
    return json.dumps({"value": meas.value, "ts": meas.ts, "status": meas.status},
                      separators=(',', ':'))


async def handle_meas_get(args: list[str], context: dict = None) -> bytes:
    """Handle MGET instrument resource."""
    if len(args) < 2:
        return RESPSerializer.error(
            "wrong number of arguments for 'MGET' command")

    instrument, resource = args[0], args[1]
    store = get_store()
    meas = store.get_meas(instrument, resource)
    if meas is None:
        return RESPSerializer.null()
    return RESPSerializer.bulk_string(_meas_to_json(meas))


async def handle_meas_getall(args: list[str], context: dict = None) -> bytes:
    """Handle MGETALL [instrument] — get all MEAS values.

    Returns flat array [key1, json1, key2, json2, ...].
    Keys are displayed without the '_meas:' prefix.
    """
    store = get_store()
    instrument = args[0] if args else None
    entries = store.get_all_meas(instrument)

    result = []
    for display_key, meas in entries:
        result.append(display_key)
        result.append(_meas_to_json(meas))
    return RESPSerializer.array(result)


async def handle_meas_keys(args: list[str], context: dict = None) -> bytes:
    """Handle MKEYS [instrument] — list MEAS keys."""
    store = get_store()
    instrument = args[0] if args else None
    keys = store.get_meas_keys(instrument)
    return RESPSerializer.array(keys)


# Global dispatcher instance
dispatcher = CommandDispatcher()

# Register server commands (no prefix — subcommands for CLIENT/COMMAND/DRIVER)
dispatcher.register("PING", handle_ping)
dispatcher.register("SHUTDOWN", handle_shutdown)
dispatcher.register("COMMAND LIST", handle_command)
dispatcher.register("INFO", handle_info)
dispatcher.register("TIME", handle_time)
dispatcher.register("CLIENT ID", handle_clientid)
dispatcher.register("CLIENT LIST", handle_clientlist)
dispatcher.register("CLIENT NAME", handle_clientname)
dispatcher.register("MONITOR", handle_monitor)
dispatcher.register("SUBSCRIBE", handle_subscribe)
dispatcher.register("UNSUBSCRIBE", handle_unsubscribe)
dispatcher.register("JOURNAL", handle_journal)

# Register KV commands (spec §6.2) — K prefix
dispatcher.register("KSET", handle_set)
dispatcher.register("KGET", handle_get)
dispatcher.register("KMGET", handle_kmget)
dispatcher.register("KMSET", handle_mset)
dispatcher.register("KDEL", handle_del)
dispatcher.register("KEXISTS", handle_exists)
dispatcher.register("KKEYS", handle_keys)
dispatcher.register("KDBSIZE", handle_dbsize)
dispatcher.register("KFLUSH", handle_flushdb)
dispatcher.register("KGETALL", handle_getall)

# Register bench commands — B prefix
dispatcher.register("BINFO", handle_bench_info)
dispatcher.register("BTAKE", handle_bench_take)
dispatcher.register("BRELEASE", handle_bench_release)
dispatcher.register("BSAFE", handle_bench_safe)
dispatcher.register("BCLEAR", handle_bench_clear)

# Register instrument commands — I prefix
dispatcher.register("IADD", handle_instrument_add)
dispatcher.register("IREMOVE", handle_instrument_remove)
dispatcher.register("IINIT", handle_instrument_init)
dispatcher.register("IRECONNECT", handle_instrument_reconnect)
dispatcher.register("ISAFE", handle_instrument_safe)
dispatcher.register("ILIST", handle_instrument_list)
dispatcher.register("IRESOURCES", handle_instrument_resources)
dispatcher.register("IWAIT", handle_instrument_wait)
dispatcher.register("IWATCH", handle_watch)
dispatcher.register("IUNWATCH", handle_unwatch)
dispatcher.register("IWATCHES", handle_watches)
dispatcher.register("DRIVER LIST", handle_driver_list)

# Register resource commands (spec §6.4) — I prefix
dispatcher.register("IREAD", handle_read)
dispatcher.register("IWRITE", handle_write)
dispatcher.register("IRAW", handle_raw)
dispatcher.register("IMREAD", handle_readmulti)
dispatcher.register("ILOAD", handle_load)
dispatcher.register("ISAVE", handle_save)

# Register MEAS commands
dispatcher.register("MGET", handle_meas_get)
dispatcher.register("MGETALL", handle_meas_getall)
dispatcher.register("MKEYS", handle_meas_keys)
