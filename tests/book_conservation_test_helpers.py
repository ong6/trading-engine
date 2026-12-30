"""Independent reconciliation of public league money receipts, without replaying strategies.

``reconcile(con)`` only selects data. The caller supplies an explicitly read-only
generation for the published-book audit; the test suite uses synthetic in-memory data.
All quantities in the comparison are expressed in the latest retained price units.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from itertools import accumulate
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


def _rows(con, query, *args):
    return con.execute(query, list(args)).fetchall()


def _end(day):
    return datetime.combine(day, time.max, NY).astimezone(timezone.utc).replace(tzinfo=None)


def _local(stamp):
    return stamp.replace(tzinfo=timezone.utc).astimezone(NY).date()


@dataclass(frozen=True)
class Bar:
    day: date
    opening: float
    close: float
    fetched: datetime | None
    first: datetime | None
    replaced: datetime | None = None


class Market:
    def __init__(self, bars, splits):
        self.splits = splits
        self.by_day = defaultdict(lambda: defaultdict(list))
        for symbol, bar in bars:
            self.by_day[symbol][bar.day].append(bar)
        self.days = {symbol: sorted(history) for symbol, history in self.by_day.items()}

    def remaining(self, symbol, day):
        return math.prod(r for ex, r in self.splits.get(symbol, ()) if ex > day)

    def fill_units(self, symbol, signal, day, ref):
        ratios = [r for ex, r in reversed(self.splits.get(symbol, ())) if ex > day]
        if not ratios:
            return 1.
        first = bisect_right(self.days.get(symbol, []), signal) if signal else None
        candidates = {day}
        if first is not None and first < len(self.days[symbol]) and self.days[symbol][first] <= day:
            candidates.add(self.days[symbol][first])
        observations = [b.opening for d in candidates for b in self.by_day[symbol].get(d, ())
                        if b.replaced is None]
        # A continuous price ratio is never a share ratio. Accept only a unique
        # recorded split product corroborated by the order's observed open.
        factors = {1., *accumulate(ratios, lambda a, b: a * b)}
        possible = {f for f in factors if any(abs(math.log(ref / op / f)) <= math.log(1.02)
                                               for op in observations)}
        if len(possible) != 1:
            raise ValueError(f"cannot establish receipt units for {symbol} on {day}: {possible}")
        return possible.pop()

    def mark(self, symbol, day, cutoff, mode):
        """Latest close, or a retained predecessor at the cut; never invent missing prices."""
        days = self.days.get(symbol, [])
        end = bisect_right(days, day)
        for idx in range(end - 1, -1, -1):
            bar_day = days[idx]
            versions = self.by_day[symbol][bar_day]
            current = next((b for b in versions if b.replaced is None), None)
            if mode == "latest":
                if current is not None:
                    return current.close, "latest"
                continue
            eligible = [b for b in versions if b.replaced is not None and b.replaced > cutoff
                        and b.fetched is not None and b.fetched <= cutoff]
            if eligible:
                old = min(eligible, key=lambda b: b.replaced)
                # Predecessors carry the units observable at their own capture;
                # later applied share changes affect the comparable per-share price.
                return old.close / self.remaining(symbol, max(bar_day, _local(old.fetched))), "predecessor"
            if current is not None and current.fetched is not None and current.fetched <= cutoff:
                return current.close, "dated_current"
            if (mode == "first_seen" and current is not None and current.first is not None
                    and current.first <= cutoff):
                # This only proves the bar existed; it does not pin the old close.
                return current.close, "first_presence_only"
        return None, "unknown"


@dataclass
class Journal:
    cash: float
    qty: dict = field(default_factory=lambda: defaultdict(float))

    def apply(self, entry):
        symbol, cash, deltas = entry
        self.cash += cash
        for name, delta in deltas:
            self.qty[name] += delta
            if abs(self.qty[name]) < 1e-9:
                del self.qty[name]

    def value(self, market, day, cutoff, mode):
        total, sources = [], Counter()
        for name, qty in self.qty.items():
            price, source = market.mark(name, day, cutoff, mode)
            sources[source] += 1
            if price is not None:
                total.append(qty * price)
        return None if sources["unknown"] else math.fsum(total), dict(sources)


def _ledger(con):
    books = dict(_rows(con, "SELECT id,initial_cash FROM portfolios p JOIN portfolio_accounts_v a "
                       "ON a.portfolio_id=p.id WHERE pa_engine='league' AND pa_visibility='public'"))
    ids = list(books)
    fills = _rows(con, "SELECT f.portfolio_id,f.ticker,f.fill_date,o.signal_date,f.order_id,f.side,"
                  "f.qty,f.open_px,f.fill_px,coalesce(ff.total_usd,0) FROM sim_fills f "
                  "LEFT JOIN sim_fill_fees ff USING(order_id) LEFT JOIN sim_orders o ON o.id=f.order_id "
                  "WHERE f.portfolio_id IN (SELECT unnest(?)) ORDER BY 1,3,5", ids)
    divs = _rows(con, "SELECT portfolio_id,ticker,ex_date,qty,dps,amount FROM sim_dividends "
                 "WHERE portfolio_id IN (SELECT unnest(?)) ORDER BY 1,3,2", ids)
    settlements = _rows(con, "SELECT portfolio_id,ticker,effective,qty,price,kind,into_ticker,ratio,"
                        "created_at FROM sim_settlements WHERE portfolio_id IN (SELECT unnest(?)) "
                        "ORDER BY 1,3,2", ids)
    flows = _rows(con, "SELECT portfolio_id,event_date,seq,amount FROM sim_cash_events "
                  "WHERE portfolio_id IN (SELECT unnest(?)) ORDER BY 1,2,3", ids)
    marks = _rows(con, "SELECT portfolio_id,date,cash,equity,n_positions FROM sim_equity "
                  "WHERE portfolio_id IN (SELECT unnest(?)) ORDER BY 1,2", ids)
    return books, fills, divs, settlements, flows, marks


def _market(con, symbols, start, end):
    splits = defaultdict(list)
    for sym, ex, ratio in _rows(con, "SELECT ticker,ex_date,ratio FROM split_adjustments "
                                "WHERE ticker IN (SELECT unnest(?)) AND ex_date BETWEEN ? AND ? "
                                "AND outcome IN ('applied','noop_restated','superseded_by_refetch') "
                                "AND ratio>0 ORDER BY ticker,ex_date", symbols, start, end):
        splits[sym].append((ex, ratio))
    geom = ("open>0 AND isfinite(open) AND low>0 AND isfinite(low) AND isfinite(close) "
            "AND isfinite(high) AND close BETWEEN low AND high AND volume>0 "
            "AND (open BETWEEN low AND high OR timezone('America/New_York',"
            "timezone('UTC',fetched_at))::date<=date)")
    bars = []
    for table, history in (("prices", False), ("price_observation_rejects", True)):
        where = " AND reason IN ('replacement_predecessor','split_restatement_predecessor')" if history else ""
        stamp = "recorded_at" if history else "NULL"
        for sym, *values in _rows(con, f"SELECT ticker,date,open,close,fetched_at,first_fetched_at,{stamp} "
                                  f"FROM {table} WHERE ticker IN (SELECT unnest(?)) AND date BETWEEN ? AND ? "
                                  f"AND {geom}{where}", symbols, start, end):
            bars.append((sym, Bar(*values)))
    # A stale position can be valued on the last real close before this window.
    for sym, *values in _rows(con, "SELECT ticker,date,open,close,fetched_at,first_fetched_at "
                             f"FROM prices WHERE ticker IN (SELECT unnest(?)) AND date<? AND {geom} "
                             "QUALIFY row_number() OVER(PARTITION BY ticker ORDER BY date DESC)=1", symbols, start):
        bars.append((sym, Bar(*values)))
    return Market(bars, splits)


def _dividend_receipts(con, symbols):
    """Identify a unique distribution added between successful snapshots of the count."""
    all_ex = defaultdict(list)
    for s, day in _rows(con, "SELECT ticker,ex_date FROM corporate_actions WHERE kind='dividend' "
                        "AND ticker IN (SELECT unnest(?)) ORDER BY 1,2", symbols):
        all_ex[s].append(day)
    prior, receipts = {}, {}
    for s, day, count in _rows(con, "SELECT ticker,fetched_on,n_dividends FROM actions_fetch_log "
                              "WHERE status='ok' AND ticker IN (SELECT unnest(?)) AND n_dividends IS NOT NULL "
                              "ORDER BY ticker,fetched_on,attempted_at", symbols):
        if s in prior:
            last_day, last_count = prior[s]
            if count == last_count + 1:
                # A next-session publication often reports the previous day's
                # ex-date, inclusive here. Multiple candidates are not proof.
                possible = [ex for ex in all_ex[s] if last_day <= ex <= day]
                if len(possible) == 1:
                    receipts.setdefault((s, possible[0]), day)
        prior[s] = (day, count)
    return receipts


def reconcile(con, *, backfill=None):
    """Compare every public league close. Explicit optional backfill is a dated incident input."""
    books, fills, divs, deals, flows, marks = _ledger(con)
    if not marks:
        return []
    symbols = sorted({r[1] for r in fills} | {r[6] for r in deals if r[6]})
    start = min([r[1] for r in marks] + [r[2] for r in fills])
    end = max(r[1] for r in marks)
    market = _market(con, symbols, start, end)
    receipt = _dividend_receipts(con, symbols)
    windows = dict(((book, day), stamp) for book, day, stamp in _rows(
        con, "SELECT portfolio_id,market_date,completed_at FROM p15_book_windows "
        "WHERE portfolio_id IN (SELECT unnest(?))", list(books)) if stamp)
    effective, posted = defaultdict(list), defaultdict(list)

    def add(book, day, booked, key, entry):
        effective[book].append((day, key, entry))
        posted[book].append((booked, key, entry))

    for book, sym, day, signal, oid, side, qty, ref, px, fee in fills:
        sign = {"buy": 1, "cover": 1, "sell": -1, "short": -1}[side]
        factor = market.fill_units(sym, signal, day, ref)
        add(book, day, day, (3, oid), (sym, -sign * qty * px - fee, [(sym, sign * qty * factor)]))
    for book, sym, day, qty, dps, amount in divs:
        if not math.isclose(qty * dps, amount, rel_tol=1e-12, abs_tol=1e-8):
            raise ValueError("dividend receipt quantity times rate disagrees with amount")
        booked = receipt.get((sym, day), day)
        if backfill and day < backfill:
            booked = max(booked, backfill)
        add(book, day, booked, (1, sym), (sym, qty * dps, []))
    for book, sym, day, qty, px, kind, into, ratio, stamp in deals:
        deltas = [(sym, -qty * market.remaining(sym, day))]
        if kind == "stock":
            deltas.append((into, qty * ratio * market.remaining(into, day)))
        elif kind not in {"cash", "worthless"}:
            raise ValueError(kind)
        add(book, day, max(_local(stamp), day), (2, sym), (sym, qty * px, deltas))
    for book, day, seq, amount in flows:
        add(book, day, day, (4, seq), (None, amount, []))

    states, pending = {}, {}
    for book, cash in books.items():
        states[book] = (Journal(cash), Journal(cash))
        pending[book] = [sorted(entries[book], reverse=True, key=lambda e: e[:2])
                         for entries in (effective, posted)]
    rows = []
    for book, day, recorded_cash, equity, n_positions in marks:
        fold, booked = states[book]
        for state, events in zip(states[book], pending[book], strict=True):
            while events and events[-1][0] <= day:
                state.apply(events.pop()[2])
        cutoff = windows.get((book, day), _end(day))
        latest, _ = fold.value(market, day, cutoff, "latest")
        if latest is None:
            raise ValueError(f"unpriced effective holding: {book} {day}")
        booked_value, _ = booked.value(market, day, cutoff, "latest")
        dated, evidence = booked.value(market, day, cutoff, "vintage")
        first, weak = booked.value(market, day, cutoff, "first_seen")
        unit = abs(equity) / 10_000
        target = equity - recorded_cash
        bp = lambda value: None if value is None else value / unit  # noqa: E731
        rows.append(dict(book=book, day=day.isoformat(), threshold_bp=0.1,
                         effective_equity_bp=bp(fold.cash + latest - equity),
                         effective_cash_bp=bp(fold.cash - recorded_cash),
                         effective_holdings_bp=bp(latest - target),
                         dated_cash_bp=bp(booked.cash - recorded_cash),
                         dated_deals_holdings_bp=bp(booked_value - target),
                         vintage_holdings_bp=bp(None if dated is None else dated - target),
                         presence_holdings_bp=bp(None if first is None else first - target),
                         effective_count=len(fold.qty), booking_count=len(booked.qty),
                         recorded_count=n_positions, vintage_sources=evidence, presence_sources=weak))
    return rows
