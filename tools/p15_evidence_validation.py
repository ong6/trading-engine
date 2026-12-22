"""Read-only integrity checks for P15 pre-open and event evidence."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time, timedelta, timezone

import duckdb

from engine import p15_event_sources
from engine.lib.db import REAL_BAR_SQL
from engine.lib.provenance import canonical_sha256
from engine.p15_calendar import observed_sessions
from engine.verify_prices import TOLERANCE_ABS_USD, TOLERANCE_BP, _diff_bp, _within_tolerance

MAX_AUDIT_ROWS = 100_000


def validation_sessions(
    con: duckdb.DuckDBPyConnection, *, source_market_date: date,
    entry_date: date, exit_date: date, horizon_sessions: int,
    include_source_date: bool = False, missing_bar_status: str = "complete",
) -> list[date]:
    """Return a stored label's current date-only SPY session calendar."""
    if missing_bar_status == "complete":
        return observed_sessions(con, after=entry_date, through=exit_date, include_after=True)
    return observed_sessions(con, after=source_market_date, include_after=include_source_date,
                             limit=horizon_sessions)


def material_revision(stored: dict, current: dict) -> bool:
    """Whether current bars change a stored label beyond the price verifier's tolerance.

    Bars settle after a label is written, so its prefix hash changes when any field of any
    bar moves. Every price the label records, both SPY legs through their return, and the
    net result must replay within the tolerance; dates and bar status must be identical.
    """
    if any(stored[key] != current[key] for key in ("entry_date", "exit_date",
                                                    "missing_bar_status")):
        return True

    def prices(label):
        entry = float(label["entry_open"])
        return (entry, float(label["exit_close"]), *(
            entry * (1 + float(label[key]))
            for key in ("maximum_adverse_excursion", "maximum_favorable_excursion")
            if stored.get(key) is not None))

    return not (
        all(_within_tolerance(old, new, TOLERANCE_BP, TOLERANCE_ABS_USD)
            for old, new in zip(prices(stored), prices(current), strict=True))
        and _diff_bp(1 + stored["spy_return"], 1 + current["spy_return"]) <= TOLERANCE_BP
        and abs(stored["net_excess_return"] - current["net_excess_return"]) * 10_000
        <= TOLERANCE_BP
    )


def record_revision(status: dict, revision: str | None, label_id: int) -> None:
    """Count one label under the material or the immaterial source revisions."""
    if revision is not None:
        key = "labels_source_revised" + ("_immaterial" if revision == "immaterial" else "")
        status[f"{key}_ids"].append(int(label_id))
        status[key] += 1


def revision_status() -> dict:
    return {"labels_source_revised": 0, "labels_source_revised_ids": [],
            "labels_source_revised_immaterial": 0,
            "labels_source_revised_immaterial_ids": []}


def daily_label_source_revised(
    con: duckdb.DuckDBPyConnection, *, ticker: str, source_market_date: date,
    entry_date: date, exit_date: date, horizon_sessions: int,
    price_prefix_sha256: str, generated_at: datetime, label_outcome,
    error_type, error_message: str, include_source_date: bool = False,
    missing_bar_status: str = "complete", stored: dict | None = None,
) -> str | None:
    """Validate immutable dates and classify how current bars differ from a label.

    Without the stored label values any changed prefix is material. With them, a changed
    SPY leg is found too: the prefix hash covers the asset's bars only.
    """
    sessions = validation_sessions(
        con, source_market_date=source_market_date, entry_date=entry_date,
        exit_date=exit_date, horizon_sessions=horizon_sessions,
        include_source_date=include_source_date, missing_bar_status=missing_bar_status,
    )
    if (len(sessions) != horizon_sessions
            or (missing_bar_status == "complete" and (
                sessions[0] != entry_date or sessions[-1] != exit_date
            ))):
        raise error_type(error_message)
    current = label_outcome(con, ticker, sessions, generated_at)
    if current is None:
        return "material"
    same_prefix = current["price_prefix_sha256"] == price_prefix_sha256
    if same_prefix and (stored is None or stored["spy_return"] == current["spy_return"]):
        return None
    return "material" if stored is None or material_revision(stored, current) else "immaterial"


