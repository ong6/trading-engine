# Host rebuild rehearsal, 2026-12-30

[Scope](../plans/host-rebuild.md). This is a recovery rehearsal, not authorization to
turn on a writer. The engine base is `3496a294`; the private export is commit `357cb30b`,
stamp `20261230T043317Z`. The independent reference is the six-session x86 decision
file described in the [session replay handoff](handoff-replay-asof-2026-12-30.md).
Do not use a replay from the original snapshot as evidence of a successful restore.

## 1. Complete private export

Select `engine/{schema.sql,manifest.json,tables,evidence}` and the restore scripts from
the exact backup Git tree; apply the [compact restore change](handoff-cold-evidence-2026-12-30.md#on-the-new-host)
to a private copy. Require both the manifest and installed DuckDB to be 1.5.5. Use an
absent output in an isolated `store/` and set `TMPDIR` there or on the same work volume.
Never run the private backup producer to perform a restore.

`git ls-remote origin HEAD refs/heads/lane/compact-restore` on the private remote returned
the expected backup HEAD only. The compact change used here came from the supplied patch
(SHA-256 `05eae84de6b9a6d79d43b57647c6954535bf2927e5e6c5ce478504e6d1996aa2`).
The data commit alone does not supply it; retain the reviewed private bundle off-host or
resolve its private publication before relying on a Git-only rebuild.

**Restore: pass.** `python restore.py engine "$HOST/store/market.duckdb"` exited zero:
`restored 160 tables ... every checksum matches the manifest`. These fingerprints include
the count across all 101,121,029 rows. They do not identify the entire DuckDB catalog,
next sequence values, or files outside the database.

| Measurement | Result |
|---|---:|
| Restore and verify, wall time (excludes Git extraction and limiter wait) | 734.730 s |
| Restored file (DuckDB magic validated, header format 68) | 15,469,391,872 bytes |
| Peak allocated work bytes, including extracted input (sampled at ~0.5 s intervals) | 22,138,171,392 |
| Minimum filesystem free bytes sampled during restore | 81,261,146,112 |
| Peak restore process RSS (Linux, KiB) | 11,886,436 |

The private restorer used its normal 10 GB connection limit and fell back to batched
insertion for `intraday_prices`. No checksum or manifest was regenerated. One x86 run,
not an arm64 benchmark. The private reference file independently matched the integration
handoff's 888,724 bytes and digest; that is an input check, not a replay result.

**Publication: refused.** After deleting the disposable input parts, run
`python -m tools.publish_snapshot --repo-root "$HOST" --source store/market.duckdb`.
The real publisher exited 1: `81.7 GiB free ... needs 28.8 GiB plus the 70.0 GiB reserve`.
No generation, manifest or latest pointer was created. **Decision comparison: not run**;
there was no published restored snapshot for `repro_replay_asof.py`. More disk would clear
this first check but would not repair the following independent catalog failure.
**Activation: hold.** A successful table restore is necessary, not sufficient.

**Independent catalog check:** execute the committed `engine/schema.sql` in memory,
load only the committed `schema_migrations` add segment into its empty table, and
call `engine.lib.db.require_compatible_database_schema(con)`. It refused with
`database catalog changed outside the migration sequence`. The SQL recreated zero
user views and zero sequences. The migration baseline requires `portfolio_accounts_v`
and `sim_order_id_seq`; recreating a sequence at its original start would not restore
its next value. The private format documents this limitation.

The private fallback includes the nine prospective evidence files. It does not contain
a matching bundle manifest or the required `logs/friday-postflight.json` in the checkpoint
cohort. An older acceptance receipt or a file from a later working tree is not a substitute.
Before retirement the backup owner needs a coherent recovery artifact in private remote
storage with the catalog, exact sequence state, and complete publication cohort. A materialized
v4 bundle has `market.duckdb`, `manifest.json`, and the entire matching `evidence/` tree.
In the authorized backup window verify the original, transfer the complete artifact privately,
download it into an empty directory and rerun `python -m tools.backup_database verify "$BUNDLE"`.
Require success and the same manifest identity at both ends before any producer runs.
Do not put the multi-GB database in an ordinary Git blob.

Preserve the December 29 comparison generation and its reference decisions **separately**
from the final recovery checkpoint. The [integration checklist](handoff-integration-2026-12-30.md#new-host-landing-order)
lists its manifest, parts, cohort and private dependencies. Cold views can contain the
publisher's part paths; test at the new location with the old path unavailable. Neither
remote retention nor relocation of these artifacts was established by the table rehearsal.

## 2. Clean install and read-only smoke

Follow [the offline runbook](../operate/rebuild.md). In an empty HOME, with only system
utilities on PATH, the previous quick start exited 127 (`uv: not found`). Supplying uv as
a prerequisite, fetching the public tree and installing CPython 3.12.13 in that HOME let
`uv sync --extra dev --frozen` install 58 packages; the fresh interpreter imported DuckDB
1.5.5 on x86-64. No existing virtual environment or dependency cache was used. The four
private source files were fetched by filtered clone; the compact patch was a separate input.

| Check in the clean environment | Observed |
|---|---|
| Private segmented fixture restore | All three checksums matched; one job, no orders, portfolios or prices |
| Real HTTP on that unpublished fixture | Health 200; mutation 405; orders 503; exit 1 |
| Native synthetic fixture | Restored database and cohort from a pinned generation; removed original; republished |
| Real HTTP on the republished restore | Health 200; mutation 405; orders 200; expected generation; exit 0 |
| Focused fixture and smoke tests | 10 passed; no scheduler or normal API lifespan |

The API probe permits only two production GET routes and uses the production generation
reader. A failing read is not replaced with a query against the primary. The native fixture
proves a route from complete input, not recovery of anything absent from the private export.
No pinned source changed. Native arm64 execution and restored production parity remain open.

The initial affected tier on the documentation change reported 114 failures, not a green
suite. It included protected forward and registration checks inherited from integration
and a unit-file verifier that could not resolve installed commands under the empty HOME.
No registration, unit or test threshold was changed.

## 3. One-command recovery

[`tools.rebuild_host`](../../tools/rebuild_host.py) has a [runbook](../operate/rebuild.md#one-command-rebuild).
The launcher obtains the exact public commit, installs the frozen runtime, and stages either
selected files from the exact private export commit or a previously downloaded, independently
identified v4 bundle. Applicable table fingerprints, catalog, sequences, nightly artifacts
and cohort are checked before publication. Comparison runs the unmodified six-night script
against a pinned generation and compares bytes, not parsed JSON. No activation step exists.

On x86, a disposable Git remote serving the actual private fixture reached `restore PASS`,
`verify FAIL: operational catalog validation failed`, then `publish NOT RUN`, `compare NOT RUN`.
A complete September native test bundle passed `restore`, `verify` and `publish`.
The actual December replay child then refused the first session: this fixture does not
provide its inputs. Neither result is production decision parity. The byte-match and
byte-mismatch unit tests use a stub replay child to exercise the comparison itself.

The lock test kills only a disposable launcher while its real child remains alive: a second
resume is refused until that child exits. A wrong ref, altered runtime, changed store or
decision bytes, unowned destination, or crossed generation is not accepted on resume.
The command does not fetch a new native bundle when rechecking a restored one. Run the
private-download verification separately. No pinned source was changed in this item.

## Queue status

| Item | Result |
|---|---|
| Complete export | All table checksums matched; publication refused on space; catalog separately rejected; parity not run |
| Clean install and read-only smoke | Clean x86 install, real private fixture restore, negative and positive HTTP checks run |
| Resumable rebuild command | Exercised on x86 fixtures; real December parity and native arm64 remain unverified |
| Activation dry-run | Not yet run |
| Restart decision table | Not yet run |
| Fixture failure drills | Not yet run |

No pinned file changed in the full-size rehearsal.
