---
plan: P29
title: Seal old provider receipts separately
status: rejected
opened: 2026-12-30
---

Rejected on 2026-12-30. Separate body packs, receipt indexes and a second recovery manifest
are not worth maintaining. On the November 16 to 23 sample, DuckDB 1.5.5's native format
reduced receipts from 432.3 to 83.4 MB and facts from 173.8 to 167.5 MB, with the same
write time and zero differing rows. The approved alternative pins the format at file creation;
the new host restores one ordinary database. Keep the [census](../cold-evidence-table-census-2026-12-30.csv).
