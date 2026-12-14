# Revision 28 data repair rehearsal

Revision 28 binds the Massive daily session-date correction and the snapshot publisher's
one-thread, unordered bulk build inside its existing 4 GB allowance. The Massive rejection
limit remains 5%, and retained response bytes and original fetch times remain the evidence.
The changed pins are `engine/free_sources.py` and `tools/publish_snapshot.py`.

## Admission and registration

The revision-27 parser accepts the retained 2026-12-04 response but rejects all 12,747 bars
for 12-07 and all 12,700 for 12-10. The latter timestamps fall at 01:00 UTC on the next day,
within the requested New York session date. The regression fixtures contain the first 20
unmodified bars from each retained response, with reduced envelope counts; their provenance
is in `tests/contracts/fixtures/manifest.json`.

The publisher fails while building a hot generation with four threads and 4 GB. Its new
connection settings permit unordered spilling with one thread. Existing cardinality and
`EXCEPT ALL` checks continue to prove equality, including duplicates and NULLs.

Run the [mechanical revision procedure](deploy.md#land-a-branch) against the revision-27
predecessor explicitly. These two files are outside the E1, sector and XS runtime closures;
the re-pin must report no changed families. No catalog or forward-record migration is needed.
Any changed family or registered value is a refusal requiring investigation.

## Replay retained Massive responses

Run from the candidate clone. Set `RETAINED_CACHE` to the retained cache directory containing
`massive/2026-12-07/receipt.json` and the content-addressed responses, and set `TMPDIR` to
`$PWD/.tmp`. Copy only the four required date directories. The following command uses the
normal cache validator and loader, refuses any network attempt, and writes only under `.tmp`.
It preserves the source hashes, session dates, original fetch times and response bytes.

```bash
export TMPDIR="$PWD/.tmp"
PYTHONDONTWRITEBYTECODE=1 timeout 900 .venv/bin/python - <<'PY'
import os
import shutil
from datetime import date
from pathlib import Path
from tools import free_sources as capture

scratch = Path.cwd() / '.tmp/r28-massive-replay'
scratch.mkdir(parents=True, exist_ok=False)
cache = scratch / 'cache'
database = scratch / 'free-sources.duckdb'
retained = Path(os.environ['RETAINED_CACHE'])
dates = [date(2026, 12, day) for day in (7, 8, 9, 10)]
for session_date in dates:
    shutil.copytree(retained / 'massive' / str(session_date),
                    cache / 'massive' / str(session_date))

class Offline:
    def get(self, *args, **kwargs):
        raise AssertionError('Replay attempted a network request')

for attempt in range(2):
    results = capture.capture_massive_dates(
        dates, api_key='offline', database=database, data_dir=cache, session=Offline(),
    )
    assert all(row['resumed'] and row['rejected'] == 0 for row in results)
    if attempt:
        assert all(row['inserted'] == 0 and row['replayed'] for row in results)
    print(results)
PY
```

Expect 12,747, 12,679, 12,691 and 12,700 accepted bars for 12-07 through 12-10, respectively.
The second pass inserts zero rows. Before an operational replay, the orchestrator schedules
the same normal loader in the queue during a quiet writer window, using the retained cache
and the isolated free-source database. Keep the receipts; never replace timestamps or prices
and never load these research bars into operational prices.

## Quiet-window snapshot rehearsal

The orchestrator runs these steps on the final candidate before landing:

1. Read `/meta`, record the candidate SHA and revision, and confirm a quiet producer window.
   Verify the source is `store/snapshots/market-latest.duckdb`, pin its resolved generation,
   and retain its manifest. No writer opens the original store or published generation.
2. Set `TMPDIR=$PWD/.tmp`, disable pytest's tmpfs override with `TEST_SPEED_TMPFS=0`, and
   verify `.tmp` resolves to the mounted data volume. Call `store_limits.require_free_space` before
   copying, budgeting the source copy, rebuilt hot database and spill space above the
   unchanged 70 GiB reserve. Refuse if the guard fails; never stage on `/`.
3. Copy the pinned hot database into a fresh `.tmp` rehearsal directory and make that copy
   read-only. Run `_build_hot_database(copy, destination, [], {})` under `timeout 1800`.
   This rebuilds the published generation's hot tables and copies its existing cold views.
   Measure elapsed time and maximum RSS; require completion with the unchanged 4 GB setting.
4. Census every user table in the copy. Run `_verify_semantic_equality` against the rebuilt
   file using that census under `timeout 1800`. Require equality for every hot table and
   identical SQL for every copied view. This hot-build rehearsal leaves existing cold
   Parquet references unchanged; it does not test a new cold export or a primary WAL capture.
   If the comparison cannot fit its spill files above the reserve, stop it and reclaim only
   its scratch files. An exact local comparison can use disjoint year and hash partitions,
   with a 1 GB spill cap: require equal counts and zero `EXCEPT ALL` rows for every partition,
   and require the covered counts to equal each table's total. Include a separate NULL-date
   partition and split large groups by a deterministic hash. Equal rows always belong to
   the same partition, so this preserves duplicate and NULL multiplicities. The publisher's
   existing whole-table equality gate still runs during the final publication rehearsal.
5. Run `tools.repin --deployed 882321f9 --check --rehearse` under `timeout 300`,
   `tools.registration_identity` under `timeout 120`, the fast tier, and the full suite
   in UTC and Asia/Singapore with `-W error -n 8`. Any identity drift, memory failure,
   semantic difference, missing retained response or failing test blocks landing.

The writer pushes only the candidate branch. The orchestrator lands it after green CI and
the quiet-window rehearsal. The existing deployer handles the registration update. After
deployment, require a newly verified publication and a successful Massive capture; the
previous verified generation remains the fallback if publication refuses.

## Writer's copy evidence

The retained responses replay into scratch through `capture_massive_dates`: 63,475 bars
across 12-04 and 12-07 through 12-10, zero rejects, and zero new rows on the second pass.
The copied published hot database matches its manifest's SHA-256. The revised builder
completes in 438 seconds, with 4 GB configured and maximum process RSS about 4.06 GiB.
All 157 hot tables, 51,605,409 rows and four view definitions match: 390 exact disjoint
partitions complete in 427 seconds with a 1 GB spill cap. The local equality proof uses
four threads inside the existing memory allowance; production publication uses one thread.

The original four-thread builder also completes on this older published snapshot, in
259 seconds. The reported OOM on the newer primary is not reproduced from this snapshot.
The unpartitioned comparison is stopped when spilling crosses the reserve; its scratch
files are reclaimed. The final quiet-window publication must still pass the existing
whole-table equality gate with adequate disk headroom. No primary capture, new cold export,
operational replay, merge or deployment is performed by the writer.
