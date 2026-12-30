import hashlib
import json
import os
import subprocess
import sys
import time
from argparse import Namespace

import pytest

from tools import rebuild_host as host


@pytest.fixture
def run(tmp_path, monkeypatch):
    ref = tmp_path / "reference"
    ref.write_bytes(b"independent reference")
    digest = hashlib.sha256(ref.read_bytes()).hexdigest()
    args = Namespace(dest=tmp_path / "dest", apply=True, resume=False,
                     engine_remote="engine", engine_commit="1" * 40,
                     backup_remote="backup", backup_commit="2" * 40,
                     reference=ref, reference_sha256=digest, patch=None,
                     patch_sha256=None, bundle=None, bundle_sha256=None)
    calls = []
    stop = {}
    monkeypatch.setattr(host, "prerequisites", lambda _: None)

    def exercise(stage, opts, path, *, saved=None):
        calls.append((stage, saved is not None))
        if stage == stop.get("stage"):
            raise RuntimeError("stage refused")
        if stage == "restore" and saved is None:
            (path / "host" / "store").mkdir()
            (path / "host" / "store" / "market.duckdb").write_bytes(b"restored")
        if stage == "compare" and saved is None:
            output = path / "replay" / "result"
            output.mkdir()
            (output / "decisions.json").write_bytes(ref.read_bytes())
        return {"generation": "fixture"} if stage in {"publish", "compare"} else {}

    monkeypatch.setattr(host, "execute", exercise)
    return args, calls, stop


@pytest.mark.parametrize("stage", ["engine", "runtime", "backup", "restore",
                                   "verify", "publish", "compare"])
def test_no_downstream_stage_after_failure_and_resume(run, stage, capsys):
    args, calls, stop = run
    stop["stage"] = stage
    assert host.rebuild(args) == 1
    report = capsys.readouterr().out
    assert "FAIL" in report and calls[-1] == (stage, False)
    assert not (args.dest / "replay" / "result" / "decisions.json").exists()
    args.resume = True
    stop.clear()
    assert host.rebuild(args) == 0
    assert calls.count(("restore", False)) == (2 if stage == "restore" else 1)
    assert "PASS" in capsys.readouterr().out


def test_dry_run_no_workspace_and_occupied_refusal(run):
    args, calls, _ = run
    args.apply = False
    assert host.rebuild(args) == 0 and not args.dest.exists() and not calls
    args.apply = True
    args.dest.mkdir()
    marker = args.dest / "mine"
    marker.touch()
    assert host.rebuild(args) == 1 and marker.exists() and not calls
    args.resume = True
    assert host.rebuild(args) == 1 and marker.exists() and not calls


def test_resume_checks_input_workspace_and_decision_bytes(run):
    args, calls, _ = run
    assert host.rebuild(args) == 0
    args.resume = True
    args.engine_commit = "3" * 40
    checkpoint = list(calls)
    assert host.rebuild(args) == 1 and calls == checkpoint
    args.engine_commit = "1" * 40
    result = args.dest / "replay" / "result" / "decisions.json"
    result.write_text("changed")
    assert host.rebuild(args) == 1
    result.write_bytes(args.reference.read_bytes())
    assert host.rebuild(args) == 0
    (args.dest / "unknown").touch()
    assert host.rebuild(args) == 1


def test_no_cleanup_of_replaced_stage(run, tmp_path):
    args, _, stop = run
    stop["stage"] = "restore"
    assert host.rebuild(args) == 1
    target = args.dest / "host"
    target.rename(tmp_path / "old")
    target.mkdir()
    marker = target / "unrelated"
    marker.touch()
    args.resume = True
    assert host.rebuild(args) == 1 and marker.exists()


def test_corrupt_checkpoint_refused(run):
    args, _, stop = run
    stop["stage"] = "runtime"
    assert host.rebuild(args) == 1
    (args.dest / ".rebuild.json").write_text(json.dumps([]))
    args.resume = True
    assert host.rebuild(args) == 1


def test_workspace_lock_and_no_fake_dry_resume(run):
    args, calls, _ = run
    with host._workspace(args):
        assert os.fstat(int(os.environ["REBUILD_WORKSPACE_FD"])).st_ino == args.dest.stat().st_ino
        args.resume = True
        assert host.rebuild(args) == 1 and not calls
    args.dest = args.dest.with_name("nothing-here")
    args.apply = False
    assert host.rebuild(args) == 1 and not args.dest.exists()


def test_stage_child_holds_lock_after_launcher_dies(tmp_path):
    dest, ready, release = (tmp_path / n for n in ("workspace", "ready", "release"))
    child = (
        "import sys,time; from pathlib import Path\n"
        "ready,release=map(Path,sys.argv[1:]); ready.touch()\n"
        "for _ in range(200):\n"
        " if release.exists(): break\n"
        " time.sleep(.05)\n"
    )
    parent = (
        "import sys; from pathlib import Path; from argparse import Namespace\n"
        "from tools import rebuild_host as h,rebuild_sources as s\n"
        "with h._workspace(Namespace(dest=Path(sys.argv[1]),resume=False,apply=True,bundle=None)):\n"
        " s._cmd([sys.executable,'-c',*sys.argv[2:]], Path.cwd())"
    )
    with subprocess.Popen([sys.executable, "-c", parent, str(dest), child, ready, release]) as p:
        try:
            for _ in range(100):
                if ready.exists():
                    break
                time.sleep(.05)
            assert ready.exists()
            p.kill()
            p.wait(timeout=5)
            args = Namespace(dest=dest, resume=True, apply=True, bundle=None)
            with pytest.raises(BlockingIOError), host._workspace(args):
                pytest.fail("overlapping resume")
        finally:
            release.touch()
        for _ in range(100):
            try:
                with host._workspace(args):
                    return
            except BlockingIOError:
                time.sleep(.05)
        pytest.fail("stage lock not released")


def test_preflight_refuses_versions_inputs_and_space(tmp_path, monkeypatch):
    f = tmp_path / "ref"
    f.write_bytes(b"ref")
    a = Namespace(dest=tmp_path / "target", engine_remote="source", engine_commit="1" * 40,
                  backup_remote="backup", backup_commit="2" * 40, patch=None, patch_sha256=None,
                  bundle=None, bundle_sha256=None, reference=f, reference_sha256=host.digest(f))
    monkeypatch.setattr(host.platform, "system", lambda: "Linux")
    monkeypatch.setattr(host.shutil, "which", lambda name: name)
    monkeypatch.setattr(host.shutil, "disk_usage", lambda _: Namespace(free=host.FLOOR))
    for architecture in ("aarch64", "x86_64"):
        monkeypatch.setattr(host.platform, "machine", lambda arch=architecture: arch)
        host.prerequisites(a)
    for field, value in (("engine_commit", "main"), ("backup_commit", "latest"),
                         ("reference_sha256", "0" * 64), ("patch", f), ("bundle", tmp_path)):
        with monkeypatch.context() as m:
            m.setattr(a, field, value)
            with pytest.raises(ValueError):
                host.prerequisites(a)
    monkeypatch.setattr(host.shutil, "disk_usage", lambda _: Namespace(free=host.FLOOR-1))
    with pytest.raises(ValueError, match="45 GB"):
        host.prerequisites(a)
    monkeypatch.setattr(host.platform, "system", lambda: "other")
    with pytest.raises(ValueError, match="Linux"):
        host.prerequisites(a)
    assert not a.dest.exists()
