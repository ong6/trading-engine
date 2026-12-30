"""Rehearse an offline paper-engine rebuild. No scheduler, deployment or producer."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

STAGES = ("engine", "runtime", "backup", "restore", "verify", "publish", "compare")
DIRS = {"engine": "engine", "runtime": "runtime", "backup": "backup",
        "restore": "host", "compare": "replay"}
STATE = ".rebuild.json"
FLOOR = 45_000_000_000


def digest(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular input or recovered file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _hex(value, size):
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{size}}}", value) is not None


def prerequisites(a):
    if sys.version_info < (3, 11):
        raise ValueError("bootstrap with Python 3.11 or newer; uv installs the locked runtime")
    if platform.system() != "Linux" or platform.machine().lower() not in {
        "x86_64", "aarch64", "arm64", "amd64",
    }:
        raise ValueError("requires Linux arm64 or x86-64")
    if not all(shutil.which(cmd) for cmd in ("uv", "git")):
        raise ValueError("git and uv must be on PATH")
    if not a.engine_remote or not _hex(a.engine_commit, 40):
        raise ValueError("a trusted engine remote and full commit are required")
    if a.bundle:
        if (a.backup_remote or a.backup_commit or a.patch or a.patch_sha256
                or not _hex(a.bundle_sha256, 64) or a.bundle.is_symlink()
                or not a.bundle.is_dir() or a.dest.resolve().is_relative_to(a.bundle.resolve())):
            raise ValueError("use a separate v4 bundle and its independent manifest identity")
    elif a.bundle_sha256 or not a.backup_remote or not _hex(a.backup_commit, 40):
        raise ValueError("a trusted export remote and full commit are required")
    if not _hex(a.reference_sha256, 64) or digest(a.reference) != a.reference_sha256:
        raise ValueError("independent reference is missing or differs from its SHA-256")
    if bool(a.patch) != bool(a.patch_sha256) or a.patch and (
        not _hex(a.patch_sha256, 64) or digest(a.patch) != a.patch_sha256
    ):
        raise ValueError("compact patch is missing or differs from its SHA-256")
    _space(a.dest.parent)


def _space(directory):
    if shutil.disk_usage(directory).free < FLOOR:
        raise ValueError("less than 45 GB free; recovery stopped")


def _identity(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise ValueError("workspace directory no longer owned by this run")
    return [info.st_dev, info.st_ino]


def _save(path, state):
    pending = path / ".rebuild.tmp"
    with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                           0o600), "w") as f:
        json.dump(state, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    pending.replace(path / STATE)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _workspace(a):
    path = a.dest.parent.resolve(strict=True) / a.dest.name
    config = {k: str(v.resolve() if isinstance(v, Path) else v)
              for k, v in vars(a).items() if k not in {"apply", "resume", "_generation"}}
    signature = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    if not a.resume:
        path.mkdir(mode=0o700)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        binding = {"version": 1, "directory": _identity(path), "inputs": signature,
                   "launcher": digest(Path(__file__)),
                   "fetcher": digest(Path(__file__).with_name("rebuild_sources.py"))}
        if a.resume:
            marker = path / STATE
            if marker.is_symlink() or not marker.is_file() or path.stat().st_mode & 0o077:
                raise ValueError("not an owned private recovery workspace")
            s = json.loads(marker.read_text())
            if (not isinstance(s, dict) or s.get("binding") != binding
                    or not isinstance(s.get("done"), dict) or not isinstance(s.get("owns"), dict)
                    or not all(isinstance(v, dict) for v in s["done"].values())
                    or not set(s["owns"]) <= set(DIRS.values())):
                raise ValueError("workspace or recovery inputs differ from checkpoint")
            order = [k for k in STAGES if k != "backup" or not a.bundle]
            if set(s["done"]) != set(order[:len(s["done"])]) or not {
                DIRS[k] for k in s["done"] if k in DIRS
            } <= set(s["owns"]):
                raise ValueError("inconsistent stage checkpoint")
            if {p.name for p in path.iterdir()} - {STATE, ".rebuild.tmp", *s["owns"]}:
                raise ValueError("unknown files in destination; nothing removed")
            for name, ident in s["owns"].items():
                if _identity(path / name) != ident:
                    raise ValueError("stage directory replaced; nothing removed")
        else:
            s = {"binding": binding, "owns": {}, "done": {}}
            _save(path, s)
        previous = os.environ.get("REBUILD_WORKSPACE_FD")
        os.environ["REBUILD_WORKSPACE_FD"] = str(fd)
        try:
            yield path, s
        finally:
            if previous is None:
                os.environ.pop("REBUILD_WORKSPACE_FD", None)
            else:
                os.environ["REBUILD_WORKSPACE_FD"] = previous
    finally:
        os.close(fd)


def _start(path, s, stage):
    name = DIRS.get(stage)
    if name:
        target = path / name
        if name in s["owns"]:
            if _identity(target) != s["owns"][name]:
                raise ValueError("stage directory replaced; nothing removed")
            # Resume only the incomplete stage. Keep its registered directory inode.
            for item in target.iterdir():
                if not item.is_symlink() and item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink()
        else:
            target.mkdir(mode=0o700)
            s["owns"][name] = _identity(target)
            _save(path, s)


def execute(stage, a, path, *, saved=None):
    if __package__:
        from . import rebuild_sources as src
    else:
        import rebuild_sources as src

    engine, runtime, backup = (path / key for key in ("engine", "runtime", "backup"))
    if stage in {"engine", "runtime", "backup"}:
        if stage == "engine":
            if saved is None:
                src.fetch_engine(engine, a.engine_remote, a.engine_commit)
            valid = src.engine_ok(engine, a.engine_commit)
        elif stage == "runtime":
            if saved is None:
                src.install(runtime, engine)
            valid = src.runtime_ok(runtime, engine)
        else:
            if saved is None:
                src.fetch_backup(backup, a.backup_remote, a.backup_commit, a.patch, a.patch_sha256)
            valid = src.backup_ok(backup, a.backup_commit, a.patch_sha256)
        if not valid:
            raise ValueError("stage identity mismatch")
        if stage == "runtime":
            receipt = {"installed": digest(runtime / "installed.json")}
            if saved is not None and saved != receipt:
                raise ValueError("installed runtime identity changed")
            return receipt
        return {}
    if stage == "restore" and saved is not None:
        return saved  # The caller re-hashes the store; verify also runs on every resume.
    if stage == "compare" and saved is not None:
        return saved  # Revalidate the exact decision bytes below.
    home = runtime / "worker-home"
    temp = runtime / "worker-tmp"
    home.mkdir(mode=0o700, exist_ok=True)
    temp.mkdir(mode=0o700, exist_ok=True)
    args = [runtime / ".venv/bin/python", "-m", "tools.rebuild_recovery", stage,
            "--host", path / "host", "--backup", backup]
    if a.bundle:
        args.extend(["--bundle", a.bundle.resolve(), "--bundle-sha256", a.bundle_sha256])
    if stage == "publish" and saved is not None:
        args.extend(["--expect-generation", saved["generation"]])
    if stage == "compare":
        args.extend(["--reference", a.reference.resolve(), "--reference-sha256",
                     a.reference_sha256, "--output", path / "replay/result",
                     "--expect-generation", a._generation])
    lock = os.environ["REBUILD_WORKSPACE_FD"]
    result = subprocess.run(args, cwd=engine, pass_fds=(int(lock),), env={
        "PATH": f"{runtime}/.venv/bin:{os.defpath}", "HOME": str(home), "TMPDIR": str(temp),
        "TZ": "UTC", "PYTHONPATH": str(engine), "PYTHONDONTWRITEBYTECODE": "1",
        "REBUILD_WORKSPACE_FD": lock,
        "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
        "TRADING_ENGINE_DB": str(path / "host/store/market.duckdb"),
        "TRADING_ENGINE_DATA_DIR": str(path / "host/data"),
    }, capture_output=True, text=True)
    try:
        report = json.loads(result.stdout)
    except ValueError:
        raise ValueError(f"worker returned no valid stage receipt (exit {result.returncode})") from None
    if (not isinstance(report, dict) or report.get("stage") != stage
            or result.returncode or report.get("ok") is not True):
        reason = report.get("reason", "worker refused") if isinstance(report, dict) else "invalid receipt"
        raise ValueError(str(reason))
    return {"generation": report["generation"]} if stage in {"publish", "compare"} else {}


def rebuild(a):
    rows = dict.fromkeys(("preflight", *STAGES), "NOT RUN")
    current = "preflight"
    try:
        prerequisites(a)
        if not a.apply:
            if a.resume:
                with _workspace(a):
                    pass
            elif os.path.lexists(a.dest):
                raise FileExistsError("destination is occupied")
            rows.update(dict.fromkeys(STAGES, "PLAN"))
            rows["preflight"] = "PASS (dry run; no writes)"
            return 0
        with _workspace(a) as (path, state):
            done = state["done"]
            rows[current] = "PASS"
            for current in STAGES:
                if current == "backup" and a.bundle:
                    rows[current] = "N/A (materialized bundle)"
                    continue
                _space(path)
                saved = done.get(current)
                if saved is None:
                    _start(path, state, current)
                receipt = execute(current, a, path, saved=saved)
                if current == "restore":
                    value = digest(path / "host/store/market.duckdb")
                    if saved is not None and saved.get("sha256") != value:
                        raise ValueError("restored database bytes changed")
                    receipt = {"sha256": value}
                if current == "publish":
                    a._generation = receipt["generation"]
                    if not a._generation or saved is not None and saved != receipt:
                        raise ValueError("published generation changed")
                if current == "compare" and (
                    a._generation != receipt["generation"]
                    or digest(path / "replay/result/decisions.json") != a.reference_sha256
                ):
                    raise ValueError("decision bytes or generation differ")
                done[current] = receipt
                _save(path, state)
                rows[current] = "PASS" if saved is None else "PASS (rechecked)"
            return 0
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        rows[current] = f"FAIL: {exc}"
        return 1
    except KeyboardInterrupt:
        rows[current] = "INTERRUPTED"
        return 130
    finally:
        for stage, status in rows.items():
            print(f"{stage:12} {status}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dest", type=Path, required=True, help="new private workspace")
    for prefix in ("engine", "backup"):
        for name in ("remote", "commit"):
            p.add_argument(f"--{prefix}-{name}", required=prefix == "engine")
    for name in ("reference", "patch", "bundle"):
        p.add_argument(f"--{name}", type=Path, required=name == "reference")
        p.add_argument(f"--{name}-sha256", required=name == "reference")
    p.add_argument("--resume", action="store_true", help="recheck and continue this exact run")
    p.add_argument("--apply", action="store_true", help="fetch and rehearse; otherwise dry run")
    return rebuild(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
