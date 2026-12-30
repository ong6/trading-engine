"""Mutate future observations, not clocks or frozen public registrations."""
import json
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from importlib.util import find_spec

import duckdb
import pytest

from engine.lib import db
from farm import experiment, p16_filing_report
from farm import experiment_runner as forward
from farm.backtest import hist_screen
from farm.replay.corpus import deduplicate_visible_headlines, facts_as_of
from farm.research.canonical import canonical_bytes
from farm.textlab import evaluation
from tests.test_p16_filing_report import _daily, _intraday
from tests.test_textlab_evaluation import SPEC, panel


def _bytes(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str,
                      allow_nan=False).encode()


# Removed executors still have registrations. Do not silently call those covered
# or let a restored/new executable bypass the mutation test.
_REGISTRATIONS = sorted(path for path in experiment.EXPERIMENTS_DIR.iterdir()
                        if path.suffix in {".yaml", ".yml", ".json"})
_DAY = date(2024, 1, 8)


def _prices(con, ticker):
    con.execute("""CREATE TABLE prices AS
        SELECT ?::VARCHAR AS ticker, day::DATE AS date, 100.+n AS open, 102.+n AS high,
               99.+n AS low, 101.+n AS close, 1.e7 AS volume, NULL::TIMESTAMP AS fetched_at
        FROM (SELECT day, row_number() OVER (ORDER BY day) AS n
              FROM generate_series(DATE '2022-10-01', DATE '2024-02-01', INTERVAL 1 DAY) f(day)
              WHERE isodow(day) BETWEEN 1 AND 5)""", [ticker])


@pytest.mark.parametrize("path", _REGISTRATIONS, ids=lambda path: path.name)
def test_public_experiment_readers_are_future_invariant(path):
    if path.name == "credit-confirmed-spy-v1.yaml":
        assert find_spec("farm.credit_confirmed_experiment") is None
        return
    if path.name in {"agent-2022-contamination-probes-v1.json", "agent-2022-replay-v1.json"}:
        assert find_spec("farm.agent_2022_replay") is None
        return
    with closing(duckdb.connect(":memory:")) as con:
        if path.name == "e1-spy-monday.yaml":
            cfg = experiment.load_config(path)
            ticker = cfg["instrument"]

            def read():
                rows = experiment.build_trades(cfg, con).set_index("date")
                assert rows.at[_DAY, "regime"] != "unknown"
                return (_bytes(rows.at[_DAY, "regime"]), _bytes(rows.loc[_DAY].to_dict()),
                        _bytes(rows.loc[rows.index > _DAY].to_dict("records")))

        elif path.name == "e1-spy-monday.forward.json":
            cfg, _ = forward.load_forward_config(None, str(path))
            ticker = cfg["params"]["ticker"]
            weekday = forward.WEEKDAY[cfg["params"]["weekday"]]

            def read():
                bars = forward._mondays(con, ticker, weekday, _DAY, _DAY + timedelta(days=7))
                at = datetime.combine(_DAY, forward.SETTLE_UTC, timezone.utc)
                assert not forward.validate_oos_schedule(cfg, [], bars, at - timedelta(seconds=1))
                eligible = forward.validate_oos_schedule(cfg, [], bars, at)
                assert eligible == [_DAY]
                _, open_, close = bars[0]
                return (_bytes(eligible), _bytes(forward.compute_trade(con, ticker, _DAY, open_, close)),
                        _bytes(bars[1:]))

        else:
            pytest.fail(f"no mutation probe for public experiment registration {path.name}")
        _prices(con, ticker)
        decision, label, later = read()
        con.execute("UPDATE prices SET close=open/2, low=open/3, volume=1 WHERE date > ?", [_DAY])
        changed_decision, changed_label, changed_later = read()
        assert changed_later != later
        assert (changed_decision, changed_label) == (decision, label)
        # Today's close is a label, not a pre-open regime or a schedule input.
        con.execute("UPDATE prices SET close=open, volume=5.e6 WHERE date = ?", [_DAY])
        new_decision, new_label, _ = read()
        assert new_decision == decision and new_label != label


