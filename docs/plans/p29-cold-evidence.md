---
plan: P29
title: Seal old provider receipts when building the next store
status: proposed
opened: 2026-12-30
owner_decision: approve a copy-only implementation and rehearsal; primary cutover is a separate decision
---

## Goal

Stop copying historical response bodies under the writer lock. A caller asking for a receipt
gets the same row, including the original bytes, or an error. A backup is not good unless it
can restore that contract without the original store, the network or the old host.

## Why now

The Dec 29 publication records a 21,575,512,064-byte primary. Receipts contain 7,472,057,542
raw body bytes; deduplication by the recorded response hash would remove 1,421,704,816 of
them before compression. Those are not allocated DuckDB bytes. The published generation
*already* stores receipts (1,422,235,338 bytes) and facts (1,275,668,770 bytes) in Parquet.
Its hot DuckDB is 2,200,186,880 bytes. Do not count the existing snapshot split as a P29 saving.

## Scope

- **Hot:** keep facts, prices, rejects, accounts, orders, jobs and all unrelated tables in
  their existing primary layout. Keep receipt lookup keys (`id`, unique `receipt_sha256`),
  the distinct body locator and the manifest identity indexed in the primary. Keep recent
  receipt metadata and new distinct bodies in transactional hot storage. `receipt_sha256`
  identifies an observation, not a body; two receipts with the same response remain two rows.
- **Cold:** at one recorded UTC `as_of`, seal receipts with `received_at < as_of - 30 days`.
  Equality stays hot. Thirty days bounds the active tail without putting a TTL on evidence.
  Late arrivals with old clocks enter the hot tail and are candidates on the next roll; an
  ID frontier alone is not an age cutoff. No deletion policy for logical receipts or bodies.
- **Format:** immutable Parquet metadata segments partitioned by UTC receipt date, and
  zstd-compressed Parquet body packs keyed by SHA-256 of the **uncompressed** bytes. Deduplicate
  across dates, sources and both tiers. Reuse an existing packed body even for a hot receipt;
  do not overwrite a pack for a late row. Group bodies in receipt order for compression and
  cap pack/segment file sizes below the private backup's file limit. Carry the original
  schema, field order, byte lengths, request text, microsecond clocks and separate identities.
- **Manifest:** bind a version, source copy identity, schema, UTC cutoff, parent manifest,
  table, row counts, key ranges, lengths and file SHA-256s. Use relative, content-addressed
  members; no globs or machine-specific paths. Keep the expected manifest digest in the
  database transaction. A complete logical receipt has exactly one metadata row and one
  resolvable body. Verify that invariant; neither an inner join nor a file list proves it.
- **Access:** `engine/bitemporal_facts.py` owns the single logical receipt relation and append
  path. Retain SQL projection, joins, counts and cutoff predicates over both tiers; fetch bytes
  only when requested. Preserve existing receipt lookup, conflict, replay and next-ID behavior.
  Producers must read their own transaction; never substitute the published generation for a
  primary writer. Keep legacy all-hot stores and standalone published generations readable.
  Add a versioned module under `engine/migrations/`, register it in `engine/lib/snapshots.py`
  and apply it through `engine/schema_migrations.py`; do not edit a historical migration.
  Snapshot, bundle and private restore must all understand the new format.

## Copy And Recovery

1. Open a nominated **offline copy** read-only. Reject the operational store, its aliases and
   the published generation as migration targets. Stage a fresh sibling store and private
   object tree; never shrink the old DuckDB by issuing deletes. Check disk reserve first.
2. Freeze the source identity and cutoff. Resume only against that exact input. Flush each
   bounded segment, reopen and verify it, then durably checkpoint progress. Ignore unfinished
   temporaries; verify existing files before reuse. Repeating a completed migration must
   return the same logical state and create no extra objects or receipts.
3. Verify all original columns, including bytes, keyed by receipt ID in both directions.
   Recompute body and request hashes, sizes and the canonical receipt identity for **every
   row**. Check global uniqueness, fact-to-receipt links, source and destination counts,
   non-receipt table fingerprints and identical as-of reads across the cutoff. Fail closed
   on a missing, extra referenced row, duplicate key, corrupt file, wrong manifest or unsafe
   path. Never refetch, omit a partition or substitute an empty body.
4. Publish only the verified root: durable files first, durable manifest second, atomic
   catalog/pointer switch last. Pin readers to one generation through completion. Keep the
   original copy and the previous root. For a rehearsal rollback, discard the unpublished
   directory or select the previous verified root. After any new writes, a rollback must
   replay the new tail into a verified legacy copy first; pointing at a stale copy loses data.

## Backup And Snapshot

`tools/publish_snapshot.py` must capture the smaller primary plus a pin on the exact sealed
manifest, reuse immutable members, and publish a relocatable logical generation. Its current
parts already skip unchanged evidence. The immediate target is **capture bytes and lock
seconds**, not another saving of the whole receipt/fact archive on each publication.
`tools/backup_database.py` must carry and verify the same root rather than restoring every
body into an intermediate all-hot file. Both the regular private backup and its locked-copy
fallback need the closure of that root. Restore must verify the complete staged set before
exposing a database. Keep the old backup format readable; a missing new-format manifest must
not be mistaken for an old backup.

## Not in scope

Moving facts or rejects, changing their retention, changing any producer schedule, a new
endpoint, re-pinning a registration, migrating forward records, or running on the live store.
This proposal does not authorize an implementation or a late-January cutover.

## Done when

- A synthetic store covers cross-source/day duplicates, distinct binary bodies, late arrivals,
  exact cutoff, replay and ID allocation, old fact links, point-in-time reads and relocation.
  Kill a subprocess after a partial pack, after sealing, after checkpoint and on both sides
  of publication. Resume twice. Remove/truncate/swap a member and change the manifest: fail
  closed without changing the source or the previously published destination.
- Repeat on a bounded real partition; reconcile every field and body and demonstrate a
  standalone private-backup round trip, including the fallback. The regular reader paths,
  not just a diagnostic join, must pass. Run engine suites in UTC and Asia/Singapore.
- On the new host, time original and candidate on the **same offline copy**: full and
  incremental publication, writer lock, backup (both paths), and standalone restore. Report
  primary allocated bytes, cold members, hot keys, manifest, backup bytes transferred,
  peak scratch space and wall seconds separately. The Dec 29 publication took 458.73 s
  (151.29 s locked); the subsequent backup took 900 s end to end. A one-day format probe
  reduced receipt Parquet from 25,939,057 to 18,675,573 bytes before index/manifest overhead.
  Neither result predicts whole-store restore time. No claim of speedup without the paired run.

## Budget

One proposal; after approval, separate accessor/format, copy migration, and recovery/rehearsal
steps under the repository commit budget. Bounded samples only on the old host. Private backup
code and tests stay private. Keep raw payloads, requests and sample files out of public Git.

## Risks

Loose compressed files can cost more than the current Parquet, and historical Git objects will
not shrink when a working tree does. A split backup can look healthy while referring to missing
evidence. Neither byte reduction nor a passing SQL table count overrides the recovery checks.
Retain the verified old store and backup; do not switch if the new layout cannot recover alone.