def enforce_bounds(con: duckdb.DuckDBPyConnection, error_type) -> None:
    tables = (
        "agent_evaluation_traces", "agent_evaluation_decisions", "agent_evaluation_labels_v2",
        "p15_evaluation_origin_grid", "p15_evaluation_looks", "p15_evaluation_look_anchors",
        "p15_price_fetch_batches", "price_fetch_attempts",
        "p15_scoring_runs", "p15_scoring_samples", "p15_scoring_news_responses",
        "p15_order_intents", "p15_limit_attempts", "p15_book_windows", "p15_book_fills",
        "p15_limit_labels", "p15_preopen_runs", "p15_preopen_decisions",
        "p15_preopen_news_responses", "p15_event_triggers", "p15_event_windows",
        "p15_event_calls", "p15_event_decisions", "p15_event_labels",
    )
    for table in tables:
        exists = con.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name=?", [table]
        ).fetchone()[0]
        if exists and con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] > MAX_AUDIT_ROWS:
            raise error_type(f"P15 evidence exceeds bounded audit size: {table}")
    for table in ("sim_orders", "sim_fills", "sim_equity"):
        exists = con.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name=?", [table]
        ).fetchone()[0]
        if exists and con.execute(
            f"SELECT COUNT(*) FROM {table} WHERE portfolio_id IN "
            "('p15_ai_ranked','p15_rule_control','p15_hybrid_veto')"
        ).fetchone()[0] > MAX_AUDIT_ROWS:
            raise error_type(f"P15 evidence exceeds bounded audit size: {table}")


def validate_links(con: duckdb.DuckDBPyConnection, error_type) -> None:
    if con.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name='p15_scoring_runs'"
    ).fetchone()[0]:
        bad = con.execute(
            "SELECT COUNT(*) FROM p15_scoring_runs r LEFT JOIN agent_evaluation_traces t "
            "ON t.trace_sha256=r.aggregate_trace_sha256 AND t.policy_id=r.policy_id "
            "AND t.source_kind='p15_scoring_run' AND t.source_identifier=CAST(r.id AS VARCHAR) "
            "WHERE r.status='completed' AND t.id IS NULL"
        ).fetchone()[0]
        if bad:
            raise error_type("P15 completed scoring run has no canonical trace")
    if con.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name='agent_evaluation_decisions'"
    ).fetchone()[0]:
        orphan_decisions = con.execute(
            "SELECT COUNT(*) FROM agent_evaluation_decisions d LEFT JOIN agent_evaluation_traces t "
            "ON t.id=d.trace_id WHERE t.id IS NULL AND "
            "json_extract_string(d.decision_payload,'$.scoring_status') IS NOT NULL"
        ).fetchone()[0]
        orphan_labels = con.execute(
            "SELECT COUNT(*) FROM agent_evaluation_labels_v2 l LEFT JOIN "
            "agent_evaluation_decisions d ON d.id=l.decision_id WHERE d.id IS NULL"
        ).fetchone()[0]
        if orphan_decisions or orphan_labels:
            raise error_type("P15 scoring evidence has orphan rows")


def validate_common_labels(
    con, generated_at: datetime, error_type, label_outcome,
) -> dict:
    status = revision_status()
    if not con.execute(
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE table_name='agent_evaluation_labels_v2'"
    ).fetchone()[0]:
        return status
    rows = con.execute(
        "SELECT l.*,d.ticker FROM agent_evaluation_labels_v2 l "
        "JOIN agent_evaluation_decisions d ON d.id=l.decision_id "
        "WHERE l.label_basis='common_entry' AND l.labeled_at<=? ORDER BY l.id",
        [generated_at.replace(tzinfo=None)],
    )
    columns = [item[0] for item in rows.description]
    for values in rows.fetchall():
        row = dict(zip(columns, values, strict=True))
        body = {key: row[key] for key in (
            "schema_version", "decision_id", "horizon_sessions", "label_basis", "entry_open",
            "exit_close", "asset_return", "spy_return", "excess_return",
            "maximum_adverse_excursion", "maximum_favorable_excursion", "price_prefix_sha256",
            "missing_bar_status", "round_trip_cost_bps", "net_return", "net_excess_return",
        )}
        if row["schema_version"] >= 2:
            body["spy_net_return"] = row["spy_net_return"]
        body.update(entry_date=row["entry_date"].isoformat(), exit_date=row["exit_date"].isoformat())
        close = datetime.combine(
            row["exit_date"], p15_event_sources.session_close(row["exit_date"]),
            p15_event_sources.ET,
        ).astimezone(timezone.utc).replace(tzinfo=None)
        if (canonical_sha256(body) != row["label_sha256"]
                or row["labeled_at"] < close):
            raise error_type("common-entry label evidence differs")
        if row["schema_version"] >= 2:
            record_revision(status, daily_label_source_revised(
                con, ticker=row["ticker"],
                source_market_date=row["entry_date"],
                entry_date=row["entry_date"], exit_date=row["exit_date"],
                horizon_sessions=row["horizon_sessions"],
                price_prefix_sha256=row["price_prefix_sha256"],
                generated_at=generated_at, label_outcome=label_outcome,
                error_type=error_type, error_message="common-entry label evidence differs",
                include_source_date=True,
                missing_bar_status=row["missing_bar_status"], stored=row,
            ), row["id"])
    return status


