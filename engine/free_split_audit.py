"""Offline split-discovery comparison; never authorizes an operational action."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from engine import free_sources, raw_payload


def _capture_pages(directory, cutoff):
    paths = {}
    for path in Path(directory).iterdir():
        name = re.fullmatch(r"([0-9a-f]{64})\.json(?:\.zst)?", path.name)
        if name:
            stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
            digest = name[1]
            paths[digest] = min(stamp, paths.get(digest, stamp))
    pages = []
    for digest, stamp in sorted(paths.items(), key=lambda pair: (pair[1], pair[0])):
        if stamp > cutoff:
            continue
        body = raw_payload.read(Path(directory) / f"{digest}.json", expected_sha256=digest)
        rows, next_url = free_sources.parse_massive_splits(body)
        values = defaultdict(set)
        for row in rows:
            values[row["ticker"], row["ex_date"]].add(row["split_to"] / row["split_from"])
        dates = [row["ex_date"] for row in rows]
        # Missing keys strictly inside a sorted terminal page are absence evidence,
        # not proof of a reconciled withdrawal or completeness of the request chain.
        interior = (min(dates), max(dates)) if (dates and dates == sorted(dates)
                    and not next_url and len(rows) < free_sources.MAX_SPLIT_RESULTS) else None
        pages.append((stamp, digest, values, interior))
    if not pages or not any(values for _, _, values, _ in pages):
        raise ValueError("no captured split rows at the supplied cutoff")
    return pages


def compare_history(snapshot, directory: Path, *, cutoff: datetime) -> dict:
    """Compare Yahoo split keys to retained pages; caller supplies a read-only snapshot.

    Cache-file mtimes and the earliest retained Yahoo fetch/adjudication of the
    same value are diagnostics only. Neither reconstructs first discovery.
    """
    if cutoff.utcoffset() is None:
        raise ValueError("split comparison cutoff needs an explicit timezone")
    pages = _capture_pages(directory, cutoff)
    observed = defaultdict(lambda: defaultdict(list))
    for stamp, digest, values, _ in pages:
        for key, ratios in values.items():
            for ratio in ratios:
                observed[key][ratio].append((stamp, digest))
    first_day, last_day = min(k[1] for k in observed), max(k[1] for k in observed)
    records = []
    for ticker, ex, value, fetched, decided in snapshot.execute("""
        SELECT c.ticker,c.ex_date,c.value,c.fetched_at,s.applied_at
        FROM corporate_actions c LEFT JOIN split_adjustments s
          ON s.ticker=c.ticker AND s.ex_date=c.ex_date AND s.ratio=c.value
        WHERE c.kind='split' AND c.source='yfinance' ORDER BY c.ex_date,c.ticker
    """).fetchall():
        key = (ticker, ex)
        versions = observed.get(key, {})
        if ex < first_day or ex > last_day:
            status = "outside_feed_dates"
        elif not versions:
            status = "missing_key"
        elif value not in versions:
            status = "ratio_mismatch"
        elif len(versions) > 1:
            status = "ratio_ambiguous"
        else:
            status = "exact"
        earliest = versions[value][0][0] if value in versions else None
        known_by = min((d.replace(tzinfo=timezone.utc) for d in (fetched, decided) if d),
                       default=None)
        last_positive = max((stamp for v in versions.values() for stamp, _ in v), default=None)
        later_absences = sum(1 for stamp, _, page_values, interior in pages
                             if last_positive and stamp > last_positive and interior
                             and interior[0] < ex < interior[1] and ex <= stamp.date()
                             and key not in page_values)
        records.append({
            "ticker": ticker, "ex_date": ex.isoformat(), "yahoo_ratio": value, "status": status,
            "feed_ratios": sorted(versions), "first_equal_page_mtime": earliest,
            "yahoo_known_by": known_by,
            "equal_page_mtime_by_yahoo_stamp": earliest <= known_by if earliest and known_by else None,
            "later_terminal_page_absences": later_absences,
        })
    return {
        "cutoff": cutoff.isoformat(), "first_ex_date": first_day.isoformat(),
        "last_ex_date": last_day.isoformat(), "feed_keys": len(observed),
        "capture_pages": [digest for _, digest, _, _ in pages],
        "counts": dict(Counter(row["status"] for row in records)), "rows": records,
    }
