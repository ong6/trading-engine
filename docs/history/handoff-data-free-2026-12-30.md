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

## 2. Splits: replacement refused

Against published generation `market-20261229T224849403379Z.duckdb`, 35 retained
content-verified split pages had a local file timestamp no later than generation time.
Use `engine.free_split_audit.compare_history(read_only_connection, page_directory,
cutoff=aware_generation_time)` to reproduce the row list. It compares all Yahoo split
keys with **any** observed ratio, flags ambiguous ratios separately, and does not attach
the provider database. This is a comparison of recorded data, not a counterfactual nightly.

| Old split rows | Count |
|---|---:|
| Before the first feed ex-date (2024-10-02) | 7,414 |
| In span, exact ticker, ex-date and ratio | 1,501 |
| In span, ticker and ex-date found, ratio disagrees | 50 |
| In span, ticker and ex-date not found | 187 |
| All stored Yahoo splits | 9,152 |

Of the 187 missing keys, 77 have the same ticker on a different feed date; 110 do not have the
ticker anywhere in the selected pages. One recent counterexample is SLTE on 2026-12-15.
The complete private `splits-misses.csv` lists each of the 7,651 non-exact rows and its
reason. A second implementation using DuckDB JSON expansion returned the same four counts.
The 50 ratio mismatches could still nominate a ticker for Yahoo confirmation; they are not
50 missed ticker nominations. Future announced ex-dates do not extend historical coverage.
Later page omissions are not adjudicated withdrawals. Cache mtimes are not receipt times;
Yahoo's row timestamp can change on refetch. Timely discovery is unproven.

The [unapplied actions patch](data-free-actions.patch) adds a **preview only**: split names
from a trusted completed capture nominate Yahoo checks. Dividend targets include nonzero
holdings, pending orders, core ETFs and recently closed positions to preserve entitlements.
The preview keeps existing rewrite/rejection probes and reports the legacy selection on
unusable input. A private patched-copy rehearsal checked the two target sets and eight
fallback cases. Page digests and cursor shape cannot prove that arbitrary staged pages
belong to a single run: the original producer result and a trusted completion timestamp
are prerequisites. It adds no CLI, flag, writer or scheduler call. `git apply --check
docs/history/data-free-actions.patch` checks it against this base. Do not enable it on the
new host on this evidence. **Pinned files touched:** none; applying the patch would touch
`engine/actions.py`. Before a replacement, reconcile the misses and retain real completion
receipts and decision-time inputs for a prospective shadow comparison.

## 3. Earnings: filing-clock proxy only

`engine.free_earnings_timing.filing_timing` is an offline reader, not part of the nightly
miner. Supply an independently matched issuer/earnings date, original 8-K with exact
item 2.02, and SGML acceptance. Output is `before_open`, `regular_session`, `after_close`
or `unknown`, with the filing's availability instant. A usable answer has confidence
`filing_proxy_low`, **never** a verified press-release time. A label or receipt alone is an
availability bound, not a verified acceptance. Amendments, mismatching dates and non-sessions
abstain. The helper uses the historical exchange calendar, including exceptional sessions.

- **Filing-clock check:** 30 eligible item 2.02 records with independently recorded index
  and SGML clocks. Using the index date solely to check the classifier: 9 before open,
  6 during trading, 15 after close; 0/30 date/session disagreements against the index.
  Treating the conservative bulk label as acceptance would give 9/30 wrong dates or sessions.
  Using SEC *filing date* as the input instead rejects 2 of 30 (accepted the prior evening).
- **Actual release check:** no independently timed release paired with these 30 filings.
  The snapshot's 218,348 earnings-calendar rows start in April 2026 and contain dates only;
  they do not overlap the eligible sample. Release-time label coverage is 0/30 and
  release-time error is **undefined**, not zero. No sealed filing text or event returns used.
- **Verification:** `python -m pytest -W error tests/test_free_earnings_timing.py`;
  includes normal, holiday, early close, special open/close, contradictory receipt and
  exact clock boundary cases. No calendar row, registration or collector was changed.

