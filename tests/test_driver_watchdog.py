import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tools import driver_watchdog

PROC = Path("/proc")
STALLED = "exec 9>\"$(dirname \"$0\")/../.test.lock\"\nflock 9\nsleep 600\n"
ORPHANING = ("exec 9>\"$(dirname \"$0\")/../.test.lock\"\nflock 9\n"
             "( sleep 600 & )\nsleep 600\n")
BUSY = "exec 9>\"$(dirname \"$0\")/../.test.lock\"\nflock 9\nwhile :; do :; done\n"
LATER = timedelta(seconds=150)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    (tmp_path / "engine").mkdir()
    (tmp_path / "logs").mkdir()
    manifest = {"units": [], "cron": [{"name": "run_test", "state": "enabled",
                                       "match": "{engine}/engine/run_test.sh",
                                       "max_runtime": "100s"}]}
    monkeypatch.setattr(driver_watchdog.schedule_contract, "load_manifest", lambda: manifest)
    monkeypatch.setattr(driver_watchdog, "reset_failed_units", lambda manifest: [])
    return tmp_path


def _start(engine: Path, body: str) -> subprocess.Popen:
    script = engine / "engine/run_test.sh"
    preamble = 'exec 9>"$(dirname "$0")/../.test.lock"\nflock 9\n'
    script.write_text("#!/usr/bin/env bash\nDRIVER_LOCK=.test.lock\n" + body.removeprefix(preamble))
    # Own the flock before exec: a dead flock child's PID is omitted by /proc/locks
    # in a PID namespace, although its inherited open description still holds the lock.
    launcher = '''import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)
if fd != 9:
    os.dup2(fd, 9)
    os.close(fd)
os.set_inheritable(9, True)
fcntl.flock(9, fcntl.LOCK_EX)
os.execvp('bash', ['bash', sys.argv[2]])
'''
    process = subprocess.Popen([sys.executable, "-c", launcher,
                                str(engine / ".test.lock"), str(script)], start_new_session=True)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if driver_watchdog.lock_is_held(PROC, engine / ".test.lock"):
            return process
        time.sleep(0.05)
    _stop(process)
    raise AssertionError("driver never took its lock")


