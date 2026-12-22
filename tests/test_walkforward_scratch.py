"""Shared walk-forward scratch and interruption cleanup."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import Future
from datetime import date
from pathlib import Path

import pytest

from engine import queue_runner as qr
from engine.lib import db
from farm.walkforward import runner


def test_orphan_sweep_never_removes_locked_or_open_directory(tmp_path):
    stale = tmp_path / "wf__stale"
    locked = tmp_path / "wf__locked"
    opened = tmp_path / "wf__opened"
    for directory in (stale, locked, opened):
        directory.mkdir()
        (directory / "replay.duckdb").write_bytes(b"scratch")

    with (opened / "replay.duckdb").open("rb") as open_db:
        with runner._hold_scratch_directory(locked):
            stats = qr._sweep_walkforward_orphans(tmp_path)
            assert open_db.read(1) == b"s"
            assert stats["removed"] == 1
            assert stats["held"] == 2
            assert not stale.exists()
            assert locked.exists()
            assert opened.exists()

    stats = qr._sweep_walkforward_orphans(tmp_path)
    assert stats["removed"] == 2
    assert not locked.exists()
    assert not opened.exists()


class _Result:
    def __init__(self, one=None):
        self.one = one

    def fetchone(self):
        return self.one


class _LiveConnection:
    def execute(self, sql, _params=None):
        if "MIN(date)" in sql:
            return _Result((date(2023, 1, 3),))
        if "MAX(date)" in sql:
            return _Result((date(2026, 1, 2),))
        raise AssertionError(sql)


def _book(config_id="probe"):
    return {
        "id": config_id,
        "name": config_id,
        "strategy": "spy_benchmark",
        "config": {"id": config_id, "cadence": "monthly"},
        "config_json": json.dumps({"id": config_id, "cadence": "monthly"}),
        "created": "2026-01-01",
        "initial_cash": 39_000.0,
        "execution_profile": "baseline_v1",
        "comparison": {"control_id": "fixture", "protocol": "fixture-v1"},
        "excluded": None,
    }


def test_sigterm_runs_walkforward_finally_cleanup(tmp_path):
    ready_file = tmp_path / "building.ready"
    script = "\n".join([
        "import json, os, pathlib, signal, sys",
        "from datetime import date",
        "from farm.walkforward import runner",
        "tmp = pathlib.Path(sys.argv[1])",
        "rdy = pathlib.Path(sys.argv[2])",
        "os.environ.pop(runner.SHARED_RUN_ENV, None)",
        "runner._provenance = lambda _cfg: {}",
        "runner.data_snapshot = lambda _con: {}",
        "runner.data_floor = lambda *_a: date(2000, 1, 1)",
        "runner.hist_screen.sessions_between = lambda *_a: [date(2023, 1, 3), date(2025, 1, 3), date(2026, 1, 2)]",
        "def block(_live, scratch_dir, _s, _e, verbose=False):",
        "    (scratch_dir / 'replay.duckdb').touch()",
        "    rdy.write_text('1')",
        "    signal.pause()",
        "runner.build_scratch = block",
        "book = {",
        "    'id': 'probe', 'name': 'probe', 'strategy': 'spy_benchmark',",
        "    'config': {'id': 'probe', 'cadence': 'monthly'},",
        "    'config_json': json.dumps({'id': 'probe', 'cadence': 'monthly'}),",
        "    'created': '2026-01-01', 'initial_cash': 39000.0, 'execution_profile': 'baseline_v1',",
        "    'comparison': {'control_id': 'fixture', 'protocol': 'fixture-v1'}, 'excluded': None,",
        "}",
        "class Res:",
        "    def __init__(self, one=None): self.one = one",
        "    def fetchone(self): return self.one",
        "class Live:",
        "    def execute(self, sql, _p=None):",
        "        if 'MIN(date)' in sql: return Res((date(2023, 1, 3),))",
        "        if 'MAX(date)' in sql: return Res((date(2026, 1, 2),))",
        "        return Res(None)",
        "try:",
        "    runner.run_book(",
        "        Live(), 'probe', anchor=date(2026, 1, 3), n_folds=1,",
        "        book=book, scratch_root=tmp, results_dir=tmp,",
        "        write_result=False, verbose=False, threads=None, mem_mb=None,",
        "    )",
        "except SystemExit:",
        "    pass",
    ])
    process = subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(ready_file)])
    try:
        deadline = time.monotonic() + 15
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists()
        os.kill(process.pid, signal.SIGTERM)
        rc = process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)

    assert rc == 0
    assert list(tmp_path.glob("wf__probe__p*")) == []

def test_shared_overlay_fixture_grid_matches_private_results(
    con, monkeypatch, tmp_path
):
    db.init_schema(con)
    db.init_queue_schema(con)
    db.init_mining_schema(con)
    db.init_actions_schema(con)
    dates = [date(2023, 1, 3), date(2024, 1, 3),
             date(2025, 1, 3), date(2026, 1, 2)]
    con.executemany(
        "INSERT INTO prices (ticker,date,open,high,low,close,volume) "
        "VALUES ('SPY',?,?,?,?,?,1000000)",
        [(day, 100.0, 101.0, 99.0, 100.0 + index)
         for index, day in enumerate(dates)],
    )
    monkeypatch.setattr(runner, "_provenance", lambda cfg: {
        "config": dict(cfg), "config_sha256": cfg["id"],
        "source_sha256": "fixture", "source_file_count": 1,
        "git_sha": "fixture", "git_dirty": False,
    })
    monkeypatch.setattr(runner, "data_snapshot", lambda _con: {"sha256": "fixture"})
    monkeypatch.setattr(runner, "data_floor", lambda *_args: date(2000, 1, 1))
    monkeypatch.setattr(runner.hist_screen, "sessions_between", lambda *_args: dates)

    def fixture_fold(scratch_con, _book, fold, sessions, *_args, **_kwargs):
        count, total = scratch_con.execute(
            "SELECT COUNT(*), SUM(close) FROM prices"
        ).fetchone()
        scratch_con.execute(
            "INSERT INTO sim_equity VALUES (?, ?, ?, ?, ?)",
            [_book["id"], sessions[-1], float(total), 1.0, 0],
        )
        return {
            **fold.as_dict(), "status": "inert", "sessions": int(count),
            "reason": f"fixture price sum {total}",
        }

    monkeypatch.setattr(runner, "run_fold", fixture_fold)
    real_build = runner.build_scratch
    builds = []

    def counted_build(*args, **kwargs):
        builds.append(Path(args[1]))
        return real_build(*args, **kwargs)

    monkeypatch.setattr(runner, "build_scratch", counted_build)
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    old = []
    monkeypatch.delenv(runner.SHARED_RUN_ENV, raising=False)
    for config_id in ("fixture-a", "fixture-b"):
        old.append(runner.run_book(
            con, config_id, anchor=date(2026, 1, 3), n_folds=1,
            book=_book(config_id), scratch_root=old_root,
            write_result=False, verbose=False, threads=None, mem_mb=None,
        ))

    monkeypatch.setenv(runner.SHARED_RUN_ENV, "fixture-grid")
    new = []
    for config_id in ("fixture-a", "fixture-b"):
        new.append(runner.run_book(
            con, config_id, anchor=date(2026, 1, 3), n_folds=1,
            book=_book(config_id), scratch_root=new_root,
            write_result=False, verbose=False, threads=None, mem_mb=None,
        ))

    def stable(result):
        return {key: value for key, value in result.items()
                if key not in {"generated_utc", "runtime_s", "scratch_s", "screen_s"}}

    assert [stable(result) for result in new] == [stable(result) for result in old]
    assert len(builds) == 3  # two private copies, then one base shared by both workers
    assert len(list((new_root / "wf__shared__fixture-grid").glob("replay.duckdb"))) == 1


def _pooled_book(con, monkeypatch, tmp_path, *, mem_mb):
    """One queue-shaped run over a tiny store, split into four fold groups."""
    dates = [date(2023, 1, 3), date(2025, 1, 2), date(2025, 7, 1), date(2026, 1, 2)]
    db.init_schema(con)
    db.init_queue_schema(con)
    db.init_mining_schema(con)
    db.init_actions_schema(con)
    con.executemany(
        "INSERT INTO prices (ticker, date, open, high, low, close, volume) "
        "VALUES ('SPY', ?, 1, 1, 1, 1, 100)", [(day,) for day in dates])
    monkeypatch.setattr(runner, "_provenance", lambda _config: {
        "source_sha256": "fixture", "source_file_count": 1,
        "git_sha": "fixture", "git_dirty": False,
    })
    monkeypatch.setattr(runner, "data_snapshot", lambda _con: {"sha256": "fixture"})
    monkeypatch.setattr(runner, "data_floor", lambda *_args: date(2000, 1, 1))
    monkeypatch.setattr(runner.hist_screen, "sessions_between", lambda *_args: dates)
    # A pytest-xdist worker has no main file, which alone would disable the pool.
    monkeypatch.setattr(sys.modules["__main__"], "__file__", runner.__file__, raising=False)
    monkeypatch.setenv(runner.SHARED_RUN_ENV, "fixture-pool")
    monkeypatch.setenv(runner.FOLD_WORKERS_ENV, "4")
    return runner.run_book(
        con, "probe", anchor=date(2026, 1, 3), n_folds=4, train_months=12,
        validate_months=3, step_months=3, book=_book(), scratch_root=tmp_path / "scratch",
        write_result=False, verbose=False, threads=None, mem_mb=mem_mb)


# RssAnon peak of one fold worker on the 12-year production span (2026-12-22).
MEASURED_WORKER_MB = 3_100


@pytest.mark.parametrize("mem_mb, at_most", [
    (qr.JOB_TYPES["walkforward"]["mem_mb"], 1), (8000, 2), (48000, 4), (None, 1)])
def test_concurrent_fold_workers_fit_the_declared_memory(con, monkeypatch, tmp_path,
                                                         mem_mb, at_most):
    widths, groups = [], []

    class InlinePool:
        def __init__(self, max_workers, mp_context):
            widths.append(max_workers)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def submit(self, _fn, *args):
            folds = [fold for fold, _sessions, _clamped in args[5]]
            groups.append([fold["index"] for fold in folds])
            future = Future()
            future.set_result([{**fold, "status": "inert"} for fold in folds])
            return future

    monkeypatch.setattr(runner, "ProcessPoolExecutor", InlinePool)
    _pooled_book(con, monkeypatch, tmp_path, mem_mb=mem_mb)

    assert widths == [at_most]
    assert mem_mb is None or widths[0] * MEASURED_WORKER_MB <= mem_mb
    # Order ids run on within a group, so the grouping must not follow the width.
    assert groups == [[1], [2], [3], [4]]


def _killed_worker(*_args):
    os.kill(os.getpid(), signal.SIGKILL)


def test_fold_worker_killed_by_the_os_is_reported_as_such(con, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "_run_fold_batch", _killed_worker)
    with pytest.raises(RuntimeError, match=r"probe: .*exit code\(s\) -9.*out of memory"):
        _pooled_book(con, monkeypatch, tmp_path, mem_mb=4500)
