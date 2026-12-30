# Cold evidence handoff, 2026-12-30

**Decision:** [P29](plans/p29-cold-evidence.md) was rejected. The approved T2 change uses
native DuckDB compression in new files. There is no tiered layout, migration, accessor or
new backup format. See [the new-host restore step](#on-the-new-host).

## Paired restore

The Dec 30 04:33:17 UTC private export was read, not modified. The largest set rehearsed
here was **157 complete tables and three bounded tables**, including the full 22,143,548
prices and 2,280,621 rejects with their historical add/delete segments. In total,
**28,411,036 rows in 160 tables; zero differing rows**.

| Same input, DuckDB 1.5.5 | Legacy `v1.0.0` | Pinned `v1.5.5` |
|---|---:|---:|
| File format / receipt BLOB codec | 64 / Uncompressed | 68 / ZSTD |
| Restored file bytes | 2,744,922,112 | 2,319,200,256 |
| Restore including table checksums | 158.306 s | 154.106 s |
| Physical snapshot capture | 7.112 s | 4.223 s |
| Fetch one response body by receipt ID | 0.416 ms | **10.962 ms** |
| Count known facts by source at a cutoff | 2.980 ms | 2.722 ms |
| Latest 60 daily closes for SPY | 23.461 ms | 9.503 ms |

**Result:** 425,721,856 fewer bytes (15.51%). The receipt point lookup was slower, not faster.
Readers returned the same values; timings are medians of nine runs after one warm-up per query
(one key/cutoff, two threads). Restore and capture are one observation per format, not a
whole-store forecast. Capture ran the real `tools.publish_snapshot._open_capture_handle`
and `_copy_capture` on the restored file, with the copy's SHA-256 independently checked.
It does not include generation building, cold validation, or a network backup.

Both runs called the private `store_export.restore` with its verification enabled, two
threads, 10 GB memory and at most 1,200 MB spill. For the three append-only tables, confirm
the active manifest has no deletes and that its adds sum to the source count, then take:

| Table | UTC half-open filter (2026) | Included rows |
|---|---|---:|
| `source_response_receipts` | `received_at >= Nov 16 AND received_at < Nov 23` | 16,658 |
| `bitemporal_facts` | `ingested_at >= Nov 16 AND ingested_at < Nov 23` | 435,827 |
| `intraday_prices` | `as_of >= Nov 20 AND as_of < Nov 23` | 366,742 |

These slices had new counts and checksums computed from the selected **backup** rows. Each
restored DB passed all 160 checks. Both were then attached read-only. For every table, verify
equal counts and no rows in `legacy EXCEPT ALL compact`, over **all columns** including blobs;
large tables used disjoint buckets of the primary key. Equal cardinality plus an empty multiset
difference proves equality including multiplicity. Comparison took 64.838 s. The paired run,
including input preparation, restores, queries, captures and comparison, took **412.37 s**.
Peak sampled allocation was 5,489,848,320 bytes of work files; with 264,556,544 bytes already
in the lane, 5,754,404,864 bytes in total. Transient exports were removed before capture and
regenerated from the same input. The live database was never opened or copied. A 4 GB **memory**
pilot fell back to sequential reject replay and was stopped at 598 s; it was not a successful
restore. Full 21.6 GB restore, full publication timing, and cold-cache latency were not tested.

## What exists

Measured generation `market-20261229T224849403379Z`, as of 2026-12-29 22:51:20.580686 UTC,
DuckDB 1.5.5. The source catalog captured in its manifest has 160 tables and one view. The
published hot catalog has 157 tables and four views: receipts, facts and intraday prices are
already views over immutable Parquet. Queries against the published logical tables returned
459,343 receipts and 11,702,134 facts. `GET /meta` returned 200.

| Bytes (decimal, not GiB) | Receipts | Bitemporal facts | Intraday prices |
|---|---:|---:|---:|
| Published rows | 459,343 | 11,702,134 | 61,367,743 |
| Published Parquet parts | 80 | 80 | 102 |
| Published Parquet bytes | 1,422,235,338 | 1,275,668,770 | 744,890,250 |
| Nov 30 private backup Parquet bytes | 891,040,511 | 1,220,582,928 | 895,591,258 |
| Dec 30 private backup Parquet bytes | 1,211,394,674 | 1,427,785,640 | 1,044,697,548 |

The primary was **21,575,512,064 bytes** (manifest storage identity; independently checked by
file `stat`, no database open). The published hot database was 2,200,186,880 bytes, plus
3,442,794,358 bytes of cold table parts, excluding cohort artifacts and the manifest. Publication
took 458.73 s, including 151.29 s under the writer lock; 261 of 262 parts were reused and only
5,071,956 new Parquet bytes were written. The Dec 30 private backup used its locked-copy
fallback and took 900 s **including** restore verification, mirrors and push. Its engine export
contained 3,768 Parquet files totaling 6,624,276,219 bytes. This is not the Git history size.

The [160-table census](cold-evidence-table-census-2026-12-30.csv) separates published row
counts, hot column blocks, manifest-referenced Parquet and private export growth. Hot counts
use distinct persistent `block_id` and `additional_block_ids` from `pragma_storage_info` and
the generation's 262,144-byte block size. A shared block is reported once per referencing
table; don't sum that column. Indexes, catalog and unattributed blocks are **not** assigned
to columns. Blank means not applicable, not zero. Backup deltas compare the Nov 30 04:34:53
and Dec 30 04:33:17 UTC manifests and the `.parquet` Git tree entries at those same commits.
All 160 table names are in the public baseline or dataset catalog. There are no provider rows
in the census. The manifest does **not** record live per-table block allocation: the queued
13.6 GB estimate was not independently reproduced by opening the primary.

## Growth and duplication

Counts include all sources. Raw bytes here mean `response_size_bytes` for receipts and UTF-8
bytes of `normalized_payload` for facts; they are not the on-disk space per provider. Shared
Parquet pages cannot be allocated exactly to individual sources.

| Source | Receipts | Distinct body hashes | Raw body bytes | Bytes after dedup, before compression | Facts | Fact payload bytes |
|---|---:|---:|---:|---:|---:|---:|
| `local_rss` | 1,395 | 1,395 | 7,631,836 | 7,631,836 | 20,319 | 1,881,915 |
| `sec_edgar` | 7,979 | 3,008 | 1,816,255,278 | 394,574,071 | 110,396 | 34,680,390 |
| `tradingview_unofficial` | 17,328 | 17,328 | 697,987,028 | 697,987,028 | 4,417,192 | 1,580,191,152 |
| `yfinance` | 432,641 | 432,639 | 4,950,183,400 | 4,950,159,791 | 7,154,227 | 821,032,719 |
| All (global dedup) | 459,343 | 454,370 | 7,472,057,542 | 6,050,352,726 | 11,702,134 | 2,437,786,176 |

There were 4,973 repeated body occurrences and no hash with conflicting recorded sizes;
4,971 repeats were from `sec_edgar`. These full-population numbers group **recorded** SHA-256s.
Only the bounded partition below was independently byte-hashed. The rejected 30-day cutoff
would have selected 325,862 rows / 5,491,586,878 body bytes. T2 has no age cutoff and never
moves or expires a logical row.

| UTC month / source | New receipts | New raw body bytes | New facts | New fact payload bytes |
|---|---:|---:|---:|---:|
| Sep / RSS | 49 | 156,640 | 425 | 38,819 |
| Sep / TradingView | 1,903 | 86,372,229 | 559,857 | 200,155,698 |
| Sep / yfinance | 15,631 | 178,234,125 | 1,731,138 | 198,276,123 |
| Oct / RSS | 547 | 2,454,883 | 6,650 | 607,738 |
| Oct / SEC | 3,283 | 787,393,470 | 58,210 | 18,479,611 |
| Oct / TradingView | 9,103 | 430,499,097 | 2,813,489 | 1,006,441,794 |
| Oct / yfinance | 168,819 | 1,940,724,143 | 2,553,421 | 292,881,671 |
| Nov / RSS | 410 | 2,763,217 | 7,399 | 669,589 |
| Nov / SEC | 2,521 | 584,550,516 | 46,117 | 14,630,805 |
| Nov / TradingView | 3,515 | 131,235,962 | 821,149 | 293,923,263 |
| Nov / yfinance | 128,230 | 1,452,088,932 | 1,448,524 | 166,576,366 |
| Dec / RSS | 389 | 2,257,096 | 5,845 | 565,769 |
| Dec / SEC | 2,175 | 444,311,292 | 6,069 | 1,569,974 |
| Dec / TradingView | 2,807 | 49,879,740 | 222,697 | 79,670,397 |
| Dec / yfinance | 119,961 | 1,379,136,200 | 1,421,144 | 163,298,559 |

Group by month of `received_at` / `ingested_at`. The first receipt and fact partitions are
Sep 23; the last are Dec 22. Neither table has a later partition through this publication.

## Rejected format comparison

One complete, pre-cutoff partition, 2026-11-23; all four sources, all 8,144 rows, 8,119
distinct bodies. Only manifest-listed input was used. The input file SHA-256 matched the
manifest. Raw bodies occupied 135,684,796 bytes (115,785,496 distinct). Each raw length and
SHA-256 matched its recorded value. Recomputing `request_sha256` from stored request text and
`receipt_sha256` from the canonical identity also matched on every row. One zstd frame per distinct body using
`engine.raw_payload.encode` at level 6 took 26,122,677 bytes; all decoded to original bytes.
This is already **larger** than the complete 25,939,057-byte published Parquet file, before
metadata or filesystem overhead.

| Measured on the same rows | Bytes |
|---|---:|
| Current published receipt partition, all columns | 25,939,057 |
| Separate receipt metadata, zstd Parquet | 704,027 |
| Separate unique body pack, zstd Parquet | 17,971,546 |
| Two files together, before indexes and manifest | **18,675,573** |

The two-file encoding saved 28.0% on this day but required a new layout and recovery contract.
It is not the T2 implementation or part of the new-host procedure.

## Readers and writers

Engine source at `e199e86b`. Line numbers below are production sites (including inactive
consumers), not tests. To reproduce: `rg -n 'source_response_receipts|bitemporal_facts'
engine server farm tools` and `rg -n 'retain_response\(|retain_observations\(|record_receipt\('`.

| Receipt path | File:line |
|---|---|
| Schema, unique replay, next ID, only SQL insert, fact linkage, quote-batch write | `engine/bitemporal_facts.py:37,82,90,93,125,224`; baseline DDL `engine/migrations/0000_post_r15_baseline.py:258` |
| Source writers through that insert | `engine/p15_event_sources.py:342,572`; `server/hourly_opportunity_observer.py:97,108`; `server/p16_filing_store.py:298`; `tools/sec_edgar_capture.py:227`; `server/market_data_sources.py:110` |
| Official and history adapters through the generic source writer | `server/official_quote_source.py:200,232,258,287,341`; `engine/tradingview_history_archive.py:450` |
| Body readers (filing provenance, previous response, acceptance, security map, cached map, validation) | `server/p16_filing_store.py:46,342,445`; `server/p16_filing_runner.py:168`; `tools/sec_edgar_capture.py:185`; `tools/p15_evidence_validation.py:629` |
| Metadata, joins, counts and cache keys | `server/p16_filing_store.py:508,796`; `server/market_data_sources.py:127`; `engine/p15_event_sources.py:427,446`; `server/agent_evaluation_reporting.py:329`; `server/main.py:103,364,369` |

| Fact path (remains hot in primary) | File:line |
|---|---|
| Schema, revision lookup, ID allocation, single/batch inserts, as-of reader | `engine/bitemporal_facts.py:47,166,174,182,238,274,277,291`; baseline DDL `engine/migrations/0000_post_r15_baseline.py:133` |
| Generic source revision checks, single and separate batch writer | `server/market_data_sources.py:157,165,199,209,240,255`; `server/official_quote_source.py:204,236,262,291,350`; `engine/tradingview_history_archive.py:460` |
| Other writers through the fact/quote writers | `engine/p15_event_sources.py:369,572,601`; `server/hourly_opportunity_observer.py:108`; `server/p16_filing_store.py:646`; `tools/sec_edgar_capture.py:244,352` |
| Event/filing readers and validators | `engine/p15_event_sources.py:69,426,432`; `farm/p15_event_runner.py:86,522,558`; `farm/p16_filing_report.py:187`; `server/p15_preopen.py:125`; `server/p16_filing_store.py:617`; `tools/p15_evidence_validation.py:327,340,527,608`; `tools/sec_edgar_capture.py:212` |
| Counts, history and cache keys | `engine/tradingview_history_archive.py:343,359`; `server/agent_evaluation_reporting.py:335`; `server/main.py:102,364,369` |

Both tables also have generic readers/writers: append-only guard `engine/lib/db.py:191,405`,
snapshot policy `engine/lib/snapshots.py:40,41,44,45`, part creation and publication
`tools/publish_snapshot.py:283,736,1051,1117,1152`, API generation pin/read
`server/db.py:478,566`, and bundle rehydration `tools/backup_database.py:1425,1439`.
All these readers keep their original SQL. T2 needs no accessor.

## Native storage

The engine and the private restore pin `v1.5.5`, supported by the locked DuckDB 1.5.5
(file format ID 68). `engine/lib/db.py` pins first creation, releases the creation-only
configuration and returns an ordinary guarded connection. Existing files, including format
64, take the previous open path. `tools/publish_snapshot.py` creates a pinned hot file;
`tools/backup_database.py` pins the logical copy and generation restore. A format-68 hot file
retains the fast physical-copy path; an older hot file is logically copied into a new file.
Physical capture, WAL replay onto a copy, byte-exact fallback backup and physical rollback
preserve their input format by design. They must not transcode or pretend to upgrade a file.

In the private repo, `store_export._RestoreSession` sets the version on the **first** `ATTACH`
of the fresh staging DB. Checkpoint/reopen, table verification and no-clobber publication
remain unchanged. Neither `backup.py` nor the Parquet export layout needs a change. Killing
the restore before its final publication left the target absent; a retry restored successfully.
DuckDB 1.3.2 read a format-64 file and refused 68: "we can only read versions between 64 and 66."

The private suite passed **178/178**. Private commit `d665702b` is on `lane/compact-restore`
locally, **not on the remote**. The installed new-branch pre-push hook refused inherited
private content: it scans from the empty tree, while the actual outgoing diff contains only
`store_export.py`, `test_store_export.py` and the restore instructions. The hook was not changed
or bypassed. The lane output contains `compact-restore.bundle` (verified against private base
`357cb30b`) and `trading-data.patch` (checked against the committed tree). Resolve private
publication with the hook owner before retiring the host.

## Release checks

**Not green for deployment.** Across all 7,032 engine tests, the UTC and Singapore
results were **6,921 passed, 111 identity failures**, none skipped. The
[per-test audit](cold-evidence-pin-checks-2026-12-30.csv) gives every failed node, gate and failure
mode. The same 111 tests passed in both zones on the pre-T2 parent `f6d201dd`.

- Commands: `TZ=UTC python -m pytest -q -W error -n 4`, then the same under
  `TZ=Asia/Singapore`. The UTC attempt lost its worker temp root: 1,168 fixtures errored
  and four file-based cases failed. Those exact 1,172 nodes were retried under UTC with an
  isolated `--basetemp`: 1,168 passed and four refused on pins. UTC totals above use those
  retry results; the Singapore run had no setup errors. The failed node sets match exactly.
- Gate breakdown: P15 **2**, E1 **11**, sector **46**, XS **52**. For each of the latter
  three, running its digest function over the parent files matched its registered digest;
  on the branch it did not. The **only** changed file in each forward contract was
  `engine/lib/db.py`. This also explains `INVALID` projections and checkpoint refusals.
  `python -m tools.registration_identity` independently named all four changed P15 pins.
- `python -m tools.affected_tests --run --workers 4` initially found a real recovery
  import-dependency failure alongside the pin failures. Moving the version constant to
  settings fixed it without expanding the recovery manifest. The storage, recovery-import
  and documentation checks then passed (22/22), and neither final timezone result contains
  that failure. The private suite (`python -m pytest -q -W error`) passed all 178 tests.

## On the new host

Use the reviewed engine branch and private `lane/compact-restore` change. With producers not
yet started, the engine's locked environment installed, and the complete verified private export
in the current directory, run (set `NEW_ENGINE` to the new engine checkout):

```sh
umask 077
mkdir -p "$NEW_ENGINE/store"
"$NEW_ENGINE/.venv/bin/python" restore.py engine "$NEW_ENGINE/store/market.duckdb"
```

Require exit zero and "every checksum matches the manifest" before enabling producers. The
destination must not exist. Do not delete an occupied destination; use a fresh directory.
Restore separately backed-up evidence files per the private runbook. Retain the original
backup for rollback; no in-place upgrade, new credentials or sealed external files are needed.
After producers append new evidence, do not roll back to a stale pre-cutover backup.
Do not merge to or deploy on the retiring host. The engine branch changes four pinned files:
`engine/lib/db.py`, `engine/lib/settings.py`, `tools/backup_database.py`, `tools/publish_snapshot.py`. The release
orchestrator owns integration; this branch does not re-pin or migrate any forward record.
