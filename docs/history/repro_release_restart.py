"""Kill the release orchestrator after every receipt/state write on a disposable fake host."""
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from tests import test_release_deploy as t


class Operations(t.FakeOperations):
    def __init__(self, store):
        super().__init__(store)
        self.head_file = store.directory.parent / "checkout-head"
        if self.head_file.exists():
            self.head = self.head_file.read_text()

    def switch_source(self, state):
        result = super().switch_source(state)
        self.head_file.write_text(self.head)
        return result

    def restore_source(self, state):
        result = super().restore_source(state)
        self.head_file.write_text(self.head)
        return result


def run(root, cut, retry=False):
    store = t.release_deploy.StateStore(root / "state")
    ops = Operations(store)
    deployment = t.release_deploy.ReleaseDeployment(store, ops)
    real = t.release_deploy._atomic_json
    count = 0
    def atomic(path, value):
        nonlocal count
        real(path, value)
        count += 1
        label = value.get("phase") if path == store.state_path else value["status"]
        if cut == 0 or count == cut:
            print(count, path.stem, label, flush=True)
        if count == cut:
            os.kill(os.getpid(), signal.SIGKILL)
    t.release_deploy._atomic_json = atomic
    repo = root / "repo"
    db = repo / "fixture.duckdb"
    if not retry:
        repo.mkdir()
        db.write_bytes(b"synthetic")
    phase = store.load().phase if retry else None
    if phase in (None, "preparing"):
        t.prepare((deployment, ops, repo, db))
        phase = store.load().phase
    if phase in ("prepared", "applying"):
        deployment.apply(execute=True, approve_plan=None)
        phase = store.load().phase
    if phase in ("applied", "verifying"):
        deployment.verify(execute=True)
    assert store.load().phase == "verified" and ops.head == t.NEW_SHA


def matrix():
    def invoke(root, cut, retry=False):
        return subprocess.run([sys.executable, __file__, str(root), str(cut),
                               str(int(retry))], capture_output=True, text=True, timeout=30)
    with tempfile.TemporaryDirectory() as scratch:
        base = invoke(scratch, 0)
        assert base.returncode == 0, base.stderr
        count = int(base.stdout.splitlines()[-1].split()[0])
    failed = 0
    for cut in range(1, count + 1):
        with tempfile.TemporaryDirectory() as root:
            first = invoke(root, cut)
            assert first.returncode == -signal.SIGKILL, first.stderr
            retry = invoke(root, -1, True)
            msg = "verified" if not retry.returncode else retry.stderr.splitlines()[-1]
            print(first.stdout.strip(), "->", msg, flush=True)
            failed += bool(retry.returncode)
    print("boundaries", count, "nonresumable", failed)
    return int(bool(failed))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.exit(matrix())
    run(Path(sys.argv[1]), int(sys.argv[2]), bool(int(sys.argv[3])))
