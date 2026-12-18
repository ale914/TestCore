# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""A task that is cancelled must end: a watch that was stopped reads no more.

On Python before 3.12 asyncio.wait_for can return the result and swallow the
cancellation of its caller, when what it waits for ends in the same moment.
A watch stopped in that moment (IUNWATCH, or the bench lost) went on reading
the instrument: no entry in IWATCHES, nobody able to stop it, and a guard
still able to trip on the bench of the next controller.

The moment is a few turns of the event loop wide. Here the driver call runs
without a thread, so that it ends at a known turn, and the cancellation is
tried at every turn around it.
"""

import asyncio
import pathlib
import re

import pytest

import testcore
from testcore.commands import dispatcher
from testcore.events import send_or_drop
from testcore.instruments import get_registry
from testcore.watch import get_watch_manager

S1 = {"session_id": 1}

# Turns of the event loop between the start of a call and its cancellation
MOMENTS = range(10)


async def inline(func, *args):
    """In place of asyncio.to_thread: the call ends at a known turn."""
    return func(*args)


@pytest.fixture
def no_threads(monkeypatch):
    monkeypatch.setattr(asyncio, "to_thread", inline)
    dispatcher._dispatch_lock = None


async def turns(count: int) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


async def put_down(task) -> None:
    """End a watch that survived its stop: it would survive the end of the
    test too, and the test would never end instead of failing."""
    for _ in range(400):
        if task.done():
            return
        task.cancel()
        await asyncio.sleep(0.005)


async def instrument(name: str):
    for words in (["BTAKE"], ["IADD", name, "dryrun"]):
        reply = await dispatcher.dispatch(words, dict(S1))
        assert not reply.startswith(b"-"), reply
    return get_registry().get(name)


class TestCancelledMeansCancelled:

    @pytest.mark.asyncio
    async def test_driver_call(self, no_threads):
        inst = await instrument("pm")
        registry = get_registry()
        cancelled = 0
        for moment in MOMENTS:
            task = asyncio.ensure_future(
                registry._call_driver(inst, inst.driver.read, "VOUT"))
            await turns(moment)
            if task.done():
                continue                    # answered before the cancellation
            task.cancel()
            await asyncio.wait({task})
            assert task.cancelled(), (
                f"cancelled {moment} turns after the call, and it went on")
            cancelled += 1
        assert cancelled >= 3

    @pytest.mark.asyncio
    async def test_driver_call_leaves_the_instrument_free(self, no_threads):
        inst = await instrument("pm")
        registry = get_registry()
        for moment in MOMENTS:
            task = asyncio.ensure_future(
                registry._call_driver(inst, inst.driver.read, "VOUT"))
            await turns(moment)
            task.cancel()
            await asyncio.wait({task})
            assert not inst._lock.locked()
            assert await registry.read("pm", "VOUT") is not None

    @pytest.mark.asyncio
    async def test_event_to_a_client(self):
        class Client:
            async def _write(self, data):
                await asyncio.sleep(0)      # taken at the next turn

        cancelled = 0
        for moment in MOMENTS:
            task = asyncio.ensure_future(send_or_drop(Client(), b"+x\r\n"))
            await turns(moment)
            if task.done():
                continue
            task.cancel()
            await asyncio.wait({task})
            assert task.cancelled(), (
                f"cancelled {moment} turns after the send, and it went on")
            cancelled += 1
        assert cancelled >= 3

    @pytest.mark.asyncio
    async def test_stopped_watch_reads_no_more(self, no_threads):
        inst = await instrument("pm")
        reads = []
        read = inst.driver.read

        def counted(resource):
            reads.append(resource)
            return read(resource)
        inst.driver.read = counted

        wm = get_watch_manager()
        for moment in MOMENTS:
            wm.start(inst, "VOUT", 10, None, None)
            task = wm._watches["pm"]["VOUT"].task
            seen = len(reads)
            while len(reads) == seen:       # the instrument has just been read
                await asyncio.sleep(0)
            await turns(moment)

            assert wm.stop("pm", "VOUT")
            await turns(10)
            try:
                assert task.done(), (
                    f"stopped {moment} turns after a reading, and it went on")
            finally:
                await put_down(task)
            seen = len(reads)
            await asyncio.sleep(0.03)
            assert len(reads) == seen

    @pytest.mark.asyncio
    async def test_bench_lost_stops_every_watch(self, no_threads):
        from testcore.commands import release_bench
        inst = await instrument("pm")
        reads = []
        read = inst.driver.read

        def counted(resource):
            reads.append(resource)
            return read(resource)
        inst.driver.read = counted

        wm = get_watch_manager()
        for moment in MOMENTS:
            get_registry().take(1)
            wm.start(inst, "VOUT", 10, None, None)
            task = wm._watches["pm"]["VOUT"].task
            seen = len(reads)
            while len(reads) == seen:
                await asyncio.sleep(0)
            await turns(moment)

            assert await release_bench("released") == []
            await turns(10)
            try:
                assert task.done(), (
                    f"bench lost {moment} turns after a reading: "
                    f"watch still alive")
            finally:
                await put_down(task)
            seen = len(reads)
            await asyncio.sleep(0.03)
            assert len(reads) == seen


class TestRule:

    def test_the_server_does_not_use_wait_for(self):
        """asyncio.wait({task}, timeout=...) instead: it never swallows."""
        root = pathlib.Path(testcore.__file__).parent
        found = []
        for path in sorted(root.rglob("*.py")):
            lines = path.read_text(encoding="utf-8").splitlines()
            for number, line in enumerate(lines, 1):
                code = line.split("#", 1)[0]
                if re.search(r"\bwait_for\s*\(", code):
                    found.append(f"{path.relative_to(root)}:{number}")
        assert found == []
