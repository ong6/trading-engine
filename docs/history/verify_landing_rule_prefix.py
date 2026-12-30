"""Compare the historical rule prefix in two independently pinned checkouts.

Usage: python verify_landing_rule_prefix.py DEPLOYED PUBLISHED_LATEST LEGACY_TREE
CANDIDATE_TREE inactive|YYYY-MM-DD. No store, report or checkout is written.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import date, timezone
from pathlib import Path

XS = "data/reports/forward/xs_momentum_12_1"
P15 = ("data/reports/agent-eval/p15.md", "data/reports/agent-evaluation.json",
       "data/reports/agent-eval/p15-look-anchors.jsonl")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(*args):
    return subprocess.check_output(["git", *args])


def serialized(value):
    return (json.dumps(value, indent=2, sort_keys=True, default=str) + "\n").encode()


def receipt(value):
    return hashlib.sha256(serialized(value)).hexdigest()


def xs_prefix(con, ref):
    from engine import xs_forward_review as xs

    saved = git("show", f"{ref}:{XS}.json")
    published = json.loads(saved)
    old = published["frozen_runtime"]
    if old["runtime_contract_sha256"] == xs.EXPECTED_RUNTIME_CONTRACT_SHA256:
        rebuilt = xs.evaluate(con, published)
    else:
        migrated = xs.migrate_runtime_contract(con, published)
        rebuilt = xs.evaluate(con, migrated)
        runtime = rebuilt["frozen_runtime"]
        require(runtime["runtime_contract_sha256"] == xs.EXPECTED_RUNTIME_CONTRACT_SHA256
                and runtime["runtime_contract_files"] == list(xs.RUNTIME_CONTRACT_FILES)
                and old["runtime_contract_sha256"] == xs.AMENDED_RUNTIME_CONTRACT_SHA256,
                "unexpected runtime transition")
        for key in ("runtime_contract_sha256", "runtime_contract_files"):
            runtime[key] = old[key]
        boundary = runtime["signal_boundary"]["protocol_contract"]
        require(boundary["runtime_contract_sha256"] == xs.EXPECTED_RUNTIME_CONTRACT_SHA256,
                "unexpected XS signal boundary identity")
        boundary["runtime_contract_sha256"] = old["signal_boundary"]["protocol_contract"][
            "runtime_contract_sha256"]
    require(serialized(rebuilt) == saved, "rebuilt XS watermark differs outside runtime identity")
    require(xs.render(rebuilt).encode() == git("show", f"{ref}:{XS}.md"),
            "rebuilt XS Markdown differs from publication")

    # Older orders can acquire a new status. These are the two rules on the same
    # retained inputs, not reconstructed point-in-time verdicts for earlier closes.
    dates = con.execute(
        "SELECT a.date FROM sim_equity a JOIN sim_equity b USING (date) "
        "WHERE a.portfolio_id=? AND b.portfolio_id=? AND a.date>=? ORDER BY a.date",
        [xs.CANDIDATE_ID, xs.CONTROL_ID, xs.OBSERVATION_START]).fetchall()
    audits = [(day, xs._execution_audit(con, day)) for (day,) in dates]
    require(audits and audits[-1][1] == published["execution"], "XS watermark audit differs")
    commits = git("log", "--first-parent", "--format=%H", ref, "--", f"{XS}.json").decode().split()
    for commit in commits:
        raw = git("show", f"{commit}:{XS}.json")
        report = json.loads(raw)
        require(serialized(report) == raw and xs.render(report).encode() == git(
            "show", f"{commit}:{XS}.md"), f"XS publication bytes differ at {commit}")
    return {"stored_xs_reports": len(commits), "shared_closes": len(dates),
            "execution_seq": receipt(audits)}


def p15_prefix(published):
    from engine import p15_calendar
    from engine.lib import db
    from engine.p15_evaluation import POLICY_ID

    # Copy only session identity/availability into RAM. The two source SELECTs
    # contain no prices, filing text, label values, or returns.
    with db.connect(":memory:") as con:
        for table, columns in (("prices", "ticker,date,fetched_at"),
                               ("price_observation_rejects",
                                "ticker,date,interval,reason,fetched_at,recorded_at")):
            rows = published.execute(f"SELECT {columns} FROM {table} WHERE ticker='SPY'").fetch_df()
            with db.registered_frame(con, "source_rows", rows):
                con.execute(f"CREATE TABLE {table} AS SELECT * REPLACE (date::DATE AS date) "
                            "FROM source_rows")
        sessions = p15_calendar.observed_sessions(con)
        direct = p15_calendar.observed_sessions(published)
        require(bool(sessions) and sessions == direct, "narrowed clock inputs differ from snapshot")
        labels = [
            published.execute(
                "SELECT l.id,l.label_sha256,l.labeled_at,t.market_date,l.horizon_sessions,false "
                "FROM agent_evaluation_labels_v2 l "
                "JOIN agent_evaluation_decisions d ON d.id=l.decision_id "
                "JOIN agent_evaluation_traces t ON t.id=d.trace_id WHERE t.policy_id=? ORDER BY l.id",
                [POLICY_ID]).fetchall(),
            published.execute(
                "SELECT l.id,l.label_sha256,l.labeled_at,d.decision_at::DATE,l.horizon_sessions,"
                "l.label_basis='next_bar' FROM p15_event_labels l JOIN p15_event_decisions d "
                "ON d.id=l.decision_id ORDER BY l.id").fetchall(),
            published.execute("SELECT intent_id,label_sha256,labeled_at,attempt_date,"
                              "horizon_sessions,true FROM p15_limit_labels ORDER BY intent_id").fetchall(),
        ]
        cutoffs = sorted({row[2] for table in labels for row in table})
        require(labels[0] and cutoffs, "missing P15 label evidence")
        prefix = [(stamp, receipt(p15_calendar.observed_sessions(
            con, known_at=stamp.replace(tzinfo=timezone.utc)))) for stamp in cutoffs]
        windows = sorted({(n, *row[2:]) for n, table in enumerate(labels) for row in table})
        bounded = [p15_calendar.observed_sessions(
            con, after=day, through=sessions[-1], include_after=include,
            known_at=stamp.replace(tzinfo=timezone.utc) if n == 0 else None, limit=horizon)
            for n, stamp, day, horizon, include in windows]
    return {"p15_sessions": len(sessions), "p15_receipt_cutoffs": len(cutoffs),
            "label_windows": len(windows), "p15_clock": receipt([sessions, prefix, windows, bounded]),
            "stored_labels": sum(map(len, labels)),
            "p15_label_identities": receipt(labels)}


def published_latest(value):
    latest = Path(value).expanduser().absolute()
    snap = latest.resolve(strict=True)
    require(latest.name == "market-latest.duckdb" and latest.is_symlink()
            and snap.parent == latest.parent.resolve() and snap.parent.name == "snapshots"
            and snap.parent.parent.name == "store"
            and re.fullmatch(r"market-\d{8}T\d{12}Z(?:-\d+)?\.duckdb", snap.name),
            "expected the published latest link pointing to its immutable sibling")
    return snap


def probe(ref, latest, mode):
    from engine import p15_calendar
    from engine.lib import db
    from engine.xs_forward_review import REPO_ROOT

    require(REPO_ROOT.resolve() == Path.cwd().resolve(), "wrong checkout imported")
    require(not git("status", "--porcelain"), "proof checkout is dirty")
    git("merge-base", "--is-ancestor", ref, "HEAD")
    paths = (*P15, f"{XS}.md", f"{XS}.json")
    require(not git("log", "-1", "--format=%H", f"{ref}..HEAD", "--", *paths),
            "an intervening commit modified a published report")
    git("diff", "--exit-code", ref, "--", *paths)
    marker = getattr(p15_calendar, "PROSPECTIVE_RULES_FROM", "legacy")
    expected = None if mode == "inactive" else mode
    require(marker == expected, "wrong prospective rule configuration for the requested proof")
    with db.connect(published_latest(latest), read_only=True) as con:
        watermark = con.execute("SELECT max(date) FROM prices").fetchone()[0]
        if mode not in ("inactive", "legacy"):
            require(date.fromisoformat(mode) > watermark, "snapshot overlaps the new rule")
        result = {**xs_prefix(con, ref), **p15_prefix(con)}
    result["stored_p15_publications"] = len(git(
        "log", "--format=%H", "--first-parent", ref, "--", P15[0]).splitlines())
    print(json.dumps(result, sort_keys=True))


def compare(ref, latest, before, after, mode):
    snap = published_latest(latest)
    sources = [Path(p).expanduser().resolve(strict=True) for p in (before, after)]
    require(sources[0] != sources[1], "supply independent legacy and prospective checkouts")
    if mode != "inactive":
        date.fromisoformat(mode)
    stat = snap.stat()
    reports = []
    for tree, setting in zip(sources, ("legacy", mode), strict=True):
        env = {**os.environ, "PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1"}
        raw = subprocess.check_output(
            [sys.executable, str(Path(__file__).resolve()), "--probe", ref,
             str(Path(latest).expanduser().absolute()), setting],
            env=env, cwd=tree)
        reports.append(json.loads(raw))
    now = snap.stat()
    require(published_latest(latest) == snap and (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            == (now.st_ino, now.st_size, now.st_mtime_ns), "published generation changed")
    differing = [k for k in reports[0] if reports[0][k] != reports[1][k]]
    require(not differing, "historical prefix differs: " + ", ".join(differing))
    r = reports[0]
    print(f"PASS {snap.name} {mode}: {r['stored_xs_reports']} XS publications, "
          f"{r['shared_closes']} retrospective execution audits, "
          f"{r['stored_p15_publications']} P15 publications retained, {r['p15_sessions']} P15 sessions, "
          f"{r['p15_receipt_cutoffs']} clock cutoffs, {r['label_windows']} label windows, "
          f"{r['stored_labels']} retained label identities")


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--probe":
        probe(*sys.argv[2:])
    elif len(sys.argv) == 6:
        compare(*sys.argv[1:])
    else:
        raise SystemExit(__doc__)
