---
plan: P27
title: P15 successor evaluation (v2)
status: dropped
opened: 2026-12-22
owner_decision: none; the owner delegated it on 2026-12-22 and the orchestrator approved design D that day, staged (see "Release gate")
---

# P15 successor evaluation (P27)

**Dropped 2026-12-23.** The owner delegated this decision on 2026-12-23. P27 is withdrawn before
registration and is to be replaced by a one-shot test of a model pinned by weight hash. The inert
v2 modules (`engine/p15v2_*.py`, `farm/stats/p15_v2_power.py`) and their tests are removed; they are at
the tag `pre-trim-2026-12-23`. The filing-text gate and the filing parser stay. P15 v1's code,
registration and record are unchanged.

## Goal

One pre-registered test, on a fresh clock started by an explicit step after the engine moves to
its dedicated host, says whether the AI's stock ranking beats the relative-strength rule. It
finishes about twelve months after activation, survives outages without letting them pick the
sample, uses labels that are correct when written, and can see an effect of a useful size. P15 v1
keeps its record unmodified, ends without a verdict and is never pooled with v2.

## Release gate

Only **step 6, filing text**, is admitted now, starting with a retrospective measurement of the
gate. Every other step waits until **both** hold:

1. text is captured for ≥ 90% of in-scope 8-Ks and 8-K/As; and
2. the orchestrator releases the remaining steps.

**Gate result, 2026-12-22: passed.** Captured 110 of 112 (98.2%) for 8-21 December and 89 of 92
(96.7%) in the validation window, 23 November-7 December. It shows the text can be fetched after
the fact, not live timing or ranking value. **Released: steps 2-4**, built and
reviewed 2026-12-22, inert. Steps 1 and 5-9 wait for the host move: they need the new host, and the
pre-open receipt must be shown to work before more is built on it.

Before step 6's scheduled capture: `MAX_BUNDLE_BYTES` (8 MB, sources and store) still refuses
bundles the gate tool accepted (largest filing 18.6 MB), and 125 of 321 recent candidates have no
SEC ID in the store. Fix both, or the live rate will fall below the measured one.

If the text gate fails, v2 is **not registered at all**. There is no fallback to v1's inputs: the
reason to restart is genuinely new information, and repeating a year on inputs mostly shared with
the rule is not worth it. This is a judgement about inputs, not about v1's results.

## Why now

- **v1 cannot finish.** 2026-11-17 is a primary origin with no decisions, and
  `block_prefix_no_replacement` blocks every look behind it.
- **v1 could not have seen a realistic edge.** Its three looks have 15% power at a true IC
  difference of 0.05 and 9% at 0.03. ICs of 0.02–0.05 are the range usually quoted for a good
  stock signal (a rule of thumb, not measured here).
- **v1's labels were written too early.** On the 2026-12-22 snapshot, 9,065 of 10,839 nightly
  labels were written by the morning after the exit. Splits aside, 505 entry opens differ from the
  settled bar by more than 10 bp. Four labels pair an entry and an exit on different split bases
  (three EMBJ, one SNDK).

### Power

Method: `farm/stats/p15_v2_power.py`. `measure` reads a snapshot read-only and prints spreads and
autocorrelations, never a mean or a sign; `simulate` (20,000 draws, fixed seed) needs no store.

Measured inputs, for `d` = champion rank IC minus rule rank IC, h5 labels rebuilt from settled bars:

| Quantity | v1 sessions | 2023–26 price history, stand-in scores | Planned |
|---|---|---|---|
| sd of `d`, raw labels, 60 names | 0.270 (49 sessions); 0.232 with ≥ 40 pairs (47) | 0.24–0.32 | 0.27 |
| sd, beta/volatility-neutral labels, 60 names | 0.170 with ≥ 40 pairs | 0.19–0.25 | 0.19 |
| sd, neutral, 120 / 240 names | not available | 0.15–0.21 / 0.13–0.19 | 0.155 / 0.13 |
| Variance inflation from overlap, lags 1–4 | 2.1 (too few sessions to trust) | 2.0–3.0 | 2.6–2.8 |