def test_filing_controls_and_completed_evaluation_ignore_later_prices():
    rows, prices = panel()
    cut = rows[0]["prior_to"]
    maturity = max(row["exit"] for row in rows)

    def features():
        return _bytes(evaluation.controls(prices["A"], prices["INDEX"], cut, SPEC))

    def report():
        return _bytes(evaluation.evaluate(rows, prices, SPEC))

    original_features, original_report = features(), report()
    for frame in prices.values():
        mask = frame.index > maturity
        assert mask.any()
        frame.loc[mask, ["open_price", "close_price", "total_open", "total_close"]] *= 4
        frame.loc[mask, "dollar_volume"] *= 3
    assert (features(), report()) == (original_features, original_report)
    # Within-window outcome changes are allowed to change the report, not the controls.
    prices["A"].loc[maturity, ["close_price", "total_close"]] *= 3
    assert features() == original_features and report() != original_report


def test_walkforward_screen_future_prices_and_listing_cannot_reorder_a_past_rank():
    with closing(duckdb.connect(":memory:")) as con:
        db.init_schema(con)
        con.execute("ALTER TABLE prices RENAME TO empty_prices")
        _prices(con, "A")
        con.execute("INSERT INTO prices SELECT 'B', date, 20, 21, 19, 20, volume, fetched_at FROM prices")
        later = _DAY + timedelta(days=3)

        def read():
            con.execute("DELETE FROM screen_results")
            hist_screen.screen_sessions(con, [_DAY, later], passing_only=False, verbose=False)
            fields = ", ".join(hist_screen.SCREEN_COLS)
            return tuple(_bytes(con.execute(
                f"SELECT {fields} FROM screen_results WHERE run_date=? ORDER BY ticker", [day]
            ).fetchall()) for day in (_DAY, later))

        prefix, future = read()
        assert len(json.loads(prefix)) == 2 and b'"A"' in prefix
        con.execute("UPDATE prices SET close=4, low=3, high=5, open=4 WHERE ticker='A' AND date > ?", [_DAY])
        con.execute("INSERT INTO prices SELECT 'NEW', date, open, high, low, close, volume, fetched_at "
                    "FROM prices WHERE ticker='A' AND date > ?", [_DAY])
        new_prefix, new_future = read()
        assert new_prefix == prefix and new_future != future


@pytest.mark.parametrize("basis", ["next_session_open", "next_bar"])
def test_filing_label_at_maturity_ignores_a_later_price_receipt(basis):
    decided = datetime(2024, 1, 5, 15, 2, tzinfo=timezone.utc)
    target = p16_filing_report.entry_target(decided, basis)
    entry = target.date()
    cutoff = datetime.combine(entry, datetime.min.time(), timezone.utc) + timedelta(hours=23)
    daily = [_daily("A", entry, 100, 110), _daily("SPY", entry, 100, 100)]
    intraday = [_intraday(name, target, 100) for name in ("A", "SPY")]

    def read(at):
        return p16_filing_report.make_label(
            decided_at=decided, labelled_at=at, security_id="A", horizon=1,
            entry_basis=basis, daily_rows=daily, intraday_rows=intraday)

    assert read(target)["status"] == "pending"
    mature = read(cutoff)
    assert mature["status"] == "available" and mature["asset_return"] > 0
    late = (cutoff + timedelta(days=1)).isoformat()
    for rows, field in ((daily, "close"), (intraday, "open")):
        revised = dict(rows[0], ingested_at=late)
        revised[field] = 500
        revised.pop("row_sha256")
        rows.append(revised | {"row_sha256": p16_filing_report.canonical_sha256(revised)})
    assert _bytes(read(cutoff)) == _bytes(mature)


def test_replay_feature_revisions_are_bounded_by_receipt_time():
    at = datetime(2024, 1, 5, 14, tzinfo=timezone.utc)
    early, late = (at - timedelta(seconds=1)).isoformat(), (at + timedelta(seconds=1)).isoformat()
    fact = {"fact_id": "fixture", "revision": 1, "value": 4, "available_at_replay": early}
    news = {"source": "fixture", "source_id": "1", "headline": "First receipt",
            "event_at": early, "available_at_replay": early}
    revised = fact | {"available_at_replay": late, "revision": 2, "value": 40}
    new_story = news | {"available_at_replay": late, "source_id": "2", "headline": "New receipt"}

    def read(facts, stories, cutoff):
        return canonical_bytes([facts_as_of(facts, cutoff), deduplicate_visible_headlines(stories, cutoff)])

    prefix = read([fact], [news], at)
    assert read([revised, fact], [new_story, news], at) == prefix
    assert read([revised, fact], [new_story, news], at + timedelta(seconds=1)) != prefix
