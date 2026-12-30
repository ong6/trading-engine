"""Read-only rebuild smoke: the real API must not fall back to a primary."""
import asyncio
import subprocess
from pathlib import Path

import pytest
from starlette.datastructures import Headers

from tools import publish_snapshot, rebuild_smoke


@pytest.mark.parametrize(("method", "path", "status"), [
    ("POST", "/tickets", 405), ("DELETE", "/orders", 405),
    ("GET", "/meta", 404), ("GET", "/agent/evaluation/status", 404),
])
def test_refuses_before_application_dispatch(method, path, status):
    async def fail(*_args):
        pytest.fail("refused request reached the application")

    events = []

    async def send(event):
        events.append(event)

    asyncio.run(rebuild_smoke.read_only(fail)(
        {"type": "http", "method": method, "path": path}, fail, send,
    ))
    assert events[0]["status"] == status


def test_missing_primary_is_not_created(tmp_path):
    missing = tmp_path / "absent" / "market.duckdb"
    with pytest.raises(ValueError, match="existing regular file"):
        rebuild_smoke.smoke(missing)
    assert not missing.parent.exists()


def test_worker_has_explicit_paths_and_no_inherited_credentials(tmp_path, monkeypatch):
    source = tmp_path / "market.duckdb"
    source.touch()
    monkeypatch.setenv("TRADING_ENGINE_DB", "wrong.db")
    monkeypatch.setenv("UNRELATED_PRIVATE_SETTING", "not-for-the-worker")

    def inspect(args, *, env, **kwargs):
        assert env["TRADING_ENGINE_DB"] == str(source)
        assert Path(env["HOME"]).is_dir() and env["HOME"] == env["TMPDIR"]
        assert "UNRELATED_PRIVATE_SETTING" not in env
        return subprocess.CompletedProcess(args, 1, '{"ok": false}', "")

    monkeypatch.setattr(subprocess, "run", inspect)
    assert rebuild_smoke.smoke(source) == {"ok": False}


@pytest.mark.slow
def test_production_routes_respect_generation_identity(tmp_path, monkeypatch):
    from engine.lib.snapshots import GenerationError
    from server import db, main
    from tests.test_publish_snapshot import NOW, _repo
    from tests.test_server_routes import _request_messages, _request_status

    def request(method, path):
        if method != "GET":
            return asyncio.run(_request_status(method, path)), {}, b""
        messages = asyncio.run(_request_messages(path))
        start = next(m for m in messages if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return start["status"], Headers(raw=start["headers"]), body

    root, primary = _repo(tmp_path)
    primary_before = primary.read_bytes()
    monkeypatch.setattr(db, "DEFAULT_DB", primary)
    monkeypatch.setattr(db, "_generation_reader", db._GenerationReader())
    monkeypatch.setattr(main, "app", rebuild_smoke.read_only(main.app))
    with pytest.raises(GenerationError):
        db.refresh_generation()
    refused = rebuild_smoke._checks(request, None)
    assert not refused["ok"]
    assert (refused["health"], refused["mutation"], refused["orders"]) == (200, 405, 503)
    assert refused["generation"] is None
    manifest = publish_snapshot.publish_snapshot(root, primary, now=NOW)
    try:
        assert db.refresh_generation()
        success = rebuild_smoke._checks(request, manifest["generation_id"])
        assert success["ok"] and success["orders"] == 200
        assert success["generation"] == manifest["generation_id"]
        mismatch = rebuild_smoke._checks(request, "another-generation")
        assert not mismatch["ok"] and mismatch["orders"] == 200
    finally:
        db.close_generation_reader()
    assert primary.read_bytes() == primary_before