About half of v1's variance is market-beta and volatility dispersion, which more names do not
remove and neutral labels do. In the history, correlation is zero or slightly negative from lag 5.
The planned 0.155 sits near the low end of its range because v1's own spread at 60 names (0.170) is
below every stand-in's.

"Detectable" is the true IC difference found 80% of the time. False pass is with no true
difference; "persistent" adds a 5% AR(1) component (φ = 0.9) to the overlap.

| Design | Detectable | Power at 0.02 / 0.03 / 0.05 / 0.10 | False pass: null / persistent |
|---|---|---|---|
| v1: 12, 18, 24 separate origins | 0.166 (by look: 0.259, 0.203, 0.172) | 7 / 9 / 15 / 41% | 3.3 / 7.2% |
| A: v1 looks (60, 90, 120), every session | 0.125 (0.215, 0.157, 0.131) | 9 / 13 / 24 / 63% | 4.3 / 5.7% |
| B: one look at 250 sessions | 0.078 | 13 / 22 / 46 / 94% | 3.5 / 4.7% |
| C: B with neutral labels | 0.053 | 22 / 39 / 76 / 100% | 3.7 / 4.8% |
| **D: C with 120 names, stop at 120 if hopeless** | **0.043** | **28 / 51 / 89 / 100%** | **3.6 / 4.7%** |
| E: D with an extra pass look at 120 | 0.044 | 27 / 49 / 89 / 100% | 3.6 / 5.1% |
| F: D with 240 names | 0.037 | 36 / 64 / 97 / 100% | 3.7 / 4.6% |
| G: D with the final look at 370 | 0.037 | 36 / 64 / 96 / 100% | 3.2 / 4.3% |

- Heavy-tailed (t5) noise leaves D at 3.6%. Pairs of random scores on real returns pass 3.3% of the
  time, but over only three separate return windows.
- If the sd is 0.18 rather than 0.155, D detects 0.050 and has 80% power at 0.05. At 0.21, the top
  of the measured range, it detects about 0.058.

**Recommendation: restart, with design D, if the text gate passes.** With no edge it stops at session
120 half the time, and its result settles whether this approach deserves more time. F costs twice
D's calls and dilutes the list with quieter names; G adds six months. If a year-long test must
detect 0.03 at 80%, do not restart.

**Limits of the guarantee.**

- **Small edges are missed.** Useful power starts at a difference of about 0.045. A failure means "no
  large edge", not "no edge". With a label sd near 8.6%, an IC of 0.03 on the top 8 of 120 names is
  worth roughly 50 bp per trade before the 20 bp cost, so a missed edge could matter.
- **The 5% false-pass limit covers overlap and mild persistence only.** Slow drift breaks it: 8.6%
  with a 10% AR(1) at φ = 0.95, and 8.3% with a 5% AR(1) at φ = 0.98 in the orchestrator's
  independent simulation. The 2023–26 history shows no sign of either.
- **Power depends on the measured overlap.** That simulation assumes a full triangular five-day
  overlap (variance inflation 5, against 2.6–2.8 measured) at sd 0.15:

| D under | False pass, null | Power at 0.02 / 0.03 / 0.05 / 0.10 |
|---|---|---|
| Measured overlap, sd 0.155 | 3.6% | 28 / 51 / 89 / 100% |
| Full triangular overlap, sd 0.15 | 3.9% | 20 / 35 / 71 / 100% |

Under the harsher case even 0.05 falls short of 80% power.

## Design

### Test

- **Statistic.** On every eligible session, `d` = Spearman(champion score, neutral label) −
  Spearman(−rule rank, neutral label), on the same names. The neutral label is the h5 net excess
  return (next open to fifth close, 20 bp) after a cross-sectional regression on `beta60` and
  log `vol60`, clipped at 1%/99% and standardised. Both exposures are computed and stored **with
  the decision**, before the open. Momentum is not removed: it is the rule being tested.