def validate_preopen(con: duckdb.DuckDBPyConnection, generated_at: datetime, error_type) -> None:
    from server import p15_preopen

    orphans = con.execute(
        "SELECT (SELECT COUNT(*) FROM p15_preopen_decisions d LEFT JOIN p15_preopen_runs r "
        "ON r.id=d.run_id WHERE r.id IS NULL)+(SELECT COUNT(*) FROM p15_preopen_news_responses n "
        "LEFT JOIN p15_preopen_runs r ON r.id=n.run_id WHERE r.id IS NULL)"
    ).fetchone()[0]
    if orphans:
        raise error_type("P15 pre-open evidence has orphan rows")
    for run_id, run_status in con.execute(
        "SELECT id,status FROM p15_preopen_runs WHERE status<>'running' ORDER BY id"
    ).fetchall():
        try:
            p15_preopen._replay_run(con, int(run_id), run_status)
        except p15_preopen.PreopenError as exc:
            raise error_type("P15 pre-open evidence differs") from exc
    for intent_id, intent_status, session_date, outcome in con.execute(
        "SELECT d.intent_id,i.status,r.session_date,a.outcome "
        "FROM p15_preopen_decisions d JOIN p15_preopen_runs r ON r.id=d.run_id "
        "JOIN p15_order_intents i ON i.id=d.intent_id LEFT JOIN "
        "(SELECT intent_id,outcome FROM p15_limit_attempts WHERE outcome LIKE 'cancelled_%' "
        "QUALIFY ROW_NUMBER() OVER (PARTITION BY intent_id ORDER BY attempt_date DESC)=1) a "
        "ON a.intent_id=d.intent_id WHERE d.decision='cancel' ORDER BY d.id"
    ).fetchall():
        closed = generated_at.astimezone(p15_preopen.ET).date() > session_date
        if intent_status != "cancelled" or outcome not in {
            None, "cancelled_would_fill", "cancelled_limit_not_reached"
        } or (closed and outcome is None):
            raise error_type(f"P15 cancelled intent {intent_id} evidence differs")
    unreviewed = con.execute(
        "SELECT a.attempt_date,i.id FROM p15_limit_attempts a "
        "JOIN p15_order_intents i ON i.id=a.intent_id "
        "WHERE i.order_role='entry' AND i.status<>'cancelled' "
        "AND i.portfolio_id IN ('p15_ai_ranked','p15_hybrid_veto') "
        "AND NOT EXISTS (SELECT 1 FROM p15_preopen_decisions d "
        "JOIN p15_preopen_runs r ON r.id=d.run_id WHERE r.policy_id=? "
        "AND r.session_date=a.attempt_date AND r.status<>'running' "
        "AND d.intent_id=i.id) ORDER BY a.attempt_date,i.id LIMIT 1",
        [p15_preopen.POLICY_ID],
    ).fetchone()
    if unreviewed is not None:
        raise error_type(
            f"P15 AI-book entry {unreviewed[1]} met the {unreviewed[0]} open with no "
            "pre-open run"
        )


