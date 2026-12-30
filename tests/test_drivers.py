"""engine/run_*.sh drivers on the shared engine/lib/driver.sh preamble.

Each driver is copied into a throwaway fake repo (so REPO_ROOT resolves there)
with a stub `.venv/bin/python` that logs its argv, and run for real. Checks
the contract the cron logs depend on: lock-file name and refusal, log path,
header/footer markers, the stage breadcrumb, exit-code propagation, and the
warn-and-continue vs fatal semantics of each stage.
"""

from __future__ import annotations

import fcntl
import json
import os
import selectors
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from server import driver_log
from tools import driver_watchdog

REPO_ROOT = Path(__file__).resolve().parents[1]
DRIVERS = sorted(p.name for p in (REPO_ROOT / "engine").glob("run_*.sh"))

FAKE_PY = r"""#!/usr/bin/env bash
echo "$*" >> "${FAKE_ARGV_LOG:?}"
if [ -n "${FAKE_FAIL_MATCH:-}" ] && [[ "$*" == *"${FAKE_FAIL_MATCH}"* ]]; then
  echo "[fakepy] simulated failure" >&2; exit 3
fi
case "$*" in
  *"engine.market_date"*) printf '2026-09-04\n'; exit 0 ;;
  *"farm.sweep.sweep --grid recurring"*)
    if [ "${FAKE_SWEEP_GRIDS+set}" = set ]; then
      printf '%s' "${FAKE_SWEEP_GRIDS}"
    else
      printf 'grid_a\tcharter-a-v1\ngrid_b\tcharter-b-v1\n'
    fi
    ;;
esac
echo "[fakepy] argv: $*"
exit 0
"""

# driver -> (lock file, log prefix, stage file or None)
SPEC = {
    "run_daily.sh": (".nightly.lock", "run", ".last_stage"),
    "run_weekend_sweeps.sh": (".sweeps.lock", "sweeps", ".last_stage_sweeps"),
    "run_weekly_walkforward.sh": (".walkforward.lock", "walkforward", ".last_stage_walkforward"),
    "run_weekly_verify.sh": (".verify.lock", "verify-full", None),
    "run_weekly_liquid.sh": (".liquid.lock", "liquid", None),
}


@pytest.fixture
def fake_repo(tmp_path):
    fake = tmp_path / "repo"
    (fake / "engine" / "lib").mkdir(parents=True)
    (fake / ".venv" / "bin").mkdir(parents=True)
    for d in DRIVERS:
        shutil.copy(REPO_ROOT / "engine" / d, fake / "engine" / d)
    shutil.copy(REPO_ROOT / "engine" / "lib" / "driver.sh", fake / "engine" / "lib" / "driver.sh")
    shutil.copy(REPO_ROOT / "engine/queue_status.sh", fake / "engine")
    py = fake / ".venv" / "bin" / "python"
    py.write_text(FAKE_PY)
    py.chmod(0o755)
    subprocess.run(["git", "init", "-q", str(fake)], check=True)
    return fake


def run_driver(
    fake: Path,
    name: str,
    fail_match: str = "",
    sweep_grids: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str, list[str]]:
    argv_log = fake / "argv.log"
    argv_log.write_text("")
    env = dict(os.environ, FAKE_ARGV_LOG=str(argv_log), FAKE_FAIL_MATCH=fail_match,
               TRADING_ENGINE_DAILY_CLOCK="2026-10-16 23:00 UTC",
               TRADING_ENGINE_WALKFORWARD_CLOCK="2026-10-18 06:00 UTC")  # its Sunday slot
    env.pop("TRADING_ENGINE_WALKFORWARD_OVERRIDE", None)
    env.update(extra_env or {})
    if sweep_grids is not None:
        env["FAKE_SWEEP_GRIDS"] = sweep_grids
    env.pop("PYTHONUNBUFFERED", None)
    cp = subprocess.run(
        ["bash", str(fake / "engine" / name)],
        cwd=str(fake),
        env=env,
        capture_output=True,
        text=True,
    )
    return cp.returncode, cp.stdout + cp.stderr, argv_log.read_text().splitlines()


def test_all_drivers_and_preamble_parse():
    for f in [*(REPO_ROOT / "engine" / d for d in DRIVERS), REPO_ROOT / "engine/lib/driver.sh"]:
        subprocess.run(["bash", "-n", str(f)], check=True)


def test_every_driver_sources_the_shared_preamble():
    assert set(DRIVERS) == set(SPEC)
    for d in DRIVERS:
        text = (REPO_ROOT / "engine" / d).read_text()
        assert 'source "$(dirname "${BASH_SOURCE[0]}")/lib/driver.sh"' in text, d
        assert "driver_main body" in text, d
        assert "flock -n 9" not in text, f"{d} still carries its own lock preamble"


