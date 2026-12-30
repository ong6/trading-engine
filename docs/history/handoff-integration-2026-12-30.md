# Integration handoff | 2026-12-30

**Hold, not deployable.** This branch preserves five reviewed histories from
`e199e86b`. Neither the protected XS/P15 rules nor any registration or published
forward record was changed. No producer, service or primary database was used
for a write. The tests below distinguish mechanical identity failures from
defects; this is not a release waiver.

## Merge record

All five rows are two-parent commits, fetched in order and pushed individually.
Each row ran `python -m tools.affected_tests --run --workers 4` at its merge SHA.

| Order | Reviewed head | Merge | Conflicts and resolution |
|---|---|---|---|
| 1 [Audit](handoff-audit-2026-12-30.md) | `8737071c` | `6c7a3708` | Clean; both protected counterexamples retained. |
| 2 [Replay](handoff-replay-asof-2026-12-30.md) | `07246227` | `4c5d7a63` | Joined both BUILDLOG tails. Automatic source merge kept dated membership and atomic screen correction, split rewrite dates and per-ticker failure, and league-only checkpoints. |
| 3 [Filing reader](handoff-filing-reader-2026-12-30.md) | `808fd93e` | `1b156c5d` | Kept both log appendices and index links; no activation. |
| 4 [Provider gateway](handoff-provider-gateway-2026-12-30.md) | `f6560f28` | `cc2dad3f` | Kept both log appendices and index links; local filing client and separately routed jobs coexist. |
| 5 [Native storage](handoff-cold-evidence-2026-12-30.md) | `0d2186a0` | `69544c70` | Fetched after the successful 12:29:14 UTC exit marker. Kept both logs and links; regenerated the Dec 30 metrics JSON/index. `engine/lib/db.py` and digest tests retained both branches' changes automatically. |

Affected cases run in order: 5,939; 5,952; 5,991; 7,155; 7,159. All five
passed the lint and compile steps and reported the same 114 failed IDs. The
first ran in the lane clone; the others ran at their detached merge commits
so no source changed underneath pytest.

## Interactions and parity

At `2f7391c0` (tests only),
`python -m pytest -W error tests/test_replay_integration.py tests/test_local_model_client.py::test_filing_groups_resume_from_the_verified_local_receipt`
reported **8 failed, 8 passed**. Run the same selectors at `8e8ac3d5`.
Expanded replay, split, account, money and receipt coverage: **341 passed**.

| Pair | What the merged tests proved |
|---|---|
| Dated directory / screen publication | A valid dated rerun used the old membership. Three superseded paths still returned zero: a correction with no existing rows and two retries. `0b5e29b6` refuses all before row or artifact publication; later rows and `latest.md` retain their bytes. |
| Finite producer actions / share-basis replay | Both infinite action kinds were accepted from older captures, and an infinite watermark could be copied after a good one. `f2d0ad88` rejects invalid captured values/ratios before changing book state. The collector still records one bad ticker without losing its batch; valid split and repeated replay paths still pass. |
| Captured market / restored book | The actual publisher and generation restorer produced a complete writable format-68 book from both format-64 and format-68 synthetic captures. A cold receipt survived materialization. Read-only replay saw the capture's membership despite a conflicting local row; closing the connection exposed the original local row. No primary was copied. |
| Dividend units / replayed actions | A pre-open quote and a split from another source each paid 40 instead of 20 in the league. `8e8ac3d5` shares effective, same-source quote splits with the audit's account reader. A late same-source quote still converts, the conflicting checkpoint quote is ignored, and retry does not pay twice. The account check exercises its fold helper, not authorization to advance account books via the replay CLI. |
| Filing groups / provider client | Two synthetic events with the same text retained their separate accession mappings and shared one verified terminal receipt across restart, with one loopback stub generation. No external model was called. |

Same-night compatibility on the combined x86 code, using the generation named
below and the replay lane's private `final-nightly/decisions.json` as `REFERENCE`:

```sh
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 PYTHONPATH="$PWD" nice -n 10 \
  python docs/history/repro_replay_asof.py "$SNAPSHOT" "$FRESH_OUTPUT"
cmp "$REFERENCE" "$FRESH_OUTPUT/decisions.json"
sha256sum "$FRESH_OUTPUT/decisions.json"
```

`cmp` exited 0: **888,724 identical bytes**, digest
`4fd373136fe4287d74176b5163723f8d50d816dbe22f845eafa122993b13e2fc`.
There are zero differing fields or sessions to explain. This covers all eight
recorded tables at each of six December 21-29 sessions on the bounded fixture
with funded empty starting books. It is not a live-book reconstruction, proof
of missed January inputs, or a native ARM result.

## Frozen-rule decisions