**Pinned files touched:** none. **Left:** pair independently timestamped issuer/wire releases
with the same issuer, fiscal period and original accession before estimating release-time
accuracy or changing a date-only calendar consumer.

## 4. News: title-only offline matcher

The published snapshot had no mapped security among 20,319 distinct retained local RSS
GUIDs. The registered P15 rule is cashtag or exact universe name. A normal short company
name did not match a directory label ending in `Inc. - Common Stock`; the reproduction
returned `[]`. That registered rule is unchanged. The independent `engine.free_news.HeadlineMatcher`
normalizes directory names, matches bounded tokens, and refuses ambiguous normalized
names. `rank` stably moves recognized listicles below ordinary stories; nothing is deleted.

**Label protocol.** Freeze the active non-ETF directory (6,074 tickers) and 320 unique
title IDs before predictions. Select the smallest salted title hashes from 26,693
eligible distinct editorial headlines in the private feed. Exclude filings and common
earnings/return phrases. No stories, links or outcomes were opened. Two model annotators
independently read disjoint batches of 160 titles, blinded to predictions. The target
was an explicitly identifiable issuer, not an inferred parent, product maker or publisher;
unqualified dual common classes were not mapped. Of 320 titles, 202 had at least one
eligible issuer. A third reviewer agreed on all ticker sets and listicle labels in a
systematic 16-title recheck. These are editorial judgements, not human-verified labels.

| Title/issuer pairs, same directory | Correct | Spurious | Missed | Precision | Recall |
|---|---:|---:|---:|---:|---:|
| Existing exact-name/cashtag matcher | 0 | 0 | 302 | undefined | 0.0% |
| Offline normalized matcher | 213 | 46 | 89 | 82.2% | 70.5% |
| Listicle flag (title-level) | 9 | 2 | 19 | 81.8% | 32.1% |

This is a data-quality comparison, not a replay of the smaller P15 universe or evidence
of trading value. One ordinary-word issuer alias accounted for 19 false links. The
snapshot directory is not historical proof of identity. Raw headlines, ID-to-label
files and per-row scores remain private; preserve the `news` output directory plus
`news_sample.py` and `score_news.py` before the move. Do not refit on this sample.
**Pinned files touched:** none. **Left:** independent labels on a new sample, better
ambiguous-name and list coverage, and approval for any operational consumer.

## 5. Security master: dated evidence, not permanent identity

The private master consists of three independently attributable tables. Each keeps source
digests and availability times. `engine.free_security_listings` parses exact symbols and
bounded Tiingo coverage intervals, plus individual Nasdaq directory observations dated to
the publisher footer. A cache filename, file mtime or absence on a later date is not
evidence of an effective listing or delisting. Without a verified receipt the listing
parsers take the time the staged bytes were actually inspected.

`engine.free_security_sec` extracts dated positive issuer/symbol observations from insider
submissions. It groups every index participant for a Form 25 accession; an exchange CIK is
not the issuer CIK. Only explicit eligible detail identifies the issuer; no security class
is invented. Since 2024-10-01: 150,403 submissions identifier observations (5,396 symbols,
5,235 issuers) through 2025-06-30, and 870 distinct notice accessions through 2025-08-05.
755 notices had multiple indexed CIKs, 607 identified an issuer in XML, and **zero**
identified a security ticker. Only XML from completed quarters ending before the filing
cutoff was opened; the mixed third-quarter insider table was not read. Issuer sightings
are never carried forward to another ticker-day. No delisting return was estimated.

For coverage, `engine.free_security_master.classify_days` takes the staged relations and
an explicitly read-only `market` attachment in a scratch connection. `membership` measures
distinct **active** ticker/dates actually recorded by `universe_snapshot`; `prices` uses
stored ticker/dates as a separate proxy and reads no OHLCV values. The first membership
snapshot was 2026-07-16. Do not backfill missing membership from prices.

