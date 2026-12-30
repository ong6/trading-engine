"""Pinned inputs for the offline rebuild. No collector or deployment entry points."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

SCRIPTS = ("README.md", "restore.py", "store_export.py", "test_store_export.py")
EXPORT = ("engine/manifest.json", "engine/schema.sql", "engine/tables", "engine/evidence",
          "engine/bundle-manifest.json")
PYTHON = "3.12.13"
DUCKDB = "1.5.5"


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _cmd(args, cwd, *, env=None, data=None):
    lock = os.environ.get("REBUILD_WORKSPACE_FD")
    result = subprocess.run(args, cwd=cwd, env=env, input=data, capture_output=True,
                            pass_fds=() if lock is None else (int(lock),))
    if result.returncode:
        # Git and package managers may include private URLs in their diagnostics.
        raise RuntimeError(f"{Path(args[0]).name} {args[1]} failed (exit {result.returncode})")
    return result


def _git(repo, *args, data=None, **environ):
    auth = {"GIT_ASKPASS", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSL_CAINFO"}
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in auth}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https:ssh:file", **environ)
    return _cmd(["git", *args], repo, data=data, env=env)


def _empty(path):
    _require(path.is_dir() and not path.is_symlink() and not any(path.iterdir()),
             "stage destination must be an empty directory")


def _hash(path, *, blob=False):
    h = hashlib.sha1() if blob else hashlib.sha256()
    if blob:
        h.update(f"blob {path.stat().st_size}\0".encode())
    with path.open("rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _tree(repo, commit, paths):
    _require(re.fullmatch("[0-9a-f]{40}", commit), "need a full Git commit ID")
    meta = repo / ".git"
    _require(meta.is_dir() and not meta.is_symlink() and not repo.is_symlink()
             and not (meta / "objects/info/alternates").exists(), "not an independent checkout")
    raw = _git(repo, "ls-tree", "-rz", commit, "--", *paths).stdout
    tree = {}
    for line in raw.rstrip(b"\0").split(b"\0"):
        entry, name = line.decode().split("\t", 1)
        mode, kind, oid = entry.split(" ")
        _require(mode in ("100755", "100644") and kind == "blob"
                 and not Path(name).is_absolute() and ".git" not in Path(name).parts
                 and ".." not in Path(name).parts and name.isprintable(), "non-regular source entry")
        tree[name] = (mode, oid)
    return tree


def _fetch(dest, remote, commit, paths):
    _empty(dest)
    _require(re.fullmatch("[0-9a-f]{40}", commit), "need a full Git commit ID")
    parsed = urlsplit(remote)
    safe_url = (parsed.scheme in {"https", "ssh", "file"} and not parsed.query
                and not parsed.fragment and not parsed.password
                and (parsed.scheme == "ssh" or not parsed.username))
    _require(safe_url or Path(remote).is_absolute() or re.fullmatch(
        r"[\w.-]+@[\w.-]+:[\w./-]+", remote), "unsupported remote; use Git transport auth")
    _git(dest, "init", "-q", "--template=")
    config = _git(dest, "config", "--null", "--name-only", "--list").stdout.lower().split(b"\0")
    _require(b"core.hookspath" not in config, "custom checkout hook configuration; refusing")
    _git(dest, "remote", "add", "origin", remote)
    options = []
    if paths:
        trace = _git(dest, "-c", "protocol.version=2", "ls-remote", "origin", "HEAD",
                     GIT_TRACE_PACKET="1").stderr
        _require(any(b"fetch=" in line and b"filter" in line.split() for line in trace.splitlines()),
                 "private remote must support filtered fetches")
        _git(dest, "config", "core.repositoryformatversion", "1")
        _git(dest, "config", "extensions.partialClone", "origin")
        _git(dest, "config", "remote.origin.promisor", "true")
        _git(dest, "config", "remote.origin.partialclonefilter", "blob:none")
        options = ["--filter=blob:none"]
    _git(dest, "fetch", "-q", "--no-tags", "--depth=1", *options, "origin", commit)
    _require(_git(dest, "rev-parse", "FETCH_HEAD^{commit}").stdout.decode().strip() == commit,
             "fetched commit differs")
    tree = _tree(dest, commit, paths)
    selected = [p for p in paths if p in tree or any(s.startswith(p + "/") for s in tree)]
    try:
        _git(dest, "checkout", "-q", commit, "--", *(selected or ["."]))
    except RuntimeError as exc:
        if paths:
            raise RuntimeError("filtered checkout failed; the remote must serve the pinned blobs") from exc
        raise
    _git(dest, "update-ref", "--no-deref", "HEAD", commit)


def _patched(repo, commit, digest):
    path = repo / ".git" / "rebuild.patch"
    if digest is None:
        _require(not os.path.lexists(path), "unexpected compact patch")
        return {}
    _require(not path.is_symlink() and _hash(path) == digest, "compact patch identity differs")
    patch = path.read_bytes()
    with tempfile.TemporaryDirectory(prefix="rebuild-patch-", dir=repo / ".git") as name:
        scratch = Path(name)
        scope = {"GIT_CEILING_DIRECTORIES": str(scratch.parent)}
        stats = _git(scratch, "apply", "--numstat", "-z", data=patch, **scope).stdout
        targets = {line.split(b"\t", 2)[-1].decode() for line in stats.rstrip(b"\0").split(b"\0")}
        _require(targets and targets <= set(SCRIPTS), "patch outside restore scripts")
        for target in targets:
            (scratch / target).write_bytes(_git(repo, "cat-file", "blob", f"{commit}:{target}").stdout)
        _git(scratch, "apply", data=patch, **scope)
        _require(all((scratch / f).is_file() and not (scratch / f).is_symlink() for f in targets),
                 "patch changed file type")
        return {f: (scratch / f).read_bytes() for f in targets}


def _checked(repo, commit, paths, needed, patched):
    tree = _tree(repo, commit, paths)
    _require(_git(repo, "rev-parse", "HEAD").stdout.decode().strip() == commit
             and needed <= tree.keys(), "checkout missing required files or wrong commit")
    seen = set()
    for directory, dirs, files in os.walk(repo):
        base = Path(directory)
        if base == repo:
            dirs.remove(".git")
        _require(not any((base / d).is_symlink() for d in dirs), "linked source directory")
        for leaf in files:
            path = base / leaf
            name = path.relative_to(repo).as_posix()
            _require(name in tree and not path.is_symlink() and path.is_file(),
                     "unexpected source file")
            mode, oid = tree[name]
            right = path.read_bytes() == patched[name] if name in patched else _hash(path, blob=True) == oid
            _require(right and bool(path.stat().st_mode & 0o100) == (mode == "100755"),
                     "source file differs from pinned input")
            seen.add(name)
    _require(seen == tree.keys(), "source file missing")
    return True


def engine_ok(dest, commit):
    return _checked(dest, commit, (), {"uv.lock", "pyproject.toml"}, {})


def fetch_engine(dest, remote, commit):
    _fetch(dest, remote, commit, ())
    engine_ok(dest, commit)


def backup_ok(dest, commit, patch_sha256):
    return _checked(dest, commit, SCRIPTS + EXPORT, {"restore.py", "store_export.py", *EXPORT[:2]},
                    _patched(dest, commit, patch_sha256))


def fetch_backup(dest, remote, commit, patch=None, patch_sha256=None):
    _require((patch is None) == (patch_sha256 is None), "patch and its digest are a pair")
    if patch is not None:
        _require(patch.is_file() and not patch.is_symlink() and _hash(patch) == patch_sha256,
                 "compact patch identity differs")
    _fetch(dest, remote, commit, SCRIPTS + EXPORT)
    if patch is not None:
        shutil.copyfile(patch, dest / ".git" / "rebuild.patch")
        for name, data in _patched(dest, commit, patch_sha256).items():
            (dest / name).write_bytes(data)
    backup_ok(dest, commit, patch_sha256)


def _runtime_identity(runtime, engine):
    manifest = hashlib.sha256()
    for root in (runtime / ".venv", runtime / "python"):
        _require(root.is_dir() and not root.is_symlink(), "runtime directory missing")
        for path in sorted(root.rglob("*")):
            if path.is_symlink():
                _require(path.resolve().is_relative_to(runtime.resolve()), "external runtime link")
                identity = ("link", os.readlink(path))
            elif path.is_dir():
                continue
            elif path.is_file():
                identity = (path.stat().st_mode, _hash(path))
            else:
                raise ValueError("unexpected runtime file")
            manifest.update(json.dumps([str(path.relative_to(runtime)), identity]).encode() + b"\n")
    return [_hash(engine / "uv.lock"), _hash(engine / "pyproject.toml"), manifest.hexdigest()]


def runtime_ok(runtime, engine):
    receipt = runtime / "installed.json"
    _require(not runtime.is_symlink() and not receipt.is_symlink() and json.loads(receipt.read_text()) ==
             _runtime_identity(runtime, engine), "runtime or lockfile changed")
    return True


def install(runtime, engine):
    _empty(runtime)
    _require(all((engine / f).is_file() and not (engine / f).is_symlink()
                 for f in ("uv.lock", "pyproject.toml")), "missing locked project")
    engine_ok(engine, _git(engine, "rev-parse", "--verify", "HEAD").stdout.decode().strip())
    runtime = runtime.resolve()
    uv = shutil.which("uv")
    _require(uv is not None, "uv unavailable")
    for name in ("home", "tmp"):
        (runtime / name).mkdir(mode=0o700)
    env = dict(HOME=str(runtime / "home"), TMPDIR=str(runtime / "tmp"), PATH=os.environ["PATH"],
               UV_PYTHON_INSTALL_DIR=str(runtime / "python"), UV_CACHE_DIR=str(runtime / "cache"),
               UV_PROJECT_ENVIRONMENT=str(runtime / ".venv"), UV_MANAGED_PYTHON="1",
               PYTHONDONTWRITEBYTECODE="1", OPENBLAS_NUM_THREADS="1")
    _cmd([uv, "python", "install", PYTHON], engine, env=env)
    _cmd([uv, "sync", "--frozen", "--extra", "dev", "--no-install-project", "--no-build",
          "--python", PYTHON], engine, env=env)
    py = runtime / ".venv/bin/python"
    _require(py.resolve().is_relative_to(runtime / "python"), "interpreter outside runtime")
    result = _cmd([str(py), "-IB", "-c", "import duckdb,platform; "
                   "print(platform.python_version(),duckdb.__version__)"], engine, env=env)
    _require(result.stdout.decode().strip() == f"{PYTHON} {DUCKDB}", "unexpected locked runtime")
    # The publisher's isolated capture child ignores PYTHONDONTWRITEBYTECODE.
    # Materialize its interpreter and stdlib caches before sealing every byte.
    _cmd([str(py), "-I", "-c", "import hashlib,json,os,sys; "
          "json.dumps(hashlib.sha256(b'').hexdigest())"], engine, env=env)
    (runtime / "installed.json").write_text(json.dumps(_runtime_identity(runtime, engine)))
