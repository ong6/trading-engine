"""Small executable specifications for paper stock accounts; no engine dependencies.

Sources: docs/architecture/paper-account-contract.md (admission, units, accounting);
docs/site/paper-books.md (execution costs); docs/settlement-runbook.md (settlements).
Each input price is an observation supplied by the scenario, never a generated fallback.
"""

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal


def _d(number):
    return Decimal(str(number))


def eligible(kind, received_at, opens_at, closes_at):
    """Check the cutoff for the specified session; next_open assumes a completed signal."""
    if kind == "next_open":
        return received_at < opens_at
    if kind == "moo":
        return received_at <= opens_at - timedelta(minutes=2)
    if kind == "moc":
        return received_at <= closes_at - timedelta(minutes=10)
    raise ValueError(kind)


def quote(kind, side, open_px, close_px, adverse_bps):
    reference = {"moo": open_px, "next_open": open_px, "moc": close_px}[kind]
    sign = {"buy": 1, "cover": 1, "sell": -1, "short": -1}[side]
    return _d(reference) * (1 + sign * _d(adverse_bps) / 10_000)


def subshare_commission(qty, px):
    """IBKR US stock pricing disclosure, fractional share examples, read 2026-12-30."""
    qty, px = _d(qty), _d(px)
    if not 0 < qty < 1 or px <= 0:
        raise ValueError("expected a positive sub-share execution")
    return max(_d("0.01"), qty * px / 100)


def fee(day, kind, side, qty, px):
    """USD, Q4 2026, Nasdaq listed equities >= $1 and executions of at least one share.

    Undated IBKR Pro US tiered (lowest volume band) and Nasdaq Trading Price List
    (Opening Cross, Closing Cross Tier F) as observed 2026-12-30, not a certification
    of historical venue or broker terms. The Nasdaq rates are a paper assumption.
    Dated Q4 rules: CAT Fee Alerts 2026-1/2, SEC order 2026-04233, FINRA 2026-021.
    The P22 cost contract rounds the total once, half up.
    """
    qty, px = _d(qty), _d(px)
    if not date(2026, 10, 1) <= day <= date(2026, 12, 31) or qty < 1 or px < 1:
        raise ValueError("outside the documented fee example domain")
    commission = min(px * qty / 100, max(_d("0.35"), qty * _d("0.0035")))
    auction = {"moo": "0.0015", "next_open": "0.0015", "moc": "0.0016"}[kind]
    # Per-share: auction + clearing + two CAT assessments. SRO pass-through is on
    # commission, not notional. Section 31 is on sales; the Q4 TAF is paused.
    fees = commission * _d("1.000735") + qty * (_d(auction) + _d("0.0002") + _d("0.000003"))
    if side in ("short", "sell"):
        fees += qty * px * _d("0.0000206")
    return fees.quantize(_d("0.01"), rounding=ROUND_HALF_UP)


def delisting(last_trade, last_close, inactive_since, subsequent_sessions):
    """Unsourced cash close-out, given the current inactive run and trusted bar history."""
    if last_trade is None or inactive_since is None or inactive_since < last_trade:
        return None
    return _d(last_close) if subsequent_sessions >= 5 else None


class State:
    """Signed-share cash journal; calls are made in economic event order."""

    def __init__(self, initial_cash):
        self.cash = _d(initial_cash)
        self.positions = {}

    def _set(self, ticker, qty):
        if qty:
            self.positions[ticker] = qty
        else:
            self.positions.pop(ticker, None)

    def execute(self, ticker, side, qty, px, fee):
        qty = _d(qty)
        before = self.positions.get(ticker, 0)
        valid = {
            "buy": before >= 0,
            "sell": before >= qty,
            "short": before <= 0,
            "cover": -before >= qty,
        }
        if qty <= 0 or not valid[side]:
            raise ValueError("a fill cannot sell or cover a position the account does not hold")
        movement = qty if side in ("buy", "cover") else -qty
        self.cash -= movement * _d(px) + _d(fee)
        self._set(ticker, before + movement)

    def split(self, ticker, ratio):
        self._set(ticker, self.positions.get(ticker, 0) * _d(ratio))

    def dividend(self, ticker, dps, withholding=0):
        # Entitlement is opening inventory before ex-date fills. A short owes gross.
        gross = self.positions.get(ticker, 0) * _d(dps)
        self.cash += gross - max(gross, 0) * _d(withholding)

    def settle(self, ticker, kind, price=0, into=None, ratio=0):
        qty = self.positions.pop(ticker, 0)
        if kind in ("cash", "stock"):
            self.cash += qty * _d(price)
        if kind == "stock":
            self._set(into, self.positions.get(into, 0) + qty * _d(ratio))
        elif kind not in ("cash", "worthless"):
            raise ValueError(kind)

    def equity(self, marks):
        return self.cash + sum(qty * _d(marks[ticker]) for ticker, qty in self.positions.items())
