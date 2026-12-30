"""Run explicitly with pytest. Every Git repository and service in this drill is a fixture."""
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tests import test_auto_deploy as t

pytest_plugins = ("tests.test_auto_deploy",)


def kill_child(host, target, stage):
    root = Path(t.__file__).resolve().parents[1]
    result = subprocess.run([sys.executable, __file__, str(host["tmp"]), target, stage],
                            cwd=root, env={**os.environ, "PYTHONPATH": str(root)}, timeout=30)
    assert result.returncode == -signal.SIGKILL


def child(tmp, target, stage):
    tmp = Path(tmp)
    fake = t._deployer({"tmp": tmp, "live": tmp / "live"}, green={target})
    run = fake.run
    fake.ops._wait_health = lambda: ({}, {})
    fake.post_ok = stage != "rollback"

    def interrupt(argv, **kwargs):
        result = run(argv, **kwargs)
        args = [s for s in argv if s != "--no-optional-locks"]
        if not result.returncode and (
            (stage == "clone" and args[:2] == ["git", "clone"])
            or (stage == "reset" and args[:2] == ["git", "reset"])
            or (stage == "pick" and args[:2] == ["git", "cherry-pick"])
        ):
            os.kill(os.getpid(), signal.SIGKILL)
        return result

    fake.run = interrupt
    decision = fake.decide(execute=True)
    if stage == "rollback" and decision.label == "rolled-back":
        os.kill(os.getpid(), signal.SIGKILL)


def test_interrupted_mirror_preparation(host):
    target = t._push(host, "green change", {"new.py": "pass\n"})
    kill_child(host, target, "clone")
    assert t._deployer(host, green={target}).decide(execute=True).outcome == "deployed"


@pytest.mark.parametrize("where", ["reset", "pick"])
def test_recovery_of_recovery(host, where):
    good = t._git(host["live"], "rev-parse", "HEAD")
    target = t._push(host, "next", {"new.py": "pass\n"})
    t._git(host["live"], "pull", "-q", "--ff-only", "origin", "main")
    t._deployer(host).save_state(last_good_sha=good, in_flight={
        "previous": good, "moved": target, "families": [],
    })
    for name in ["first", "second"]:
        t._commit(host["live"], name, {f"data/{name}.txt": name})
    kill_child(host, target, where)
    retry = t._deployer(host, green={target})
    assert retry.decide(execute=True).outcome == "recovered"
    assert (host["live"] / "data/second.txt").is_file(), "lost second data commit in checkout"


def test_rollback_refusal_is_remembered(host):
    target = t._push(host, "bad target", {"new.py": "pass\n"})
    kill_child(host, target, "rollback")
    retry = t._deployer(host, green={target})
    with pytest.raises(t.auto_deploy.Stop, match="skipped:refused-target"):
        retry.decide(execute=True)


if __name__ == "__main__":
    child(*sys.argv[1:])
