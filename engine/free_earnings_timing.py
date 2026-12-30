"""Offline session timing for a filing linked to a known earnings date."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from engine import sec_acceptance
from engine.lib.data_quality import session_schedule


@dataclass(frozen=True)
class FilingTiming:
    timing: str
    confidence: str
    reason: str
    available_at: datetime | None


def filing_timing(
    *, earnings_date: date, form: str, items: str, sgml: str | None = None,
    label: str | None = None, received_at: datetime | None = None,
) -> FilingTiming:
    """Classify the filing clock, not a confirmed announcement time.

    The caller must independently match the issuer and reported earnings date.
    ``available_at`` is the filing evidence clock only: it does not establish
    when a date or identifier from another source was knowable.
    """
    if not isinstance(earnings_date, date) or isinstance(earnings_date, datetime):
        raise ValueError("earnings_date must be a calendar date")
    if received_at is not None and received_at.utcoffset() is None:
        raise ValueError("receipt must have an explicit offset")
    instant = sec_acceptance.available_at(sgml=sgml, label=label, received_at=received_at)
    if sgml is not None and received_at is not None and instant > received_at:
        return FilingTiming("unknown", "unavailable", "receipt_precedes_acceptance", None)
    if form == "8-K/A":
        reason = "amendment"
    elif form != "8-K" or "2.02" not in {token.strip() for token in items.split(",")}:
        reason = "not_item_202"
    elif instant is None or sgml is None:
        reason = "no_verified_acceptance"
    else:
        local = instant.astimezone(sec_acceptance.ET)
        if local.date() != earnings_date:
            reason = "date_mismatch"
        else:
            schedule = session_schedule(earnings_date.year)
            if earnings_date.isoformat() not in schedule.index:
                return FilingTiming("unknown", "unavailable", "not_exchange_session", instant)
            session = schedule.loc[earnings_date.isoformat()]
            if instant < session.market_open:
                bucket = "before_open"
            elif instant < session.market_close:
                bucket = "regular_session"
            else:
                bucket = "after_close"
            return FilingTiming(bucket, "filing_proxy_low", "sgml_acceptance", instant)
    return FilingTiming("unknown", "unavailable", reason, instant)
