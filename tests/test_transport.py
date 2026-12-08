# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""Transports: every wait for a response has a timeout, on every kind of connection.

A transport that waits forever freezes the driver thread (and the whole server when the call is
made from the event loop). When the instrument does not answer, the transport raises
TransportTimeout; the registry turns it into UNRESPONSIVE, like its own watchdog.
"""

import socket
import sys
import threading
import time
import types

import pytest

from testcore.base_driver import DriverError, TransportTimeout
from testcore.commands import handle_lock, handle_instrument_init, handle_read
from testcore.instruments import get_registry, InstrumentState
from testcore.transport import SocketTransport, SerialTransport, VisaTransport, Transport


# ---------------------------------------------------------------------------
# A scriptable fake instrument on a real local socket
# ---------------------------------------------------------------------------

class FakeInstrument:
    """Answers the first `answers` commands with a line, then goes silent or closes."""

    def __init__(self, answers=1, then="silent"):
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.answers, self.then = answers, then
        self.received = []
        self._stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        conn, _ = self.srv.accept()
        conn.settimeout(0.05)
        buf = b""
        answered = 0
        while not self._stop.is_set():
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, _, buf = buf.partition(b"\n")
                cmd = line.decode()
                self.received.append(cmd)
                if answered < self.answers:
                    if cmd.endswith("?"):
                        answered += 1
                        conn.sendall(b"REPLY\n")
                elif self.then == "close":
                    conn.close()
                    return
        try:
            conn.close()
        except OSError:
            pass

    def close(self):
        self._stop.set()
        self.srv.close()


@pytest.fixture
def instrument():
    made = []

    def make(**kw):
        inst = FakeInstrument(**kw)
        made.append(inst)
        return inst
    yield make
    for inst in made:
        inst.close()


# ---------------------------------------------------------------------------
# SocketTransport
# ---------------------------------------------------------------------------

class TestSocketTransport:

    def test_timeout_survives_a_query(self, instrument):
        """Flushing the receive buffer must not remove the socket timeout."""
        t = SocketTransport("127.0.0.1", instrument(answers=5).port, timeout=1.5)
        assert t.get_timeout() == 1.5
        assert t.query("*IDN?") == "REPLY"
        assert t.get_timeout() == 1.5
        assert t.query("*IDN?") == "REPLY"
        assert t.get_timeout() == 1.5
        t.close()

    def test_silent_instrument_times_out(self, instrument):
        t = SocketTransport("127.0.0.1", instrument(answers=1).port, timeout=0.5)
        assert t.query("*IDN?") == "REPLY"
        t0 = time.monotonic()
        with pytest.raises(TransportTimeout, match=r"\*OPC\?"):
            t.query("*OPC?")
        assert 0.4 < time.monotonic() - t0 < 2.0
        t.close()

    def test_connection_closed_is_an_error_not_an_empty_answer(self, instrument):
        """A connection error (OSError), not a DriverError: the registry turns it into FAULT,
        which is what leads to IRESET and a reconnection."""
        t = SocketTransport("127.0.0.1", instrument(answers=0, then="close").port, timeout=1.0)
        t0 = time.monotonic()
        with pytest.raises(OSError) as exc:
            t.query("*IDN?")
        assert not isinstance(exc.value, DriverError)
        assert time.monotonic() - t0 < 2.0
        t.close()

    def test_query_after_the_peer_closed_does_not_spin(self, instrument):
        """The flush loop must stop when the connection is closed (recv returns b'')."""
        inst = instrument(answers=0, then="close")
        t = SocketTransport("127.0.0.1", inst.port, timeout=1.0)
        with pytest.raises(OSError):
            t.query("*IDN?")
        t0 = time.monotonic()
        with pytest.raises(OSError):
            t.query("*IDN?")
        assert time.monotonic() - t0 < 2.0
        t.close()

    def test_temporary_timeout_is_restored(self, instrument):
        t = SocketTransport("127.0.0.1", instrument(answers=1).port, timeout=5.0)
        t.query("*IDN?")
        with t.temporary_timeout(0.3):
            assert t.get_timeout() == 0.3
            t0 = time.monotonic()
            with pytest.raises(TransportTimeout):
                t.query("*OPC?")
            assert time.monotonic() - t0 < 1.5
        assert t.get_timeout() == 5.0
        t.close()


# ---------------------------------------------------------------------------
# SerialTransport (pyserial replaced by a fake module)
# ---------------------------------------------------------------------------

class FakeSerialPort:
    def __init__(self, port=None, baudrate=9600, timeout=None, write_timeout=None, **kw):
        self.timeout, self.write_timeout = timeout, write_timeout
        self.written, self.reply = [], b""
        self.write_raises = None

    def write(self, data):
        if self.write_raises:
            raise self.write_raises
        self.written.append(data)

    def readline(self):
        return self.reply

    def close(self):
        pass


@pytest.fixture
def fake_serial(monkeypatch):
    mod = types.ModuleType("serial")

    class SerialTimeoutException(Exception):
        pass
    mod.Serial = FakeSerialPort
    mod.SerialTimeoutException = SerialTimeoutException
    monkeypatch.setitem(sys.modules, "serial", mod)
    return mod


class TestSerialTransport:

    def test_read_and_write_timeouts_are_set(self, fake_serial):
        t = SerialTransport("COM9", timeout=3.0)
        assert t._ser.timeout == 3.0
        assert t._ser.write_timeout == 3.0             # a blocked write must not hang
        assert t.get_timeout() == 3.0

    def test_no_response_is_a_timeout_not_an_empty_string(self, fake_serial):
        t = SerialTransport("COM9", timeout=0.1)
        t._ser.reply = b""                              # readline timed out
        with pytest.raises(TransportTimeout, match=r"MEAS\?"):
            t.query("MEAS?")

    def test_answer_is_returned(self, fake_serial):
        t = SerialTransport("COM9")
        t._ser.reply = b"1.234\r\n"
        assert t.query("MEAS?") == "1.234"
        assert t._ser.written == [b"MEAS?\n"]

    def test_answer_without_newline_is_still_returned(self, fake_serial):
        """Instruments ending the line with CR only: readline returns at the timeout."""
        t = SerialTransport("COM9")
        t._ser.reply = b"1.234\r"
        assert t.query("MEAS?") == "1.234"

    def test_blocked_write_is_a_timeout(self, fake_serial):
        t = SerialTransport("COM9", timeout=0.1)
        t._ser.write_raises = fake_serial.SerialTimeoutException("Write timeout")
        with pytest.raises(TransportTimeout):
            t.send("OUTP OFF")

    def test_set_timeout_sets_read_and_write(self, fake_serial):
        t = SerialTransport("COM9", timeout=5.0)
        with t.temporary_timeout(2.0):
            assert t._ser.timeout == 2.0 and t._ser.write_timeout == 2.0
        assert t._ser.timeout == 5.0 and t._ser.write_timeout == 5.0


# ---------------------------------------------------------------------------
# VisaTransport (resource manager replaced by a fake)
# ---------------------------------------------------------------------------

pyvisa = pytest.importorskip("pyvisa")


class FakeVisaResource:
    def __init__(self):
        self.timeout = None
        self.raises = None
        self.written = []

    def write(self, cmd):
        if self.raises:
            raise self.raises
        self.written.append(cmd)

    def query(self, cmd):
        if self.raises:
            raise self.raises
        return "REPLY"

    def close(self):
        pass


@pytest.fixture
def fake_visa(monkeypatch):
    res = FakeVisaResource()

    class RM:
        def open_resource(self, address):
            return res
    monkeypatch.setattr(pyvisa, "ResourceManager", lambda *a, **k: RM())
    return res


class TestVisaTransport:

    def test_timeout_in_seconds(self, fake_visa):
        t = VisaTransport("GPIB0::22::INSTR", timeout=5000)
        assert fake_visa.timeout == 5000
        assert t.get_timeout() == 5.0
        with t.temporary_timeout(2.0):
            assert fake_visa.timeout == 2000
        assert fake_visa.timeout == 5000

    def test_visa_timeout_becomes_transport_timeout(self, fake_visa):
        t = VisaTransport("GPIB0::22::INSTR")
        fake_visa.raises = pyvisa.errors.VisaIOError(pyvisa.constants.StatusCode.error_timeout)
        with pytest.raises(TransportTimeout, match=r"\*OPC\?"):
            t.query("*OPC?")
        with pytest.raises(TransportTimeout):
            t.send("*RST")

    def test_other_visa_errors_are_not_timeouts(self, fake_visa):
        t = VisaTransport("GPIB0::22::INSTR")
        fake_visa.raises = pyvisa.errors.VisaIOError(pyvisa.constants.StatusCode.error_connection_lost)
        with pytest.raises(pyvisa.errors.VisaIOError):
            t.query("*OPC?")


# ---------------------------------------------------------------------------
# Base class and registry
# ---------------------------------------------------------------------------

class TestTransportBase:

    def test_custom_transport_without_timeout_support(self):
        """A transport that does not override get/set_timeout still works."""
        class Minimal(Transport):
            def send(self, command): pass
            def query(self, command): return "x"
            def close(self): pass
        t = Minimal()
        assert t.get_timeout() is None
        with t.temporary_timeout(2.0):
            assert t.query("?") == "x"


class TestRegistryMapsTransportTimeout:

    @pytest.fixture(autouse=True)
    def reset(self):
        registry = get_registry()
        for name in list(registry._instruments.keys()):
            try:
                registry.remove(name)
            except Exception:
                pass
        registry._instruments.clear()
        registry._driver_modules.clear()

    @pytest.mark.asyncio
    async def test_transport_timeout_makes_the_instrument_unresponsive(self):
        """Same outcome as the server watchdog: UNRESPONSIVE, not FAULT and not READY."""
        ctx = {"session_id": 1}
        get_registry().add("sim", "dryrun")
        await handle_lock(["sim"], ctx)
        await handle_instrument_init(["sim"], ctx)
        inst = get_registry().get("sim")

        def silent(resource):
            raise TransportTimeout("no response to 'MEAS?' within 5s")
        inst.driver.read = silent
        r = await handle_read(["sim", "VOUT"], ctx)
        assert r.startswith(b"-DRIVER") and b"timeout" in r
        assert inst.state == InstrumentState.UNRESPONSIVE