- **Universe.** `p15-universe-v2`: v1's filters with 80 movers and 40 trend names. Held names are
  scored but excluded. A session needs ≥ 80 names with a valid score and exposures.
- **Pass.** At exactly 250 eligible sessions: lower bound = mean − 2.0 × SE > 0 over 25 means of 10
  consecutive sessions (t above 2.0; exactly 2.0 fails, as in the power script), and mean neutral champion IC > 0. The value 2.0, not the
  nominal 1.71, buys the autocorrelation margin above.
- **Which sessions.** A look uses the first 120 or 250 eligible sessions, however late it runs. Held
  names, and names without a score, rule rank or exposure, are out. Exposures are clipped and
  standardised over every name in the test, resolved or not, because that set is fixed before the open.
- **Stop.** At 120 eligible sessions, `kill` if the mean of `d` is ≤ 0. This look can never pass.
  No pass at 250 is `kill`. No other look is computed or published; reports before a look show
  counts and spread only. If the stop look says continue, only that word and a hash of its inputs
  are published, not the mean.
- **Reported, never gating.** Raw-label IC, h10, strata, calibration, 8-K vs non-8-K names.
- **Books.** Two books, AI-ranked and rule, with v1 mechanics; promotion still needs a book
  difference with a positive lower bound and drawdown within −20%. The hybrid veto and the pre-open
  cancel are dropped: neither informs the primary test.
- **Model.** One registered model identity. A voluntary upgrade before the verdict is forbidden.
  If the provider withdraws the model, one replacement may be registered before the next open and
  the test stays pooled; a second withdrawal voids it.

### Outages

- **Commitment.** When scoring completes, the job writes one line to an append-only, hash-chained
  file, `{session, index, trace_sha256, name_count, rankable, completed_at, previous_sha256}`, and
  pushes it. It holds no scores: `rankable` is false when every score is equal, which must be fixed
  before the open like the name count. `index` is the session's position on the exchange calendar
  from the epoch. An eligible session has completed by 12:00 UTC on the day of the next open, and
  its commitment is on the remote before that open. The file lives on a Git ref used for nothing
  else, created empty at activation.
- **What proves "before the open".** Only a time recorded by the server: when the ref moved to a
  commit, plus that commit's content. Author, committer and push times reported by this host are
  set by the sender and prove nothing. The receipts must run unbroken from the ref's creation to
  its current tip; a gap, or a rewrite of earlier lines, is refused instead of read as an outage.
- **Limits of that proof.** (1) No independent receipt is wired up or tested yet. GitHub documents a
  repository-activity list with a `timestamp` per push, but not what that time means or how long it
  is kept. Until the rehearsal shows it works for this ref, and receipts are saved as they appear,
  "before the open" rests on this host's word and v2 is not registered. (2) `completed_at` is always
  the host's own claim, so the 12:00 UTC deadline is checked but not proven. (3) A receipt proves
  that a hash existed, not that the model produced the rows behind it.
- **Skip.** Any other session is an `outage`; one with < 80 valid names or a constant score is
  `thin`. Both are skipped and delay the look by one session. A late run is never eligible. An
  unscheduled full-day market closure is an `outage` with reason `market_closed`, whether or not
  scoring ran, and counts toward the cap. The calendar in force at activation is never edited.
- **Host down at the deadline.** On its next start, a reconciler walks the exchange calendar from
  the epoch and writes an `outage` row for each past session with no pre-open commitment. The row
  may be late because nothing in it is a choice: it is a function of the calendar and the remote's
  pre-open history. The next commitment's index and previous hash also expose the gap. The
  classifier's signature takes no price, label or score, and a test enforces that.
- **Why this is outcome-independent.** The label starts at the next open, and eligibility is fixed
  before it. Overnight news that breaks the run is already in the entry price.
- **Loss is not an outage.** A committed session whose rows are missing or do not hash to the
  commitment is `evidence_lost`. It blocks the look until the rows are restored from backup and
  match, and otherwise voids the test.
