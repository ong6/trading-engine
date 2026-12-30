---
title: Offline host rebuild rehearsal
status: active
opened: 2026-12-30
owner_decision: the owner requested a Git-only paper-engine rehearsal before retirement
---

## Goal
Determine whether a fresh Linux host can recover the engine and reproduce the reference
decisions without starting a producer. A refusal is a rehearsal result, not a reason to
change a gate.

## Scope
Rehearse the complete private export first. Then exercise a clean install, fixture restore
and read-only API; provide a resumable rebuild command; inventory activation without
installing anything; describe the effect of the gap on paper records; exercise corruption,
missing inputs, version, space, interruption and timezone on the fixture.

## Not in scope
Deployment, scheduler changes, private research, creating a registration, re-pinning,
replaying missed sessions into a record, or choosing new terms for a frozen experiment.
Native arm64 execution is a separate acceptance check on the replacement host.

## Done when
Each step has an independent check, a recorded result and a reproducible command. Identify
anything that cannot be recovered from the supplied commits. Never mark a downstream check
passed when its required input was not recovered.

## Budget
One branch and one checkpoint per queue item. Full-size scratch stays in the dedicated
work directory, with a 60 GB allowance and a 45 GB free-space stop. Production reserves
still apply. Remove transient data before retirement.
