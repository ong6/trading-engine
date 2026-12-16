---
title: Roadmap
summary: Engine v2.1 storage and pipeline upgrades are complete; operations are paused pending personal hardware migration, with evaluation, filing-text, and account-cutover work next when resumed.
order: 10
section: Start here
---

# Roadmap

The roadmap follows evidence, not feature count. The engine already has more built-but-inactive
capability than proven edge. Work therefore keeps the paper evidence clean, removes operational
bottlenecks, and reaches trustworthy verdicts faster.

## Done recently

- **Engine v2.1 operational and pipeline overhaul (December 2026).** Completed the storage
  compaction and pipeline speedups across the live system:
  - **Replay and walk-forward speed:** added an in-memory replay cache, persistent in-memory ledger
    checkpoints, and a four-worker walk-forward fold pool — cutting one-year paper-book replay step
    time by 6.3× and four-fold walk-forward wall time by 8× with exact output digest parity.
  - **Storage, snapshots, and API speed:** archived 25.96 million non-consumer reject rows to cut
    the hot database snapshot from 7.7 to 2.0 GiB, added memory-bounded snapshot verification,
    cached `GET /meta` (1,190 ms down to 6.5 ms), made `GET /ready` schedule-aware outside US
    market hours, and sped up verified backup restores by roughly 9.7×.
  - **Free data-pipeline overhaul:** wired the local grouped-daily Massive archive into primary
    nightly price verification (about 40 minutes down to about 1.5 seconds, triangulated with
    Nasdaq) and weekly liquidity pre-filtering (about 23 minutes down to about 2 minutes), added
    daily fail-soft split refreshes and opening-gap plus SIP split confirmation (clearing active
    crash quarantines to zero), bounded nightly enrichment ahead of snapshot publication, paused
    the zero-consumer TradingView history archive, and added a bounded extended-hours session-frame
    prototype (research-only, no fill authority).
  - **Decoupled agent strategies:** introduced a provider-agnostic signal backend and explicit
    plugin registration, paused four low-signal agent timers via a strategy switchboard, and
    parallelized scoring chunks.
- **Engine v2 (October 2026).** Since 18 October the engine is the single executor and ledger for
  every paper book and every separately funded paper account. It adds a registered commission
  schedule, opening- and closing-auction fills, delayed intraday fills, stock shorts with borrow
  costs, margin and day-trading limits, and automatic account halts. Each book's evaluation clock
  restarted on 19 October so old and new cost rules are never mixed.
- **Retiring books with no edge.** Paper books that showed no edge after costs stopped trading
  while keeping their full history readable, bringing the active league down to 15 books.

## Current status: paused pending personal hardware migration

As of 16 December 2026, the engine is paused while migrating off its previous host and waiting for
dedicated personal hardware (Mac Studio, expected late January 2027). Unattended daily operations
will resume on personal hardware once the migration is complete.

This is an open-ended, longer-running project with no fixed calendar stop date. The non-calendar
kill principles remain in force: stop building toward live capital if trading and data costs exceed
demonstrated excess return at deployable capital, or if work drifts into governance for an edge
that does not exist.

## Next focus when operations resume

1. **Fix evaluation revision-hashing and comparator pairing.** Separate material entry/exit price
   revisions from minor upstream floating-point noise so matured score labels are not falsely
   invalidated, and resolve missing matched comparator pairs in the AI-versus-rule book report.
2. **Activate SEC 8-K and Exhibit 99.1 filing text plus mover catalyst context.** Turn on the
   already-built filing-text parser over real-time SEC Atom feeds and enrich intraday mover scoring
   with same-day catalyst context as a new pre-registered test without mutating frozen cohorts.
3. **Thin legacy paper books.** Retire redundant legacy books that no longer answer an open
   research question, reducing nightly noise and stale marks while preserving their histories.
4. **Decide the Engine v2 generic account cutover.** The generic Engine v2 paper-account tables are
   built and ready while active books still run on the paper league ledger; either wire one live
   strategy onto an engine-owned paper account end to end or keep the generic account layer paused
   until a candidate shows positive after-cost edge.

Private research strategies continue to run in a separate private repository and reach the engine
only through the shared backtest core and paper accounts. Their rules, prompts, parameter sets,
registrations, active strategy names, and numeric results stay private; only plain-English names,
lanes, trial counts, and high-level verdicts for closed studies — plus anonymized lane and progress
for active trials — are summarized publicly. None of them has a proven edge.

## Later, explicitly not now

The personal-host IBKR paper execution and reconciliation plan is future work. It would run on
personal hardware against a broker paper account, beside a frozen simulator twin, measuring
attribution, reconciliation, slippage, partial fills, and unexplained orders for one to three
months.

That plan is proposed, not approved for implementation. There is no account action, credential,
broker connection, installation, or order work now. It requires a prospective policy pass and a new
owner approval before anything begins.

Real capital is later still. It would require a separate plan, provider-pinned model identity,
loss limits, capital steps, tax and instrument review, and clean broker-paper reconciliation. None
of those conditions exists as current authority.

## What would change the plan

The roadmap changes when evidence changes:

- A prospective policy pass would make broker-paper design worth reconsidering.
- A policy kill would retire its book and reduce operational noise.
- A demonstrated simulator or data defect would take priority over research throughput.
- Better survivor-aware data could admit historical questions that are currently blocked.
- A material difference between modeled and observed opens would require a new registered fill
  cohort, not a quiet adjustment to old results.
- An owner decision could approve spending, personal hardware, or a later broker mandate.

Failures are investigated on demand by an agent; there is no push alerting. Operational incidents
can reorder work, but they do not broaden authority. The default remains public research
infrastructure, paper books, and no real money.

<!-- sources: BUILDLOG.md, docs/product.md, docs/scope.md, docs/plans/README.md, docs/plans/p17-personal-host-ibkr-paper-execution.md, docs/plans/p22-engine-v2-accounts.md, docs/plans/p24-quant-review-and-speed.md, tools/check_invariants.py -->