- **Cap: 10%.** The 29th skip before the 250th eligible session voids the test (28 of 278). To fake
  a mean of 0.04 from nothing, 28 skipped sessions would need an average `d` of −0.36, over two
  standard deviations below zero each. v1 lost 5 of 59 sessions (8.5%), so a host no more reliable
  than the old one has a real chance of voiding; hence the ten-session proof below. The cap voids
  only a look whose last session comes after the 29th skip, so the order of events, not the time of
  the report, decides between void and kill.

### Labels

- **One basis.** Entry and exit come from one provider response covering the session before entry
  through three sessions after exit, for the name and SPY, kept as a receipt. If a split falls in
  that window, the closes on both sides must be continuous: a jump nearer the recorded ratio than
  no change means the response is not on one basis, and the label is held, never rescaled. For
  split-sized ratios (1.5 and up, or the inverse) every other day of the window is checked too. The
  values used must also match the store's bars within the price verifier's tolerance, or the label
  is held. An entry or exit price is never repaired here.
- **Limits of that check.** The provider and the store share one source, so an error common to both
  passes; checklist line 7 is the only independent comparison. A split nobody recorded is caught
  only if the store disagrees. For very small ratios (a 5% stock dividend) an ordinary move can
  look like the split and hold the label.
- **Settled.** Written no earlier than the close of the third session after the exit, from a
  response fetched after that close. The earliest valid receipt is the label. It is never
  rewritten; later revisions are reported.
- **One readiness rule.** `label_state(decision, now, receipts)` returns `pending`, `terminal` or
  `unresolved` from the same three-session grace and the same receipts. The writer, the evaluator
  and any event-shadow check call it. v1's event check flags a label missing at five sessions while
  its writer waits three more; that cannot recur. Shadow evidence never changes the primary status.
- **Missing.** A confirmed halt or delisting exits at the last available close, as in v1; a name
  with no entry bar has zero excess, as in v1. Confirmed means it traded again within the window,
  or a sourced halt notice or exchange-directory drop matches the gap. Unlike v1, repeated empty
  responses confirm nothing. A name with no valid receipt by the close of the 20th session after
  the exit is `unresolved` for good: a later repair cannot rescue it. It is kept, never dropped, and
  ranked as badly as possible for the champion: the exact placement that minimises the difference,
  and separately the champion IC. (Top or bottom, the earlier wording, is not always the worst,
  because it also shifts the names in between.) More than 1% unresolved pairs among a look's
  sessions voids the test at that look, 120 or 250.
- **Unscheduled closure.** One explicit set of closed days feeds both the session rows and the
  labels. It moves an entry or exit to the next open session. **Proof:** the exchange's own public
  notice (NYSE, trading halted for the whole day), saved with its address, capture time and hash
  before the closed day's row is recorded, which is at the following open. The code cannot read a
  notice, so the job that records the row must refuse a closure without one. Two checks stop a
  closure being used to drop an inconvenient session: one that would change a recorded row is
  refused, and a label whose window has a SPY bar on the closed day is held. A closure missed until
  after its row is recorded cannot be added; the labels it breaks stay unresolved and may void the
  test.

### Treatment

**One arm: the v1 scoring policy with recent 8-K text added.** No second arm.

- **Why not the same inputs.** v1's model saw prices the rule also ranks on, headlines, and 8-K
  *metadata* only (form, accession, link), never the filing text. 21% of v1 candidates had an 8-K
  in the previous seven days and 44% in thirty. Repeating a year on inputs that are mostly the
  rule's own is the weaker use of the slot. This is a judgement about inputs, not v1 results.
- **Why not both.** An 8-K gain confined to a fifth of the names is diluted about fivefold, so
  telling the two AI versions apart needs a gain near 0.10 IC inside those names. It would double
  the calls to answer little.
- **Macro signals: excluded.** They are the same for every name on a day, so they cannot rank names
  except through interactions, and add 19 series of prompt freedom.
