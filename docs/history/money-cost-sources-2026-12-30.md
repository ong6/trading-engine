# Paper transaction costs: source check, 2026-12-30

This compares the frozen paper schedule with independent public disclosures. Dollars are USD.
Examples below are synthetic fee-calculator calls, not market observations or broker receipts.
The schedule records a retrieval date of October 6, 2026; the account cutover was October 19.
A web table seen on December 30 establishes neither its October terms nor an actual historical
charge. A dated regulatory order can establish a cutoff even on a non-trading day. The profile's
open-ended date rows do not establish that an earlier or later fee was identical.

## Stocks and options

| Component | Source, applicability and comparison |
|---|---|
| Whole-share commission | The [broker's US tiered schedule](https://portal.interactivebrokers.com/en/pricing/commissions-stocks.php) shows $0.0035/share up to 300,000 shares/month, $0.35 minimum/order, maximum 1% of value. The higher-volume bands ($0.0020, $0.0015, $0.0010, $0.0005) are not modeled. Exchange, clearing and regulatory fees are additional. |
| Fractional commission | Footnote 8 on that table specifies the greater of 1% of trade value or $0.01. Half a share at $200 costs $1.00 under the disclosed rule and $0.35 in the model. Mixed whole/fractional routing was not verified. |
| Clearing and pass-through | That table lists $0.00020/share, capped at 0.5% of trade value (note 6). At 1,000 shares for $0.01/share, v1 charges $0.20, versus $0.05. NYSE pass-through is commission times 0.000175. FINRA pass-through is times 0.00056, versus v1's 0.000565: a 681-share $100 opening buy totals $3.54 versus $3.55. No change date was established. |
| Trading venue | [Nasdaq equity pricing](https://nasdaqtrader.com/Trader.aspx?id=PriceListTrading2) supports the $0.0015/share open for securities at least $1; $0.0016 closing is **Tier F**, not universal. Removing liquidity at $0.003/share and ignoring maker rebates are venue/tier assumptions. Below $1 the regular-hours remove fee is **0.30% of value** and the opening fee is **0.25% of value**. For 1,000 shares at $0.50, regular is $1.50 versus modeled $3.00; opening is $1.25 versus $1.50. An eligible firm's $35,000 monthly opening cap is not a per-order cap. Actual routing and monthly tiers were not observed. |
| Section 31 | The [FY2025 order](https://www.federalregister.gov/documents/2025/04/11/2025-06214/order-making-fiscal-year-2025-annual-adjustments-to-transaction-fee-rates) and [FY2026 order](https://www.federalregister.gov/documents/2026/03/04/2026-04233/order-making-fiscal-year-2026-annual-adjustments-to-transaction-fee-rates) establish $27.80/million immediately before May 14, 2025, zero from that date through April 3, 2026, and $20.60/million starting April 4. A $100,000 sale on May 13, 2025 costs $2.78 versus v1's zero. The paper charge uses sale proceeds (option premium times contract size), not a buy or cover. |
| FINRA Trading Activity Fee | [Schedule A, section 1(b)](https://www.finra.org/rules-guidance/rulebooks/corporate-organization/section-1-member-regulatory-fees) ([2024-25](https://www.finra.org/rev/1880951), [early 2026](https://www.finra.org/rev/2009531), [holiday](https://www.finra.org/rules-guidance/rule-filings/sr-finra-2026-021), [2027-28](https://www.finra.org/rev/2034566), [2029](https://www.finra.org/rev/2035871)). Stock per share / maximum per trade / option per contract: $0.000166 / $8.30 / $0.00279 in 2024-25; $0.000195 / $9.79 / $0.00329 from January through September 2026; zero October through December. The January 2027 schedule restores the early-2026 rates; the announced 2029 rates are $0.000232 / $11.61 / $0.00390. These are published effective dates, not actual future trades. The stock cap is **not** an options cap: 4,000 contracts on September 30 cost $13.16 versus frozen $9.79. A sale priced below the applicable per-share/per-contract fee is exempt; at $0.0001/share the paper model charges $0.195 for 1,000 shares. |
| CAT | [CAT fee alerts](https://www.catnmsplan.com/cat-fee-alerts) 2026-1 and 2026-2 assess $0.000001 and $0.000002 per share-equivalent beginning May 2026. The sum agrees with the broker's December table: $0.000003/share, $0.0003 per standard option contract. Later alerts 2026-3 and 2026-4 announce conditional prospective/historical assessments; a perpetual December rate is not verified. |
| Option commission | The [US options table](https://portal.interactivebrokers.com/en/pricing/commissions-options.php) supports the first monthly tier (up to 10,000 contracts): $0.25 for premium below $0.05, $0.50 from $0.05 to under $0.10, otherwise $0.65; $1 minimum/order. V1 sums the legs before charging the minimum. This does not prove an adjusted contract deliverable, higher-volume commission or direct-routing charge. |
| OCC, ORF and exchange | The same broker table shows OCC clearing $0.00/contract, versus v1's $0.025 ($25 difference per 1,000). Effective dates for that OCC quote were not independently established. The [broker's ORF notice](https://portal.interactivebrokers.com/support/faq/content/options-regulatory-fee-orf-1112364993) dates the switch to on-exchange rates to July 1, 2026. Its **December 1** table lists CBOE $0.01248, NASDAQOM $0.020 and BOX $0.022: v1's flat $0.020 both overcharges and undercharges depending on venue. The separate $0.30/contract exchange fee is an unverified paper placeholder. These are fee-calculator comparisons, not executable option orders. |
| Cent rounding | The model's own contract calls for half-up on the total, not its components. Selling 3 shares at $2,740 in the October 20 closing auction gives exactly $0.525000 from frozen decimal rates; summing first in binary floating point produces a $0.52 fee rather than $0.53. This difference does not depend on any rate change. |

## Liquidity, capacity and sizing

The [paper fill contract](../site/paper-books.md) describes simulated execution, not a
source of venue fees. V1's 25/15/10/5 bp half-spreads split trailing median dollar volume
at $5m/$20m/$50m; the baseline adds 5 bp per side. A sensitivity doubles the friction;
another adds square-root impact of 10 bp at 1% participation. The 1% participation bound,
three-session wait for a tradeable bar, fractional sizing, auction spread concession,
adverse market-bar reference and tick-cross limit fill are paper assumptions. The nominal
ticks ($0.01 at $1 or more; $0.0001 below) are not evidence of a universal exchange tick.
Cash reservations, quantity limits and sale-before-buy sequencing are model controls, not
quoted fees. No observed execution quality or universal regulatory minimum is implied.

The [separate size profile](../plans/p28-research-gate-v2.md#cost-model) is for new research,
not paper books. Its six volume buckets split at $1m/$5m/$20m/$50m/$250m. The linked table gives
each spread and time-of-day ratio. September 2026 reports are listed by both
[Jane Street](https://www.janestreet.com/execution-quality-reports/) and
[HRT](https://external.s3.com/rule605/hrtf/). This check did **not** rebuild the Rule 605
quantiles, the minute-bar ratios or the opening/closing volume-share arrays from raw inputs.
The half-cent continuous floor, 0.7 volatility coefficient, using the greater auction impact,
double harsh-case impact, and caps of 5% of auction volume, 1% of daily volume or 0.25%
before 10:00 are modeling choices, not exchange limits.

[Goyal, Jegadeesh and Wu](https://jfqa.org/wp-content/uploads/2026/01/25551_Price_Impact.pdf),
Tables 3 and 5 and accompanying text: at 1% ADV, equally weighting NYSE and Nasdaq gives
opening impact of 96.25/65.50/39.90 bp and closing impact of 31.45/9.95/7.35 bp, by micro-,
small- and large-cap group. The closing series uses the reported impact estimates; the rounded
table coefficients can differ slightly. Mapping the paper's market-cap buckets to daily
dollar-volume tiers, and extrapolating to a single order, are assumptions.
No acceptance sample, account return or held-out window was opened for this comparison.

## Financing and buying power

- [Regulation T, section 220.12](https://www.law.cornell.edu/cfr/text/12/220.12):
  50% for an eligible long, 150% for a short including its proceeds (50% additional equity).
  [FINRA 4210(c)](https://www.finra.org/rules-guidance/rulebooks/finra-rules/4210)
  sets 25% on eligible longs. Short maintenance for stocks at least $5 is the greater
  of $5/share and 30%; below $5 it is the greater of $2.50/share and 100%. V1's flat
  $5 floor on all shorts is a conservative paper assumption below $5.
- [NASD Notice 01-26](https://www.finra.org/rules-guidance/notices/01-26): the historical
  $25,000 equity/four day trades in five business days rule includes a greater-than-6%
  test. A 90-day restriction follows an unmet call; refusing the fourth trade and waiting
  90 days is a house convention. [Notice 26-10](https://www.finra.org/rules-guidance/notices/26-10)
  made the replacement effective June 4, 2026, with phase-in through October 20, 2027;
  the paper account's no-count mode is not a complete implementation of the new regime.
- [US margin rates](https://portal.interactivebrokers.com/en/trading/margin-rates.php):
  lowest USD pro tier through $100,000 adds 1.50% to benchmark. The
  [October](https://portal.interactivebrokers.com/en/accounts/fees/monthlyInterestRates.php?date=202610&ib_entity=llc)
  benchmark was 3.88% on October 1 and 2; frozen v1 uses 4.33% on the first of these.
  The [December archive](https://portal.interactivebrokers.com/en/accounts/fees/monthlyInterestRates.php?date=202612&ib_entity=llc)
  puts December 29 at 4.14%, versus frozen 3.88%.
- [Interest calculation](https://portal.interactivebrokers.com/en/trading/margin-calculation-details.php)
  supports the USD 360-day denominator; broker calculations also depend on settled balances
  and collateral marks. [Stock borrow](https://portal.interactivebrokers.com/en/pricing/short-sale-cost.php)
  is instrument-specific. A flat 0.25% annual borrow charge on short market value is a proxy,
  not a quote or a locate. [Regulation SHO sections 203](https://www.law.cornell.edu/cfr/text/17/242.203)
  and [204](https://www.law.cornell.edu/cfr/text/17/242.204) specify locate and delivery/close-out
  rules. The simulator's price, liquidity, short-interest age, forced buy-in and adverse-price
  settings are not regulatory deadlines or per-security loan terms.

Reproduction: `python -m pytest -q tests/test_money_cost_sources.py tests/test_costs_ibkr.py tests/test_costs_ibkr_size.py`.
Both UTC and Asia/Singapore passed all 47 cases. The half-up arithmetic violation remains
unfixed: historical missing-fee recovery uses this same frozen calculator. No new fee version
or replay cutover was approved; no frozen rate, receipt or research parameter was changed.