**XS, prospective review only.** The private `xs-order-cutoff.patch` changes
the status-count query in `_execution_audit` from `signal_date >= ?` to
`signal_date BETWEEN ? AND ?`, binding `as_of` as the last argument. The
synthetic later rejection count changes from one to zero. Open generation
`market-20261229T224849403379Z` read-only, join the monitored books' equity
dates from `OBSERVATION_START` and compare both queries at each shared date.
At the Dec 29 watermark both match the manifest's published execution object.
At 41 of 62 retained shared closes the count vector differs; at 21 the
`execution_clean` predicate differs **using the statuses in this generation**.
These are not counts of changed historical publications: old orders can acquire
new statuses after the cutoff. Recommend versioning a future decision-time
status boundary using immutable attempts or per-night captures. Do not rewrite
the XS report or certify the minimal patch as a full historical reconstruction.

**P15, prospective review only.** The private `p15-reject-clock.patch` applies
the existing XNYS check to both hard-invalid rejected dates and basis holds in
`observed_sessions`. It does not generate dates or filter the captured price
branch of the union. The synthetic holiday goes from one observed session to
zero. In the same read-only generation both readers return the same 8,537
dates. There is no non-session SPY daily reject at all, so even a receipt
cutoff cannot change a stored horizon through this generation. Recommend a
separately approved future clock, not an amendment to the existing hard-invalid
union or a re-labeling of the frozen prefix.

## Re-pin packet

The [file inventory](integration-pins-2026-12-30.csv) is the plan against
deployed revision 38 at `e199e86b`. It lists every affected file, its family
memberships and its full old, integration and limited-trial file digests.
The trial digests are measured output, **not approved release pins**.

- **P15:** 20 existing file digests differ in the integration source.
  The project's import-closure walker also requires six additions:
  `engine/lib/jsonl.py`, `engine/lib/session_inputs.py`,
  `server/local_model_client.py`, `server/model_output.py`,
  `server/model_providers.py`, `sim/session_replay.py`. The re-pin itself
  changes three more existing P15 files: `farm/experiment_runner.py`,
  `engine/forward_review.py`, `engine/xs_forward_review.py`. No other public
  registration contains a changed predecessor file digest.
- **E1 v8:** `engine/lib/db.py` changes, plus E1's tool-edited self-file.
  No new reader; the offline session does not run the E1 producer.
- **Sector v12:** `engine/accounts/actions.py`, `engine/actions.py`,
  `engine/lib/db.py`, `sim/league.py`, `sim/portfolio.py` and the sector
  self-file. **XS v23:** the same five shared files, plus `engine/screen.py`,
  `farm/walkforward/monthly.py` and the XS self-file. For both curated decision
  manifests add `engine/lib/session_inputs.py` and `sim/session_replay.py`;
  replay explicitly requires the latter to be a member, not merely reachable.

Do not confuse Python import reachability with a forward decision manifest.
Compared with the predecessor, the P15 walker's transitive search from sector
also newly reaches `engine/lib/leverage.py`, `engine/market_date.py`,
`engine/screen.py`, `engine/xs_forward_review.py`, `farm/walkforward/controls.py`
and `farm/walkforward/monthly.py`; the XS search also newly reaches
`engine/market_date.py` and `engine/forward_review.py`. Both newly reach all
six P15 additions above. E1's import membership does not grow. Optional model
code is not executed by this replay, and the peer monitor validates its own
identity. Review this distinction when authorizing the forward manifests; the
current registration tool authorizes **no** forward membership change.

**Source-only trial, never pushed.** Seed the six P15 paths using the
[P15 preparation patch](integration-p15-closure-2026-12-30.patch) on a disposable
checkout. This is only the file-list input to the tool, not a valid registration
by itself. The actual rehearsal used the following sequence:

```sh
git apply docs/history/integration-p15-closure-2026-12-30.patch
git add server/p15-registration.json tests/test_p15_registration.py
git commit -m 'Stage the reviewed P15 dependency additions'
python -m tools.repin --deployed "$DEPLOYED" --check
python -m tools.repin --deployed "$DEPLOYED" --reason-file "$REASON"
python -m tools.repin --deployed "$DEPLOYED" --check
python -m tools.registration_identity --base "$DEPLOYED"
```

Here `DEPLOYED=e199e86b`. `REASON` contained one sentence: “Integrate the
reviewed paper accounting corrections, dated replay inputs, offline filing
reader, provider routing and native store format without altering the
registered clock rules.” First check: exit 2, E1/sector/XS changed; apply:
contract source and fixtures `16f491e0`, registration revision 39 `3cd60447`;
second check and identity: exit 0. These local commit IDs are receipts, not
refs a replacement host needs to fetch. No files under `data/` changed, and no
`--rehearse`, runtime migration, deploy or live write was run.