def validate_book_links(con: duckdb.DuckDBPyConnection, error_type) -> dict:
    missing = con.execute(
        "SELECT (SELECT COUNT(*) FROM sim_fills f LEFT JOIN p15_book_fills p "
        "ON p.order_id=f.order_id WHERE f.portfolio_id IN "
        "('p15_ai_ranked','p15_rule_control','p15_hybrid_veto') AND p.order_id IS NULL)+"
        "(SELECT COUNT(*) FROM sim_orders o LEFT JOIN p15_order_intents i "
        "ON i.sim_order_id=o.id WHERE o.portfolio_id IN "
        "('p15_ai_ranked','p15_rule_control','p15_hybrid_veto') AND i.id IS NULL)+"
        "(SELECT COUNT(*) FROM p15_book_fills f LEFT JOIN p15_order_intents i "
        "ON i.id=f.intent_id WHERE i.id IS NULL)"
    ).fetchone()[0]
    if missing:
        raise error_type("P15 book evidence has orphan rows")
    missing_windows = con.execute(
        "SELECT e.portfolio_id,e.date,"
        "(SELECT MAX(w2.market_date) FROM p15_book_windows w2 "
        "WHERE w2.portfolio_id=e.portfolio_id),"
        "(SELECT MAX(e2.date) FROM sim_equity e2 WHERE e2.portfolio_id=e.portfolio_id) "
        "FROM sim_equity e LEFT JOIN p15_book_windows w "
        "ON w.portfolio_id=e.portfolio_id AND w.market_date=e.date WHERE e.portfolio_id IN "
        "('p15_ai_ranked','p15_rule_control','p15_hybrid_veto') AND w.portfolio_id IS NULL "
        "AND e.date<>(SELECT MIN(e3.date) FROM sim_equity e3 "
        "WHERE e3.portfolio_id=e.portfolio_id) ORDER BY e.portfolio_id,e.date"
    ).fetchall()
    pending_dates = set()
    for _portfolio_id, equity_date, latest_window, latest_equity in missing_windows:
        if (latest_window is None or equity_date <= latest_window
                or equity_date != latest_equity):
            raise error_type("P15 book evidence has orphan rows")
        pending_dates.add(equity_date)
    if len(pending_dates) > 1:
        raise error_type("P15 book evidence has orphan rows")
    dates = [item.isoformat() for item in sorted(pending_dates)]
    return {"book_windows_pending": len(dates), "book_windows_pending_dates": dates}


_FACT_COLUMNS = (
    "schema_version,entity_id,security_id,fact_type,event_at,published_at,available_at,"
    "ingested_at,revision,normalized_payload,normalized_sha256,source,source_version,"
    "receipt_sha256,previous_fact_sha256,fact_sha256"
)


def _fact_rows(cursor) -> list[dict]:
    columns = [item[0] for item in cursor.description]
    return [dict(zip(columns, values, strict=True)) for values in cursor.fetchall()]


def _fact_identity_matches(row: dict) -> bool:
    identity = {key: row[key] for key in (
        "schema_version", "entity_id", "security_id", "fact_type", "revision",
        "normalized_sha256", "source", "source_version", "receipt_sha256",
        "previous_fact_sha256",
    )}
    identity.update(
        event_at=row["event_at"].isoformat(),
        published_at=(
            None if row["published_at"] is None else row["published_at"].isoformat()
        ),
        available_at=row["available_at"].isoformat(),
        ingested_at=row["ingested_at"].isoformat(),
    )
    return (
        canonical_sha256(json.loads(row["normalized_payload"]))
        == row["normalized_sha256"]
        and canonical_sha256(identity) == row["fact_sha256"]
    )


def _entry_fact_candidates(con, security_id: str, entry_at, labeled_at) -> list[dict]:
    return _fact_rows(con.execute(
        f"SELECT {_FACT_COLUMNS} FROM bitemporal_facts WHERE security_id=? "
        "AND fact_type='intraday.ohlcv.5m' AND event_at=? "
        "AND available_at<=? AND ingested_at<=? "
        "QUALIFY revision=MAX(revision) OVER "
        "(PARTITION BY entity_id,fact_type,event_at) ORDER BY entity_id",
        [security_id, entry_at, labeled_at, labeled_at],
    ))


def _first_entry_fact(con, security_id: str, entry_at, entity_id: str | None = None):
    entity_clause = "" if entity_id is None else "AND entity_id=? "
    parameters = [security_id, entry_at, *([] if entity_id is None else [entity_id])]
    rows = _fact_rows(con.execute(
        f"SELECT {_FACT_COLUMNS} FROM bitemporal_facts WHERE security_id=? "
        f"AND fact_type='intraday.ohlcv.5m' AND event_at=? {entity_clause}"
        "ORDER BY ingested_at,available_at,revision LIMIT 1",
        parameters,
    ))
    return None if not rows else rows[0]


