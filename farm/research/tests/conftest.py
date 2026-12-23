"""Research tests never touch the host's real holdout-lease registry."""
from __future__ import annotations

import pytest

from farm.research import runner


@pytest.fixture(autouse=True)
def _lease_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "STORE_DIR", tmp_path / "lease-store")
