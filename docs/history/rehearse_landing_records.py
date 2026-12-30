"""Rehearse the three forward migrations on a bounded, disposable market copy.

Set PYTHONPATH to the pinned candidate checkout, then run this file with the
deployed Git ref, the published market-latest.duckdb link and a NEW scratch
directory. No source DB, source report or working-tree registration is written.
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from engine import forward_review as sector
from engine import xs_forward_review as xs
from engine.lib import db, snapshots, store_limits
from farm import experiment_runner as e1
from tools import repin


def copy_market(snapshot: Path, target: Path, experiment: str) -> int:
    books = [sector.CANDIDATE_ID, sector.CONTROL_ID, xs.CANDIDATE_ID, xs.CONTROL_ID]
    marks = sorted({p[0] for s in sector.EXPECTED_BASELINE_STATE.values() for p in s["positions"]})
    cfg, _ = e1.load_forward_config(experiment, None)
    ticker = cfg["params"]["ticker"]
    with db.connect(target) as con:
        escaped = str(snapshot).replace("'", "''")
        con.execute(f"ATTACH '{escaped}' AS published (TYPE DUCKDB, READ_ONLY)")

        def take(table, predicate, params):
            con.execute(f"CREATE TABLE {table} AS SELECT * FROM published.main.{table} "
                        f"WHERE {predicate}", params)

        take("portfolios", "id = ANY(?)", [books])
        for table in ("sim_equity", "sim_orders", "sim_fills", "sim_book_breaks", "sim_settlements"):
            take(table, "portfolio_id = ANY(?)", [books])
        take("sim_fill_costs", "order_id IN (SELECT order_id FROM sim_fills)", [])
        take("sim_execution_attempts", "order_id IN (SELECT id FROM sim_orders)", [])
        take("screen_results", "run_date = ?", [xs.SIGNAL_DATE])
        take("universe_snapshot", "snapshot_date = ?", [xs.SIGNAL_DATE])
        take("experiment_results", "experiment_id = ? AND partition LIKE ?",
             [experiment, e1.OOS_PREFIX + "%"])
        # E1 also renders a read-only market-context report using prior daily bars.
        take("prices", "ticker = ? OR (ticker, date) IN (SELECT ticker, max(date) "
             "FROM published.main.prices WHERE ticker = ANY(?) AND date <= ? "
             "AND close IS NOT NULL GROUP BY ticker)", [ticker, marks, sector.OBSERVATION_START])
        if con.execute("SELECT (SELECT max(date) FROM prices) IS DISTINCT FROM "
                       "(SELECT max(date) FROM published.main.prices)").fetchone()[0]:
            raise ValueError("bounded copy does not reproduce the E1 market watermark")
        con.execute("DETACH published")
        tables = con.execute("SELECT count(*) FROM duckdb_tables() WHERE NOT internal").fetchone()[0]
    return tables


def expected_record(family, before: dict, module) -> dict:
    expected = copy.deepcopy(before)
    runtime = expected[family.frozen_key] if family.frozen_key else expected
    old, new = module.AMENDED_RUNTIME_CONTRACT_SHA256, module.EXPECTED_RUNTIME_CONTRACT_SHA256
    if (runtime["runtime_contract_sha256"] != old or old == new
            or runtime["runtime_contract_files"] != list(module.AMENDED_RUNTIME_CONTRACT_FILES)):
        raise ValueError("input is not the candidate's exact deployed runtime identity")
    if module._runtime_contract_sha256() != new:
        raise ValueError("candidate's runtime files are not pinned")
    runtime.update(runtime_contract_sha256=new, runtime_contract_files=list(module.RUNTIME_CONTRACT_FILES))
    if family.key == "xs" and runtime.get("signal_boundary") is not None:
        contract = runtime["signal_boundary"]["protocol_contract"]
        if contract["runtime_contract_sha256"] != old:
            raise ValueError("input XS boundary does not carry the deployed identity")
        contract["runtime_contract_sha256"] = new
    return expected


def normalized_markdown(text: str, digest: str, family: str) -> str:
    text = text.replace(digest, "<runtime digest>")
    if family == "e1":
        text = re.sub(r"(report generated )\d{4}-\d\d-\d\d \d\d:\d\d UTC", r"\1<time>", text)
    return text


def rehearse(ref: str, latest: Path, fresh: Path) -> None:
    candidate = repin.REPO_ROOT
    snapshot = latest.resolve(strict=True)
    if (latest.name != snapshots.LATEST_NAME or not latest.is_symlink()
            or snapshot.parent != latest.parent.resolve() or not snapshots.SNAPSHOT_PATTERN.fullmatch(snapshot.name)):
        raise ValueError("expected a published latest link to its immutable sibling generation")
    if (fresh.is_relative_to(candidate) or fresh.is_relative_to(snapshot.parent.parent)
            or ((snapshot.parents[2] / ".git").exists() and fresh.is_relative_to(snapshot.parents[2]))
            or store_limits.store_path_guarded(fresh)):
        raise ValueError("scratch must be outside the checkout and store")
    ref = repin.git(candidate, "rev-parse", "--verify", f"{ref}^{{commit}}")
    fresh.mkdir(mode=0o700, parents=True, exist_ok=False)
    market = fresh / "forward-inputs.duckdb"
    original = snapshot.stat()
    source_bytes = {}
    for family in repin.FAMILIES:
        for path in (Path(family.report), Path(family.report).with_suffix(".md")):
            content = subprocess.check_output(["git", "show", f"{ref}:{path.as_posix()}"], cwd=candidate)
            source_bytes[path] = (candidate / path).read_bytes()
            (fresh / path).parent.mkdir(parents=True, exist_ok=True)
            (fresh / path).write_bytes(content)
    checkpoint = json.loads((fresh / repin.FAMILIES[0].report).read_bytes())
    tables = copy_market(snapshot, market, checkpoint["experiment_id"])
    digest = hashlib.file_digest
    with market.open("rb") as handle:
        input_hash = digest(handle, "sha256").digest()
    print(f"source={snapshot.name} copied_tables={tables} bytes={market.stat().st_size}", flush=True)
    env = {**os.environ, "PYTHONPATH": str(candidate), "TRADING_ENGINE_DB": str(market),
           "TRADING_ENGINE_DATA_DIR": str(fresh / "data"), "PYTHONDONTWRITEBYTECODE": "1"}
    problems = []
    for family in repin.FAMILIES:
        module = importlib.import_module(family.module)
        path = fresh / family.report
        md = path.with_suffix(".md")
        before, prior_md = path.read_bytes(), md.read_text()
        try:
            expected = expected_record(family, json.loads(before), module)
            result = subprocess.run(repin.migration_argv(sys.executable, family), cwd=candidate,
                                    env=env, capture_output=True, text=True, timeout=1800)
            (fresh / f"{family.key}.log").write_text(result.stdout + result.stderr)
            if result.returncode:
                last = (result.stderr or result.stdout).strip().splitlines()[-1]
                unchanged = path.read_bytes() == before and md.read_text() == prior_md
                raise ValueError(f"exit {result.returncode}; inputs intact={unchanged}; {last}")
            actual = json.loads(path.read_bytes())
            if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
                raise ValueError("record differs outside the exact permitted transition: "
                                 + ", ".join(repin._differences(expected, actual)))
            if normalized_markdown(prior_md, module.AMENDED_RUNTIME_CONTRACT_SHA256, family.key) != (
                    normalized_markdown(md.read_text(), module.EXPECTED_RUNTIME_CONTRACT_SHA256, family.key)):
                raise ValueError("rendered report changed beyond identity or generation time")
            print(f"{family.key}: migrated exact predecessor; nonidentity fields and evidence unchanged")
        except ValueError as exc:
            print(f"{family.key}: REFUSED {exc}")
            problems.append(family.key)
    with market.open("rb") as handle:
        if digest(handle, "sha256").digest() != input_hash:
            problems.append("disposable input store changed")
    now = snapshot.stat()
    if (latest.resolve(strict=True) != snapshot or (original.st_dev, original.st_ino, original.st_size,
            original.st_mtime_ns) != (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns)):
        problems.append("published generation changed during rehearsal")
    if any((candidate / path).read_bytes() != content for path, content in source_bytes.items()):
        problems.append("source reports changed")
    if problems:
        raise SystemExit("rehearsal refused: " + ", ".join(problems))
    print("PASS: all three reports migrated on the read-only disposable input store")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("usage: rehearse_landing_records.py DEPLOYED PUBLISHED_LATEST NEW_SCRATCH")
    rehearse(sys.argv[1], Path(sys.argv[2]).expanduser(), Path(sys.argv[3]).expanduser().resolve())
