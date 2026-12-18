# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""Instrument registry and the bench.

One thing is taken and released: the whole bench. Whoever holds it is the
controller, and only the controller commands the instruments. There are no
per-instrument locks and no owners per instrument.

An instrument has two states: OK, or FAULT with the reason. A timeout, a lost
connection, an unexpected driver exception or a failed safe state give FAULT;
the only way out is reconnect(). An error answered by the instrument (unknown
resource, value refused) is just an error: the instrument stays OK.

Driver calls are offloaded to a thread with a watchdog timeout, one at a time
per instrument.
"""

from __future__ import annotations
import asyncio
import collections
import importlib.util
import logging
import time
from enum import Enum
from dataclasses import dataclass, field
from .base_driver import BaseDriver, DriverError, TransportTimeout
from .journal import get_journal

logger = logging.getLogger(__name__)


class InstrumentState(Enum):
    """The two states of an instrument."""
    OK = "OK"            # answers
    FAULT = "FAULT"      # does not: every command is refused until IRECONNECT


@dataclass
class Instrument:
    """A physical instrument instance with state."""
    name: str
    driver: BaseDriver
    driver_path: str
    connect_config: dict
    transport_opts: dict = field(default_factory=dict)
    state: InstrumentState = InstrumentState.OK
    fault_reason: str = ""
    resources: list[str] = field(default_factory=list)
    total_calls: int = 0
    total_errors: int = 0
    response_times: collections.deque = field(default=None)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def __post_init__(self):
        if self.response_times is None:
            self.response_times = collections.deque(maxlen=1000)

    @property
    def mean_response_ms(self) -> float:
        if not self.response_times:
            return 0.0
        return sum(self.response_times) / len(self.response_times) * 1000

    @property
    def is_source(self) -> bool:
        """True if the driver declares that the instrument powers the bench."""
        return bool(getattr(self.driver, "SAFE_STATE_CRITICAL", False))


@dataclass
class Bench:
    """Who commands the bench, and how it was lost the last time."""
    owner: int | None = None       # session id of the controller
    since: float = 0.0
    last_loss: dict | None = None  # {"cause", "ts", "session", "not_safe": [...]}


class DriverModule:
    """A loaded driver Python module (reusable across instruments)."""

    def __init__(self, path: str, driver_class: type[BaseDriver]):
        self.path = path
        self.driver_class = driver_class


class InstrumentRegistry:
    """Registry for all instruments and loaded driver modules."""

    # Slow operations (init, configure, reset, load, save) get a longer timeout
    SLOW_TIMEOUT_MULTIPLIER = 12  # 5s * 12 = 60s default

    def __init__(self, driver_timeout: float = 5.0):
        self.bench = Bench()
        self._telling: set[asyncio.Task] = set()   # event tasks in flight
        self._instruments: dict[str, Instrument] = {}
        self._driver_modules: dict[str, DriverModule] = {}  # path -> module
        self._driver_timeout = driver_timeout
        self._slow_timeout = driver_timeout * self.SLOW_TIMEOUT_MULTIPLIER

    def _is_file_path(self, name: str) -> bool:
        """Check if name looks like a file path (vs a bundled driver name)."""
        return '/' in name or '\\' in name or name.endswith('.py')

    def _load_driver_module(self, name: str) -> DriverModule:
        """Load driver module by name or file path, caching by key.

        Short name (e.g. 'dryrun') → bundled driver from testcore.drivers.<name>
        File path (e.g. './my_driver.py') → loaded via importlib from file
        """
        if name in self._driver_modules:
            return self._driver_modules[name]

        if self._is_file_path(name):
            driver_class = self._load_from_file(name)
        else:
            from .drivers import resolve_driver
            driver_class = resolve_driver(name)

        dm = DriverModule(name, driver_class)
        self._driver_modules[name] = dm
        return dm

    def _load_from_file(self, path: str) -> type[BaseDriver]:
        """Load a driver class from a Python file path."""
        try:
            spec = importlib.util.spec_from_file_location("driver_module", path)
            if spec is None or spec.loader is None:
                raise DriverError(f"cannot load module from {path}")

            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except DriverError:
            raise
        except Exception as e:
            raise DriverError(f"cannot load module from {path}: {e}")

        # The driver is the class defined in the file: a base class it
        # imports (ScpiDriver, another driver) is not
        found = [attr for attr in vars(module).values()
                 if isinstance(attr, type) and issubclass(attr, BaseDriver)
                 and attr.__module__ == module.__name__]
        if len(found) == 1:
            return found[0]
        if not found:
            raise DriverError(f"no BaseDriver subclass defined in {path}")
        raise DriverError(
            f"more than one driver class defined in {path}: "
            + ", ".join(sorted(c.__name__ for c in found)))

    def add(self, name: str, driver_name: str,
            address: str | None = None,
            config: dict | None = None,
            transport_opts: dict | None = None) -> Instrument:
        """Add instrument (IADD): open the transport and connect the driver.

        Args:
            name: Instrument alias (e.g. 'awg', 'scope')
            driver_name: Bundled driver name or file path
            address: Instrument address (VISA, TCP host:port, COM port, or None)
            config: Extra driver-specific settings (merged into connect config)
            transport_opts: Transport overrides (baudrate, timeout, parity, etc.)
        """
        if name in self._instruments:
            raise DriverError(f"instrument '{name}' already exists")

        dm = self._load_driver_module(driver_name)
        driver = dm.driver_class()

        # Build config: driver-specific settings + transport from address
        connect_config = dict(config) if config else {}
        if address:
            from .transport import resolve_transport
            connect_config["address"] = address
            connect_config["transport"] = resolve_transport(
                address, **(transport_opts or {}))

        driver.connect(connect_config)

        inst = Instrument(
            name=name,
            driver=driver,
            driver_path=driver_name,
            connect_config=connect_config,
            transport_opts=dict(transport_opts) if transport_opts else {},
        )
        self._describe(inst)
        self._instruments[name] = inst
        return inst

    @staticmethod
    def _describe(inst: Instrument) -> None:
        """Ask the driver for the parameters of the instrument, once, when it
        is connected.

        IRESOURCES answers from here: whoever only observes never makes
        traffic towards an instrument.
        """
        try:
            inst.resources = list(inst.driver.discover())
        except Exception as e:
            logger.warning(f"{inst.name}: resource list not available: {e}")
            inst.resources = []

    async def remove(self, name: str) -> None:
        """Remove instrument (IREMOVE): safe state, then disconnect.

        A failed safe state does not keep the instrument on the bench: it is
        logged, and the instrument is removed anyway.
        """
        inst = self._get(name)
        try:
            await self.safe(name)
        except FaultError as e:
            logger.warning(f"safe_state failed during remove of {name}: {e}")
        try:
            inst.driver.disconnect()
        except Exception as e:
            logger.warning(f"disconnect failed during remove of {name}: {e}")
        del self._instruments[name]

    # -- The bench -----------------------------------------------------

    def take(self, session_id: int) -> None:
        """Take the bench (BTAKE). Refused while another session holds it."""
        bench = self.bench
        if bench.owner is not None and bench.owner != session_id:
            raise LockedError(f"bench in use by session {bench.owner}")
        if bench.owner is None:
            bench.owner = session_id
            bench.since = time.time()

    async def lose_bench(self, cause: str,
                         name: str = "") -> list[tuple[str, str]]:
        """The controller is gone, or has finished: make everything safe and
        free the bench. One rule, whatever the cause.

        Every instrument gets its safe state (sources switched off, analysis
        instruments reset), in the order of the bench. A failure does not
        keep the bench: it is recorded, and whoever takes the bench next
        sees it. Returns [(name, error)] for what could not be made safe.
        """
        session = self.bench.owner
        failed = []
        for inst_name in list(self._instruments):
            try:
                await self.safe(inst_name)
            except FaultError as e:
                failed.append((inst_name, str(e)))
        self.bench.owner = None
        self.bench.last_loss = {
            "cause": cause,
            "ts": time.time(),
            "session": session,
            "name": name,
            "not_safe": [n for n, _ in failed],
        }
        if failed:
            logger.error(
                f"Bench lost ({cause}); NOT safe: "
                f"{', '.join(n for n, _ in failed)}")
        else:
            logger.info(f"Bench lost ({cause}); every instrument made safe")
        return failed

    # -- Driver calls --------------------------------------------------

    def _fault(self, inst: Instrument, reason: str) -> None:
        """The instrument no longer answers as it should."""
        inst.state = InstrumentState.FAULT
        inst.fault_reason = reason
        inst.total_errors += 1
        logger.error(f"FAULT on {inst.name}: {reason}")
        get_journal().fact(f"FAULT {inst.name}: {reason}")
        from .events import publish_instrument_event
        try:
            task = asyncio.get_running_loop().create_task(
                publish_instrument_event("FAULT", inst.name, reason=reason))
        except RuntimeError:
            return      # no loop (called from a synchronous test)
        self._telling.add(task)
        task.add_done_callback(self._telling.discard)

    async def _call_driver(self, inst: Instrument, func, *args,
                           timeout: float | None = None):
        """Execute a synchronous driver call in a thread with watchdog timeout.

        If the timeout fires, or the transport gives up waiting, the
        instrument goes to FAULT.

        The per-instrument lock (inst._lock) serializes all transport access —
        client commands, watch reads and guard actions — because transports
        (VISA, socket, serial) are not thread safe.

        Args:
            timeout: Override timeout in seconds. Defaults to _driver_timeout.
        """
        t = timeout if timeout is not None else self._driver_timeout
        async with inst._lock:
            call = await _in_thread(func, *args, timeout=t)
            if not call.done():
                self._fault(inst, f"no answer within {t:g} s "
                                  f"({func.__name__})")
                raise DriverError(f"driver timeout ({t}s) → FAULT")
            try:
                return call.result()
            except TransportTimeout as e:
                # The transport gave up waiting before the watchdog did: same
                # meaning, same outcome
                self._fault(inst, f"no answer ({e})")
                raise DriverError(f"driver timeout ({e}) → FAULT")

    async def _tracked_call(self, inst: Instrument, func, *args,
                            timeout=None):
        """Call a driver method with timing and error tracking.

        A DriverError is an answer of the instrument: it stays OK. Anything
        else is unexpected: FAULT.
        """
        start = time.perf_counter()
        try:
            result = await self._call_driver(inst, func, *args,
                                             timeout=timeout)
            inst.total_calls += 1
            inst.response_times.append(time.perf_counter() - start)
            return result
        except DriverError:
            if inst.state == InstrumentState.OK:
                inst.total_errors += 1
            raise
        except Exception as e:
            self._fault(inst, str(e) or type(e).__name__)
            raise DriverError(str(e))

    async def init_instrument(self, name: str,
                              config_path: str | None = None,
                              selftest: bool = False) -> None:
        """Initialize the instrument (IINIT). A command, not a state to go
        through: an instrument can be read without it."""
        inst = self._get(name)
        self._check_ok(inst)
        if config_path:
            await self._tracked_call(inst, inst.driver.configure, config_path,
                                     timeout=self._slow_timeout)
        await self._tracked_call(inst, inst.driver.init, selftest,
                                 timeout=self._slow_timeout)
        inst.resources = await self._tracked_call(inst, inst.driver.discover)

    async def reconnect(self, name: str) -> None:
        """Close and reopen the connection (IRECONNECT). The way out of FAULT."""
        inst = self._get(name)

        def reopen():
            try:
                inst.driver.disconnect()
            except Exception as e:
                logger.warning(
                    f"disconnect failed during reconnect of {name}: {e}")
            # The old transport was closed: a new one from the same address
            address = inst.connect_config.get("address")
            if address:
                from .transport import resolve_transport
                inst.connect_config["transport"] = resolve_transport(
                    address, **inst.transport_opts)
            inst.driver.connect(inst.connect_config)
            self._describe(inst)

        async with inst._lock:
            call = await _in_thread(reopen, timeout=self._slow_timeout)
            if not call.done():
                self._fault(inst, "reconnect failed: no answer")
                raise DriverError(f"{name} reconnect failed: no answer")
            try:
                call.result()
            except Exception as e:
                self._fault(inst, f"reconnect failed: {e}")
                raise DriverError(f"{name} reconnect failed: {e}")
            inst.state = InstrumentState.OK
            inst.fault_reason = ""

    async def safe(self, name: str) -> None:
        """Put one instrument in its safe state (ISAFE, BSAFE, losing the bench).

        Goes through _call_driver(): it waits for the exchange in progress on
        that instrument and runs in a thread, so a watch guard can use it
        while the controller is busy elsewhere.

        A failure means the instrument is NOT safe: FAULT and FaultError.
        """
        inst = self._get(name)
        try:
            await self._call_driver(inst, inst.driver.safe_state)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if inst.state == InstrumentState.OK:
                self._fault(inst, f"safe state failed: {e}")
            raise FaultError(
                f"{name} safe_state failed: {e}; use IRECONNECT")

    def sources(self) -> list[str]:
        """Source instruments, in the order they were added to the bench.

        The order is the shutdown order: the bench file lists them on purpose
        (on an amplifier: RF first, then drain, then gate).
        """
        return [name for name, inst in self._instruments.items()
                if inst.is_source]

    async def safe_sources(self) -> list[tuple[str, str]]:
        """Switch off every source (BSAFE). Analysis instruments are not
        touched. Every source is attempted; returns [(name, error)] for those
        that could not be made safe.
        """
        failed = []
        for name in self.sources():
            try:
                await self.safe(name)
            except FaultError as e:
                failed.append((name, str(e)))
        return failed

    async def read(self, name: str, resource: str) -> str:
        """Read resource value."""
        inst = self._get(name)
        self._check_ok(inst)
        return await self._tracked_call(inst, inst.driver.read, resource)

    async def write(self, name: str, resource: str, value: str) -> None:
        """Write resource value."""
        inst = self._get(name)
        self._check_ok(inst)
        await self._tracked_call(inst, inst.driver.write, resource, value)

    async def passthrough(self, name: str, command: str) -> str:
        """Raw command passthrough."""
        inst = self._get(name)
        self._check_ok(inst)
        return await self._tracked_call(inst, inst.driver.passthrough, command)

    async def save(self, name: str, target: str, file_path: str) -> str:
        """Save data from instrument to file."""
        inst = self._get(name)
        self._check_ok(inst)
        return await self._tracked_call(
            inst, inst.driver.save, target, file_path,
            timeout=self._slow_timeout)

    async def load(self, name: str, target: str, file_path: str) -> str:
        """Load data from file into instrument."""
        inst = self._get(name)
        self._check_ok(inst)
        return await self._tracked_call(
            inst, inst.driver.load, target, file_path,
            timeout=self._slow_timeout)

    async def wait_complete(self, name: str) -> None:
        """Wait for pending operations to complete (IWAIT)."""
        inst = self._get(name)
        self._check_ok(inst)
        await self._tracked_call(inst, inst.driver.wait_complete,
                                 timeout=self._slow_timeout)

    def get(self, name: str) -> Instrument:
        """Get instrument by name."""
        return self._get(name)

    def list_instruments(self) -> list[str]:
        """List all instrument names."""
        return sorted(self._instruments.keys())

    def list_drivers(self) -> list[str]:
        """List all loaded driver names (short names for bundled, paths for external)."""
        return sorted(self._driver_modules.keys())

    @staticmethod
    def list_bundled_drivers() -> list[str]:
        """List available bundled driver names (folder names under testcore/drivers/)."""
        from .drivers import list_bundled
        return list_bundled()

    def _get(self, name: str) -> Instrument:
        inst = self._instruments.get(name)
        if inst is None:
            raise DriverError(f"instrument '{name}' not found")
        return inst

    def _check_ok(self, inst: Instrument) -> None:
        if inst.state == InstrumentState.FAULT:
            raise FaultError(
                f"{inst.name} is FAULT ({inst.fault_reason}): use IRECONNECT")


async def _in_thread(func, *args, timeout: float) -> asyncio.Future:
    """Run a blocking driver call in a thread and wait for it, at most
    `timeout` seconds. Returns the call: not done() means no answer in time.

    If whoever asked is cancelled (a watch that was stopped) while the thread
    is still talking to the instrument, the cancellation waits until that
    exchange is over: the caller holds the lock of the instrument, and the
    next exchange (the safe state, when the bench is lost) must not mix its
    answers with this one.

    Never asyncio.wait_for here or anywhere in the server: before Python 3.12
    it returns the result and swallows the cancellation of its caller when
    the call ends in the same moment, and a watch stopped in that moment went
    on reading. asyncio.wait always lets the cancellation through.
    """
    call = asyncio.ensure_future(asyncio.to_thread(func, *args))
    call.add_done_callback(_ignore_late_result)
    try:
        await asyncio.wait({call}, timeout=timeout)
    except asyncio.CancelledError:
        await asyncio.wait({call}, timeout=timeout)
        raise
    return call


def _ignore_late_result(call: asyncio.Future) -> None:
    """A driver call that ends after nobody waits for it any more (timeout,
    cancellation): take its exception, so that asyncio does not report it."""
    if not call.cancelled():
        call.exception()


class IdleError(Exception):
    """Nobody holds the bench. Returns -IDLE to client."""
    pass


class LockedError(Exception):
    """Another session holds the bench. Returns -LOCKED to client."""
    pass


class FaultError(Exception):
    """Instrument in FAULT, or not made safe. Returns -FAULT to client."""
    pass


# Global singleton
_registry: InstrumentRegistry | None = None


def get_registry(driver_timeout: float | None = None) -> InstrumentRegistry:
    """Get global instrument registry.

    Args:
        driver_timeout: Watchdog timeout in seconds (only used on first call).
    """
    global _registry
    if _registry is None:
        _registry = InstrumentRegistry(
            driver_timeout=driver_timeout or 5.0)
    return _registry
