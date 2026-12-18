# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""AsyncIO-based TCP server with multi-client support."""

from __future__ import annotations
import asyncio
import logging
import time
from typing import Optional
from .protocol import RESPParser, RESPProtocolError
from .commands import dispatcher
from .instruments import get_registry

logger = logging.getLogger(__name__)

# Server singleton
_server: TestCoreServer | None = None


def get_server() -> TestCoreServer | None:
    """Get global server instance (None if not started)."""
    return _server


class ClientHandler:
    """Handles individual client connection."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        client_id: int
    ):
        self.reader = reader
        self.writer = writer
        self.client_id = client_id
        self.parser = RESPParser()
        self.running = True
        self.connect_time: float = time.time()
        self.name: str | None = None
        self.cmd_count: int = 0
        self.monitoring: bool = False
        self.subscribing: bool = False

        # Get client address
        peername = writer.get_extra_info('peername')
        self.address = f"{peername[0]}:{peername[1]}" if peername else "unknown"

        logger.info(f"Client {client_id} connected from {self.address}")

    async def _publish_connect_event(self):
        """Publish session connect event."""
        from .events import publish_session_event
        await publish_session_event(
            "connect", self.client_id, address=self.address)

    async def handle(self):
        """Main client handling loop."""
        try:
            await self._publish_connect_event()
            while self.running:
                # Read data from client
                data = await self.reader.read(4096)

                if not data:
                    # Client disconnected
                    logger.info(f"Client {self.client_id} disconnected")
                    break

                # Parse RESP messages
                try:
                    messages = self.parser.feed(data)
                except RESPProtocolError as e:
                    logger.error(f"Client {self.client_id} protocol error: {e}")
                    # Send error and close connection
                    from .protocol import RESPSerializer
                    await self._write(RESPSerializer.error(str(e)))
                    break

                # Process each complete message
                for message in messages:
                    await self._process_message(message)

        except asyncio.CancelledError:
            logger.info(f"Client {self.client_id} handler cancelled")
            raise
        except ConnectionResetError:
            logger.info(f"Client {self.client_id} disconnected (connection reset)")
        except Exception as e:
            logger.error(f"Client {self.client_id} error: {e}", exc_info=True)
        finally:
            await self.close()

    async def _process_message(self, message):
        """Process a single RESP message or inline command."""
        logger.debug(f"Client {self.client_id} received: {message}")

        # Message should be array of strings (command + args)
        if not isinstance(message, list):
            from .protocol import RESPSerializer
            await self._write(RESPSerializer.error("expected array"))
            return

        # Skip empty commands (e.g., from empty lines in inline mode)
        if not message:
            return

        # Convert all elements to strings
        command = [str(item) for item in message]

        self.cmd_count += 1

        # Track server-wide command count
        server = get_server()
        if server:
            server.total_commands += 1

        # Auto-exit MONITOR mode when client sends a non-MONITOR command
        cmd_upper = command[0].upper() if command else ""
        if self.monitoring and cmd_upper != "MONITOR":
            server = get_server()
            if server:
                server.monitors.discard(self)
            self.monitoring = False

        # Dispatch command with session context
        context = {"session_id": self.client_id, "client_handler": self}
        response = await dispatcher.dispatch(command, context)

        # Send response
        await self._write(response)

        # SHUTDOWN: the server stops once the reply has been written
        if getattr(self, "_pending_shutdown", False):
            self._pending_shutdown = False
            server = get_server()
            if server:
                server.request_shutdown()

        # Deferred MONITOR registration: activate AFTER +OK is sent,
        # so monitor broadcasts don't arrive before the client sees +OK
        if getattr(self, "_pending_monitor", False):
            self._pending_monitor = False
            server = get_server()
            if server:
                server.monitors.add(self)
                self.monitoring = True

    async def _write(self, data: bytes):
        """Write data to client."""
        self.writer.write(data)
        await self.writer.drain()

    def drop(self, reason: str) -> None:
        """Cut a client that does not read what the server sends it.

        Aborting the transport ends the read loop, and close() then does the
        normal cleanup (bench, subscriptions).
        """
        logger.warning(f"Client {self.client_id} dropped: {reason}")
        try:
            self.writer.transport.abort()
        except Exception:
            pass

    async def close(self):
        """Close the connection. If it was the controller, the bench is lost."""
        if not self.running:
            return

        self.running = False

        # The controller is gone: every instrument safe, bench free
        try:
            if get_registry().bench.owner == self.client_id:
                from .commands import release_bench
                failed = await release_bench("connection closed")
                logger.info(
                    f"Client {self.client_id} disconnect: bench lost"
                    + (f", NOT safe: {', '.join(n for n, _ in failed)}"
                       if failed else ", every instrument made safe"))
        except Exception as e:
            logger.error(
                f"Client {self.client_id} disconnect: "
                f"failed to release the bench: {e}")

        # Release RO keys owned by this session
        try:
            from .store import get_store
            get_store().release_owner(self.client_id)
        except Exception as e:
            logger.error(
                f"Client {self.client_id} disconnect: "
                f"failed to release RO keys: {e}")

        # Publish session disconnect event (spec §9.1)
        try:
            from .events import publish_session_event
            await publish_session_event(
                "disconnect", self.client_id, address=self.address)
        except Exception as e:
            logger.error(
                f"Client {self.client_id} disconnect: "
                f"failed to publish event: {e}")

        # Remove from event subscribers (spec §9.1)
        try:
            from .events import get_event_bus
            bus = get_event_bus()
            bus.unsubscribe_all(self)
        except Exception as e:
            logger.error(
                f"Client {self.client_id} disconnect: "
                f"failed to unsubscribe events: {e}")

        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass  # Connection already closed by client

        logger.info(f"Client {self.client_id} connection closed")


class TestCoreServer:
    """Main TestCore server with multi-client support."""

    def __init__(self, host: str = "127.0.0.1", port: int = 6399,
                 max_clients: int = 64):
        global _server
        self.host = host
        self.port = port
        self.max_clients = max_clients
        self.server: Optional[asyncio.Server] = None
        self.clients: dict[int, asyncio.Task] = {}
        self.client_handlers: dict[int, ClientHandler] = {}
        self.monitors: set[ClientHandler] = set()
        self.next_client_id = 1
        self.running = False
        self.start_time: float = time.time()
        self.total_connections: int = 0
        self.total_commands: int = 0
        self.rejected_connections: int = 0
        self.shutdown_requested = asyncio.Event()
        _server = self

    async def broadcast_monitors(self, data: bytes):
        """Send data to all MONITOR clients. Remove dead ones."""
        from .events import send_or_drop
        for handler in list(self.monitors):
            # A MONITOR client that stops reading must not hold every command
            if not await send_or_drop(handler, data):
                self.monitors.discard(handler)
                drop = getattr(handler, "drop", None)
                if callable(drop):
                    drop("monitor line not delivered")

    async def start(self):
        """Start the server."""
        self.server = await asyncio.start_server(
            self._client_connected,
            self.host,
            self.port
        )

        self.running = True
        addr = self.server.sockets[0].getsockname()
        logger.info(f"TestCore server started on {addr[0]}:{addr[1]}")
        from . import __version__
        from .journal import get_journal
        get_journal().fact(
            f"SERVER START version {__version__} on {addr[0]}:{addr[1]}")

        async with self.server:
            await self.server.serve_forever()

    async def _client_connected(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter
    ):
        """Handle new client connection."""
        # Enforce max_clients limit
        if len(self.clients) >= self.max_clients:
            self.rejected_connections += 1
            peername = writer.get_extra_info('peername')
            addr = f"{peername[0]}:{peername[1]}" if peername else "unknown"
            logger.warning(
                f"Rejected connection from {addr}: "
                f"max_clients ({self.max_clients}) reached")
            from .protocol import RESPSerializer
            writer.write(RESPSerializer.error(
                f"max clients reached ({self.max_clients})"))
            writer.close()
            return

        client_id = self.next_client_id
        self.next_client_id += 1
        self.total_connections += 1

        handler = ClientHandler(reader, writer, client_id)
        task = asyncio.create_task(handler.handle())
        self.clients[client_id] = task
        self.client_handlers[client_id] = handler

        # Clean up when task completes
        def _cleanup(_):
            self.clients.pop(client_id, None)
            h = self.client_handlers.pop(client_id, None)
            if h:
                self.monitors.discard(h)

        task.add_done_callback(_cleanup)

    def request_shutdown(self) -> None:
        """SHUTDOWN was answered: run_server() stops the server."""
        logger.info("Shutdown requested by a client")
        self.shutdown_requested.set()

    async def stop(self):
        """Stop the server gracefully.

        1. Close all client connections (the controller's loses the bench)
        2. Safe-state all remaining instruments (belt-and-suspenders)
        3. Disconnect all instruments
        4. Stop listening
        """
        if not self.running:
            return

        logger.info("Stopping TestCore server...")
        self.running = False

        # Close all client connections (the controller's makes the bench safe)
        for client_id, task in list(self.clients.items()):
            logger.info(f"Closing client {client_id}")
            task.cancel()

        if self.clients:
            await asyncio.gather(*self.clients.values(), return_exceptions=True)

        # Stop watch guard tasks
        from .watch import get_watch_manager
        get_watch_manager().stop_all()

        # Belt-and-suspenders: safe_state + disconnect ALL instruments,
        # whether or not somebody held the bench
        from .journal import get_journal
        registry = get_registry()
        registry.bench.owner = None
        for name in registry.list_instruments():
            try:
                inst = registry.get(name)
                try:
                    inst.driver.safe_state()
                    logger.info(f"Shutdown: {name} safe_state OK")
                except Exception as e:
                    logger.warning(f"Shutdown: {name} safe_state failed: {e}")
                    get_journal().fact(
                        f"NOT safe at server stop: {name}: {e}")
                try:
                    inst.driver.disconnect()
                    logger.info(f"Shutdown: {name} disconnected")
                except Exception as e:
                    logger.warning(f"Shutdown: {name} disconnect failed: {e}")
            except Exception as e:
                logger.error(f"Shutdown: error cleaning up {name}: {e}")

        # Stop server
        if self.server:
            self.server.close()
            await self.server.wait_closed()

        get_journal().fact("SERVER STOP")
        logger.info("TestCore server stopped")


async def load_bench_config(path: str) -> None:
    """Load bench.cfg and register instruments via IADD.

    Each non-comment, non-blank line is treated as IADD arguments:
        name driver [address] [key=value ...]

    Failures are logged and skipped — a bad line does not abort startup.
    The server holds the bench as session 0 while it reads the file, and
    leaves it free at the end.
    """
    from .commands import handle_instrument_add

    ctx = {"session_id": 0}
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as e:
        logger.error(f"bench.cfg: cannot open '{path}': {e}")
        return

    registry = get_registry()
    registry.take(0)
    loaded = 0
    try:
        for lineno, raw in enumerate(lines, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2:
                logger.warning(
                    f"bench.cfg:{lineno}: skipped "
                    f"(need at least name driver): {line!r}")
                continue
            try:
                resp = await handle_instrument_add(parts, ctx)
                if resp == b"+OK\r\n":
                    logger.info(f"bench.cfg:{lineno}: added {parts[0]}")
                    loaded += 1
                else:
                    logger.warning(
                        f"bench.cfg:{lineno}: IADD {parts[0]} failed: {resp!r}")
            except Exception as e:
                logger.error(f"bench.cfg:{lineno}: IADD {parts[0]} error: {e}")
    finally:
        registry.bench.owner = None

    logger.info(f"bench.cfg: {loaded} instrument(s) loaded from '{path}'")


async def run_server(host: str = "127.0.0.1", port: int = 6399,
                     max_clients: int = 64, bench_file: str | None = None):
    """Run the TestCore server (spec §11: port 6399 to avoid Redis conflicts)."""
    server = TestCoreServer(host, port, max_clients=max_clients)
    if bench_file:
        await load_bench_config(bench_file)
    serving = asyncio.ensure_future(server.start())
    asked = asyncio.ensure_future(server.shutdown_requested.wait())
    try:
        await asyncio.wait({serving, asked},
                           return_when=asyncio.FIRST_COMPLETED)
        if serving.done():
            serving.result()            # a failure to start is reported
    except KeyboardInterrupt:
        logger.info("Received interrupt signal")
    finally:
        asked.cancel()
        await server.stop()
        serving.cancel()
        await asyncio.wait({serving})
