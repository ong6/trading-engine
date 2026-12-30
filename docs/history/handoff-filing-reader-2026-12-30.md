# Offline filing infrastructure handoff | 2026-12-30

**Status:** offline library and synthetic rehearsal only. Nothing was registered or deployed;
no operational store, producer, scheduler or forward record was changed. No held-out filing
text was accessed or held-out event return computed. Study inputs, prompt, thresholds,
numeric research evidence and registration decisions are not in this repository.

## Changes

- `farm/textlab/fetch_8k.py`: network downloads, including resumptions, require a frozen
  registration and expected digests. The existing shared dispatcher handles rate limits,
  declared contact, pauses and receipts. A transient failure exits unfinished; a subsequent
  invocation processes the missing accession.
- `farm/textlab/events.py`: convert aware acceptance timestamps to exchange time before
  assigning sessions. Exclude ticker and price evidence dated on or after acceptance or
  filing, whichever is earlier.
- `farm/textlab/scoring.py` reconciles completed capture identities, checks source-part hashes
  and maps a terminal local-model receipt to its filing group. It has no outcome reader.
  `farm/textlab/recall.py` measures the first answer token of dated multiple-choice questions
  against a separately held key, checking coverage, controls and the caller's statistical rule.
- `farm/textlab/evaluation.py` checks the session clock, requires dated prior information,
  fits weekly cross-sectional controls, ranks residuals, summarizes calendar blocks, and
  costs the candidate separately from gross reference books. Settings and the one-look
  workflow belong to the private caller.

## Evidence

At the lane base, the new synthetic regression cases produced three failures: a UTC clock
selected a later entry, eligibility used an after-acceptance close, and HTTP 503 reported
`completed`. After the changes:

```sh
python -m pytest -W error tests/test_textlab_{events,fetch_8k,evaluation,scoring}.py
# 71 passed
python -m tools.affected_tests --run --workers 4
# ruff, compileall and the selected tests exited 0
```

The initial affected run had two deployment-test setup failures because the clean clone had
no `.venv/bin/python`. Pointing the ignored clone-local `.venv` at the approved interpreter
resolved both without editing tests. `python -m pytest -q -W error -n 4` passed all 7,038
tests in each timezone: `TZ=UTC` in 552.31 s and `TZ=Asia/Singapore` in 550.98 s. No pin
failures were expected or observed. `python -m tools.metrics_snapshot --check-budget`
reported no violations.

## Landing

Fetch `lane/filing-reader`; the implementation ends at `8143dcde`. **Pinned files touched:
none.** Retain all current registrations and forward records. On the new host the orchestrator
checks the diff against the then-current main, repeats the timezone suites and budget check,
and uses the normal reviewed landing process only after the outgoing deployment path is no
longer active. The branch does not start a job or grant permission to use any corpus.

Not verified here: a real SEC request, a production local-model server or accelerator, and a
real end-to-end research run. The caller must independently verify input coverage, clocks,
price/action units, the rendered model contract and study-specific interpretations before
registration. Passing synthetic tests does not establish those facts.