- **Interface.** Each candidate gains `filings: [{accession, form, items, accepted_at,
  available_at, text_excerpt, text_sha256}]`: 8-K and 8-K/A primary document plus exhibit 99.1,
  available before the cutoff, last seven days, bounded length, marked untrusted. The policy is
  `{policy_id, instructions_sha256, output_schema_version}`, with its text loaded from the private
  repo; a hash mismatch refuses to run. Output schema, three samples and aggregation are unchanged.
- **Cost.** About 39 calls a session (13 chunks × 3) against v1's 21, roughly 1.9M input tokens
  against 0.8M, and about 35 minutes at v1's pace. Stopping event scoring and pre-open review
  offsets part of it.
- **Gate.** See "Release gate": below 90% capture, v2 is not registered. The ten rehearsal sessions
  must confirm the rate live before the registration commit.

### Activation checklist (new host)

The clock starts only when every line is recorded in the activation commit:

1. Store restored; row counts and content hashes match the old host; the old host's timers are off,
   so there is one writer.
2. v1 closed (below), with its registration, looks, labels and books in a restore-checked backup.
3. Clock synchronised; full test suite green in the host's timezone and in UTC.
4. Model gateway returns the registered identity; SEC contact set; price, news and SEC access work
   from the new address.
5. Ten consecutive sessions of the complete v2 path in rehearsal, on time, with commitments pushed
   before the open as shown by server-recorded receipts (not commit dates), and text captured for ≥ 90% of in-scope 8-Ks. Rehearsal rows carry another policy id and are never evaluated.
6. One forced outage across a deadline, one kill mid-run and one restore, each classified correctly.
7. Rehearsal labels for ≥ 5 sessions match an independent price source, including one real split
   or a replayed EMBJ case.
8. Registration committed alone, then activation. Epoch = first session whose cutoff is after it.

If activation is 2027-02-08 and nothing is skipped, the stop look lands about 2027-08-11 and the
verdict about 2028-02-15 (a name still unresolved delays either by up to 17 sessions more); with the maximum 28 skips, about 2028-03-27.

| v1 job | At the host move |
|---|---|
| Nightly scoring | Stop; v2 scoring replaces it |
| Pre-open review | Stop |
| Event windows | Keep headline and 8-K capture (scoring input); stop the mover scan and model scoring |
| Label maturation | Run until the last v1 label matures, then stop |
| Books | No new entries; run exits to the ten-session limit, then retire (`active = FALSE`) |
| Evaluation report | Publish a final v1 report: closed, no verdict, blocked at 2026-11-17 |

### Pinned files

v1 pins 175 files (62,650 lines), and its registration has been committed 76 times since
activation. The cause is one import: `engine/lib/db.py` reaches collection, account and archive
code, so its closure alone is 54 files. Anything importing it inherits them: `p15_evaluation.py`
90, `p15_scoring_runner.py` 114, `p15_books.py` 112. Stopping there and at the strategy registry
(`sim/strategies/__init__.py`), v2's reused decision, label and fill code closes over 31 files.

| Pinned group | Files |
|---|---|
| Decisions | `engine/daily_opportunities.py`, `engine/p16_filing_parser.py`, `engine/p16_filing_sources.py`, `server/agent_model_client.py`, `server/daily_opportunity_news.py`, `server/p15_scoring_store.py`, `sim/strategies/base.py`, new universe and runner |
| Labels and statistic | `engine/p15_calendar.py`, `sim/nyse.py`, `sim/calendar.py`, new session, label and statistic modules |
| Fills | `sim/fills.py`, `sim/p15_fills.py`, `sim/execution.py`, `sim/order_types.py`, `sim/bar_sources.py`, `sim/money_inputs.py`, `sim/costs/*` |
| Accounting | `sim/p15_books.py`, `sim/ledger.py`, `sim/portfolio.py`, `sim/schema.py`, `sim/settle.py`, `sim/valuation.py`, `sim/book_breaks.py` |
| Shared | `engine/lib/{data_quality,util,provenance,settings,log}.py`, `server/{file,json}_utils.py`, package markers |