**Complete plan refused.** With those source hashes current, the unmodified
replay on a synthetic restored checkpoint refused `replay reader not in
approved runtime closure` before changing either report, screen rows, equity,
orders or split watermarks. On the throwaway branch, stage the
[required forward additions](integration-forward-closure-2026-12-30.patch):

```sh
git apply docs/history/integration-forward-closure-2026-12-30.patch
git add engine/forward_review.py engine/xs_forward_review.py
git commit -m 'Stage the proposed forward reader memberships'
python -m tools.repin --deployed "$DEPLOYED" --check
```

Exit 2: `REFUSED engine/forward_review.py: frozen constants changed:
RUNTIME_CONTRACT_FILES`. The check stopped at sector, before XS; it wrote
nothing. **There is no complete one-re-pin command with the current tool.**
Do not omit the new readers, substitute a different deployed reference,
change the tool's frozen-constant guard, or migrate a report to get past this.

## Test accounting

The [per-node comparison](integration-test-outcomes-2026-12-30.csv) gives
the results for every node failing in either the unpinned or source-only
trial tree. The final affected run on `8e8ac3d5` exercised all **7,175** cases:
7,061 passed and 114 failed, the same IDs as each merge. After the source-only
re-pin, 112 of the 114 passed outright. For XS the source refusal had masked
`REVIEW-KILL` instead of `ACCUMULATING`; P15's `assert not True` was never a
pin failure.

With `TZ=UTC` and `TZ=Asia/Singapore`, each full trial ran both file shards:
`python -m pytest -q -W error -n 4 --test-shards=2 --test-shard=N`, `N=0,1`.
Separate temp roots, niceness 10, at most 12 workers combined. In **each**
zone: 3,892 + 3,283 = **7,175** distinct tests, **7,157 passed, 18 failed,
no errors or skips**. Same IDs in both zones. The two clock cases reached the
assertions above; the other 16 all refused `protected book: paper` because the
test store's synthetic ID occurred in the trial revision reason.

`a9fb4f13` isolated the test's public registration directory alongside its
already synthetic private one; its new positive case proves that an exact
reference in public prose still prevents retirement. Neither production
code nor the trial reason changed. On that correction, rechecking **every**
unpinned failure plus the complete retirement file in **both** zones gave
**148 passed, 2 failed out of 150**. All 36 retirement cases passed. The
union of the full runs and corrected rechecks matches all **7,176** final
collected IDs per zone, with only the two protected failures outstanding.
The entire suite was not run a second time after the test-only correction;
the two-zone release rehearsal was on the local re-pin, not the unpinned branch.
Outside `testpaths`, `python -m pytest -q -W error -n 2 farm/research/tests`
passed all **97** cases in each timezone.

## New-host landing order

1. **Before retirement**, transfer the reference decisions, immutable generation,
   manifest, all referenced parts/cohort artifacts, verified private export,
   and both private clock patches to independent private storage. The cold
   lane's companion restore commit was **not** on its remote: preserve its
   verified `compact-restore.bundle` or resolve publication with the hook owner.
   The public integration branch cannot substitute for these artifacts.
2. On the replacement host keep producers and deployment inactive. Fetch
   `origin/main` and `origin/lane/integration`; stage a fresh branch from
   integration and identify the actual deployed predecessor. Review both
   parents of all five merges against the table. If the base, source digests
   or registrations differ, regenerate the packet rather than reusing hashes.
   Install the locked environment there (`uv sync --frozen --extra dev`).
3. Verify and restore the private backup into a new destination following the
   cold handoff. Do not overwrite an occupied store. Repeat the byte comparison
   above on the actual target architecture. For missed sessions follow the
   replay handoff: without authentic decision-time inputs, stop the forward
   records at the last verified close. Do not activate the offline replay DB.
4. **Hold for review.** Resolve the two frozen-rule decisions prospectively
   and authorize a supported additive forward-manifest transition against the
   exact predecessor. Independently, `python -m tools.public_hygiene --range
   origin/main..HEAD` reports one historical `credential_assignment` in
   `e313f0eb`: the output limit `base.MAX_OUTPUT_TOKENS`, not a credential.
   The worktree scan passes. Resolve the history finding with the gate owner;
   do not rewrite the five branches or bypass a hook.
5. **Only after those blockers are resolved**, prepare both approved lists
   together on the reviewed staging branch, run `tools.repin --check` and
   `tools.repin --reason-file "$REASON"` against the true `--deployed` ref
   **once**, then `tools.registration_identity`, both full timezone suites,
   parity, and the authorized disposable predecessor rehearsal. Require green
   release checks before the new-host orchestrator uses the [landing
   procedure](../change/deploy.md). The dependency declaration also requires
   human release review. Do not land the limited local trial.

Not verified here: native ARM execution, genuine missing-night inputs, a
whole-store replacement-host restore, real model/filing services, a completed
forward membership transition, remote CI or deployment. No forward record was
migrated and nothing was pushed to `main`.