| Since 2024-10-01 | Ticker/days | Listing support | One same-day issuer | Multiple same-day issuers | Neither listing nor issuer |
|---|---:|---:|---:|---:|---:|
| Active membership, 117 snapshots | 1,410,272 | 1,374,963 (97.50%) | 0 | 0 | 35,309 |
| Stored bar keys, 563 dates | 3,631,411 | 2,743,503 (75.55%) | 34,904 | 12 | 887,662 |

There were 13,145 distinct active membership symbols and 12,946 distinct price symbols.
Identifier observations have no same-day overlap with the later membership history.
The 117 directory copies contain 113 distinct footer days; four cache filenames would
have assigned a later day. Nasdaq is the universe producer's own source, so this overlap is
not independent validation. Tiingo contributed 16,527 intervals, not 16,527 unique issuers.
**Zero** listing-backed keys have retained proof of availability by their historical New
York day-end. This master supports retrospective data accounting, not a new research gate.

Preserve private `master/{listings,sec_identifiers,sec_notices}.parquet`, the receipts,
per-symbol coverage CSVs and the staging scripts `master_listings.py`, `master-sec.py` and
`master_coverage.py`. The first two rebuild from immutable private caches; the third takes
the published snapshot read-only. An independent per-ticker day-set calculation agreed.
**Pinned files touched:** none. **Left:** historical membership before July 2026, genuine
historical listing receipts, dated class identifiers and verified effective delisting dates.

## 6. Prices: all stored keys accounted for

`tools.free_price_archive.stage_archive` verifies retained Massive date receipts and
decodes the adjusted bars without a key, network or second-source database.
`tools.free_price_crosscheck.write_crosscheck` opens the published snapshot read-only,
joins exact ticker/date keys and writes private Parquet output into a **new** directory.
Both refuse an occupied output. The source window has 583 receipts (21 empty), 6,552,936
accepted bars, no parser rejects and no duplicate keys. This is a two-vintage comparison,
not a historical decision input. The final session's source receipt arrived after the
snapshot was published.

| Stored bar classification | Count |
|---|---:|
| Predates the source window (first receipt session 2024-10-02) | 18,516,176 |
| Captured date, no exact provider ticker | 77,945 |
| Exact OHLCV match | 164 |
| Volume differs, prices identical | 3,694 |
| Non-identical OHLC, all prices within verifier tolerance | 3,497,873 |
| Only provisional open/high/low above tolerance on the latest date | 550 |
| Price above comparison tolerance (`material_price`) | 47,146 |
| **All stored ticker/dates, 1962-01-02 through 2026-12-29** | **22,143,548** |

The class `material_price` means above the existing **comparison** tolerance (>10 bp
and at least one cent on a compared field), not the verifier's separate >200 bp summary.
Volume never raises a price alarm. `keys.parquet` contains one row per stored key with
its status and two bit masks (open=1, high=2, low=4, close=8; volume=16 for exact
differences). No gap or reject counts as agreement. `basis.parquet` lists 20,688
above-tolerance keys whose four prices are compatible with the cumulative split ratio
between the two source stamps. This is a hypothesis, not proof of causation. For the
remaining 26,458 above-tolerance pairs the cause is unresolved. An independent full
recount reproduced the classes and split-compatible keys. Six fixed raw-receipt
sessions also matched the row-level export. Of the 47,146 above-comparison-tolerance
pairs, 40,156 exceeded the separate 200 bp level on a non-provisional field.

Rebuild on a private destination from the same dated receipts and published generation:

```python
from tools.free_price_archive import stage_archive
from tools.free_price_crosscheck import write_crosscheck

staged = stage_archive(free_cache_root, new_archive_dir, observed_by=aware_cutoff)
report = write_crosscheck(published_snapshot, new_archive_dir, new_census_dir)
```

**Pinned files touched:** none. **Not verified:** bars outside the second source's
coverage or lacking an exact ticker, which provider is correct, and which unmatched
symbols are ticker changes. No source substitution, price repair, fill or return.
