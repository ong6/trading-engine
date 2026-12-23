"""Research tests never touch the host's real holdout-lease registry.

Plain hooks, not a fixture: this file ships inside the ``farm`` package, which may only
import declared runtime dependencies.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from farm.research import runner

_HOST_STORE_DIR = runner.STORE_DIR


def pytest_runtest_setup(item):
    item.lease_store = tempfile.TemporaryDirectory(prefix="lease-store-")
    runner.STORE_DIR = Path(item.lease_store.name)


def pytest_runtest_teardown(item):
    runner.STORE_DIR = _HOST_STORE_DIR
    store = getattr(item, "lease_store", None)
    if store is not None:
        store.cleanup()
