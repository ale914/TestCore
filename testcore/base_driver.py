# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""BaseDriver ABC and DriverError (spec §7).

BaseDriver defines the TestCore driver contract.
ScpiDriver extends it with common IEEE 488.2 commands (*IDN?, *RST, etc.)
that all SCPI-compliant instruments share.
"""

from __future__ import annotations
import logging
from abc import ABC, abstractmethod
from contextlib import contextmanager

logger = logging.getLogger(__name__)


class DriverError(Exception):
    """Driver-raised error. Server returns -DRIVER <message>."""
    pass


class TransportTimeout(DriverError):
    """The instrument did not answer within the transport timeout.

    Raised by the transports. The registry treats it like its own watchdog
    timeout: the instrument becomes UNRESPONSIVE.
    """
    pass


class BaseDriver(ABC):
    """Abstract base class for all TestCore drivers.

    A driver is a stateless Python module that can be reused across
    multiple instrument instances of the same type/family.
    """

    # True for instruments that can put energy on the bench (power supplies,
    # generators): their safe state matters, and a failure to reach it must be
    # reported (see safe_state). False for analysis instruments (oscilloscopes,
    # analyzers): there is nothing dangerous to switch off.
    # Shown by IINFO as safe_state:critical / safe_state:best_effort.
    SAFE_STATE_CRITICAL = False

    @abstractmethod
    def connect(self, config: dict) -> None:
        """Thin init: open VISA/TCP connection only.

        Called on INSTRUMENT.ADD. config = parsed JSON (addr, port, etc.).
        Raise DriverError on failure.
        """

    @abstractmethod
    def disconnect(self) -> None:
        """Close connection. Called on INSTRUMENT.REMOVE or server shutdown.

        Must not raise.
        """

    @abstractmethod
    def init(self, selftest: bool = False) -> None:
        """Full instrument initialization (reset to known state).

        Called on INSTRUMENT.INIT. Runs self-test only if selftest=True.
        Raise DriverError on failure.
        """

    @abstractmethod
    def configure(self, config_path: str) -> None:
        """Apply proprietary config file to instrument.

        Called on INSTRUMENT.INIT with config file path.
        Driver reads and interprets the file in its own format.
        Raise DriverError on failure.
        """

    @abstractmethod
    def discover(self) -> list[str]:
        """Return list of available resource names.

        Called after init/configure and on INSTRUMENT.RESOURCES.
        """

    @abstractmethod
    def read(self, resource: str) -> str:
        """Read current value from resource. Return as string.

        Raise DriverError if unknown or hardware error.
        """

    @abstractmethod
    def write(self, resource: str, value: str) -> None:
        """Write value to resource.

        Raise DriverError on failure.
        """

    @abstractmethod
    def passthrough(self, command: str) -> str:
        """Send raw command string to instrument and return response.

        This is the SCPI tunneling escape hatch.
        """

    @abstractmethod
    def load(self, target: str, file_path: str) -> str:
        """Load data from a local file into the instrument.

        Called on ILOAD. The driver reads the file, interprets its format,
        and transfers the data to the instrument. What 'load' means is
        driver-specific:
          - Waveform generator: load CSV of data points as arb waveform
          - Spectrum analyzer: load correction table
          - Power meter: load calibration data

        Args:
            target: Driver-specific destination (e.g. 'CH1:MyWave')
            file_path: Path to the local file to load

        Returns:
            Status string (e.g. 'OK', '1024 points loaded')

        Raise DriverError on failure.
        """

    @abstractmethod
    def save(self, target: str, file_path: str) -> str:
        """Save data from the instrument to a local file.

        Called on ISAVE. The driver retrieves data from the instrument
        and writes it to file_path. What 'save' means is driver-specific:
          - Oscilloscope: save screenshot (PNG/BMP)
          - Spectrum analyzer: save trace data (CSV)
          - Any instrument: save measurement results, calibration, state

        Args:
            target: Driver-specific source (e.g. 'SCREEN', 'TRACE1',
                    'CH1:DATA'). The driver decides which targets it supports.
            file_path: Path to the local file to write

        Returns:
            Status string (e.g. 'OK', '1024 bytes saved', 'screenshot saved')

        Raise DriverError on failure or unsupported target.
        """

    @abstractmethod
    def wait_complete(self) -> None:
        """Block until all pending operations are complete.

        Called on IWAIT. SCPI instruments use *OPC?; other instrument
        types implement their own mechanism.
        Must not raise under normal conditions.
        """

    @abstractmethod
    def safe_state(self) -> None:
        """Put instrument in safe/idle state.

        Called on IUNLOCK, client disconnect, IREMOVE, server shutdown and
        when a watch guard trips.

        There are two kinds of instruments.

        Sources (SAFE_STATE_CRITICAL = True): power supplies, generators,
        anything that drives the bench. Contract:
          - Use dedicated commands that switch the outputs off, not a reset:
            a reset can take many seconds and does more than is needed.
          - Attempt EVERY step, even if an earlier one fails (a failure on
            output 1 must not leave output 2 on).
          - Have the instrument confirm before returning: sending to an
            instrument that no longer answers raises no error by itself.
          - Then raise DriverError describing what could not be done.
            Do not swallow the failure: the exception is the only way the
            server can know the instrument was NOT made safe. It then reports
            FAULT instead of IDLE, and on IUNLOCK keeps the lock so the owner
            can retry. Every caller catches the exception, so raising never
            stops the cleanup of the other instruments.
          - Be quick: use a short timeout.
          ScpiDriver._make_safe(commands) does all of this.

        Analysis instruments (SAFE_STATE_CRITICAL = False): oscilloscopes,
        analyzers. Best effort, e.g. a reset: do not wait for it to complete
        and do not raise, because failing to reset them is not a risk for the
        bench. This is the default of ScpiDriver.
        """

    @abstractmethod
    def info(self) -> dict:
        """Return instrument metadata.

        Required keys: vendor, model, serial, version.
        """


class ScpiDriver(BaseDriver):
    """Base class for SCPI-compliant instrument drivers.

    Provides IEEE 488.2 common commands (*IDN?, *RST, *TST?, *OPC?, *CLS).
    Transport (send/query) is provided by TestCore via config['transport']
    in connect(). Drivers just call self._send() / self._query().
    """

    # Timeout (seconds) in force on the transport of THIS instrument while it is
    # being made safe, instead of the normal transport timeout. Short, because
    # safe_state() runs when something is already going wrong and the server
    # waits for it. A driver whose instrument needs longer can raise it.
    SAFE_STATE_TIMEOUT = 2.0

    def __init__(self):
        self._connected = False
        self._transport = None

    @contextmanager
    def _temporary_timeout(self, seconds: float):
        """Use a different transport timeout inside the block, then restore it.

        Only this instrument's transport is touched. A transport without
        timeout support is left alone.
        """
        t = self._transport
        getter = getattr(t, "get_timeout", None)
        setter = getattr(t, "set_timeout", None)
        if getter is None or setter is None:
            yield
            return
        previous = getter()
        setter(seconds)
        try:
            yield
        finally:
            try:
                setter(previous)
            except Exception:
                pass

    def _make_safe(self, commands: list[str]) -> None:
        """Critical safe state: send the commands and have the instrument confirm.

        For source instruments. Use commands that complete at once (outputs
        off), not *RST: the confirmation must arrive within SAFE_STATE_TIMEOUT.

        Every command is attempted, even if an earlier one fails. If all were
        sent, *OPC? is queried: an answer means the instrument received and
        completed them. Without it a silent instrument would look safe,
        because sending to it raises no error.
        Runs with SAFE_STATE_TIMEOUT. Raises DriverError listing what failed.
        """
        errors = []
        with self._temporary_timeout(self.SAFE_STATE_TIMEOUT):
            for command in commands:
                try:
                    self._send(command)
                except Exception as e:
                    errors.append(f"{command}: {e}")
            if not errors:
                try:
                    if not self._query("*OPC?").strip():
                        errors.append(
                            "no confirmation from the instrument (*OPC? returned nothing)")
                except Exception as e:
                    errors.append(f"no confirmation from the instrument (*OPC?): {e}")
        if errors:
            raise DriverError("; ".join(errors))

    def connect(self, config: dict) -> None:
        """Connect using transport provided by TestCore.

        Raises DriverError if no transport is provided — SCPI drivers
        require a connection (VISA, TCP, or serial).
        """
        self._transport = config.get("transport")
        if self._transport is None:
            raise DriverError(
                "no transport: IADD requires an address for this driver")
        self._connected = True

    def disconnect(self) -> None:
        """Close transport connection."""
        if self._transport is not None:
            try:
                self._transport.close()
            except Exception:
                pass
            self._transport = None
        self._connected = False

    def _send(self, command: str) -> None:
        """Send a SCPI command (no response expected)."""
        if self._transport is None:
            raise DriverError("not connected")
        self._transport.send(command)

    def _query(self, command: str) -> str:
        """Send a SCPI query and return the response string."""
        if self._transport is None:
            raise DriverError("not connected")
        return self._transport.query(command)

    # -- IEEE 488.2 Common Commands --

    def idn(self) -> str:
        """*IDN? — Query instrument identification string."""
        return self._query("*IDN?")

    def rst(self) -> None:
        """*RST — Reset instrument to factory default state."""
        self._send("*RST")

    def cls(self) -> None:
        """*CLS — Clear status registers and error queue."""
        self._send("*CLS")

    def opc(self) -> str:
        """*OPC? — Query operation complete (returns '1' when done)."""
        return self._query("*OPC?")

    def tst(self) -> str:
        """*TST? — Run self-test and return result ('0' = pass)."""
        return self._query("*TST?")

    def error(self) -> str:
        """SYST:ERR? — Query next error from the error queue."""
        return self._query("SYST:ERR?")

    def wait_complete(self) -> None:
        """*OPC? — block until all pending operations complete."""
        self.opc()

    # -- BaseDriver contract: default SCPI implementations --

    def load(self, target: str, file_path: str) -> str:
        """Default: not supported. Override in drivers that support file loading."""
        raise DriverError("load not supported by this driver")

    def save(self, target: str, file_path: str) -> str:
        """Default: not supported. Override in drivers that support file saving."""
        raise DriverError("save not supported by this driver")

    def init(self, selftest: bool = False) -> None:
        """Reset instrument and clear errors. Optionally run self-test."""
        self.rst()
        self.cls()
        if selftest:
            result = self.tst()
            if result.strip() != "0":
                raise DriverError(f"self-test failed: {result}")

    def passthrough(self, command: str) -> str:
        """SCPI tunneling: send raw command, return response if query."""
        if command.rstrip().endswith("?"):
            return self._query(command)
        self._send(command)
        return "OK"

    def safe_state(self) -> None:
        """Best-effort reset (*RST), for instruments whose safe state is not critical.

        The command is sent and nothing else: no confirmation and no waiting,
        because a reset can take many seconds, and no exception if it cannot
        be sent, because an analysis instrument left as it is does not
        endanger the bench.

        A source instrument must NOT rely on this default: its driver sets
        SAFE_STATE_CRITICAL = True and overrides safe_state() with
        self._make_safe([...]) and commands that switch its outputs off.
        """
        try:
            with self._temporary_timeout(self.SAFE_STATE_TIMEOUT):
                self.rst()
        except Exception as e:
            logger.warning(f"safe_state (best effort): *RST not sent: {e}")

    def info(self) -> dict:
        """Parse *IDN? response into vendor/model/serial/version."""
        try:
            idn = self.idn()
            parts = [p.strip() for p in idn.split(",")]
            return {
                "vendor": parts[0] if len(parts) > 0 else "unknown",
                "model": parts[1] if len(parts) > 1 else "unknown",
                "serial": parts[2] if len(parts) > 2 else "unknown",
                "version": parts[3] if len(parts) > 3 else "unknown",
            }
        except Exception:
            return {
                "vendor": "unknown", "model": "unknown",
                "serial": "unknown", "version": "unknown",
            }
