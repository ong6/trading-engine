"""Disposable SIGKILL rehearsal. Invoke from the repository with PYTHONPATH=."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path


def shell_matrix(root):
    from tests.test_drivers import FAKE_PY, fake_repo, run_driver

    fake = fake_repo.__wrapped__(root)
    py = fake / ".venv/bin/python"
    py.write_text(FAKE_PY.replace("case \"$*\" in", '''
if [[ "$*" == "${FAULT:-unused}" ]]; then
  kill -KILL -- "-${ISOLATED_NIGHTLY_PID:?}"
  exit 137
fi
if [[ "$*" == *"--enqueue-nightly --kinds fundamentals,tradingview_history" ]]; then
  echo "[queue] enqueued job 1: synthetic"
fi
case "$*" in'''))
    rc, output, baseline = run_driver(fake, "run_daily.sh")
    assert rc == 0, output
    assert len(baseline) == len(set(baseline)) == 20, baseline
    for argv in baseline:
        env = dict(os.environ, FAULT=argv, FAKE_ARGV_LOG=str(fake / "argv.log"),
                   TRADING_ENGINE_DAILY_CLOCK="23:00 UTC")
        proc = subprocess.run(
            ["bash", "-c", 'export ISOLATED_NIGHTLY_PID=$$; exec bash engine/run_daily.sh'],
            env=env, cwd=fake, capture_output=True, start_new_session=True, timeout=30,
        )
        assert proc.returncode == -signal.SIGKILL, (argv, proc.stdout, proc.stderr)
        rc, output, replayed = run_driver(fake, "run_daily.sh")
        assert rc == 0 and sorted(replayed) == sorted(baseline), (argv, output, replayed)
        print(f"shell {argv}: SIGKILL -> retry reached 20/20 commands", flush=True)


def seed(root):
    from engine.lib import db
    from sim.schema import init_sim_schema
    from tests.test_league_v2 import _portfolio
    from tests.test_screen import DAYS, _real_series, _universe

    with db.connect(root / "seed.db") as con:
        _universe(con, "REAL")
        _real_series(con, "REAL")
        db.init_screen_policy_schema(con)
        init_sim_schema(con)
        _portfolio(con, "synthetic", DAYS[-2])
        con.execute("UPDATE portfolios SET strategy='discretionary'")
        con.execute("INSERT INTO sim_orders VALUES "
                    "(1, 'synthetic', 'REAL', 'buy', 1, ?, 'pending', NULL)", [DAYS[-2]])


def stage(root, target, fault):
    from engine import screen
    from engine.lib import db, resources
    from sim import league
    from tests.test_screen import LAST

    data = root / "data"
    data.mkdir(exist_ok=True)
    screen.WATCHLIST_PATH = root / "watchlist.md"
    screen.WATCHLIST_PATH.write_text("- REAL\n")

    def checkpoint(label):
        if label == fault:
            os.kill(os.getpid(), signal.SIGKILL)

    transaction = db.transaction

    @contextlib.contextmanager
    def marked_transaction(*a, **kw):
        with transaction(*a, **kw):
            yield
            checkpoint("precommit")
        checkpoint("commit")

    db.transaction = marked_transaction
    write = resources.write_text_atomic

    def marked_write(path, text):
        write(path, text)
        checkpoint(str(Path(path).relative_to(data)))

    resources.write_text_atomic = marked_write
    with db.connect(root / "test.db") as con:
        if target == "screen":
            rc = screen._run(con, data, LAST.isoformat(), False, True, "all")
        elif target == "league":
            rc = league.step(con, LAST, data, False, verbose=False,
                             skip_if_done=True, no_accounts=True)
        else:
            raise ValueError(target)
    return rc


def data_matrix(root):
    from engine.lib import db
    from tests.test_screen import LAST

    seed(root)
    artifact_names = {
        "screen": [f"screens/{LAST}.md", "screens/latest.md", f"screens/{LAST}.csv",
                   "eod/REAL.csv", "_meta.json"],
        "league": ["reports/league.md", "reports/league.csv"],
    }
    for target, files in artifact_names.items():
        baseline = None
        for fault in ["clean", "precommit", "commit", *files]:
            with tempfile.TemporaryDirectory(dir=root) as temp:
                scenario = Path(temp)
                shutil.copyfile(root / "seed.db", scenario / "test.db")
                command = [sys.executable, __file__, "stage", str(scenario), target]
                if fault != "clean":
                    cp = subprocess.run([*command, fault], capture_output=True, text=True)
                    assert cp.returncode == -signal.SIGKILL, (fault, cp.stdout, cp.stderr)
                cp = subprocess.run([*command, "clean"], text=True, capture_output=True)
                assert cp.returncode == 0, (fault, cp.stdout, cp.stderr)
                with db.connect(scenario / "test.db", read_only=True) as con:
                    if target == "screen":
                        rows = con.execute("SELECT * FROM screen_results").fetchall()
                        assert len(rows) == 1
                    else:
                        rows = {t: con.execute(f"SELECT * FROM {t}").fetchall()
                                for t in ["sim_fills", "sim_orders", "sim_equity", "sim_positions"]}
                        assert len(rows["sim_fills"]) == len(rows["sim_equity"]) == 1
                artifacts = {f: (scenario / "data" / f).read_bytes() for f in files}
                if target == "screen":
                    meta = json.loads(artifacts.pop("_meta.json"))
                    assert meta["screen_date"] == str(LAST) and meta["screened"] == len(rows)
                if fault == "clean":
                    baseline = rows, artifacts
                else:
                    assert (rows, artifacts) == baseline, (target, fault)
                print(f"{target} {fault}: matches clean rows + report files", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "stage":
        raise SystemExit(stage(Path(sys.argv[2]), *sys.argv[3:]))
    with tempfile.TemporaryDirectory() as directory:
        if sys.argv[1] == "shell":
            shell_matrix(Path(directory))
        elif sys.argv[1] == "data":
            data_matrix(Path(directory))