def _event_label_body(row: dict) -> dict:
    body = {key: row[key] for key in (
        "decision_id", "horizon_sessions", "label_basis", "entry_px", "exit_close",
        "asset_return", "spy_return", "net_return", "net_excess_return",
        "missing_bar_status", "price_prefix_sha256",
    )}
    body.update(entry_at=row["entry_at"].isoformat(), exit_date=row["exit_date"].isoformat())
    return body


def _next_bar_expected(
    con, row: dict, ticker: str, decision_at, label_outcome, generated_at: datetime,
):
    sessions = validation_sessions(
        con, source_market_date=decision_at.date(),
        entry_date=row["entry_at"].date(), exit_date=row["exit_date"],
        horizon_sessions=row["horizon_sessions"], include_source_date=True,
        missing_bar_status=row["missing_bar_status"],
    )
    outcome = label_outcome(con, ticker, sessions, generated_at) \
        if len(sessions) == row["horizon_sessions"] else None
    if outcome is None:
        return None, []
    assets = _entry_fact_candidates(con, ticker, row["entry_at"], row["labeled_at"])
    spies = _entry_fact_candidates(con, "SPY", row["entry_at"], row["labeled_at"])
    matches = [
        (asset, spy) for asset in assets for spy in spies
        if canonical_sha256({
            "daily": outcome["price_prefix_sha256"],
            "entry_facts": [asset["fact_sha256"], spy["fact_sha256"]],
        }) == row["price_prefix_sha256"]
    ]
    if not matches and len(assets) == len(spies) == 1:
        # The daily bars settled after labeling, so the combined hash cannot replay. The
        # immutable entry facts are unambiguous; the caller compares the economic values.
        matches = [(assets[0], spies[0])]
    if len(matches) != 1:
        return None, matches
    asset_fact, spy_fact = matches[0]
    if not all(_fact_identity_matches(item) for item in matches[0]):
        return None, matches
    asset, spy = json.loads(asset_fact["normalized_payload"]), json.loads(
        spy_fact["normalized_payload"]
    )
    spy_exit = con.execute(
        f"SELECT close FROM prices WHERE ticker='SPY' AND date=? "
        f"AND {REAL_BAR_SQL}", [outcome["exit_date"]],
    ).fetchone()
    if spy_exit is None:
        return None, matches
    entry_px = float(asset["open"])
    spy_return = float(spy_exit[0]) / float(spy["open"]) - 1
    net_return = float(outcome["exit_close"]) * 0.999 / (entry_px * 1.001) - 1
    spy_net = (1 + spy_return) * 0.999 / 1.001 - 1
    expected = {
        "decision_id": row["decision_id"],
        "horizon_sessions": row["horizon_sessions"],
        "label_basis": row["label_basis"],
        "entry_at": row["entry_at"].isoformat(),
        "exit_date": outcome["exit_date"].isoformat(),
        "entry_px": entry_px,
        "exit_close": outcome["exit_close"],
        "asset_return": float(outcome["exit_close"]) / entry_px - 1,
        "spy_return": spy_return,
        "net_return": net_return,
        "net_excess_return": net_return - spy_net,
        "missing_bar_status": outcome["missing_bar_status"],
        "price_prefix_sha256": canonical_sha256({
            "daily": outcome["price_prefix_sha256"],
            "entry_facts": [asset_fact["fact_sha256"], spy_fact["fact_sha256"]],
        }),
    }
    return expected, matches


def _validate_next_bar_label(
    con, row: dict, ticker: str, decision_at, label_outcome, generated_at, error_type,
) -> str | None:
    """Return None when the label replays, else "immaterial" or "unverifiable"."""
    if row["entry_at"] + timedelta(minutes=5) > row["labeled_at"]:
        raise error_type("P15 event label evidence differs")
    first = {
        security_id: _first_entry_fact(con, security_id, row["entry_at"])
        for security_id in (ticker, "SPY")
    }
    if any(item is None or not _fact_identity_matches(item) for item in first.values()):
        raise error_type("P15 event label evidence differs")
    if any(
        item["available_at"] > row["labeled_at"] or item["ingested_at"] > row["labeled_at"]
        for item in first.values()
    ):
        raise error_type("P15 event label evidence differs")
    expected, matches = _next_bar_expected(
        con, row, ticker, decision_at, label_outcome, generated_at,
    )
    if any(not _fact_identity_matches(fact) for pair in matches for fact in pair):
        raise error_type("P15 event label evidence differs")
    if expected is None:
        return "unverifiable"
    for fact in matches[0]:
        first_used = _first_entry_fact(
            con, fact["security_id"], fact["event_at"], fact["entity_id"],
        )
        if (first_used is None or not _fact_identity_matches(first_used)
                or first_used["available_at"] > row["labeled_at"]
                or first_used["ingested_at"] > row["labeled_at"]):
            raise error_type("P15 event label evidence differs")
    return _event_revision(row, expected, "unverifiable")


