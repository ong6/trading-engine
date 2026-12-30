import hashlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from tools import rebuild_sources as rs


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args]).decode().strip()


@pytest.fixture
def remote(tmp_path):
    repo = tmp_path / "remote"
    repo.mkdir()
    git(repo, "init", "-q", "--template=")
    git(repo, "config", "uploadpack.allowfilter", "true")
    git(repo, "config", "uploadpack.allowReachableSHA1InWant", "true")
    for name in (*rs.SCRIPTS, "uv.lock", "pyproject.toml", "engine/schema.sql",
                 "engine/manifest.json", "engine/tables/t/000001/add/part_0.parquet",
                 "engine/evidence/data/check.json", "unrelated.bin"):
        path = repo / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("first\n")
    (repo / "unrelated.bin").write_text("not downloaded\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "commit", "-qm", "source")
    first = git(repo, "rev-parse", "HEAD")
    (repo / "store_export.py").write_text("second\n")
    patch = tmp_path / "compact.patch"
    patch.write_bytes(subprocess.check_output(["git", "-C", str(repo), "diff"]))
    git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "commit", "-qam", "later")
    return str(repo), first, patch


def test_engine_pins_older_commit_and_rechecks_bytes(remote, tmp_path):
    url, commit, _ = remote
    dest = tmp_path / "engine"
    dest.mkdir()
    rs.fetch_engine(dest, url, commit)
    assert rs.engine_ok(dest, commit) and (dest / "store_export.py").read_text() == "first\n"
    (dest / "store_export.py").write_text("edit")
    with pytest.raises(ValueError):
        rs.engine_ok(dest, commit)
    with pytest.raises(ValueError):
        rs.fetch_engine(dest, url, commit)


def test_private_patch_and_filtered_tree(remote, tmp_path):
    url, commit, patch = remote
    dest = tmp_path / "filtered"
    dest.mkdir()
    digest = hashlib.sha256(patch.read_bytes()).hexdigest()
    rs.fetch_backup(dest, url, commit, patch, digest)
    assert rs.backup_ok(dest, commit, digest) and not (dest / "unrelated.bin").exists()
    unrelated = git(url, "rev-parse", f"{commit}:unrelated.bin")
    assert unrelated not in git(dest, "cat-file", "--batch-all-objects", "--batch-check")
    assert (dest / "store_export.py").read_text() == "second\n"
    with pytest.raises(ValueError):
        rs.backup_ok(dest, commit, None)
    (dest / "store_export.py").write_text("wrong\n")
    with pytest.raises(ValueError):
        rs.backup_ok(dest, commit, digest)


def test_refuses_invalid_inputs_before_checking_out(remote, tmp_path):
    url, commit, patch = remote
    dest = tmp_path / "blank"
    dest.mkdir()
    for value in ("main", "0" * 39):
        with pytest.raises(ValueError):
            rs.fetch_engine(dest, url, value)
    with pytest.raises(ValueError):
        rs.fetch_backup(dest, url, commit, patch, "0" * 64)
    assert not list(dest.iterdir())


def test_no_symlinks_or_untracked_source(remote, tmp_path):
    url, commit, _ = remote
    dest = tmp_path / "src"
    dest.mkdir()
    rs.fetch_backup(dest, url, commit, None, None)
    (dest / "extra.py").touch()
    with pytest.raises(ValueError):
        rs.backup_ok(dest, commit, None)
    (dest / "extra.py").unlink()
    file = dest / "restore.py"
    file.unlink()
    file.symlink_to(dest / "README.md")
    with pytest.raises(ValueError):
        rs.backup_ok(dest, commit, None)


def test_missing_lock_or_unverified_runtime_is_not_reusable(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    with pytest.raises((OSError, ValueError, RuntimeError)):
        rs.install(runtime, tmp_path)
    with pytest.raises((OSError, ValueError, RuntimeError)):
        rs.runtime_ok(runtime, tmp_path)
    assert os.listdir(runtime) == []


def test_refuses_unfiltered_private_remote(remote, tmp_path):
    url, commit, _ = remote
    git(url, "config", "uploadpack.allowfilter", "false")
    dest = tmp_path / "stage"
    dest.mkdir()
    with pytest.raises(ValueError, match="filtered fetch"):
        rs.fetch_backup(dest, url, commit, None, None)
    assert not (dest / "restore.py").exists()


def test_patch_cannot_target_data(remote, tmp_path):
    url, commit, patch = remote
    (Path(url) / "engine/schema.sql").write_text("modified\n")
    patch.write_bytes(subprocess.check_output(["git", "-C", url, "diff"]))
    dest = tmp_path / "stage"
    dest.mkdir()
    with pytest.raises(ValueError, match="outside restore scripts"):
        rs.fetch_backup(dest, url, commit, patch, hashlib.sha256(patch.read_bytes()).hexdigest())
    assert (dest / "engine/schema.sql").read_text() == "first\n"


def test_runtime_identity_rejects_altered_payload_or_lock(tmp_path):
    engine, runtime = tmp_path / "source", tmp_path / "runtime"
    engine.mkdir()
    for name in ("uv.lock", "pyproject.toml"):
        (engine / name).touch()
    for name in ("python", ".venv"):
        (runtime / name).mkdir(parents=True)
    payload = runtime / ".venv" / "module"
    payload.write_text("original")
    (runtime / "installed.json").write_text(json.dumps(rs._runtime_identity(runtime, engine)))
    assert rs.runtime_ok(runtime, engine)
    payload.write_text("changed!")
    with pytest.raises(ValueError, match="runtime or lockfile changed"):
        rs.runtime_ok(runtime, engine)
    payload.write_text("original")
    (engine / "uv.lock").write_text("different lock")
    with pytest.raises(ValueError, match="runtime or lockfile changed"):
        rs.runtime_ok(runtime, engine)


def test_process_inherits_workspace_lock(tmp_path, monkeypatch):
    with (tmp_path / "owner").open("w") as handle:
        monkeypatch.setenv("REBUILD_WORKSPACE_FD", str(handle.fileno()))
        rs._cmd([sys.executable, "-c", f"import os; os.fstat({handle.fileno()})"], tmp_path, env={})


def test_installed_identity_survives_two_isolated_capture_children(remote, tmp_path, monkeypatch):
    from tools import publish_snapshot

    engine, runtime = Path(remote[0]), tmp_path / "runtime"
    runtime.mkdir()
    cmd = rs._cmd
    monkeypatch.setattr(rs.shutil, "which", lambda _: "fixture-uv")

    def offline(args, cwd, **kwargs):
        if args[0] != "fixture-uv":
            if args[1] == "-IB":  # The actual install separately checks the locked versions.
                return subprocess.CompletedProcess(args, 0, f"{rs.PYTHON} {rs.DUCKDB}".encode())
            return cmd(args, cwd, **kwargs)
        if args[1] == "sync":
            managed = runtime / "python" / "fixture-python"
            managed.parent.mkdir()
            prefix = shlex.quote(f"pycache_prefix={managed.parent / 'cache'}")
            managed.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -X {prefix} "$@"\n')
            managed.chmod(0o700)
            py = runtime / ".venv/bin/python"
            py.parent.mkdir(parents=True)
            py.symlink_to(managed)

    monkeypatch.setattr(rs, "_cmd", offline)
    rs.install(runtime, engine)
    monkeypatch.setattr(sys, "executable", str(runtime / ".venv/bin/python"))
    for n in range(2):
        publish_snapshot._copy_in_child(engine / "uv.lock", tmp_path / f"capture{n}")
        assert rs.runtime_ok(runtime, engine)
