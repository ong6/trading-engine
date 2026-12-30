"""Probe the production API on loopback using only an explicit scratch store."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
from functools import partial
from http.client import HTTPConnection
from pathlib import Path

from starlette.responses import PlainTextResponse


def read_only(app):
    """No host-status requests, mutations, websockets or production lifespan."""
    async def dispatch(scope, receive, send):
        if scope["type"] != "http":
            raise RuntimeError("rehearsal accepts HTTP only")
        if scope["method"] != "GET":
            response = PlainTextResponse("read only", 405, headers={"Allow": "GET"})
        elif scope["path"] not in {"/health", "/orders"}:
            response = PlainTextResponse("not found", 404)
        else:
            return await app(scope, receive, send)
        await response(scope, receive, send)

    return dispatch


def _http_request(port, method, path):
    conn = HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def _checks(request, expected: str | None) -> dict:
    health, _, liveness = request("GET", "/health")
    mutation, _, _ = request("POST", "/tickets")
    orders, headers, body = request("GET", "/orders")
    generation = headers.get("X-Generation-Id")
    passed = (
        health == 200 and json.loads(liveness).get("ok") is True and mutation == 405
        and orders == 200 and isinstance(json.loads(body).get("orders"), list)
        and expected is not None and generation == expected
        and headers.get("X-Data-Source") == "snapshot"
        and headers.get("X-Pending-Publication") == "false"
        and headers.get("X-Generation-Stale") == "false"
    )
    return {"ok": passed, "health": health, "mutation": mutation,
            "orders": orders, "generation": generation}


async def _worker(primary: Path, expected: str | None) -> dict:
    import uvicorn

    from engine.lib.snapshots import LATEST_NAME, GenerationError
    from server import db, main

    if db.db_path() != primary:
        raise ValueError("worker store does not match requested store")
    latest = primary.parent / "snapshots" / LATEST_NAME
    if expected is None and latest.is_symlink():
        expected = latest.readlink().stem
    try:
        try:
            db.refresh_generation()
        except GenerationError:
            pass  # Exercise the real HTTP 503, never a fallback to the primary.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            config = uvicorn.Config(read_only(main.app), lifespan="off", ws="none",
                                    proxy_headers=False, access_log=False, log_level="error")
            server = uvicorn.Server(config)
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                return await asyncio.to_thread(_checks, partial(_http_request, port), expected)
            finally:
                server.should_exit = True
                await task
    finally:
        db.close_generation_reader()


def _primary(path: Path) -> Path:
    if path.is_symlink() or not path.is_file():
        raise ValueError("specify the existing regular file in the scratch store")
    path = path.resolve(strict=True)
    directory = path.parent / "snapshots"
    if directory.is_symlink() or (directory / "pins").is_symlink():
        raise ValueError("scratch generation directory must not be a symlink")
    return path


def smoke(primary: Path, *, expected_generation: str | None = None) -> dict:
    """Use a fresh interpreter: the normal API binds its paths at import time."""
    path = _primary(primary)
    with tempfile.TemporaryDirectory(prefix="rebuild-api-") as scratch:
        args = [sys.executable, "-m", "tools.rebuild_smoke", str(path), "--worker"]
        if expected_generation is not None:
            args.extend(["--expect-generation", expected_generation])
        result = subprocess.run(args, cwd=Path(__file__).resolve().parents[1], env={
            "HOME": scratch, "TMPDIR": scratch, "PATH": "", "PYTHONDONTWRITEBYTECODE": "1",
            "TZ": os.environ.get("TZ", "UTC"), "TRADING_ENGINE_DB": str(path),
            "TRADING_ENGINE_DATA_DIR": scratch, "TRADING_ENGINE_STORE_DIR": scratch,
            "TRADING_ENGINE_EVALUATION_WARMER": "0", "OPENBLAS_NUM_THREADS": "1",
        }, capture_output=True, text=True, timeout=1200)
        if result.returncode not in (0, 1) or not result.stdout:
            raise RuntimeError(f"isolated API smoke worker failed (exit {result.returncode})")
        report = json.loads(result.stdout)
        if result.returncode != int(not report["ok"]):
            raise RuntimeError("isolated API smoke result and exit status disagree")
        return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("primary", type=Path)
    parser.add_argument("--expect-generation", help="require this exact immutable generation")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        path = _primary(args.primary)
        result = (asyncio.run(_worker(path, args.expect_generation)) if args.worker
                  else smoke(path, expected_generation=args.expect_generation))
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