def _event_revision(row: dict, expected: dict, material: str) -> str | None:
    """Classify a replayed event label; its entry instant must be identical."""
    if canonical_sha256(expected) == row["label_sha256"]:
        return None
    if (expected["entry_at"] != row["entry_at"].isoformat()
            or row["label_basis"] == "next_bar" and expected["entry_px"] != row["entry_px"]):
        return material
    stored, current = ({
        **label, "entry_date": label["entry_at"], "entry_open": label["entry_px"],
        "exit_date": str(label["exit_date"]),
    } for label in ({**row, "entry_at": row["entry_at"].isoformat()}, expected))
    return material if material_revision(stored, current) else "immaterial"


def _event_label_expected(con, row: dict, label_outcome, event_runner, generated_at):
    ticker, decision_at = con.execute(
        "SELECT ticker,decision_at FROM p15_event_decisions WHERE id=?", [row["decision_id"]]
    ).fetchone()
    labeled_at = row["labeled_at"].replace(tzinfo=timezone.utc)
    if row["label_basis"] == "next_session_open":
        sessions = validation_sessions(
            con, source_market_date=decision_at.date(),
            entry_date=row["entry_at"].date(), exit_date=row["exit_date"],
            horizon_sessions=row["horizon_sessions"],
            missing_bar_status=row["missing_bar_status"],
        )
        outcome = label_outcome(con, ticker, sessions, generated_at) \
            if len(sessions) == row["horizon_sessions"] else None
        entry_at = None if outcome is None else datetime.combine(
            outcome["entry_date"], time(9, 30), p15_event_sources.ET
        ).astimezone(timezone.utc).replace(tzinfo=None)
        entry_px = None if outcome is None else float(outcome["entry_open"])
        spy_return = None if outcome is None else float(outcome["spy_return"])
    elif row["missing_bar_status"] == "missing_next_bar_last_available_close":
        decision_day = decision_at.replace(tzinfo=timezone.utc).astimezone(
            p15_event_sources.ET
        ).date()
        labeled_day = labeled_at.astimezone(p15_event_sources.ET).date()
        later_sessions = len(observed_sessions(con, after=decision_day, through=labeled_day))
        last = con.execute(
            f"SELECT date,close FROM prices WHERE ticker=? AND date<? AND {REAL_BAR_SQL} "
            "ORDER BY date DESC LIMIT 1", [ticker, decision_at.date()],
        ).fetchone()
        missing = None
        if (later_sessions >= event_runner.agent_evaluation.MISSING_BAR_GRACE_SESSIONS
                and last is not None and last[1] not in (None, 0)):
            entry_at = datetime.combine(
                last[0], p15_event_sources.session_close(last[0]), p15_event_sources.ET,
            ).astimezone(timezone.utc).replace(tzinfo=None)
            price = float(last[1])
            missing = (entry_at, price, {
                "exit_date": last[0], "exit_close": price, "spy_return": 0.0,
                "missing_bar_status": "missing_next_bar_last_available_close",
                "price_prefix_sha256": canonical_sha256({
                    "requested_basis": "next_bar", "decision_at": decision_at.isoformat(),
                    "asset_rows": [(last[0].isoformat(), price)],
                }),
            })
        entry_at, entry_px, outcome = (None, None, None) if missing is None else missing
        spy_return = 0.0
    else:
        end = datetime.combine(
            decision_at.replace(tzinfo=timezone.utc).astimezone(
                p15_event_sources.ET
            ).date(), p15_event_sources.session_close(decision_at.date()),
            p15_event_sources.ET,
        ).astimezone(timezone.utc).replace(tzinfo=None)
        intraday = con.execute(
            "WITH known AS (SELECT security_id,event_at,normalized_payload,fact_sha256 "
            "FROM bitemporal_facts WHERE fact_type='intraday.ohlcv.5m' AND event_at>? "
            "AND event_at<? AND available_at<=? AND ingested_at<=? QUALIFY revision=MAX(revision) "
            "OVER (PARTITION BY entity_id,fact_type,event_at)) SELECT a.event_at,"
            "a.normalized_payload,a.fact_sha256,s.normalized_payload,s.fact_sha256 FROM known a "
            "JOIN known s ON s.security_id='SPY' AND s.event_at=a.event_at "
            "WHERE a.security_id=? ORDER BY a.event_at LIMIT 1",
            [decision_at, end, row["labeled_at"], row["labeled_at"], ticker],
        ).fetchone()
        sessions = validation_sessions(
            con, source_market_date=decision_at.date(),
            entry_date=row["entry_at"].date(), exit_date=row["exit_date"],
            horizon_sessions=row["horizon_sessions"], include_source_date=True,
            missing_bar_status=row["missing_bar_status"],
        )
        outcome = label_outcome(con, ticker, sessions, generated_at) \
            if intraday is not None and len(sessions) == row["horizon_sessions"] else None
        if outcome is not None:
            entry_at, asset_raw, asset_sha, spy_raw, spy_sha = intraday
            asset, spy = json.loads(asset_raw), json.loads(spy_raw)
            spy_exit = con.execute(
                f"SELECT close FROM prices WHERE ticker='SPY' AND date=? AND {REAL_BAR_SQL}",
                [outcome["exit_date"]],
            ).fetchone()
            if spy_exit is None:
                outcome = None
            else:
                outcome = {**outcome, "price_prefix_sha256": canonical_sha256({
                    "daily": outcome["price_prefix_sha256"],
                    "entry_facts": [asset_sha, spy_sha]})}
                entry_px = float(asset["open"])
                spy_return = float(spy_exit[0]) / float(spy["open"]) - 1
        else:
            entry_at = entry_px = spy_return = None
    if outcome is None:
        return None
    asset_return = float(outcome["exit_close"]) / entry_px - 1
    net_return = float(outcome["exit_close"]) * 0.999 / (entry_px * 1.001) - 1
    spy_net = (1 + spy_return) * 0.999 / 1.001 - 1
    return {"decision_id": row["decision_id"], "horizon_sessions": row["horizon_sessions"],
            "label_basis": row["label_basis"], "entry_at": entry_at.isoformat(),
            "exit_date": outcome["exit_date"].isoformat(), "entry_px": entry_px,
            "exit_close": outcome["exit_close"], "asset_return": asset_return,
            "spy_return": spy_return, "net_return": net_return,
            "net_excess_return": net_return - spy_net,
            "missing_bar_status": outcome["missing_bar_status"],
            "price_prefix_sha256": outcome["price_prefix_sha256"]}