def _stop(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def test_a_stalled_driver_is_terminated_on_the_second_pass_and_waiters_survive(engine):
    process = _start(engine, STALLED)
    waiter = subprocess.Popen(["bash", "-c", f"exec 8>>{engine / '.test.lock'}; sleep 600"],
                              start_new_session=True)
    try:
        now = datetime.now(UTC) + LATER
        first = driver_watchdog.check(engine, now=now, sample_seconds=0.3)
        assert [(r["status"], r["action"]) for r in first] == [("degraded", "watching")]
        assert process.poll() is None
        second = driver_watchdog.check(engine, now=now + timedelta(minutes=10),
                                       sample_seconds=0.3)
        process.wait(timeout=40)
        assert waiter.poll() is None, "a process that only has the lock open is never signalled"
    finally:
        _stop(process)
        _stop(waiter)
    assert [(r["status"], r["action"]) for r in second] == [
        ("failed", "terminating"), ("failed", "terminated")]
    assert second[0]["reason"] == "stalled" and second[1]["survivors"] == []
    assert waiter.pid not in second[0]["pids"]
    assert "== py-spy" not in Path(second[0]["stacks"]).read_text()  # bash, not Python
    assert not driver_watchdog.lock_is_held(PROC, engine / ".test.lock")


def test_an_orphan_keeping_the_lock_is_terminated_with_its_run(engine):
    process = _start(engine, ORPHANING)
    try:
        now = datetime.now(UTC) + LATER
        driver_watchdog.check(engine, now=now, sample_seconds=0.2)
        receipts = driver_watchdog.check(engine, now=now + timedelta(minutes=10),
                                         sample_seconds=0.2)
        process.wait(timeout=40)
    finally:
        _stop(process)
    assert receipts[-1]["action"] == "terminated"
    assert receipts[-1]["lock_still_held"] is False and receipts[-1]["survivors"] == []
    assert not driver_watchdog.lock_holders(PROC, engine / ".test.lock")


def test_watchdog_observes_snapshot_tail_and_defers_catch_up(engine, monkeypatch):
    """An unlocked producer lock does not make a driver with its run guard idle."""
    script = engine / "engine/run_test.sh"
    script.write_text("DRIVER_LOCK=.test.lock\n")
    guard = engine / ".test.running.lock"
    guard.touch()
    (engine / ".test.lock").touch()
    proc = engine / "proc"
    pid = 123456789
    (proc / str(pid) / "fd").mkdir(parents=True)
    (proc / str(pid) / "fd/6").symlink_to(guard)
    (proc / str(pid) / "cmdline").write_bytes(f"bash\0{script}\0".encode())
    fields = ["S", "0", str(pid), str(pid)] + ["0"] * 18
    (proc / str(pid) / "stat").write_text(f"{pid} (bash) " + " ".join(fields))
    now = datetime.now(UTC)
    (proc / "stat").write_text(f"btime {int((now - LATER).timestamp())}\n")
    info = guard.stat()
    identity = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    (proc / "locks").write_text(f"1: FLOCK ADVISORY WRITE {pid} {identity} 0 EOF\n")
    receipts = driver_watchdog.check(engine, proc=proc, now=now, act=False,
                                     sample_seconds=0, sleep=lambda _seconds: None)
    assert receipts[0]["root"] == pid and receipts[0]["action"] == "dry-run"
    assert not driver_watchdog.lock_is_held(proc, engine / ".test.lock")
    checks = []
    monkeypatch.setattr(driver_watchdog, "advance_catch_up",
                        lambda _engine, _now, _state, busy, _record: checks.append(busy()))
    driver_watchdog.check(engine, proc=proc, now=now - LATER, act=True)
    assert checks == [True]


def test_an_unconfirmed_stall_expires(engine):
    process = _start(engine, STALLED)
    try:
        now = datetime.now(UTC) + LATER
        driver_watchdog.check(engine, now=now, sample_seconds=0.2)
        late = driver_watchdog.check(engine, now=now + timedelta(hours=1), sample_seconds=0.2)
        assert process.poll() is None
    finally:
        _stop(process)
    assert [r["action"] for r in late] == ["watching"]


def test_a_busy_overdue_driver_is_reported_but_left_running(engine):
    process = _start(engine, BUSY)
    try:
        receipts = driver_watchdog.check(engine, now=datetime.now(UTC) + LATER,
                                         sample_seconds=0.5)
        assert process.poll() is None
    finally:
        _stop(process)
    assert [(r["status"], r["action"]) for r in receipts] == [("degraded", "none")]


def test_a_driver_inside_its_runtime_or_a_foreign_holder_is_ignored(engine):
    process = _start(engine, STALLED)
    try:
        assert driver_watchdog.check(engine, sample_seconds=0.1) == []
    finally:
        _stop(process)
    holder = subprocess.Popen(["flock", str(engine / ".test.lock"), "sleep", "600"],
                              start_new_session=True)
    try:
        time.sleep(0.3)
        later = datetime.now(UTC) + timedelta(hours=5)
        assert driver_watchdog.check(engine, now=later, sample_seconds=0.1) == []
        assert driver_watchdog.check(engine, now=later, sample_seconds=0.1) == []
        assert holder.poll() is None
    finally:
        _stop(holder)


def test_dry_run_reports_without_terminating(engine):
    process = _start(engine, STALLED)
    try:
        receipts = driver_watchdog.check(engine, now=datetime.now(UTC) + LATER,
                                         sample_seconds=0.3, act=False)
        assert process.poll() is None
    finally:
        _stop(process)
    assert [(r["status"], r["action"]) for r in receipts] == [("failed", "dry-run")]
    assert not (engine / "logs/.driver-watchdog-state.json").exists()


THURSDAY = datetime(2026, 11, 19, 4, 30, tzinfo=UTC)


def _advance(tmp_path, monkeypatch, state, *, now=THURSDAY, held=False, start=True, shown=""):
    started = []
    monkeypatch.setattr(driver_watchdog, "_start_catch_up",
                        lambda engine, now: started.append(now) or start)
    monkeypatch.setattr(driver_watchdog, "_systemctl",
                        lambda *args: subprocess.CompletedProcess(args, 0, shown, ""))
    receipts = []
    driver_watchdog.advance_catch_up(tmp_path, now, state, lambda: held, receipts.append)
    return started, [r["action"] for r in receipts]


def _owed(**extra):
    return {"catch_up": {"day": "2026-11-19", "status": "owed", "attempts": 0, **extra}}


@pytest.mark.parametrize(("now", "held", "started"), [
    (THURSDAY, False, True),
    (THURSDAY.replace(hour=13), False, False),        # too near the pre-open
    (datetime(2026, 11, 20, 4, 30, tzinfo=UTC), False, False),  # owed day has passed
    (THURSDAY, True, False),                          # the lock is still held
])
def test_an_owed_catch_up_starts_only_inside_its_window(tmp_path, monkeypatch, now, held, started):
    state = _owed()
    calls, actions = _advance(tmp_path, monkeypatch, state, now=now, held=held)
    assert bool(calls) is started
    if now.date() != THURSDAY.date():
        assert "catch_up" not in state and actions == ["catch-up-expired"]
    else:
        assert actions == (["catch-up-started"] if started else [])


def test_a_saturday_stall_owes_nothing_it_can_start(tmp_path, monkeypatch):
    saturday = datetime(2026, 11, 21, 4, 30, tzinfo=UTC)
    state = {"catch_up": {"day": "2026-11-21", "status": "owed", "attempts": 0}}
    calls, _ = _advance(tmp_path, monkeypatch, state, now=saturday)
    assert calls == [] and state["catch_up"]["status"] == "owed"


def test_a_started_catch_up_is_watched_retried_and_bounded(tmp_path, monkeypatch):
    state = _owed(status="started", attempts=1)
    _, actions = _advance(tmp_path, monkeypatch, state, shown="ActiveState=active\nResult=success\n")
    assert actions == [] and state["catch_up"]["status"] == "started"
    _, actions = _advance(tmp_path, monkeypatch, state, shown="ActiveState=failed\nResult=exit-code\n")
    assert actions == ["catch-up-failed", "catch-up-started"]
    assert state["catch_up"] == {"day": "2026-11-19", "status": "started", "attempts": 2}
    _, actions = _advance(tmp_path, monkeypatch, state, shown="")
    assert actions == [] and state["catch_up"]["status"] == "started"  # unreadable: wait
    calls = []
    monkeypatch.setattr(driver_watchdog, "_systemctl",
                        lambda *args: calls.append(args)
                        or subprocess.CompletedProcess(args, 0, "ActiveState=inactive\n", ""))
    receipts = []
    driver_watchdog.advance_catch_up(tmp_path, THURSDAY, state, lambda: False, receipts.append)
    assert [r["action"] for r in receipts] == ["catch-up-finished"]
    assert receipts[0]["p15_scoring_started"] is True and state["catch_up"]["status"] == "done"
    assert ("start", "--no-block", driver_watchdog.P15_SCORING_UNIT) in calls
    monkeypatch.setattr(driver_watchdog.schedule_contract, "p15_scoring_paused", lambda _root: True)
    calls.clear()
    paused = _owed(status="started", attempts=1)
    driver_watchdog.advance_catch_up(tmp_path, THURSDAY, paused, lambda: False, receipts.append)
    assert receipts[-1]["p15_scoring_started"] is False and paused["catch_up"]["status"] == "done"
    assert not any(call[0] == "start" for call in calls)
    exhausted = _owed(attempts=driver_watchdog.CATCH_UP_ATTEMPTS)
    calls, actions = _advance(tmp_path, monkeypatch, exhausted)
    assert calls == [] and actions == ["catch-up-gave-up"]


def test_the_catch_up_run_ends_before_the_pre_open(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(driver_watchdog.subprocess, "run",
                        lambda command, **kwargs: commands.append(command)
                        or subprocess.CompletedProcess(command, 0, "", ""))
    assert driver_watchdog._start_catch_up(tmp_path, THURSDAY.replace(hour=11, minute=45))
    [command] = [c for c in commands if c[0] == "systemd-run"]
    assert commands[0][-2:] == ["reset-failed", driver_watchdog.CATCH_UP_UNIT]
    assert command[:3] == ["systemd-run", "--user", f"--unit={driver_watchdog.CATCH_UP_UNIT}"]
    assert "--property=RuntimeMaxSec=3600s" in command


def test_reset_failed_touches_only_this_repositorys_units(monkeypatch):
    calls = []

    def fake(*args):
        calls.append(args)
        listed = "trading-engine-hourly-opportunity.service loaded failed failed x\n" \
                 "live-287-signal.service loaded failed failed y\n"
        return subprocess.CompletedProcess(args, 0, listed, "")

    monkeypatch.setattr(driver_watchdog, "_systemctl", fake)
    manifest = {"units": [{"unit": "trading-engine-hourly-opportunity.service", "origin": "repo"},
                          {"unit": "live-287-signal.service", "origin": "external"}]}
    assert driver_watchdog.reset_failed_units(manifest) == [
        "trading-engine-hourly-opportunity.service"]
    assert calls[-1] == ("reset-failed", "trading-engine-hourly-opportunity.service")


@pytest.mark.parametrize("act,reset_code", [(True, 0), (False, 0), (True, 1)])
def test_idle_watchdog_recovers_only_resource_failed_engine_units(engine, monkeypatch,
                                                                 act, reset_code):
    ours = "trading-engine-p15-scoring.service"
    waiter = "trading-engine-hourly-opportunity.service"
    pending = "trading-engine-daily-opportunity.service"
    other_failure = "trading-engine-p15-events.service"
    foreign = "another-project.service"
    units = [ours, waiter, pending, other_failure, foreign]
    manifest = {"cron": [], "units": [
        {"unit": unit, "origin": "external" if unit == foreign else "repo"}
        for unit in units]}
    monkeypatch.setattr(driver_watchdog.schedule_contract, "load_manifest", lambda: manifest)
    calls, emitted = [], []

    def fake(*args):
        calls.append(args)
        if args[0] == "list-units":
            output = "\n".join(f"{unit} loaded failed failed x" for unit in units)
        elif args[0] == "show":
            unit = args[1]
            output = (f"Result={'exit-code' if unit == other_failure else 'resources'}\n"
                      f"ActiveState={'activating' if unit == waiter else 'failed'}\n"
                      f"MainPID={123 if unit == waiter else 0}\n"
                      f"Job={'42/start' if unit == pending else ''}\n")
        else:
            assert args == ("reset-failed", ours)
            assert any(r["action"] == "reset-resources" for r in emitted)
            return subprocess.CompletedProcess(args, reset_code, "", "reset refused")
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(driver_watchdog, "_systemctl", fake)
    receipts = driver_watchdog.check(engine, now=THURSDAY, act=act, emit=emitted.append)
    assert not any(foreign in c for c in calls)
    assert not any(c[0] == "reset-failed" and c[1] != ours for c in calls)
    assert any(r.get("unit") == ours and r.get("result") == "resources" for r in receipts)
    if act:
        assert ("reset-failed", ours) in calls
        action = "resources-reset" if reset_code == 0 else "resources-reset-failed"
        assert any(r["action"] == action for r in receipts)
    else:
        assert not any(c[0] == "reset-failed" for c in calls)
        assert any(r["action"] == "dry-run" for r in receipts)
    assert any(r.get("unit") == waiter and r["action"] == "resources-busy"
               for r in receipts)
    assert any(r.get("unit") == pending and r["action"] == "resources-busy"
               for r in receipts)


def test_the_pause_file_disables_the_watchdog(tmp_path, capsys):
    (tmp_path / ".driver-watchdog.disabled").touch()
    assert driver_watchdog.main(["--engine-root", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "disabled"}


def test_resource_actions_are_written_to_the_watchdog_jsonl(engine, monkeypatch):
    unit = "trading-engine-p15-scoring.service"
    manifest = {"cron": [], "units": [{"unit": unit, "origin": "repo"}]}
    monkeypatch.setattr(driver_watchdog.schedule_contract, "load_manifest", lambda: manifest)
    log = engine / "logs/driver-watchdog.jsonl"

    def fake(*args):
        if args[0] == "list-units":
            output = unit + " loaded failed failed x\n"
        elif args[0] == "show":
            output = "Result=resources\nActiveState=failed\nMainPID=0\nJob=\n"
        else:
            assert args == ("reset-failed", unit)
            assert json.loads(log.read_text().splitlines()[-1])["action"] == "reset-resources"
            output = ""
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(driver_watchdog, "_systemctl", fake)
    assert driver_watchdog.main(["--engine-root", str(engine)]) == 0
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["action"] for r in rows] == ["reset-resources", "resources-reset"]
    assert all(r["unit"] == unit and r["result"] == "resources" for r in rows)


def test_every_contract_driver_has_a_lock_and_a_runtime():
    root = Path(__file__).resolve().parents[1]
    manifest = driver_watchdog.schedule_contract.load_manifest()
    found = {d["name"]: d for d in driver_watchdog.drivers(manifest, root)}
    assert set(found) == {"run_daily", "run_weekly_verify", "run_weekend_sweeps",
                          "run_weekly_liquid", "run_weekly_walkforward"}
    assert found["run_daily"]["lock"] == root / ".nightly.lock"
    assert found["run_daily"]["limit"] == 6 * 3600


def test_driver_exiting_or_pid_reused_during_sample_is_not_terminated(engine):
    import shutil

    script = engine / "engine/run_test.sh"
    script.write_text("DRIVER_LOCK=.test.lock\n")
    guard = engine / ".test.running.lock"
    guard.touch()
    proc = engine / "proc"
    pid = 123456789
    (proc / str(pid) / "fd").mkdir(parents=True)
    (proc / str(pid) / "fd/6").symlink_to(guard)
    (proc / str(pid) / "cmdline").write_bytes(f"bash\0{script}\0".encode())
    fields = ["S", "0", str(pid), str(pid)] + ["0"] * 18
    (proc / str(pid) / "stat").write_text(f"{pid} (bash) " + " ".join(fields))
    now = datetime.now(UTC)
    (proc / "stat").write_text(f"btime {int((now - LATER).timestamp())}\n")
    info = guard.stat()
    identity = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    (proc / "locks").write_text(f"1: FLOCK ADVISORY WRITE {pid} {identity} 0 EOF\n")
    state_path = engine / "logs/.driver-watchdog-state.json"
    state_path.write_text(json.dumps({
        "stall": {"run_test": {"root": pid, "start": 0, "seen": now.isoformat()}}
    }))
    receipts = driver_watchdog.check(
        engine, proc=proc, now=now, sample_seconds=0,
        sleep=lambda _s: shutil.rmtree(proc / str(pid)),
    )
    assert receipts == []
    # PID reuse with new starttime during sampling also cancels termination.
    (proc / str(pid) / "fd").mkdir(parents=True)
    (proc / str(pid) / "fd/6").symlink_to(guard)
    (proc / str(pid) / "cmdline").write_bytes(f"bash\0{script}\0".encode())
    (proc / str(pid) / "stat").write_text(f"{pid} (bash) " + " ".join(fields))
    state_path.write_text(json.dumps({
        "stall": {"run_test": {"root": pid, "start": 0, "seen": now.isoformat()}}
    }))

    def reuse(_s):
        reused = list(fields)
        reused[19] = "999999"
        (proc / str(pid) / "stat").write_text(f"{pid} (bash) " + " ".join(reused))

    assert driver_watchdog.check(engine, proc=proc, now=now, sample_seconds=0, sleep=reuse) == []
