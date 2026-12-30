# January landing decision | 2026-12-30

**Hold.** Base: `85d6930c`. This branch carries a membership proposal, not an
active registration. The recorded deployed predecessor was `e199e86b`, revision
38; `GET /meta` returned HTTP 200. Recheck the predecessor on the new host.
The [one-page landing checklist](landing-checklist-2026-12-30.md) is for
replacement-host staging; it stops at the unchanged clock gates.

## 1. Membership packet

Apply the [P15 seed](integration-p15-closure-2026-12-30.patch) and
[forward seed](integration-forward-closure-2026-12-30.patch) together, only
on a disposable staging branch. Neither patch is a registration by itself.

- On the old packet the unchanged `test_p15_registered_file_hashes_match_checkout`
  failed at dependency closure: the only extra item was `engine/queue_status.sh`,
  sourced by `engine/run_daily.sh`. The new packet adds it to both lists.
- From all 175 predecessor paths the existing P15 dependency walker finds
  exactly 182. The two proposed lists equal that set. No predecessor entry
  changed; all seven added digests match this tree (four old seed hashes
  needed refreshing). This proves membership, not identity of the full tree.
- For sector and XS the forward planner admits the same two additions as
  before: `engine/lib/session_inputs.py` and `sim/session_replay.py`. E1 has
  no addition. These are curated manifests, not every transitive import.
- Reviewed all seven files in `ad3094b9`, the unfinished landing tip. It has
  no membership change. None of its activation logic, tests, re-pin changes
  or prefix verifier is included. See the [integration handoff](handoff-integration-2-2026-12-30.md)
  for the original three failures and earlier rehearsal, not results on this tree.
  The six-member historical seed is still available with
  `git show 85d6930c:docs/history/integration-p15-closure-2026-12-30.patch`.

Pinned files touched on this branch: **none**. No stored report, trial,
registration or threshold changed.

## 2. Clock versions: stopped

There is **no activation setting** on this branch. Two settings applied to
the same synthetic in-memory inputs on the WIP (`ad3094b9`) gave:

| WIP setting | P15: Dec 31 horizon mature at Jan 1? | XS: Jan 5 rejection counted at Jan 4 mark? |
|---|---|---:|
| Unset | True | 1 |
| Jan 1 | False | 0 |

Both January dates are in 2027; the P15 input is a single rejected SPY date,
not a substitute bar. The XS input is a single rejected order on the already
registered pair. Nothing else changed between calls. The WIP's P15 test
`test_holiday_reject_does_not_mature_a_session_horizon` itself asserts that
**an existing horizon changes** at activation. Its XS dispatcher asks about
the latest shared mark, not the opening of the forward record. Its verifier
only compares a snapshot that ends *before* activation: it never exercises
either counterexample across activation.

To reproduce the table, run in a disposable checkout of `ad3094b9` with the
locked interpreter (only an in-memory fixture is opened):

```sh
python - <<'PY'
from datetime import date, datetime, timezone
from engine import p15_calendar as clock, xs_forward_review as xs
from engine.lib import db
from engine.p15_evaluation import _mature
from sim.schema import init_sim_schema
from tests.conftest import PRICES_DDL
t = datetime(2027, 1, 1, 23, tzinfo=timezone.utc)
with db.connect(":memory:") as c:
    c.execute(PRICES_DDL)
    init_sim_schema(c)
    db.append_price_observations(c, [dict(ticker="SPY", date=t.date(), fetched_at=t)],
                                 reason="off_calendar", batch_id="fixture", recorded_at=t)
    c.execute("INSERT INTO sim_orders VALUES (1,?,'AAA','buy',1,'2027-01-05','rejected','fixture')", [xs.CANDIDATE_ID])
    for clock.PROSPECTIVE_RULES_FROM in (None, "2027-01-01"):
        print(clock.PROSPECTIVE_RULES_FROM, _mature(c, date(2026, 12, 31), 1, t),
              xs._execution_audit(c, date(2027, 1, 4))[xs.CANDIDATE_ID]["rejected"])
PY
```

