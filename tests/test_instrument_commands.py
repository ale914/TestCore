# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""Tests for the instrument commands: IADD, IREMOVE, IINIT, ILIST, IRESOURCES,
IWAIT, DRIVER LIST. Who may send them is in test_bench.py."""

import pytest
from testcore.commands import (
    handle_instrument_add, handle_instrument_remove, handle_instrument_init,
    handle_instrument_list, handle_instrument_resources,
    handle_instrument_wait, handle_driver_list
)
from testcore.instruments import get_registry, InstrumentState
from testcore.protocol import RESPParser

# Bundled driver short name
DRYRUN_PATH = "dryrun"

SESSION_1 = 1
CTX = {"session_id": SESSION_1}   # the controller


@pytest.fixture(autouse=True)
def controller():
    """Session 1 holds the bench."""
    get_registry().take(SESSION_1)


def add(name, resources=None):
    """Helper: add a dry-run instrument to the bench."""
    config = {"resources": resources} if resources else None
    return get_registry().add(name, DRYRUN_PATH, config=config)


def parse(response):
    return RESPParser().feed(response)[0]


class TestInstrumentAddCommand:
    """Tests for IADD command."""

    @pytest.mark.asyncio
    async def test_add_basic(self):
        response = await handle_instrument_add(["vsg", DRYRUN_PATH], CTX)
        assert response == b'+OK\r\n'
        inst = get_registry().get("vsg")
        assert inst.state == InstrumentState.OK

    @pytest.mark.asyncio
    async def test_add_duplicate_error(self):
        await handle_instrument_add(["vsg", DRYRUN_PATH], CTX)
        response = await handle_instrument_add(["vsg", DRYRUN_PATH], CTX)
        assert response.startswith(b'-DRIVER')
        assert b'already exists' in response

    @pytest.mark.asyncio
    async def test_add_unknown_driver(self):
        response = await handle_instrument_add(["vsg", "no_such_driver"], CTX)
        assert response.startswith(b'-DRIVER')
        assert get_registry().list_instruments() == []

    @pytest.mark.asyncio
    async def test_add_wrong_args(self):
        response = await handle_instrument_add(["vsg"], CTX)
        assert response.startswith(b'-ERR')

    @pytest.mark.asyncio
    async def test_add_name_with_space_refused(self):
        response = await handle_instrument_add(["my vsg", DRYRUN_PATH], CTX)
        assert response.startswith(b'-ERR')

    @pytest.mark.asyncio
    async def test_add_two_addresses_refused(self):
        response = await handle_instrument_add(
            ["vsg", DRYRUN_PATH, "COM1", "COM2"], CTX)
        assert response.startswith(b'-ERR')


    @pytest.mark.asyncio
    async def test_options_reach_the_driver(self, tmp_path):
        """key=value options are the driver's settings too, not only the
        transport's: an instrument without an address can still be told
        what it is (decided on 2026-12-18)."""
        drv = tmp_path / "recording_driver.py"
        drv.write_text(
            "from testcore.drivers.dryrun import DryRunDriver\n"
            "class Recording(DryRunDriver):\n"
            "    def connect(self, config):\n"
            "        super().connect(config)\n"
            "        self.seen = dict(config)\n",
            encoding="utf-8")
        resp = await handle_instrument_add(
            ["pm1", str(drv), "role=pm1", "gain=2.5"], CTX)
        assert resp == b"+OK\r\n"
        seen = get_registry().get("pm1").driver.seen
        assert seen["role"] == "pm1"
        assert seen["gain"] == 2.5


    @pytest.mark.asyncio
    async def test_a_file_with_two_driver_classes_is_refused(self, tmp_path):
        """Which one would be the driver is not something to guess."""
        drv = tmp_path / "two.py"
        drv.write_text(
            "from testcore.drivers.dryrun import DryRunDriver\n"
            "class A(DryRunDriver): pass\n"
            "class B(DryRunDriver): pass\n", encoding="utf-8")
        resp = await handle_instrument_add(["x", str(drv)], CTX)
        assert resp.startswith(b"-DRIVER more than one driver class defined")
        assert b"A, B" in resp


class TestInstrumentRemoveCommand:
    """Tests for IREMOVE command."""

    @pytest.mark.asyncio
    async def test_remove_basic(self):
        add("vsg")
        response = await handle_instrument_remove(["vsg"], CTX)
        assert response == b'+OK\r\n'
        assert get_registry().list_instruments() == []

    @pytest.mark.asyncio
    async def test_remove_nonexistent(self):
        response = await handle_instrument_remove(["missing"], CTX)
        assert response.startswith(b'-DRIVER')

    @pytest.mark.asyncio
    async def test_remove_wrong_args(self):
        assert (await handle_instrument_remove([], CTX)).startswith(b'-ERR')


class TestInstrumentInitCommand:
    """Tests for IINIT command."""

    @pytest.mark.asyncio
    async def test_init_basic(self):
        inst = add("vsg", ["FREQ", "POWER"])
        response = await handle_instrument_init(["vsg"], CTX)
        assert response == b'+OK\r\n'
        assert inst.state == InstrumentState.OK

    @pytest.mark.asyncio
    async def test_init_with_config_file(self, tmp_path):
        config_file = tmp_path / "test.cfg"
        config_file.write_text("test config")

        add("vsg", ["FREQ"])
        response = await handle_instrument_init(["vsg", str(config_file)], CTX)
        assert response == b'+OK\r\n'

    @pytest.mark.asyncio
    async def test_init_with_selftest(self):
        inst = add("vsg", ["FREQ"])
        seen = []
        inst.driver.init = lambda selftest=False: seen.append(selftest)
        assert await handle_instrument_init(["vsg", "TST"], CTX) == b'+OK\r\n'
        assert seen == [True]

    @pytest.mark.asyncio
    async def test_init_on_fault_returns_error(self):
        inst = add("vsg", ["FREQ"])
        get_registry()._fault(inst, "no answer")
        response = await handle_instrument_init(["vsg"], CTX)
        assert response.startswith(b'-FAULT')

    @pytest.mark.asyncio
    async def test_init_nonexistent(self):
        response = await handle_instrument_init(["missing"], CTX)
        assert response.startswith(b'-DRIVER')

    @pytest.mark.asyncio
    async def test_init_wrong_args(self):
        response = await handle_instrument_init([], CTX)
        assert response.startswith(b'-ERR')


class TestInstrumentListCommand:
    """Tests for ILIST command."""

    @pytest.mark.asyncio
    async def test_list_empty(self):
        assert parse(await handle_instrument_list([])) == []

    @pytest.mark.asyncio
    async def test_list_with_instruments(self):
        add("vsg")
        add("sa")
        assert set(parse(await handle_instrument_list([]))) == {"sa", "vsg"}


class TestInstrumentResourcesCommand:
    """Tests for IRESOURCES command: answered without asking the instrument."""

    @pytest.mark.asyncio
    async def test_resources_known_from_add(self):
        add("vsg", ["FREQ", "POWER"])
        response = await handle_instrument_resources(["vsg"])
        assert parse(response) == ["FREQ", "POWER"]

    @pytest.mark.asyncio
    async def test_resources_refreshed_by_init(self):
        inst = add("vsg", ["FREQ"])
        inst.driver.discover = lambda: ["FREQ", "OPTION_B"]
        await handle_instrument_init(["vsg"], CTX)
        assert parse(await handle_instrument_resources(["vsg"])) == \
            ["FREQ", "OPTION_B"]

    @pytest.mark.asyncio
    async def test_resources_does_not_call_the_driver(self):
        inst = add("vsg", ["FREQ"])

        def forbidden():
            raise AssertionError("IRESOURCES asked the instrument")
        inst.driver.discover = forbidden
        assert parse(await handle_instrument_resources(["vsg"])) == ["FREQ"]

    @pytest.mark.asyncio
    async def test_resources_on_fault_still_answers(self):
        inst = add("vsg", ["FREQ"])
        get_registry()._fault(inst, "no answer")
        assert parse(await handle_instrument_resources(["vsg"])) == ["FREQ"]

    @pytest.mark.asyncio
    async def test_resources_nonexistent(self):
        response = await handle_instrument_resources(["missing"])
        assert response.startswith(b'-')

    @pytest.mark.asyncio
    async def test_resources_wrong_args(self):
        response = await handle_instrument_resources([])
        assert response.startswith(b'-ERR')


class TestDriverListCommand:
    """Tests for DRIVER LIST command."""

    @pytest.mark.asyncio
    async def test_driver_list_empty(self):
        assert parse(await handle_driver_list([])) == []

    @pytest.mark.asyncio
    async def test_driver_list(self):
        add("pm1")
        add("pm2")
        assert len(parse(await handle_driver_list([]))) == 1


class TestInstrumentWaitCommand:
    """Tests for IWAIT command."""

    @pytest.mark.asyncio
    async def test_wait(self):
        add("vsg", ["FREQ"])
        response = await handle_instrument_wait(["vsg"], CTX)
        assert response == b'+OK\r\n'

    @pytest.mark.asyncio
    async def test_wait_fault_returns_error(self):
        inst = add("vsg", ["FREQ"])
        get_registry()._fault(inst, "no answer")
        response = await handle_instrument_wait(["vsg"], CTX)
        assert response.startswith(b'-FAULT')

    @pytest.mark.asyncio
    async def test_wait_nonexistent(self):
        response = await handle_instrument_wait(["nonexistent"], CTX)
        assert response.startswith(b'-DRIVER')

    @pytest.mark.asyncio
    async def test_wait_wrong_args(self):
        response = await handle_instrument_wait([], CTX)
        assert response.startswith(b'-ERR')
