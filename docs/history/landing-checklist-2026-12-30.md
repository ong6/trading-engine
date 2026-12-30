# January landing checklist

**Decision on this branch: HOLD at step 3.** There is no clock activation setting.
Use Bash in a clean, full-history staging clone on the replacement host only.
Keep producers, scheduler and deployer off. Never apply a packet to the operating checkout.
Set `TIP` to the independently reviewed full lane SHA, `STATE` to the preserved deployer
state, `WORK` to a new private scratch path outside the clone, and `LIMITER` to the shared launcher.

**1. Identify the target.** Expect `Linux aarch64`, `3.12.13 1.5.5`, and the recorded revision-38 predecessor. Stop on a different tip, predecessor or diverged `main`.

```bash
set -euo pipefail
unset PYTEST_ADDOPTS PYTEST_PLUGINS PYTHONOPTIMIZE
umask 077
mkdir -m 700 -- "$WORK"
uname -sm
test "$(uname -sm)" = 'Linux aarch64'
git fetch origin
test -z "$(git status --porcelain)" && test "$(git rev-parse origin/lane/landing-3)" = "$TIP" || exit 1
git merge-base --is-ancestor origin/main "$TIP"
git checkout --no-track -b january-stage "$TIP"
uv sync --python 3.12.13 --frozen --extra dev
py=$PWD/.venv/bin/python
"$py" -c 'import duckdb,platform; v=(platform.python_version(),duckdb.__version__); print(*v); assert v==("3.12.13","1.5.5")'
D=$("$py" -c 'import json,sys; print(json.load(open(sys.argv[1]))["deployed_sha"])' "$STATE")
printf 'predecessor %s\n' "$D"
test "$D" = e199e86ba064598a9632796a4d1107eef8746f87 && git merge-base --is-ancestor "$D" HEAD || exit 1
```

**2. Stage membership and re-pin once.** Expect four files, 18 additions, then `e1, sector, xs` and `re-pin needed`. `REFUSED` is also exit 2: stop. Apply prints two `committed` lines; require `registration is current` and `PASS  registration identity`.

```bash
git apply --index docs/history/integration-{p15,forward}-closure-2026-12-30.patch
git diff --cached --stat
test "$(git diff --cached --numstat | awk '{a+=$1; d+=$2} END {print NR,a,d}')" = '4 18 0'
git commit -m 'Stage the reviewed January dependency membership'
printf '%s\n' 'Integrate the reviewed paper-engine changes and include the nightly queue helper and replay inputs without changing the registered clock rules.' > "$WORK/reason"
repin=("$py" -m tools.repin --deployed "$D")
rc=0; plan=$("${repin[@]}" --check) || rc=$?
printf '%s\n' "$plan"
[[ $rc == 2 && "$plan" == *'closures changed: e1, sector, xs'* && "${plan##*$'\n'}" == 're-pin needed' ]] || exit 1
"${repin[@]}" --reason-file "$WORK/reason"
"${repin[@]}" --check
"$py" -m tools.registration_identity --base "$D"
```

**3. Test the three reported defects.** Require `3 passed`. This revision gives **1 passed, 2 failed**: stop, keep the release off, do not edit the tests. The [handoff](handoff-landing-3-2026-12-30.md#2-clock-versions-stopped) explains why.

```bash
"$py" -m pytest -W error tests/test_p15_registration.py::test_p15_registered_file_hashes_match_checkout \
  tests/test_p15_cleanup_rulings.py::test_holiday_reject_does_not_mature_a_session_horizon \
  tests/test_xs_forward_review.py::test_order_after_last_shared_mark_cannot_change_verdict
```

**4. Full gates on an admitted successor only.** Use scratch with user xattrs. Require six passing summaries, no errors or skips; preserve failed scratch. A focused run or a passing retry does not replace a full run.

```bash
for tz in UTC Asia/Singapore; do
  TZ="$tz" "$LIMITER" "$py" -m pytest -W error -o addopts='' --collect-only -q tests farm/research/tests > "$WORK/${tz//\//-}.nodes"
  for part in 0 1 research; do
    args=(--test-shards=2 --test-shard="$part"); if [[ $part == research ]]; then args=(farm/research/tests); fi
    TZ="$tz" TEST_SPEED_TMPFS=0 TMPDIR="$WORK" "$LIMITER" "$py" -m pytest -W error -n 6 -rs \
      --junitxml="$WORK/${tz//\//-}-$part.xml" "${args[@]}"
  done
done
```

Run the [case inventory check](handoff-landing-3-2026-12-30.md#case-inventory); require `six green suites; identical complete inventories`.

**5. Recovery and decision.** Follow the [restore gates](handoff-rebuild-2026-12-30.md). Verify the bundle against the off-host receipt, restore both checkpoints under `WORK` with the old paths unavailable, and publish. Run the [restored-input check](handoff-landing-3-2026-12-30.md#restored-inputs) to set `COMPARE` and `FINAL`; require two verified generations. Stop on insufficient reserve, missing provenance, cohort or decision-time input. `REFERENCE` is the independently preserved decisions file.

```bash
PYTHONPATH="$PWD" "$LIMITER" "$py" docs/history/repro_replay_asof.py "$COMPARE" "$WORK/comparison"
cmp "$REFERENCE" "$WORK/comparison/decisions.json"             # silent, exit 0
git show 0c9a691d:docs/history/rehearse_landing_records.py > "$WORK/migrate.py"
PYTHONPATH="$PWD" "$LIMITER" "$py" "$WORK/migrate.py" "$D" "$FINAL" "$WORK/migration"  # PASS: all three reports migrated
test -z "$(git status --porcelain)"                           # still clean
git rev-parse HEAD                                            # exact staged release candidate
```

Only that tested commit, with green CI and the recovery/deployer holds cleared, is eligible for the owner's landing decision under the [release procedure](../change/deploy.md). The public lane lacks the staged pins; neither it nor a local rehearsal receipt is a release artifact.
