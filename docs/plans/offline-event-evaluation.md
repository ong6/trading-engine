---
title: Offline event evaluation mechanics
status: active
opened: 2026-12-30
owner_decision: engine portion of the approved private research plan, assigned for offline preparation only
---

## Goal
Carry the approved offline reader through reproducible inputs and evaluation. This is the
public scope of the existing plan, not approval to register, open a window, or trade.

## Scope
`farm/textlab/`: verify capture identity, join document parts, resume against local-model
receipts, check recall, validate session timing, fit cross-sectional controls, summarize
block statistics and compare a size-costed book against gross comparators. Use synthetic
data to exercise the pipeline. The caller supplies the settings and decision thresholds.

## Not in scope
Prompts, populations, parameters, trial records, measured study results, automatic jobs,
new data sources, and any change to a running producer or registered forward record.

## Done when
Synthetic tests cover identity, missing data, chronology, statistics, costs and decisions.
An offline handoff distinguishes tested mechanics from dependencies requiring the new host.

## Budget
One bounded offline library and its tests. No service, new store, or operator endpoint.
