"""IBKR cost by order size, venue and time of day, for new study registrations only.

One side costs the stored IBKR fee table, plus a half-spread on a continuous fill, plus size
impact. An auction order pays no spread: it gets the auction print and moves it. Every number is
frozen as of ``FROZEN_ON``; a revision is a new profile. The profiles are deliberately absent from
the ``sim.costs`` registry, so no paper book or account can select them. Sources, the choices
between them and what is not measured: ``docs/plans/p28-research-gate-v2.md`` (Cost model).
"""
from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date

from engine.lib.provenance import canonical_sha256

from .ibkr_pro_tiered_v1 import PROFILE as FEES
from .profiles import FeeBreakdown

FROZEN_ON = date(2026, 12, 23)
CALIBRATION_MONTH = "202609"
# Trailing 60-session median dollar volume. Each tuple below has one value per tier.
TIERS = ("<1M", "1-5M", "5-20M", "20-50M", "50-250M", ">250M")
TIER_FLOORS_USD = (1e6, 5e6, 20e6, 50e6, 250e6)
# Half-spreads in bp: median stock (USD 5 or more) in the CALIBRATION_MONTH public Rule 605 files
# of two market makers, market and marketable limit orders; then the 75th percentile of the quoted one.
EFFECTIVE_BPS = (18.3, 10.3, 6.7, 5.0, 3.0, 1.6)
QUOTED_BPS = (47.8, 28.7, 15.7, 9.7, 7.6, 4.1)
QUOTED_P75_BPS = (106.3, 49.6, 27.1, 16.7, 12.0, 6.5)
MIDPOINT_BPS = tuple(round((low + high) / 2, 2)
                     for low, high in zip(EFFECTIVE_BPS, QUOTED_BPS, strict=True))
# Spread before 09:35 and from 09:35 to 10:00, as a multiple of the 10:00-15:49 spread.
FIRST_MINUTES_RATIO = (2.22, 3.55, 4.91, 4.57, 6.19, 4.31)
EARLY_RATIO = (1.79, 2.71, 3.17, 2.95, 3.16, 2.08)
HALF_TICK_USD = 0.005
# Published auction impact in bp of an order worth 1% of daily volume (mean of NYSE and Nasdaq).
OPEN_IMPACT_BPS = (96.25, 96.25, 65.5, 65.5, 39.9, 39.9)
CLOSE_IMPACT_BPS = (31.45, 31.45, 9.95, 9.95, 7.35, 7.35)
IMPACT_VOLATILITY_COEFFICIENT = 0.7
# Largest order the model prices, as a share of volume: 5% of the opening minute or the closing
# auction, 1% of the day for a continuous fill and 0.25% before 10:00.
AUCTION_CAP = 0.05
CONTINUOUS_CAP = 0.01
EARLY_CAP = 0.0025
OPENING_MINUTE_SHARE = (0.020, 0.012, 0.011, 0.012, 0.014, 0.012)
CLOSING_AUCTION_SHARE = (0.10, 0.17, 0.18, 0.12, 0.08, 0.04)

_OPEN = frozenset({"moo", "open_auction", "next_open", "limit_on_open"})
_CLOSE = frozenset({"moc", "close_auction"})
_CONTINUOUS = frozenset({"market", "intraday_bar"})


def tier_index(mdv60: float) -> int:
    if not math.isfinite(mdv60) or mdv60 <= 0:
        raise ValueError("a size-aware cost needs a positive median dollar volume")
    return bisect_right(TIER_FLOORS_USD, mdv60)


def _bucket(fill_kind: str, at: str | None) -> str:
    """open, close, first_minutes, early or day."""
    if fill_kind in _OPEN:
        return "open"
    if fill_kind in _CLOSE:
        return "close"
    if fill_kind not in _CONTINUOUS:
        raise ValueError(f"no size-aware cost for fill kind {fill_kind!r}")
    hour, minute = map(int, (at or "").split(":")) if at else (-1, 0)
    clock = hour * 60 + minute
    if not 570 <= clock <= 960:
        raise ValueError("a continuous fill needs a New York time between 09:30 and 16:00")
    return "first_minutes" if clock < 575 else "early" if clock < 600 else "day"


