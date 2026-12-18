# Copyright (c) 2026 Alessandro Ricco
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
# See LICENSE file for details.

"""State shared by every test: the server is made of singletons, so each test
starts from an empty bench that nobody holds."""

import pytest

from testcore.instruments import get_registry, Bench
from testcore.store import get_store
from testcore.watch import get_watch_manager


@pytest.fixture(autouse=True)
def empty_bench():
    registry = get_registry()
    for inst in list(registry._instruments.values()):
        try:
            inst.driver.disconnect()
        except Exception:
            pass
    registry._instruments.clear()
    registry._driver_modules.clear()
    registry.bench = Bench()

    store = get_store()
    store._data.clear()
    store._meas.clear()

    get_watch_manager().stop_all()
    yield
    get_watch_manager().stop_all()
