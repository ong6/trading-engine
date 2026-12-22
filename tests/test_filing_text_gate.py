"""The P27 filing-text gate: its definitions, pacing, budget and stop rule. No network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from engine import p16_filing_sources as sources
from farm.textlab import filing_text_gate as gate

RAW = (Path(__file__).parent / "fixtures" / "p16_filings_synthetic.txt").read_bytes()
ACCESSION = "0000099999-26-000001"
NOW = datetime(2026, 12, 22, 13, tzinfo=timezone.utc)
FILING = {"accession": ACCESSION, "form": "8-K", "cik": "0000000123",
          "primary_filename": "primary.htm", "metadata_items": ("2.02", "7.01", "9.01"),
          "json_acceptance": "2026-09-25T20:30:00.000Z"}
LONG = RAW.replace(b"Synthetic release:", b"Synthetic release: " + b"word " * 120).replace(
    b"<p>Synthetic outlook is mixed.</p>", b"<p>" + b"outlook " * 20 + b"</p>")


def _assess(raw=LONG, **changes):
    return gate.assess(raw, {**FILING, **changes}, "2026-12-22T13:00:00Z")


def test_captured_needs_primary_and_results_exhibit_text():
    row = _assess()
    assert row["captured"] and row["usable_primary"] and row["usable_exhibit"]
    assert row["clock"] == "utc_matches"
    assert _assess(RAW)["reasons"] == ["primary text too short", "results exhibit text too short"]
    second = LONG.replace(b"<TYPE>EX-99.1\n", b"<TYPE>EX-99.2\n")
    assert _assess(second)["reasons"] == ["exhibit other_ex99_only"]
    assert _assess(metadata_items=("2.02", "5.02"))["reasons"] == ["declared item not located"]
    assert _assess(b"junk")["reasons"][0].startswith("refused: ")


def test_scope_uses_each_sessions_own_candidates_and_cutoff():
    sessions = [{"session": "2026-12-21", "cutoff": NOW, "tickers": ["AAA", "NOCIK"]}]
    ciks = {"AAA": "0000000001", "BBB": "0000000002"}

    def filing(name, delta):
        return {"accession": name, "json_acceptance": (NOW + delta).isoformat()}

    filings = {"0000000001": [filing("in", -timedelta(days=6)), filing("late", timedelta(seconds=1)),
                              filing("old", -timedelta(days=7))],
               "0000000002": [filing("other", -timedelta(days=1))]}
    assert set(gate.in_scope(sessions, ciks, filings)) == {"in"}


def _fetcher(tmp_path, statuses, waits):
    def dispatch(request, *, load_state, append_event, lock_path):
        load_state()
        append_event({"event_kind": "started", "scan_id": request.scan_id})
        status = statuses.pop(0)
        return sources.SecResponse(status, "text/plain", {}, b"body", NOW, NOW, request.url, 4, True)

    return gate.Fetcher(tmp_path, dispatch=dispatch, sleep=waits.append, clock=lambda: NOW)


def test_fetcher_caches_paces_and_counts_across_restarts(tmp_path):
    waits: list[float] = []
    fetcher = _fetcher(tmp_path, [200, 503, 503, 404], waits)
    url = sources.submissions_url(1)
    assert fetcher.get(url, tmp_path / "a", "submissions")["ok"]
    assert fetcher.get(url, tmp_path / "a", "submissions")["ok"]
    assert fetcher.requests == 1
    assert fetcher.get(url, tmp_path / "b", "submissions") == {"ok": False, "reason": "http_503"}
    assert fetcher.get(url, tmp_path / "c", "submissions") == {"ok": False, "reason": "http_404"}
    assert len(waits) == 3 and all(0.4 < wait <= gate.SPACING_SECONDS for wait in waits)
    assert _fetcher(tmp_path, [], []).requests == 4


@pytest.mark.parametrize("status", [403, 429])
def test_refusal_or_spent_budget_halts(tmp_path, status, monkeypatch):
    fetcher = _fetcher(tmp_path, [status, 200], [])
    with pytest.raises(gate.Halt, match=str(status)):
        fetcher.get(sources.submissions_url(1), tmp_path / "a", "submissions")
    assert not (tmp_path / "a.json").exists()
    monkeypatch.setattr(gate, "MAX_REQUESTS", 1)
    with pytest.raises(gate.Halt, match="budget"):
        fetcher.get(sources.submissions_url(1), tmp_path / "a", "submissions")


def test_output_inside_the_repository_is_refused():
    with pytest.raises(SystemExit):
        gate.main(["--snapshot", "x", "--out", str(gate.REPO_ROOT / "data" / "x")])