@pytest.mark.parametrize("name", DRIVERS)
def test_happy_path_markers_log_lock_exit(fake_repo, name):
    lock, prefix, stage_file = SPEC[name]
    rc, out, argv = run_driver(fake_repo, name)
    assert rc == 0, out
    stem = name[:-3]
    assert out.splitlines()[0].startswith(f"=== {stem} ")
    assert out.splitlines()[-1].startswith("=== done ")
    assert (fake_repo / lock).exists()
    logs = list((fake_repo / "logs").glob(f"{prefix}-*.log"))
    assert len(logs) == 1 and logs[0].read_text() == out
    assert argv, "the stub python was never invoked"
    if stage_file:
        assert (fake_repo / "logs" / stage_file).exists()
    else:
        assert not list((fake_repo / "logs").glob(".last_stage*"))
    timings = [json.loads(line) for line in (
        fake_repo / "logs" / "stage-timings.jsonl"
    ).read_text().splitlines()]
    assert timings
    assert all(item["driver"] == stem for item in timings)
    assert all(item["seconds"] >= 0 and item["exit"] == 0 for item in timings)
    assert all(item["started"].endswith("Z") and item["ended"].endswith("Z")
               for item in timings)


@pytest.mark.parametrize("name", DRIVERS)
def test_lock_held_refuses_with_exit_1(fake_repo, name):
    lock, prefix, _ = SPEC[name]
    fd = os.open(str(fake_repo / lock), os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        rc, out, argv = run_driver(fake_repo, name)
    finally:
        os.close(fd)
    assert rc == 1
    assert out.startswith("ERROR: another ") and "(lock held)" in out
    assert argv == []
    assert not list((fake_repo / "logs").glob("*.log")) if (fake_repo / "logs").exists() else True


def test_daily_fatal_stage_propagates_exit_and_breadcrumb(fake_repo):
    rc, out, argv = run_driver(
        fake_repo, "run_daily.sh", fail_match="server.p15_incremental_collect"
    )
    assert rc == 3
    assert "TODO: run_daily failed" in out and "(stage=collect exit 3)" in out
    assert (fake_repo / "logs" / ".last_stage").read_text().strip() == "collect"
    assert argv == [
        "-m engine.universe", "-m engine.account_watch",
        "-m server.p15_incremental_collect",
    ], "no stage may run after a fatal one"
    log = next((fake_repo / "logs").glob("run-*.log")).read_text()
    assert log.rstrip().endswith(out.rstrip().splitlines()[-1])  # breadcrumb reaches the log
    timings = [json.loads(line) for line in (
        fake_repo / "logs" / "stage-timings.jsonl"
    ).read_text().splitlines()]
    assert timings[-1]["stage"] == "collect"
    assert timings[-1]["exit"] == 3
    assert "STAGE driver=run_daily" in out


def test_daily_warn_stages_continue(fake_repo):
    rc, out, argv = run_driver(fake_repo, "run_daily.sh", fail_match="engine.universe")
    assert rc == 0
    assert "WARN: universe refresh failed" in out
    assert "-m server.p15_incremental_collect" in argv
    status = driver_log.driver_status(next((fake_repo / "logs").glob("run-*.log")))
    assert status["status"] == "ok"  # process completion, separate from work status
    assert _nightly_stage_exits(fake_repo)["universe"] == 3


def _nightly_stage_exits(root):
    rows = [json.loads(line) for line in (root / "logs/stage-timings.jsonl").read_text().splitlines()]
    return {row["stage"]: row["exit"] for row in rows}


def test_daily_account_freshness_failure_never_aborts_collect(fake_repo):
    rc, out, argv = run_driver(
        fake_repo, "run_daily.sh", fail_match="engine.account_watch"
    )
    assert rc == 0
    assert "WARN: account freshness failed" in out
    assert "-m server.p15_incremental_collect" in argv
    assert "-m sim.league --date 2026-09-04 --init --skip-if-done" in argv
    assert _nightly_stage_exits(fake_repo)["collect"] == 3


def test_forward_review_failure_never_fails_or_stops_nightly(fake_repo):
    rc, out, argv = run_driver(fake_repo, "run_daily.sh", fail_match="engine.forward_review")
    assert rc == 0
    assert "WARN: forward paper review failed" in out
    assert "-m farm.experiment_runner --id e1-spy-monday" in argv
    assert "-m engine.sync" in argv


def test_xs_forward_review_failure_never_fails_or_stops_nightly(fake_repo):
    rc, out, argv = run_driver(fake_repo, "run_daily.sh", fail_match="engine.xs_forward_review")
    assert rc == 0
    assert "WARN: XS forward paper review failed" in out
    assert "-m farm.experiment_runner --id e1-spy-monday" in argv
    assert "-m engine.sync" in argv


def test_daily_farm_section_never_fails_the_nightly(fake_repo):
    rc, out, argv = run_driver(fake_repo, "run_daily.sh", fail_match="queue_runner --run")
    assert rc == 0
    assert "WARN: farm section had failures (enqueue-nightly=0 run=3)" in out
    assert "WARN: farm-enrichment section had failures (enqueue-nightly=0 run=3)" in out
    exits = _nightly_stage_exits(fake_repo)
    assert exits["verify-and-farm"] == exits["farm-enrichment"] == 3
    assert "-m engine.queue_runner --enqueue-nightly --kinds intraday,signals,earnings" in argv
    assert (
        "-m engine.queue_runner --run --skip-parallel-safe --kinds intraday,signals,earnings --report-partial"
        in argv
    )
    assert (
        "-m engine.queue_runner --enqueue-nightly --kinds fundamentals,tradingview_history"
        in argv
    )
    assert "-m engine.queue_runner --run --skip-parallel-safe --report-partial" in argv


def test_daily_farm_drain_leaves_research_kinds_to_their_drivers(fake_repo):
    """A weekend leftover must not run in the weekday nightly's drain (2026-10-19:
    walk-forward children overlapped P15 scoring and blocked the pre-open), and
    heavy enrichment jobs (fundamentals, tradingview_history) must not block
    nightly snapshot publication."""
    _, _, argv = run_driver(fake_repo, "run_daily.sh")
    drains = [a for a in argv if a.startswith("-m engine.queue_runner --run")]
    assert drains == [
        "-m engine.queue_runner --run --skip-parallel-safe --kinds intraday,signals,earnings --report-partial",
        "-m engine.queue_runner --run --skip-parallel-safe --report-partial",
    ]
    snapshot_idx = next(i for i, a in enumerate(argv) if a.startswith("-m tools.publish_snapshot"))
    fast_drain_idx = argv.index(drains[0])
    enrichment_enqueue_idx = argv.index(
        "-m engine.queue_runner --enqueue-nightly --kinds fundamentals,tradingview_history"
    )
    enrichment_drain_idx = argv.index(drains[1])
    assert fast_drain_idx < snapshot_idx < enrichment_enqueue_idx < enrichment_drain_idx


def test_daily_drain_does_not_report_incomplete_work_as_done(fake_repo):
    py = fake_repo / ".venv/bin/python"
    py.write_text(FAKE_PY.replace('echo "[fakepy] argv: $*"', '''
if [[ "$*" == *"queue_runner --run"* ]]; then
  echo "[queue] drain outcome: 0 done, 0 timed out, 0 failed, 1 left pending of 1 selected"
  if [[ "$*" == *--report-partial* ]]; then echo "PARTIAL: queue drain left selected work undone"; fi
fi'''))
    rc, out, _ = run_driver(fake_repo, "run_daily.sh")
    assert rc == 0
    assert "farm section OK" not in out and "farm-enrichment OK" not in out
    assert "WORK PARTIAL: queue drain left selected work undone" in out
    assert driver_log.driver_status(next((fake_repo / "logs").glob("run-*.log")))["status"] == "ok"
    exits = _nightly_stage_exits(fake_repo)
    assert exits["verify-and-farm"] == exits["farm-enrichment"] == 75


@pytest.mark.parametrize(
    ("clock", "expected_budget_s"),
    [
        ("2026-10-16 23:00 UTC", "10500"),
        ("2026-10-17 00:30 UTC", "5100"),
    ],
)
def test_daily_farm_enrichment_republishes_snapshot_when_work_ran_before_cutoff(
    fake_repo, clock, expected_budget_s
):
    budget_log = fake_repo / "budget.log"
    py = fake_repo / ".venv" / "bin" / "python"
    py.write_text(
        FAKE_PY.replace(
            'echo "[fakepy] argv: $*"',
            'case "$*" in\n'
            '  *"queue_runner --enqueue-nightly --kinds fundamentals,tradingview_history"*)\n'
            '    echo "[queue] enqueued job 42: fundamentals priority=120 mem_mb=2000 params={}" ;;\n'
            '  *"queue_runner --run --skip-parallel-safe --report-partial")\n'
            '    echo "${TRADING_ENGINE_DRAIN_BUDGET_S:-}" > "${FAKE_BUDGET_LOG:?}"\n'
            '    echo "[queue] --- running job 42: fundamentals connection-narrowed ---"\n'
            '    echo "[queue] drain outcome: 1 done, 0 timed out, 0 failed, 0 left pending of 1 selected" ;;\n'
            '  *) echo "[fakepy] argv: $*" ;;\n'
            'esac',
        )
    )
    rc, out, argv = run_driver(
        fake_repo,
        "run_daily.sh",
        extra_env={
            "TRADING_ENGINE_DAILY_CLOCK": clock,
            "FAKE_BUDGET_LOG": str(budget_log),
        },
    )
    assert rc == 0, out
    assert budget_log.read_text().strip() == expected_budget_s
    assert f"(budget {expected_budget_s}s)" in out
    snapshots = [a for a in argv if a.startswith("-m tools.publish_snapshot")]
    assert snapshots == [
        "-m tools.publish_snapshot --held-lock .nightly.lock --release-lock-fd 9",
        "-m tools.publish_snapshot",
    ]
    assert argv[-1] == "-m tools.publish_snapshot"
    timings = [
        json.loads(line)
        for line in (fake_repo / "logs" / "stage-timings.jsonl").read_text().splitlines()
    ]
    assert timings[-1]["stage"] == "snapshot-enrichment"


def test_daily_farm_enrichment_skips_republish_when_noop(fake_repo):
    py = fake_repo / ".venv" / "bin" / "python"
    py.write_text(
        FAKE_PY.replace(
            'echo "[fakepy] argv: $*"',
            'case "$*" in\n'
            '  *"queue_runner --enqueue-nightly --kinds fundamentals,tradingview_history"*)\n'
            '    echo "[queue] nightly plan (ISO weekday 1): (none)" ;;\n'
            '  *"queue_runner --run --skip-parallel-safe --report-partial")\n'
            '    echo "[queue] no pending jobs outside the parallel-safe research kinds; nothing to do" ;;\n'
            '  *) echo "[fakepy] argv: $*" ;;\n'
            'esac',
        )
    )
    rc, out, argv = run_driver(fake_repo, "run_daily.sh")
    assert rc == 0, out
    snapshots = [a for a in argv if a.startswith("-m tools.publish_snapshot")]
    assert snapshots == [
        "-m tools.publish_snapshot --held-lock .nightly.lock --release-lock-fd 9",
    ]


def test_killed_snapshot_child_does_not_block_enrichment_writer(fake_repo):
    py = fake_repo / ".venv/bin/python"
    py.write_text(FAKE_PY.replace('echo "$*" >>', '''case "$*" in
  *"tools.publish_snapshot --held-lock"*) kill -KILL "$$" ;;
  *"queue_runner --enqueue-nightly --kinds fundamentals,tradingview_history"*)
    flock -n .nightly.lock echo "enrichment writer acquired producer lock" || exit 17 ;;
esac
echo "$*" >>'''))
    rc, out, _ = run_driver(fake_repo, "run_daily.sh")
    assert rc == 0, out
    assert "WARN: read-only snapshot publication failed" in out
    assert "enrichment writer acquired producer lock" in out


@pytest.mark.parametrize(
    "clock",
    [
        "2026-10-17 01:55 UTC",
        "2026-10-17 02:15 UTC",
        "2026-10-17 04:29 UTC",
    ],
)
def test_daily_farm_enrichment_skips_past_0155_utc_cutoff(fake_repo, clock):
    rc, out, argv = run_driver(
        fake_repo,
        "run_daily.sh",
        extra_env={"TRADING_ENGINE_DAILY_CLOCK": clock},
    )
    assert rc == 0, out
    assert "INFO: farm-enrichment skipped — past 01:55 UTC cutoff" in out
    timing = json.loads((fake_repo / "logs/stage-timings.jsonl").read_text().splitlines()[-1])
    assert timing["stage"] == "farm-enrichment" and timing["work_status"] == "noop"
    assert (
        "-m engine.queue_runner --enqueue-nightly --kinds fundamentals,tradingview_history"
        not in argv
    )
    assert "-m engine.queue_runner --run --skip-parallel-safe --report-partial" not in argv
    snapshots = [a for a in argv if a.startswith("-m tools.publish_snapshot")]
    assert snapshots == [
        "-m tools.publish_snapshot --held-lock .nightly.lock --release-lock-fd 9",
    ]


def test_daily_farm_enrichment_timeout_never_fails_nightly_or_republishes(fake_repo):
    py = fake_repo / ".venv" / "bin" / "python"
    py.write_text(
        FAKE_PY.replace(
            'echo "[fakepy] argv: $*"',
            'case "$*" in\n'
            '  *"queue_runner --run --skip-parallel-safe --report-partial")\n'
            '    echo "[queue] --- running job 42: fundamentals connection-narrowed ---"\n'
            '    sleep 5 ;;\n'
            '  *) echo "[fakepy] argv: $*" ;;\n'
            'esac',
        )
    )
    rc, out, argv = run_driver(
        fake_repo,
        "run_daily.sh",
        extra_env={
            "TRADING_ENGINE_DAILY_CLOCK": "2026-10-16 23:00 UTC",
            "TRADING_ENGINE_ENRICHMENT_MAX_S": "1",
        },
    )
    assert rc == 0, out
    assert "WARN: farm-enrichment drain hit 01:55 UTC cutoff (timeout 1s)" in out
    assert "INFO: post-enrichment snapshot skipped — past 01:55 UTC cutoff" in out
    snapshots = [a for a in argv if a.startswith("-m tools.publish_snapshot")]
    assert snapshots == [
        "-m tools.publish_snapshot --held-lock .nightly.lock --release-lock-fd 9",
    ]


def test_walkforward_drains_only_its_grid_and_reports_partial(fake_repo):
    rc, _, argv = run_driver(fake_repo, "run_weekly_walkforward.sh")
    assert rc == 0
    assert ("-m engine.queue_runner --run --jobs 8 --kinds walkforward "
            "--report-partial") in argv
    script = (fake_repo / "engine" / "run_weekly_walkforward.sh").read_text()
    assert 'TRADING_ENGINE_DRAIN_BUDGET_S="${TRADING_ENGINE_DRAIN_BUDGET_S:-28800}"' in script


@pytest.mark.parametrize("clock", [
    "2026-10-19 02:53 UTC", "2026-10-19 07:31 UTC", "2026-10-19 11:41 UTC",  # Monday reruns
    "2026-10-19 13:04 UTC", "2026-10-23 22:30 UTC",
])
def test_walkforward_refuses_a_weekday_start_inside_the_producer_window(fake_repo, clock):
    rc, out, argv = run_driver(fake_repo, "run_weekly_walkforward.sh",
                               extra_env={"TRADING_ENGINE_WALKFORWARD_CLOCK": clock})
    assert rc == 1 and "refuses a weekday start inside 22:30-13:05 UTC" in out
    assert argv == [] and not list((fake_repo / "logs").glob("walkforward-*.log"))


@pytest.mark.parametrize("clock", [
    "2026-10-19 13:05 UTC", "2026-10-19 22:29 UTC", "2026-10-24 23:00 UTC",
    "2026-10-25 06:00 UTC",
])
def test_walkforward_starts_outside_the_weekday_window(fake_repo, clock):
    rc, out, argv = run_driver(fake_repo, "run_weekly_walkforward.sh",
                               extra_env={"TRADING_ENGINE_WALKFORWARD_CLOCK": clock})
    assert rc == 0 and argv[0] == "-m farm.walkforward.grid --enqueue"
    assert "override" not in out


def test_walkforward_override_runs_and_logs_its_reason(fake_repo):
    rc, out, argv = run_driver(fake_repo, "run_weekly_walkforward.sh", extra_env={
        "TRADING_ENGINE_WALKFORWARD_CLOCK": "2026-10-19 07:31 UTC",
        "TRADING_ENGINE_WALKFORWARD_OVERRIDE": "orchestrator-supervised resume",
    })
    assert rc == 0 and argv[0] == "-m farm.walkforward.grid --enqueue"
    note = ("WARN: weekday-window override at Mon 07:31 UTC: "
            "orchestrator-supervised resume")
    assert note in out
    log = next((fake_repo / "logs").glob("walkforward-*.log")).read_text()
    assert note in log


def test_daily_stage_order(fake_repo):
    _, _, argv = run_driver(fake_repo, "run_daily.sh")
    mods = [a.split()[1] for a in argv]
    assert mods == [
        "engine.universe",
        "engine.account_watch",
        "server.p15_incremental_collect",
        "engine.actions",
        "engine.collect",
        "engine.actions",
        "engine.market_date",
        "engine.screen",
        "sim.league",
        "engine.forward_review",
        "engine.xs_forward_review",
        "farm.experiment_runner",
        "engine.sync",
        "engine.verify_prices",
        "engine.queue_runner",
        "engine.queue_runner",
        "tools.publish_snapshot",
        "engine.queue_runner",
        "engine.queue_runner",
    ]
    assert "-m engine.screen --date 2026-09-04 --skip-if-done" in argv
    assert "-m sim.league --date 2026-09-04 --init --skip-if-done" in argv
    assert "--release-lock-fd 7" in argv[-6]


def test_daily_farm_waits_only_for_verify_reader_release():
    script = (REPO_ROOT / "engine/run_daily.sh").read_text()
    assert "engine.verify_prices --sample 40 --sessions 5 --release-lock-fd 7 &" in script
    launch = script.index("--release-lock-fd 7 &")
    acquire = script.index("flock -x 7", launch)
    assert launch < acquire < script.index("checked_drain", acquire) < script.index('wait "${verify_pid}"')


def test_daily_market_date_failure_is_fatal_before_screen(fake_repo):
    rc, out, argv = run_driver(fake_repo, "run_daily.sh", fail_match="engine.market_date")
    assert rc == 3
    assert "(stage=market-date exit 3)" in out
    assert argv == [
        "-m engine.universe", "-m engine.account_watch",
        "-m server.p15_incremental_collect",
        "-m engine.actions --mode incremental",
        "-m engine.collect --recheck-refused",
        "-m engine.actions --mode reconcile",
        "-m engine.market_date",
    ]


def test_sweeps_enqueues_each_grid_then_drains(fake_repo):
    rc, out, argv = run_driver(fake_repo, "run_weekend_sweeps.sh")
    assert rc == 0
    assert "open sweeps: grid_a\tcharter-a-v1 grid_b\tcharter-b-v1" in out
    assert (
        '-m engine.queue_runner --enqueue sweep --priority 900 --mem-mb 4500 --params '
        '{"grid": "grid_a", "charter_version": "charter-a-v1"} --once'
        in argv
    )
    assert (
        '-m engine.queue_runner --enqueue sweep --priority 900 --mem-mb 4500 --params '
        '{"grid": "grid_b", "charter_version": "charter-b-v1"} --once'
        in argv
    )
    assert (
        '-m engine.queue_runner --run --jobs 8 --report-partial --run-kind sweep '
        '--run-params {"grid": "grid_a", "charter_version": "charter-a-v1"} '
        '--run-params {"grid": "grid_b", "charter_version": "charter-b-v1"}'
        in argv
    )
    # The sweep data commit is titled by its driver, like the walk-forward's.
    assert argv[-1] == "-m engine.sync --driver run_weekend_sweeps"


def test_sweeps_empty_allowlist_is_clean_noop(fake_repo):
    rc, out, argv = run_driver(fake_repo, "run_weekend_sweeps.sh", sweep_grids="")
    assert rc == 0
    assert "INFO: no open recurring sweep grids — nothing to enqueue" in out
    assert argv == ["-m farm.sweep.sweep --grid recurring"]


def test_sweeps_grid_enumeration_failure_is_fatal(fake_repo):
    rc, out, argv = run_driver(
        fake_repo,
        "run_weekend_sweeps.sh",
        fail_match="farm.sweep.sweep --grid recurring",
    )
    assert rc == 3
    assert "(stage=list-open-grids exit 3)" in out
    assert argv == ["-m farm.sweep.sweep --grid recurring"]


def test_sweeps_ignores_bracketed_grid_diagnostics(fake_repo):
    rc, out, argv = run_driver(
        fake_repo,
        "run_weekend_sweeps.sh",
        sweep_grids="[sweep] diagnostic\ngrid_a\tcharter-a-v1\n",
    )
    assert rc == 0, out
    assert "open sweeps: grid_a\tcharter-a-v1" in out
    assert not any('"grid": "[sweep]"' in arg for arg in argv)


def test_sweeps_drain_failure_breadcrumb(fake_repo):
    rc, out, _ = run_driver(fake_repo, "run_weekend_sweeps.sh", fail_match="queue_runner --run")
    assert rc == 3 and "(stage=drain exit 3)" in out


def test_walkforward_enqueue_failure_breadcrumb(fake_repo):
    rc, out, argv = run_driver(
        fake_repo, "run_weekly_walkforward.sh", fail_match="farm.walkforward.grid"
    )
    assert rc == 3 and "TODO: run_weekly_walkforward failed" in out
    assert "(stage=enqueue exit 3)" in out
    assert argv == ["-m farm.walkforward.grid --enqueue"]


def test_verify_is_fail_soft(fake_repo):
    rc, out, _ = run_driver(fake_repo, "run_weekly_verify.sh", fail_match="verify_prices")
    assert rc == 0 and "WARN: verification exited non-zero" in out


def test_liquid_is_fatal_with_stage_timing(fake_repo):
    rc, out, _ = run_driver(fake_repo, "run_weekly_liquid.sh", fail_match="engine.collect")
    assert rc == 3
    assert "TODO: run_weekly_liquid failed" in out and "(exit 3)" in out
    assert "stage=refresh-liquid" in out


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


def test_daily_takes_only_data_commits_from_upstream(fake_repo, tmp_path):
    (fake_repo / ".gitignore").write_text("logs/\nargv.log\n.*.lock\n.venv/\n")
    _git(fake_repo, "checkout", "-q", "-b", "main")
    _git(fake_repo, "add", "-A")
    _git(fake_repo, "commit", "-q", "-m", "engine")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(fake_repo, "remote", "add", "origin", str(origin))
    _git(fake_repo, "push", "-q", "-u", "origin", "main")
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", "-b", "main", str(origin), str(other))
    (other / "data").mkdir()
    (other / "data" / "result.json").write_text("{}\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "nightly data")
    _git(other, "push", "-q", "origin", "main")

    code, out, _ = run_driver(fake_repo, "run_daily.sh")
    assert code == 0, out
    assert _git(fake_repo, "rev-parse", "HEAD") == _git(other, "rev-parse", "HEAD")

    (other / "engine" / "new.py").write_text("x = 1\n")
    (other / "data" / "result.json").write_text("{\"n\": 2}\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "code")
    _git(other, "push", "-q", "origin", "main")
    before = _git(fake_repo, "rev-parse", "HEAD")
    code, out, _ = run_driver(fake_repo, "run_daily.sh")
    assert code == 0, out
    assert _git(fake_repo, "rev-parse", "HEAD") == before
    assert not (fake_repo / "engine" / "new.py").exists()
    assert "carries code changes; running on the current code" in out


def test_daily_refuses_unfinished_checkout_after_killed_rebase(fake_repo):
    (fake_repo / ".gitignore").write_text("logs/\nargv.log\n.*.lock\n.venv/\n")
    _git(fake_repo, "checkout", "-q", "-b", "local")
    _git(fake_repo, "add", "-A")
    _git(fake_repo, "commit", "-q", "-m", "base")
    _git(fake_repo, "checkout", "-q", "-b", "upstream")
    data = fake_repo / "data"
    data.mkdir()
    (data / "remote.txt").write_text("upstream output\n")
    _git(fake_repo, "add", "data")
    _git(fake_repo, "commit", "-q", "-m", "upstream data")
    _git(fake_repo, "checkout", "-q", "local")
    data.mkdir()
    (data / "first.txt").write_text("first local output\n")
    _git(fake_repo, "add", "data")
    _git(fake_repo, "commit", "-q", "-m", "first local data")
    (data / "local.txt").write_text("unpublished output\n")
    _git(fake_repo, "add", "data")
    _git(fake_repo, "commit", "-q", "-m", "local data")
    before = _git(fake_repo, "rev-parse", "HEAD")
    _git(fake_repo, "branch", "--set-upstream-to=upstream")

    # Kill this isolated nightly's process group between replayed data commits.
    # Only add a fault to the real rebase; don't synthesize Git control files.
    shim = fake_repo / ".venv/bin/git"
    shim.write_text(
        '#!/bin/bash\nif [[ $1 == rebase && $2 == --quiet ]]; then\n'
        '  shift\n  exec "$REAL_GIT" rebase --exec "kill -KILL 0" "$@"\nfi\n'
        'exec "$REAL_GIT" "$@"\n'
    )
    shim.chmod(0o755)
    env = dict(os.environ, REAL_GIT=shutil.which("git"), FAKE_ARGV_LOG=str(fake_repo / "argv.log"),
               PATH=f"{shim.parent}:{os.environ['PATH']}", GIT_COMMITTER_NAME="test",
               GIT_COMMITTER_EMAIL="test@example.invalid")
    proc = subprocess.run(["bash", "engine/run_daily.sh"], cwd=fake_repo, env=env,
                          capture_output=True, text=True, start_new_session=True, timeout=15)
    assert proc.returncode == -signal.SIGKILL, proc.stdout + proc.stderr
    assert (fake_repo / ".git/rebase-merge").is_dir()
    assert not (data / "local.txt").exists()
    rc, out, argv = run_driver(fake_repo, "run_daily.sh")
    assert rc != 0 and not argv, out
    assert "rebase" in out
    _git(fake_repo, "rebase", "--abort")
    assert _git(fake_repo, "rev-parse", "HEAD") == before
    assert (data / "local.txt").read_text() == "unpublished output\n"


def test_appended_logs_vs_truncated_nightly(fake_repo):
    for _ in range(2):
        run_driver(fake_repo, "run_weekly_liquid.sh")
        run_driver(fake_repo, "run_daily.sh")
    liquid = next((fake_repo / "logs").glob("liquid-*.log")).read_text()
    daily = next((fake_repo / "logs").glob("run-*.log")).read_text()
    assert liquid.count("=== run_weekly_liquid ") == 2  # tee -a
    assert daily.count("=== run_daily ") == 1  # tee (truncate)


@pytest.mark.parametrize("observe_status", [False, True], ids=["locks", "digest"])
def test_snapshot_releases_producer_lock_after_capture_keeps_run_guard(
    fake_repo, monkeypatch, observe_status,
):
    """Parent shell and tee inherit fd 9: closing only the body fd cannot unlock it."""
    ready_read, ready_write = os.pipe()
    command_read, command_write = os.pipe()
    publisher = fake_repo / "publisher.py"
    publisher.write_text('''import fcntl, os, sys
from pathlib import Path
assert '--held-lock' in sys.argv
assert '--release-lock-fd' in sys.argv
release_fd = int(sys.argv[sys.argv.index('--release-lock-fd') + 1])
assert release_fd == 9
lock = Path('.nightly.lock').open('a')
if '--held-lock' not in sys.argv:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
ready = int(os.environ['READY_FD'])
command = int(os.environ['COMMAND_FD'])
os.write(ready, b'C')
assert os.read(command, 1) == b'C'
fcntl.flock(release_fd, fcntl.LOCK_UN)
lock.close()
os.write(ready, b'T')
assert os.read(command, 1) == b'T'
''')
    py = fake_repo / ".venv/bin/python"
    py.write_text(FAKE_PY.replace('echo "$*" >>', '''if [[ "$*" == *tools.publish_snapshot* ]]; then
  exec "${REAL_PY}" "${PUBLISHER}" "$@"
fi
echo "$*" >>'''))
    env = dict(os.environ, FAKE_ARGV_LOG=str(fake_repo / "argv.log"),
               REAL_PY=sys.executable, PUBLISHER=str(publisher),
               READY_FD=str(ready_write), COMMAND_FD=str(command_read))
    process = subprocess.Popen(
        ["bash", str(fake_repo / "engine/run_daily.sh")], cwd=fake_repo,
        env=env, pass_fds=(ready_write, command_read), stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True,
    )
    os.close(ready_write)
    os.close(command_read)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(ready_read, selectors.EVENT_READ)
            assert selector.select(15), "publisher did not enter capture"
            assert os.read(ready_read, 1) == b"C"
            with (fake_repo / ".nightly.lock").open("a") as taker:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(taker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.write(command_write, b"C")
                assert selector.select(15), "publisher did not finish capture"
                assert os.read(ready_read, 1) == b"T"
                fcntl.flock(taker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(taker, fcntl.LOCK_UN)
            rc, out, argv = run_driver(fake_repo, "run_daily.sh")
            assert rc == 1 and "lock held" in out and not argv
            manifest = {"cron": [{"name": "run_daily", "state": "enabled",
                                  "match": "{engine}/engine/run_daily.sh",
                                  "max_runtime": "6h"}]}
            driver = driver_watchdog.drivers(manifest, fake_repo)[0]
            assert driver["run_lock"] == fake_repo / ".nightly.running.lock"
            with driver["run_lock"].open("a") as guard:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                metadata = os.fstat(guard.fileno())
                guard_identity = (f"{os.major(metadata.st_dev):02x}:"
                                  f"{os.minor(metadata.st_dev):02x}:{metadata.st_ino}")
            # Model the kernel record here; PID-sandbox /proc omits inherited shell locks.
            monkeypatch.setattr(driver_log, "_lock_table_contains",
                                lambda identity: identity == guard_identity)
            if observe_status:
                status = driver_log.driver_status(
                    next((fake_repo / "logs").glob("run-*.log")),
                    lock_path=fake_repo / ".nightly.lock",
                )
                assert status["status"] == "running"
            os.write(command_write, b"T")
        output, _ = process.communicate(timeout=15)
        assert process.returncode == 0 and "=== done " in output
        status = driver_log.driver_status(next((fake_repo / "logs").glob("run-*.log")),
                                          lock_path=fake_repo / ".nightly.lock")
        assert status["status"] == "ok"
        with driver["run_lock"].open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(command_write)
        os.close(ready_read)
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=15)


@pytest.mark.parametrize("body_status", [0, 3])
def test_full_driver_log_cannot_hide_or_replace_failure(fake_repo, body_status):
    # /dev/full supplies real ENOSPC without exhausting the test filesystem.
    script = """
set -euo pipefail
DRIVER_NAME=run_daily DRIVER_LOCK=.test.lock DRIVER_LOG_PREFIX=test
source engine/lib/driver.sh
LOG=/dev/full
run_body() { return "$BODY_STATUS"; }
driver_main run_body
"""
    cron_log = fake_repo / "cron.log"
    with cron_log.open("w") as stream:
        result = subprocess.run(["bash", "-c", script], cwd=fake_repo,
                                env={**os.environ, "BODY_STATUS": str(body_status)},
                                stdout=stream, stderr=subprocess.STDOUT, timeout=10)
    assert result.returncode == (body_status or 1)
    assert "could not write" in cron_log.read_text()
    seen = driver_log.driver_status(cron_log)
    assert seen["status"] == "failed"
    assert seen["exit_code"] == result.returncode