The [XS charter](../charters/xs_momentum_12_1.md#prospective-forward-addendum--2026-09-07)
and `engine/xs_forward_review.py` admit one signal boundary and its exact
first shared baseline. `evaluate` requires the prior frozen boundary; a
later cost break only changes the metrics window **within the same record**.
The status reader checks that same registration. Restoring its pre-signal
checkpoint after activation cannot turn it into a different record either.
Conversely, choosing v1 by its immutable opening correctly gives v1 at
*every* future mark, but leaves no authorized XS opening to exercise v2.
Changing the fixed signal, substituting a new pair or treating a later mark
as a new opening changes the charter or registers another trial. Neither is
authorized. A test-only backdated activation would not establish otherwise.

This is a stop on the **paired** change, not a claim that prospective P15
decisions are impossible. P15 would need the same decision-opening identity
at label creation, missing-bar grace checks and stored-label replay;
`validation_sessions` can start from entry rather than decision date.
No partial rule, re-pin option, changed assertion or configuration was shipped.
Independent membership verification can proceed; it cannot lift this hold.

## 3. Local re-pin and test accounting

Starting at `63752f7c` on `rehearsal/landing-3-local` (no upstream; never
pushed), the two reviewed seeds produced `62254638`. Against the deployer's
recorded `e199e86b`, `tools.repin --check` exited 2 with **`re-pin needed`**,
not `REFUSED`. One `--reason-file` invocation wrote forward identities
`6b1ad8e4` and revision 39 `2cf91959`. Rechecking the same predecessor
returned `registration is current`, then `tools.registration_identity --base
e199e86b` printed `PASS`. These are local receipts, not refs to fetch.

All 182 digests matched both the checkout and its cited source commit.
Relative to the deployed registration only `code_identity`, `revision_reason`,
`registration_revision` and `registration_sha256` differed. Relative to
integration no file under `data/` differed. The local-only changes were the
P15 registration and its test, the three monitor sources (`farm/experiment_runner.py`,
`engine/forward_review.py`, `engine/xs_forward_review.py`), their three deployed
runtime fixtures and the XS predecessor test. No runtime migration was run.

| Tree and selection | Passed | Failed | Skipped |
|---|---:|---:|---:|
| Public unpinned, affected tier against `origin/lane/integration-2`, 3 workers | 1,806 | 113 | 15 |
| Local revision 39, focused, UTC | 218 | 2 | 0 |
| Local revision 39, focused, Asia/Singapore | 218 | 2 | 0 |

The 113 affected failures are all in the [inherited list](integration-test-outcomes-2026-12-30.csv);
the holiday test was not selected. The two focused JUnit reports contained
identical test IDs and outcomes. The original P15 file-hash test, the refusal
to open XS without a published boundary, and prefix continuity over a cost
break all passed. The complete failure list **for these 220 cases**:

- `tests/test_p15_cleanup_rulings.py::test_holiday_reject_does_not_mature_a_session_horizon`: `assert not True`.
- `tests/test_xs_forward_review.py::test_order_after_last_shared_mark_cannot_change_verdict`: `REVIEW-KILL` rather than `ACCUMULATING` on the unchanged mark.

To reproduce the focused run on the local revision, set `TZ` in turn to
`UTC` and `Asia/Singapore` and run in Bash:

```sh
python -m pytest -W error -n 3 tests/test_{p15_registration,p15_cleanup_rulings,xs_forward_review,registration_identity,repin,forward_review,experiment_runner,e1_forward_status,sector_forward_status,xs_forward_status,forward_cost_break_continuity}.py
```

**Full suites: not run in either timezone.** Even a `true` probe through the
required shared launcher failed to open all three slot files (`Read-only file
system`) and timed out without starting the command. The limiter was not
bypassed. There is no full-suite failure count on this revision, including
the separate research tests. No ARM, restored production parity, private
transfer, remote CI, deployment or production activation was verified here.

## 4. Checklist receipts

These are supporting commands for the [landing checklist](landing-checklist-2026-12-30.md),
not receipts already obtained on ARM. Use its Bash session and locked environment.
On x86 the checklist's three-defect command gave `2 failed, 1 passed`.
The inventory check accepted three fixture cases per zone and refused a
duplicate shard replacing a missing one. The restored-input check accepted
two synthetic publications and refused a wrong restore root, a wrong manifest
identity and a direct database path. None of these is a production restore.

### Case inventory

The unfiltered collection of both test roots is the reference for *this*
candidate. Each zone must run every collected ID exactly once, and both must
have the same set. Pytest's JUnit name conversion preserves parametrized IDs.

```bash
"$py" -I - "$WORK" <<'PY'
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as X
import sys
from _pytest.junitxml import mangle_test_address
root = Path(sys.argv[1])
inventories = []
for zone in ("UTC", "Asia-Singapore"):
    expected = Counter()
    for line in (root / f"{zone}.nodes").read_text().splitlines():
        if line.startswith(("tests/", "farm/research/tests/")) and "::" in line:
            *parents, name = mangle_test_address(line)
            expected[".".join(parents), name] += 1
    seen = Counter()
    for part in ("0", "1", "research"):
        cases = list(X.parse(root / f"{zone}-{part}.xml").iter("testcase"))
        assert cases and all(c.find(tag) is None for c in cases for tag in ("error", "failure", "skipped"))
        seen.update((c.attrib["classname"], c.attrib["name"]) for c in cases)
    assert expected and seen == expected and max(seen.values()) == 1, zone
    inventories.append(seen)
assert inventories[0] == inventories[1]
print("six green suites; identical complete inventories")
PY
```

### Restored inputs

Before restoring, set `BUNDLE` and `BUNDLE_HASH` from the independent transfer
receipt. Require a complete recovery bundle, not a table-only checksum.

```bash
"$LIMITER" "$py" -m tools.backup_database verify "$BUNDLE" > "$WORK/bundle.json"
"$py" -I -c 'import json,sys; r=json.load(open(sys.argv[1])); assert r["status"]=="ok" and r["manifest_sha256"]==sys.argv[2]; print("verified transferred bundle")' "$WORK/bundle.json" "$BUNDLE_HASH"
```

Separately restore and publish the comparison generation and final recovery
checkpoint into new roots here. Keep their inputs read-only, all original
paths unavailable and producers off. `COMPARE_HASH` and `FINAL_HASH` are the
manifest identities from the **verified restore/publication receipts** bound
to those transfers, not guesses based on the files about to be tested.
Do not expect a new publication to have the retired host's manifest hash.

```bash
COMPARE="$WORK/restored-comparison/store/snapshots/market-latest.duckdb"
FINAL="$WORK/restored-final/store/snapshots/market-latest.duckdb"
"$LIMITER" "$py" - "$WORK" "$COMPARE" "$COMPARE_HASH" "$FINAL" "$FINAL_HASH" "$D" <<'PY'
from pathlib import Path
import hashlib, subprocess, sys
from engine.lib.snapshots import LATEST_NAME, verified_snapshot_file
from tools.repin import FAMILIES
work, comparison, chash, final, fhash, deployed = sys.argv[1:]
for key, path, expected in (("comparison", comparison, chash), ("final", final, fhash)):
    link = Path(path).absolute()
    directory = Path(work).resolve(strict=True) / f"restored-{key}" / "store" / "snapshots"
    assert link.parent.resolve(strict=True) == directory and link.name == LATEST_NAME and link.is_symlink()
    target = link.resolve(strict=True)
    assert target.parent == directory
    info = verified_snapshot_file(target)
    assert info and info.generation_id == target.stem and info.manifest_sha256 == expected
    if key == "final":
        for f in FAMILIES:
            original = subprocess.check_output(["git", "show", f"{deployed}:{f.report}"])
            assert info.cohort["prospective_evidence"][f.report]["sha256"] == hashlib.sha256(original).hexdigest()
    print("verified restored generation:", key, info.generation_id)
PY
```

The migration helper seeds its report files from the predecessor commit,
not from the restore. The final check above confirms that the three forward
JSON inputs really are the restored cohort's. Any mismatch is a stop, not an
invitation to substitute a different checkpoint or edit an expected hash.

## Update after the dividend hold was merged

The combined branch adds `engine/accounts/dividend_units.py`, which the registered nightly imports. The P15 seed now
lists it, so the closure is 183 paths and the staged packet is four files and 20 additions. Counts above describe the
earlier 182-path tree.
