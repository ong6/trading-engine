---
title: The trading engine
summary: A paper-only system that collects market data, runs research, and tests whether AI decisions add value without risking real money.
order: 1
section: Start here
---

# The trading engine

This is a research and paper-trading engine. It collects market data, screens a broad US stock and
ETF universe, runs strategies in a simulator, and records enough evidence to ask a hard question:
did a decision process add value after realistic costs, or did it merely get lucky?

“Paper” is the important word. Orders, fills, cash, positions, and costs are simulated. The engine
has no broker connection, no broker credentials, and no authority over real money. A future broker
paper account is described in an internal proposal; it is not planned for now.

The engine runs unattended on a Linux server. An LLM can make bounded research decisions through a
model gateway, while deterministic code controls the data it may see, the candidate list, position
size, risk limits, fills, accounting, halts, and evaluation. The model can express a view. It cannot
invent a price, bypass a risk check, send a broker order, or turn a weak result into a pass.

## What happens each day

On a normal market day, the engine:

1. checks pending paper entries before the market opens;
2. observes intraday bars, headlines, and scheduled market snapshots without granting intraday
   order authority;
3. collects end-of-day prices and other facts after the session;
4. advances every active paper book using the same next-open fill rules;
5. asks the daily AI policies to score candidates after the deterministic data is ready; and
6. joins older decisions to outcomes that have now matured.

Weekly jobs verify the store, refresh liquidity, rerun walk-forward checks, and summarize the state
of the research. [The daily cycle](daily-cycle.md) gives the exact schedule in New York time.

## What the engine is trying to prove

A positive return is not enough. A policy is compared with a frozen control on the same dates and
candidates. Costs are charged to the strategy. Attempts are counted. Results must survive data that
was not used during development. A policy that fails its registered test is stopped rather than
tuned after the fact.

The live profitability evidence loop scores a wider candidate set and runs three matched
paper books: AI-ranked, rule-ranked, and a rule book with an AI veto. It has run since September
2026 and is still collecting evidence. Its scoring, books, and pass/fail gates have not changed
since it started; later registration revisions only fixed the infrastructure around them.

The challenger lab, text edge, and evaluation science plan has built stronger evaluation,
shadow challengers, filing and replay paths, portfolio construction, and execution measurement.
Those parts remain inert until their own registration, rehearsal, and activation gates pass. The
shared backtest core is complete and available for public, reusable studies.

No policy has yet beaten its frozen control prospectively. That is the honest current status. The
system has working infrastructure and accumulating paper evidence; it does not have a proven edge.

## What is running now

As of December 2026, unattended operations are paused while the engine waits to migrate onto
dedicated personal hardware (expected late January 2027). When running, the live state (which paper
books are active, the registration revision, freshness of every producer and the status of each
forward record) is published by the engine's `GET /meta` endpoint and the generated reports in
`data/reports/`, not restated here. The shape is stable:

- **Engine v2 runs on paper.** Every active paper book currently runs on the paper league ledger
  and pays a registered commission schedule from a recorded break date, with its evaluation clock
  restarted there so old and new cost rules are never mixed. Engine v2's generic, separately funded
  paper accounts are built and ready for future cutover.
- **Books that show no edge after costs are retired.** Their history stays in the record; they
  simply stop trading. Fifteen books remain active in the league.
- **Three frozen forward records keep accumulating**: a weekly SPY Monday experiment, a sector
  momentum rule, and a 12-1 stock momentum comparison. Each reaches a verdict only on its
  pre-registered date.

## Public engine, private research

This repository contains public infrastructure: data handling, simulation, evaluation statistics,
replay tools, runners, schemas, and example policies. It is intended to be inspectable and useful
to anyone who wants to test their own ideas.

Private research strategies run in a separate private repository and reach the engine only through
the shared backtest core and paper accounts. Their rules, prompts, parameter sets, registrations,
active strategy names, and numeric results stay private. Only plain-English strategy names, lanes,
trial counts, and high-level verdicts for closed studies — plus anonymized lane and progress for
active trials — are summarized publicly. That private programme exists and is active, and none of
its strategies has a proven edge either. Engine v2's generic paper accounts are built and ready to
give separately funded accounts to future strategies while active books continue running on the
paper league ledger.

## Where to go next

Read [Paper books and the league](paper-books.md) to understand what a simulated trade means,
[AI agents](ai-agents.md) to see the model's narrow authority, and
[How research earns a verdict](research-process.md) for the safeguards against overfitting. The
[glossary](glossary.md) explains the statistical and trading terms.

<!-- sources: README.md, BUILDLOG.md, docs/product.md, docs/plans/README.md, data/reports/league.md, server/p15-registration.json, server/p16-registration.json, sim/fills.py, sim/league.py -->
