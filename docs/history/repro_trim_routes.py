"""Dated, offline ASGI response comparison, not a service or store maintenance tool.

From EACH clean, pushed checkout, using this same script and locked environment:
    python -B "$REPRO" "$SNAPSHOT" "$PRIVATE/first"
    python -B "$REPRO" "$SNAPSHOT" "$PRIVATE/second"
    python -B "$REPRO" compare "$PRIVATE/first" "$PRIVATE/second"

Use an approved published snapshot, never a primary or a copy of the live store.
Output directories must be new, outside the checkout/store, and kept private.
Set SOURCE_ONLY=1 on both captures to repeat just the two deployment-sensitive
responses. A nonzero comparison is a difference, even for genuine changes in
checkout identity, time, or 503 diagnostics. No normalization; no HTTP headers,
successful mutations, actual host supervision, inference, or live API lifespan.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from unittest.mock import patch

GENERATION = "market-20261229T224849403379Z.duckdb"
FRAMEWORK = ("/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc")
SOURCE = {"/meta", "/agent/authority/readiness"}
GET = set("""
/accounts /accounts/{account_id} /accounts/{account_id}/positions /accounts/{account_id}/orders
/accounts/{account_id}/fills /accounts/{account_id}/cash-events /accounts/{account_id}/equity
/health /ready /meta /research/readiness /screen/latest /screen/{run_date} /league
/league/equities /league/{portfolio_id}/equity /candidates/{ticker} /positions /orders /journal
/tickets/context /agent/context /agent/data/daily-prices /agent/data/corporate-actions
/agent/data/provider-responses /agent/data/independent-price-evidence /agent/proposals
/agent/model/status /agent/policies/evaluation /agent/attribution /agent/authority/readiness
/agent/fault-drills /agent/shadow/attempts /agent/shadow/control /daily-opportunities/status
""".split())
POST = set("""
/accounts /accounts/{account_id}/orders /accounts/{account_id}/orders/{order_id}/cancel
/accounts/{account_id}/reconciliations /accounts/{account_id}/halt /accounts/{account_id}/resume
/accounts/{account_id}/retire /accounts/{account_id}/watch /agent/proposals/shadow
/agent/paper/decisions /tickets /tickets/{ticket_id}/cancel /review-done
""".split())
# The first evaluates event receipts/returns; the second opens a writer.
EXCLUDED = {"/agent/evaluation/status", "/accounts/{account_id}/results"}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def inventory(path):
    stat = path.stat()
    return [path.name, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


async def request(app, method, template):
    target = template.format(portfolio_id="spy_benchmark", run_date="2026-12-29",
                             ticker="SPY", account_id="parity-absent", ticket_id=1, order_id=1)
    query = b"strategy_id=dual_momentum&ticker=SPY" if target == "/agent/context" else b""
    media = b"text/plain" if target in ("/tickets/1/cancel", "/review-done") else b"application/json"
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"{" if method == "POST" else b"", "more_body": False}

    async def send(message):
        messages.append(message)

    await app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
               "method": method, "scheme": "http", "path": target, "raw_path": target.encode(),
               "query_string": query, "root_path": "", "client": ("local", 1),
               "server": ("127.0.0.1", 80), "headers": [(b"host", b"127.0.0.1"),
                                                         (b"content-type", media)]}, receive, send)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    if method == "POST":
        require(status in {401, 415, 422}, "mutation was not refused")
    return status, b"".join(m["body"] for m in messages if m["type"] == "http.response.body")


def audit(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.bind", "os.system"}:
        raise RuntimeError("network/host command blocked")
    if event == "subprocess.Popen":
        require(Path(args[0]).name == "git" and args[1][1] in {
            "ls-files", "status", "rev-parse", "symbolic-ref", "config",
            "check-ref-format", "for-each-ref", "rev-list",
        }, "host command blocked")


def capture(snapshot, out):
    root = Path.cwd().resolve()
    require(snapshot.is_file() and snapshot.name == GENERATION
            and snapshot.parent.name == "snapshots", "not the reviewed published generation")
    require(not out.is_relative_to(root) and not out.is_relative_to(snapshot.parent.parent),
            "use a fresh private output directory outside the checkout and store")
    before = inventory(snapshot)
    os.umask(0o077)
    out.mkdir(mode=0o700, exist_ok=False)
    sys.path.insert(0, str(root))
    os.environ.update(TRADING_ENGINE_DB=str(snapshot), TRADING_ENGINE_EVALUATION_CACHE="",
                      TRADING_ENGINE_EVALUATION_WARMER="0", TRADING_ENGINE_LOCK_WAIT_S="0",
                      TRADING_ENGINE_STORE_DIR=str(out / "no-notes"),
                      TRADING_ENGINE_WATCHLIST=str(out / "no-watchlist"),
                      OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", TZ="UTC", GIT_OPTIONAL_LOCKS="0")
    os.environ.pop("TRADING_ENGINE_MODEL_PROVIDERS", None)
    import duckdb
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import JSONResponse

    from engine.lib import db
    from server import main

    sys.addaudithook(audit)
    original = duckdb.connect

    def readonly_open(database, *args, **kwargs):
        require(not args and kwargs.get("read_only") is True and Path(database).samefile(snapshot),
                "only read-only opens of the selected snapshot are allowed")
        return original(database, **kwargs)

    class Reader:
        def __init__(self):
            self.con = db.connect(snapshot, read_only=True, wait_s=0)

        def execute(self, statement, *args):
            sql = statement.lstrip().casefold()
            require(sql.startswith(("select", "with", "pragma table_info", "describe", "show "))
                    and not re.search(r"\b(attach|detach|update|delete|insert|copy|create|drop|install|load"
                                      r"|p16_filing_\w+|p15_event_labels|source_response_receipts"
                                      r"|bitemporal_facts)\b", sql), "restricted query")
            return self.con.execute(statement, *args)

        def close(self):
            self.con.close()

        @property
        def description(self):
            return self.con.description

    def no_writer(*args, **kwargs):
        raise RuntimeError("writer blocked")

    results = {}

    def record(label, status, body):
        name = f"{len(results):02d}.bin"
        (out / name).write_bytes(body)
        results[label] = [status, name, len(body), hashlib.sha256(body).hexdigest()]

    source_only = os.environ.get("SOURCE_ONLY") == "1"
    with (patch.object(duckdb, "connect", readonly_open), patch.object(main, "read_con", Reader),
          patch.object(main.server_db, "read_con", Reader), patch.object(main, "write_con", no_writer),
          patch.object(main.server_db, "write_con", no_writer),
          patch.object(main.accounts_routes, "_write_con", no_writer),
          patch.object(main.agent_release_readiness, "inspect",
                       partial(main.agent_release_readiness.inspect, database=snapshot)),
          patch.object(main.meta_projection.scheduler_monitor, "status",
                       partial(main.meta_projection.scheduler_monitor.invalid_status, "projection-error"))):
        operations = [(p, m.upper()) for p, methods in main.app.openapi()["paths"].items()
                      for m in sorted(methods) if m in {"get", "post"}]
        expected = {(p, "GET") for p in GET | EXCLUDED} | {(p, "POST") for p in POST}
        require(set(operations) == expected, "route inventory changed; review it before probing")
        for path, method in operations + [(p, "GET") for p in FRAMEWORK]:
            if path in EXCLUDED or (source_only and path not in SOURCE):
                continue
            record(f"{method} {path}", *asyncio.run(request(main.app, method, path)))
        if not source_only:
            con = Reader()
            try:
                report = main.p16_status_adapter.project(con, generated_at=datetime(
                    2026, 12, 30, 12, tzinfo=timezone.utc))
                require(report["status"] != "unavailable", "P16 component unavailable")
                record("component:p16_status_adapter.project", 200, JSONResponse(jsonable_encoder(report)).body)
            finally:
                con.close()
    require(before == inventory(snapshot), "snapshot file changed during probe")
    (out / "index.json").write_text(json.dumps({"generation": before, "results": results}, indent=1))
    print(f"{len(results)} raw responses/components captured")


def compare(left, right):
    a, b = [json.loads((d / "index.json").read_text()) for d in (left, right)]
    require(a["generation"] == b["generation"], "generation/file identity differs")
    ar, br = a["results"], b["results"]
    require(ar.keys() == br.keys(), "coverage differs")
    matches = 0
    for label in sorted(ar):
        pairs = []
        for directory, row in ((left, ar[label]), (right, br[label])):
            status, name, size, digest = row
            require(re.fullmatch(r"\d{2}\.bin", name), "invalid response file")
            body = (directory / name).read_bytes()
            require(len(body) == size and hashlib.sha256(body).hexdigest() == digest, "changed capture")
            pairs.append((status, body))
        if pairs[0] == pairs[1]:
            matches += 1
        else:
            print("DIFF", label)
    print(f"{matches}/{len(ar)} equal statuses and complete body bytes")
    return int(matches != len(ar))


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "compare":
        sys.exit(compare(Path(sys.argv[2]), Path(sys.argv[3])))
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    capture(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]).resolve())