def volume_cap_usd(*, mdv60: float, fill_kind: str, at: str | None = None,
                   auction_volume_usd: float | None = None) -> float:
    """Largest order in dollars; pass a trailing median auction volume when one is known."""
    tier, bucket = tier_index(mdv60), _bucket(fill_kind, at)
    if bucket in {"open", "close"}:
        share = (OPENING_MINUTE_SHARE if bucket == "open" else CLOSING_AUCTION_SHARE)[tier]
        return AUCTION_CAP * (share * mdv60 if auction_volume_usd is None else auction_volume_usd)
    return (CONTINUOUS_CAP if bucket == "day" else EARLY_CAP) * mdv60


@dataclass(frozen=True)
class SizeCost:
    fees: FeeBreakdown
    spread_bps: float
    impact_bps: float
    market_usd: float
    total_usd: float


@dataclass(frozen=True)
class SizeProfile:
    id: str
    description: str
    spread_bps: tuple[float, ...]
    impact_multiple: float

    @property
    def payload(self) -> dict:
        return {
            "id": self.id, "description": self.description, "frozen_on": FROZEN_ON.isoformat(),
            "calibration_month": CALIBRATION_MONTH,
            "fees_sha256": FEES.sha256, "tier_floors_usd": TIER_FLOORS_USD,
            "spread_bps": self.spread_bps, "first_minutes_ratio": FIRST_MINUTES_RATIO,
            "early_ratio": EARLY_RATIO, "half_tick_usd": HALF_TICK_USD,
            "open_impact_bps": OPEN_IMPACT_BPS, "close_impact_bps": CLOSE_IMPACT_BPS,
            "impact_volatility_coefficient": IMPACT_VOLATILITY_COEFFICIENT,
            "impact_multiple": self.impact_multiple,
            "caps": [AUCTION_CAP, CONTINUOUS_CAP, EARLY_CAP],
            "opening_minute_share": OPENING_MINUTE_SHARE,
            "closing_auction_share": CLOSING_AUCTION_SHARE,
        }

    @property
    def sha256(self) -> str:
        return canonical_sha256(self.payload)

    def cost(self, *, side: str, notional: float, price: float, mdv60: float,
             daily_volatility: float, fill_kind: str, session_date: date,
             at: str | None = None, instrument="stock", shares: float | None = None) -> SizeCost:
        """One side in dollars. ``daily_volatility`` is a trailing daily return SD (0.03 = 3%)."""
        if not all(math.isfinite(value) and value > 0 for value in (notional, price)):
            raise ValueError("notional and price must be positive and finite")
        if not math.isfinite(daily_volatility) or daily_volatility < 0:
            raise ValueError("daily volatility must be finite and not negative")
        tier, bucket = tier_index(mdv60), _bucket(fill_kind, at)
        share_of_volume = notional / mdv60
        spread = 0.0
        impact = IMPACT_VOLATILITY_COEFFICIENT * daily_volatility * 1e4 * math.sqrt(share_of_volume)
        if bucket in {"open", "close"}:
            published = (OPEN_IMPACT_BPS if bucket == "open" else CLOSE_IMPACT_BPS)[tier]
            impact = max(impact, published * math.sqrt(share_of_volume / 0.01))
        else:
            ratio = {"first_minutes": FIRST_MINUTES_RATIO[tier], "early": EARLY_RATIO[tier],
                     "day": 1.0}[bucket]
            spread = max(self.spread_bps[tier] * ratio, HALF_TICK_USD / price * 1e4)
        impact *= self.impact_multiple
        fees = FEES.charge(side=side, qty=notional / price if shares is None else shares,
                           price=price, fill_kind=fill_kind, instrument=instrument,
                           session_date=session_date)
        market = notional * (spread + impact) / 1e4
        return SizeCost(fees, spread, impact, market, fees.total_usd + market)


IBKR_SIZE_V1 = SizeProfile(
    "ibkr_size_v1", "IBKR fees, midpoint of public effective and quoted spread, size impact.",
    MIDPOINT_BPS, 1.0)
IBKR_SIZE_HARSH_V1 = SizeProfile(
    "ibkr_size_harsh_v1", "Harsher case: 75th-percentile quoted spread and double impact.",
    QUOTED_P75_BPS, 2.0)