def validate_events(
    con: duckdb.DuckDBPyConnection, error_type, label_outcome, generated_at: datetime,
) -> dict:
    from farm import p15_event_runner

    orphans = con.execute(
        "SELECT (SELECT COUNT(*) FROM p15_event_calls c LEFT JOIN p15_event_windows w "
        "ON w.window_id=c.window_id WHERE w.id IS NULL)+"
        "(SELECT COUNT(*) FROM p15_event_decisions d LEFT JOIN p15_event_windows w "
        "ON w.window_id=d.window_id WHERE w.id IS NULL)+"
        "(SELECT COUNT(*) FROM p15_event_labels l LEFT JOIN p15_event_decisions d "
        "ON d.id=l.decision_id WHERE d.id IS NULL)"
    ).fetchone()[0]
    if orphans:
        raise error_type("P15 event evidence has orphan rows")
    for (window_id,) in con.execute(
        "SELECT window_id FROM p15_event_windows WHERE status<>'running' ORDER BY id"
    ).fetchall():
        try:
            p15_event_runner._replay_window(con, window_id)
        except p15_event_runner.EventRunError as exc:
            raise error_type("P15 event evidence differs") from exc
    for values in con.execute(
        "SELECT session_date,ticker,source,event_type,fact_sha256,triggered_at,trigger_sha256 "
        "FROM p15_event_triggers ORDER BY id"
    ).fetchall():
        identity = {"session_date": values[0].isoformat(), "ticker": values[1],
                    "source": values[2], "event_type": values[3], "fact_sha256": values[4],
                    "triggered_at": values[5].replace(tzinfo=timezone.utc).isoformat()}
        fact = con.execute(
            "SELECT schema_version,entity_id,security_id,fact_type,event_at,published_at,"
            "available_at,ingested_at,revision,normalized_payload,normalized_sha256,source,"
            "source_version,receipt_sha256,previous_fact_sha256,fact_sha256 "
            "FROM bitemporal_facts WHERE fact_sha256=?", [values[4]]
        ).fetchone()
        if fact is None:
            raise error_type("P15 event trigger evidence differs")
        fact_identity = {
            "schema_version": fact[0], "entity_id": fact[1], "security_id": fact[2],
            "fact_type": fact[3], "event_at": fact[4].isoformat(),
            "published_at": None if fact[5] is None else fact[5].isoformat(),
            "available_at": fact[6].isoformat(), "ingested_at": fact[7].isoformat(),
            "revision": fact[8], "normalized_sha256": fact[10], "source": fact[11],
            "source_version": fact[12], "receipt_sha256": fact[13],
            "previous_fact_sha256": fact[14],
        }
        if (canonical_sha256(identity) != values[6]
                or canonical_sha256(json.loads(fact[9])) != fact[10]
                or canonical_sha256(fact_identity) != fact[15]):
            raise error_type("P15 event trigger evidence differs")
        receipt = con.execute(
            "SELECT schema_version,source,dataset,endpoint,request_payload,request_sha256,"
            "requested_at,received_at,http_status,content_type,response_size_bytes,"
            "response_sha256,response_body,license_class,receipt_sha256 "
            "FROM source_response_receipts WHERE receipt_sha256=?", [fact[13]]
        ).fetchone()
        if receipt is None:
            raise error_type("P15 event source receipt is missing")
        receipt_identity = {
            "schema_version": receipt[0], "source": receipt[1], "dataset": receipt[2],
            "endpoint": receipt[3], "request_sha256": receipt[5],
            "requested_at": receipt[6].isoformat(), "received_at": receipt[7].isoformat(),
            "http_status": receipt[8], "content_type": receipt[9],
            "response_size_bytes": receipt[10], "response_sha256": receipt[11],
            "license_class": receipt[13],
        }
        if (hashlib.sha256(receipt[4].encode()).hexdigest() != receipt[5]
                or hashlib.sha256(bytes(receipt[12])).hexdigest() != receipt[11]
                or canonical_sha256(receipt_identity) != receipt[14]):
            raise error_type("P15 event source receipt differs")
    return validate_event_labels(
        con, error_type, label_outcome, generated_at,
    )


