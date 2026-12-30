# Cold evidence handoff, 2026-12-30

**Status: blocked on implementation approval.** [P29](../plans/p29-cold-evidence.md) is
proposed. The earlier approval covered reuse of unchanged snapshot parts, not a primary-store
migration. This branch contains a measured format comparison and a recovery design, not an
executable migration. No primary, producer, registration, forward record or private repository
was changed. No pinned files changed.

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
Only the bounded partition below was independently byte-hashed. A fixed 30-day cutoff at this
publication makes 325,862 rows / 5,491,586,878 body bytes eligible; 133,481 / 1,980,470,664
stay recent. Do not assume increasing ID means increasing `received_at`.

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

## Bounded format proof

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

The two-file encoding saved **7,263,484 bytes (28.0%)** on this day. Write 3.23 s; compare
1.31 s (one thread, warm local reads). These are **not** backup, restore or snapshot timings.
There is no extrapolation to the entire primary. Reproduce in a private scratch directory
with `src` a view of that single manifest-named Parquet file, verified before use:

```sql
COPY (SELECT * EXCLUDE (response_body) FROM src ORDER BY id)
TO 'receipts.parquet' (FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 6);
COPY (SELECT response_sha256, response_body FROM src
      QUALIFY row_number() OVER (PARTITION BY response_sha256 ORDER BY id) = 1
      ORDER BY id)
TO 'bodies.parquet' (FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 6);
CREATE VIEW r AS SELECT * FROM read_parquet('receipts.parquet');
CREATE VIEW b AS SELECT * FROM read_parquet('bodies.parquet');
SELECT count(*), count(*) FILTER (WHERE s.id IS NULL OR r.id IS NULL
    OR b.response_sha256 IS NULL OR b.response_body IS DISTINCT FROM s.response_body
    OR sha256(b.response_body) IS DISTINCT FROM r.response_sha256)
FROM src s FULL JOIN r USING (id) LEFT JOIN b ON b.response_sha256 = r.response_sha256;
-- 8144, 0. Both directions of EXCEPT ALL between r and src EXCLUDE(response_body): 0.
```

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
Do not just replace the explicit `response_body` queries and leave those paths behind.

## Private recovery changes

These are required **before** a split primary can be used. The private repository was
inspected read-only; no patch or tests for a new format are supplied on this proposal.

| Existing code | Required change and proof |
|---|---|
| `backup.py:249,251` calls engine bundle create/verify; `tools/backup_database.py:1641` rebuilds a standalone database. | Bind the verified hot database, WAL if present, and the exact cold manifest as one recovery point. Copy/reuse only reachable immutable members. Never mix a later manifest into an older hot copy. |
| `backup.py:208` locks writers and copies DB/WAL and a short evidence list on fallback. | Capture and pin the expected cold root under the same lock. Keep the pin while copying immutable files outside the lock, reserve scratch space and verify hashes and lengths. A missing/corrupt root is terminal, not a reason to fall back to a DB-only backup. |
| `store_export.py:55,548` enumerates base tables, not views, and drops missing tables from the export. `backup.py:535,543,549` exports and checks the DB before syncing evidence. | Use a versioned export that includes the root and member inventory. Stage the complete new set without pruning the previous good one. Restore and verify the **logical** receipt relation and raw hashes before preflight/push; keep the 95 MiB file cap (`backup.py:94,393`) and existing content checks. |
| `restore.py:28,32` delegates to `store_export.restore`; `store_export.py:607` publishes just the DB after checking tables. | For the new version, stage a relocatable directory, refuse unsafe paths and existing destinations, verify the root, every member, counts, identities, and logical body bytes, then publish the directory as a unit. Legacy exports must still restore without external files. |

Private tests needed: both backup paths, two generations sharing an object, stale and corrupt
roots, absent/changed/truncated/swapped members, crash during copy and publish, size-limit
refusal, restore on a different path without the source, and a legacy DB-only round trip.

## Branch checks

| Command (shared interpreter, `nice -n 10`) | Result |
|---|---|
| `python -m tools.affected_tests --run --workers 4` | Exit 0; lint, compilation and selected tests passed |
| `TZ=UTC python -m pytest -q -W error -n 4` | 7,028 passed, none skipped; 588.012 s |
| `TZ=Asia/Singapore python -m pytest -q -W error -n 4` | 7,028 passed, none skipped; 566.535 s |
| `python -m tools.metrics_snapshot --check-budget` | `ok`, no violations; no product or test LOC change |

## Landing and limits

The branch is documentation only; landing it would not enable cold storage. On the new host,
review P29 and record approval in the plan and index before implementing it. Rehearse on a
disposable store; land engine and private recovery support together only after an isolated
restore and the paired timings pass. Do not merge this lane into the retiring host.

Not run: full primary migration, synthetic migration/interruption/idempotency tests,
an operational accessor or private-backup round trip on the proposed format. No post-migration
whole-store sizes or timings exist. Do not use the format-probe SQL as a migration.
