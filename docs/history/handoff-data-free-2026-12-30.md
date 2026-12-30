# Free data handoff | 2026-12-30

Branch `lane/data-free`, from integration `3496a294`. Offline work only. Neither the
active scheduler nor an operational store is a destination for these rehearsals.

## 1. SEC bulk: bounded replay, not a full restore

`tools.free_sec_bulk replay` takes two **immutable**, locally staged ZIPs. It reads referenced
older submissions pages from the ZIP or a directory of canonical page names, then loads the
facts. There is no contact lookup, provider call or ticker-history attachment. Use explicit
offsets in point-in-time reads; an unmapped CIK does not establish a ticker. Without `--apply`
the command hashes the archives and reports the destination without creating it:

```sh
python -m tools.free_sec_bulk replay --submissions "$SUBMISSIONS" --companyfacts "$FACTS" \
  --pages "$PAGES" --store-dir "$PRIVATE_REPLAY"
```

Append `--apply` to load. Each pair of ZIP digests gets its own private directory and database.
Retry with the same immutable inputs after an interruption. The two ZIP loaders commit member
progress and data together. A missing external page stops the run before facts are loaded;
on retry an already loaded page must still match its receipt. Treat **only a successful
command** as a finished generation. Keep its two ZIP digests and the separate digest of
the ordered page receipts; the directory name alone does not identify external pages.
Do not use an in-progress database for research.

| Check | Evidence and limit |
|---|---|
| Prior scale | The [October audit](sec-bulk-audit-2026-10-02.md) records an earlier full load. The retired raw cache was 3,826,812,917 bytes; the database alone was 4,990,447,616. Neither fits this rehearsal's 3 GB limit. No restore or bulk download was attempted. |
| Filing clocks | Private replay of 65 recorded pre-cutoff accession labels across 50 CIKs, including 30 item 2.02 events. All 65 filing-index times matched their SGML headers. Relative to SGML the conservative bulk clock was exact in 21 cases and late by 4/5/8/10 hours in 14/6/14/10 cases. Not a release-time oracle. |
| Point-in-time | A synthetic numeric observation for each recorded clock; 130 boundary checks, one microsecond before and exactly at availability. The second replay inserted zero rows. The ZIP fixtures also retain the original and amended accession and select each only when available. No numerical restatement was independently matched to an actual amended filing. |
| Interrupted load | The initial four interruption cases failed: both loaders lost the completed prefix or retained rows from a failed write. Reopening a private store now skips committed members and retries the incomplete batch. `python -m pytest tests/test_free_sec_bulk.py tests/test_sec_bulk_resume.py tests/test_sec_acceptance.py` |
| Missing acceptance | For a constructed unmatched accession dated on a DST change, the original fallback missed New York day-end by an hour. It now converts the next local midnight before subtracting a microsecond. Both transition dates are covered in UTC and Singapore. No historical weekend filing is asserted. |
| Schedule | The [weekly offline definition](data-free-sec-weekly.toml) loads and renders, is absent from the default registry and installer, and the runner explicitly refuses it (exit 2). It does not retrieve current SEC data. The old network command is not approved for weekly use: its cache is keyed by URL and its pacing is process-local. |

**Pinned files touched:** none. **Not verified:** contemporary full-archive throughput,
disk peak, refreshed live inputs, and actual restated numbers. On the replacement host,
stage a verified, eligible archive vintage through the approved shared provider path, verify
real amended filings, and size both inputs and output before considering activation.