def validate_event_labels(
    con: duckdb.DuckDBPyConnection, error_type, label_outcome, generated_at: datetime,
) -> dict:
    from farm import p15_event_runner

    status, unverifiable_ids = revision_status(), []
    labels = con.execute("SELECT * FROM p15_event_labels ORDER BY id")
    columns = [item[0] for item in labels.description]
    for values in labels.fetchall():
        row = dict(zip(columns, values, strict=True))
        if canonical_sha256(_event_label_body(row)) != row["label_sha256"]:
            raise error_type("P15 event label evidence differs")
        ticker, decision_at = con.execute(
            "SELECT ticker,decision_at FROM p15_event_decisions WHERE id=?",
            [row["decision_id"]],
        ).fetchone()
        if row["label_basis"] == "next_bar" and row["missing_bar_status"] == "complete":
            revision = _validate_next_bar_label(
                con, row, ticker, decision_at, label_outcome, generated_at, error_type,
            )
        else:
            expected = _event_label_expected(
                con, row, label_outcome, p15_event_runner, generated_at,
            )
            material = ("material" if row["label_basis"] == "next_session_open"
                        else "unverifiable")
            revision = material if expected is None else _event_revision(row, expected, material)
        if revision == "unverifiable":
            unverifiable_ids.append(int(row["id"]))
        else:
            record_revision(status, revision, row["id"])
    return {
        **status,
        "labels_source_unverifiable": len(unverifiable_ids),
        "labels_source_unverifiable_ids": unverifiable_ids,
    }