That is about 45 files. Units, wrappers, reports, backup, snapshots, collectors and the database
connection are not pinned. Two tests replace those pins: the closure of the pinned set may leave it
only through a short named boundary list, and a golden fixture must reproduce the same decision,
label, fill and statistic hashes.

v1's 175 pins would otherwise keep forcing revisions. A separate closure record fixes v1 at its
final source commit, and the identity check then verifies v1's files in Git at that commit. The v1
registration file itself does not change.

## Scope

Each step is one commit under 1,500 inserted lines, with its tests. Only step 6 is admitted now:

1. **Close v1:** closure record, identity check at the closing commit, timers off, final report (~400).
2. **Sessions (built, inert):** `engine/p15v2_sessions.py`: commitments, reconciler, eligibility, cap. Tests: host
   down for 1 and 6 sessions, late run, unpushed commitment, lost rows, no price argument (~800).
3. **Labels (built, inert):** `engine/p15v2_labels.py`: receipts, split continuity, settlement, `label_state`.
   Tests: the EMBJ and SNDK cases, provisional open, halt, delisting, writer and checker agree (~1,000).
4. **Statistic (built, inert):** `engine/p15v2_statistic.py`: neutral labels, blocks, both looks, worst-case
   missing labels. Tests: seeded agreement with the power script, no early peeking (~800).
5. **Scoring:** universe v2 and a runner with the policy interface and stored exposures. Tests:
   leakage per input, hash refusal, deadline (~1,200).
6. **Filing text (admitted):** parser fixes and a read-only retrospective measurement of the gate
   first; the scheduled capture through the P16 parser and dispatcher only after release (~900).
7. **Books:** `sim/p15_books.py` takes a book set; two v2 books, created inactive;
   its import of `server/agent_evaluation.py` is cut (~700).
8. **Jobs and report:** units, schedule contract, one generated report, the existing status section
   (~800).
9. **Registration:** `server/p15v2-registration.json`, closure and golden tests, rehearsal mode (~700).

**Reused unchanged:** calendar, bar trust rules, model client, sample aggregation and validation,
news capture, limit fills, costs, ledger, look hash-chaining, price-verifier tolerance.
**Not reused:** v1's look logic, label writer, event scoring, pre-open review.

## Not in scope

- Rescuing, re-scoring, relabelling or pooling v1; reading v1 means to adjust v2.
- A second AI arm, macro inputs, intraday authority, broker code or real capital.
- Prompt text in this repo; new endpoints or dashboards.
- Extending the test, adding looks or changing a registered value after activation.

## Done when

- `python -m farm.stats.p15_v2_power simulate` reproduces the design table (this stage).
- The text gate is measured and recorded, pass or fail. If it fails, the plan is `dropped`.
- `python -m tools.registration_identity` passes with v1 closed and v2 pinned.
- The activation checklist is complete and the generated report shows `collecting`, 0 of 250.

## Budget

Nine commits, about 7,300 lines with tests, then ten rehearsal market sessions on the new host. The plan closes at the verdict.

## Risks

| Risk | Response |
|---|---|
| The real edge is 0.02–0.03 and the test misses it | Stated in advance; a kill reads "no large edge" and v2 is not repeated on the same inputs |
| Names 61–120 are quieter, so the AI's IC is lower there | The power table assumes equal IC; strata are reported |
| Spread at 120 names is extrapolated from price-only stand-ins | Rehearsal gives a coarse check (sd only, about ten sessions); clearly above 0.18, review before registering |
| The model is withdrawn during the year (v1 changed model after one month) | One forced replacement allowed, then void |
| Neutral labels hide an edge that is only market exposure | Intended; the raw IC and the books still show it |
| Outages exceed the cap | Void, not rescued; the ten-session proof comes first |
| The filing text cannot be captured | v2 is not registered; the measurement comes before any other build |

Rollback before activation: leave the v2 units uninstalled. After it: stop the units; the record
stays as evidence.
