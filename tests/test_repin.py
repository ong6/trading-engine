"""tools/repin.py writes the next registration revision mechanically, or refuses."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from engine.lib.provenance import canonical_sha256
from tools import repin

ROOT = Path(__file__).resolve().parents[1]
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
SECTOR_OLD = "a" * 64
REASON_24 = (
    "Revision 24 after deployed revision 23: the league step no longer treats P15 window marks "
    "for a session as that session being stepped. Sector v12 and XS v23 keep their contract "
    "versions and migrate only the literal deployed revision-23 digests; E1 v8 is unchanged. "
    "No admission gate, label rule, fetch limit, frozen statistic, strategy, model, schedule or "
    "retained outcome is tuned. The deployed revision-20 model amendment and revision-21 to "
    "revision-23 collection, storage and recovery behavior remain in force.")

MODULE = '''import hashlib
import json
import os
import sys
from pathlib import Path

RUNTIME_CONTRACT_VERSION = {version}
SUPERSEDED_RUNTIME_CONTRACT_SHA256 = '{superseded}'
EXPECTED_RUNTIME_CONTRACT_SHA256 = (
    "{expected}"
)
RUNTIME_CONTRACT_FILES = ('{closure}', '{module}')
# The deployed code identity of this same contract version (revision 1, installed
# 2026-01-01). Revision 2 changes something unrelated;
# it does not change what the pair computes.
AMENDED_RUNTIME_CONTRACT_SHA256 = '{amended}'
{amended_files}

def _runtime_contract_sha256(root=Path(__file__).resolve().parents[1]):
    # Like the real modules, the closure covers this file with its expected digest masked.
    own = (root / '{module}').read_bytes().replace(
        EXPECTED_RUNTIME_CONTRACT_SHA256.encode(), b"<EXPECTED>")
    other = b"".join((root / p).read_bytes() for p in RUNTIME_CONTRACT_FILES
                     if p not in ('{module}', '{closure}'))
    return hashlib.sha256((root / '{closure}').read_bytes() + own + other).hexdigest()


if __name__ == "__main__":
    report = Path(os.environ["TRADING_ENGINE_DATA_DIR"]) / "{report_rel}"
    payload = json.loads(report.read_text())
    frozen = payload["frozen_runtime"] if "frozen_runtime" in payload else payload
    frozen["runtime_contract_sha256"] = _runtime_contract_sha256()
    if os.environ.get("REHEARSAL_TAMPER"):
        payload["status"] = "CONTINUE"
    report.write_text(json.dumps(payload))
    sys.exit(0)
'''


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True).stdout.strip()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _module(family: repin.Family, digest: str) -> str:
    closure = f"sim/{family.key}_closure.py"
    files = "AMENDED_RUNTIME_CONTRACT_FILES = (\n    'engine/old.py',\n)"
    return MODULE.format(version=7, superseded="c" * 64, expected=digest, closure=closure,
                         module=family.path,
                         amended=SECTOR_OLD, amended_files=files,
                         report_rel=str(Path(family.report).relative_to("data")))


def _report(family: repin.Family, digest: str, status: str = "ACCUMULATING") -> dict:
    identity = {"runtime_contract_version": 7, "runtime_contract_sha256": digest,
                "runtime_contract_files": [f"sim/{family.key}_closure.py"]}
    if family.frozen_key:
        return {"status": status, "frozen_runtime": identity}
    return identity


def _registration(repo: Path, files: list[str], revision: int, reason: str) -> dict:
    payload = {
        "books": {"config_sha256": "x"},
        "code_identity": {"files": {path: _sha(repo / path) for path in files},
                          "source_commit": ""},
        "registration_revision": revision,
        "revision_reason": reason,
        "schema_version": 1,
    }
    return payload


def _seal(repo: Path, payload: dict) -> None:
    payload.pop("registration_sha256", None)
    payload["registration_sha256"] = canonical_sha256(payload)
    _write(repo, repin.REGISTRATION, json.dumps(payload, indent=2) + "\n")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    repo = tmp_path / "engine"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write(repo, "engine/__init__.py", "")
    _write(repo, "farm/__init__.py", "")
    _write(repo, "sim/pinned.py", "VALUE = 1\n")
    for family in repin.FAMILIES:
        _write(repo, f"sim/{family.key}_closure.py", f"# {family.key} v1\n")
        _write(repo, family.path, _module(family, "e" * 64))
        digest = repin.closure_digest(repo, family)
        _write(repo, family.path, _module(family, digest))
        _write(repo, family.report, json.dumps(_report(family, digest), indent=2))
        fixture = _report(family, SECTOR_OLD)
        _write(repo, family.fixture, json.dumps(
            fixture.get("frozen_runtime", fixture), indent=2) + "\n")
    _write(repo, repin.XS_TEST, f'def test_revision2_migration_requires_literal_revision1_'
           f'predecessor():\n    assert "{SECTOR_OLD}"\n')
    _write(repo, repin.REGISTRATION_TEST,
           '    assert registration["registration_revision"] == 1\n'
           '    assert registration["revision_reason"] == "first"\n')
    _commit(repo, "code")
    pinned = ["sim/pinned.py", *(family.path for family in repin.FAMILIES),
              *(f"sim/{family.key}_closure.py" for family in repin.FAMILIES)]
    payload = _registration(repo, pinned, 1, "first")
    payload["code_identity"]["source_commit"] = _git(repo, "rev-parse", "HEAD")
    _seal(repo, payload)
    _commit(repo, "register revision 1")
    _git(repo, "tag", "deployed")
    return repo


def _plan(repo: Path, sentence: str | None = "the change is safe.") -> repin.Plan:
    return repin.plan(repo, "deployed", sentence, derived_check=lambda _root: None)


def _reason(tmp_path: Path, text: str = "the nightly no longer pulls code.") -> Path:
    path = tmp_path / "reason.txt"
    path.write_text(text + "\n")
    return path


def test_current_checkout_needs_nothing(repo):
    assert not _plan(repo).needed


def test_pinned_change_writes_the_next_revision(repo, tmp_path, monkeypatch):
    _write(repo, "sim/pinned.py", "VALUE = 2\n")
    code = _commit(repo, "change a pinned file")
    monkeypatch.setattr(repin, "_derived_identities", lambda _root: None)
    assert repin.main(["--root", str(repo), "--deployed", "deployed", "--check"]) == 2
    assert _git(repo, "rev-parse", "HEAD") == code

    assert repin.main(["--root", str(repo), "--deployed", "deployed",
                       "--reason-file", str(_reason(tmp_path))]) == 0
    registration = json.loads((repo / repin.REGISTRATION).read_text())
    recorded = registration.pop("registration_sha256")
    assert recorded == canonical_sha256(registration)
    assert registration["registration_revision"] == 2
    assert registration["code_identity"]["source_commit"] == code
    assert registration["code_identity"]["files"]["sim/pinned.py"] == _sha(repo / "sim/pinned.py")
    assert registration["revision_reason"].startswith(
        "Revision 2 after deployed revision 1: the nightly no longer pulls code. "
        "E1 v7, sector v7 and XS v7 are unchanged. No admission gate")
    test = (repo / repin.REGISTRATION_TEST).read_text()
    assert '== 2\n' in test and json.dumps(registration["revision_reason"]) in test
    assert list(json.loads((repo / repin.REGISTRATION).read_text())) == [
        "books", "code_identity", "registration_revision", "revision_reason", "schema_version",
        "registration_sha256"]
    assert _git(repo, "status", "--porcelain") == ""
    assert repin.main(["--root", str(repo), "--deployed", "deployed", "--check"]) == 0


def test_closure_change_accepts_the_published_identity_first(repo):
    sector = next(family for family in repin.FAMILIES if family.key == "sector")
    published = json.loads((repo / sector.report).read_text())["frozen_runtime"]
    _write(repo, "sim/sector_closure.py", "# sector v2\n")
    _commit(repo, "change the sector closure")
    result = _plan(repo)
    assert result.changed_families == ["sector"]
    assert sorted(result.contract_edits) == [sector.path, sector.fixture]
    commits = repin.apply(repo, result)
    assert len(commits) == 2
    module = (repo / sector.path).read_text()
    assert f'"{repin.closure_digest(repo, sector)}"' in module  # what the module itself computes
    assert f"AMENDED_RUNTIME_CONTRACT_SHA256 = '{published['runtime_contract_sha256']}'" in module
    assert "AMENDED_RUNTIME_CONTRACT_FILES = (\n    'sim/sector_closure.py',\n)" in module
    assert "(revision 1, installed\n# " in module
    assert "Revision 2 changes code inside this closure;\n" in module
    fixture = json.loads((repo / sector.fixture).read_text())
    assert fixture["runtime_contract_sha256"] == published["runtime_contract_sha256"]
    registration = json.loads((repo / repin.REGISTRATION).read_text())
    assert registration["code_identity"]["source_commit"] == commits[0]
    assert "Sector v7 keeps its contract version and migrates only the literal deployed " \
           "revision-1 digest; E1 v7 and XS v7 are unchanged." in registration["revision_reason"]
    assert not _plan(repo, None).needed


@pytest.mark.parametrize("synced", [SECTOR_OLD, "d" * 64], ids=["one behind", "two behind"])
def test_a_second_revision_before_the_data_sync_names_the_deployed_identity(repo, synced):
    """[2026-12-23, revisions 36 and 37.] Each deploy migrated the live reports; the committed ones
    still showed revision 34, and that identity was named as the predecessor."""
    deployed = {}
    for family in repin.FAMILIES:
        deployed[family.key] = repin.closure_digest(repo, family)
        _write(repo, family.report, json.dumps(_report(family, synced), indent=2))
        _write(repo, f"sim/{family.key}_closure.py", f"# {family.key} v1\n")
    _commit(repo, "deployed, its migrated reports not synced yet")
    _git(repo, "tag", "-f", "deployed")
    assert not _plan(repo, None).contract_edits
    for family in repin.FAMILIES:
        _write(repo, f"sim/{family.key}_closure.py", f"# {family.key} v2\n")
    _commit(repo, "change every closure again the same day")
    result = _plan(repo)
    assert result.changed_families == [family.key for family in repin.FAMILIES]
    for family in repin.FAMILIES:
        assert repin._literal(result.contract_edits[family.path],
                              "AMENDED_RUNTIME_CONTRACT_SHA256") == deployed[family.key]
        assert json.loads(result.contract_edits[family.fixture])[
            "runtime_contract_sha256"] == deployed[family.key]


def test_one_pass_converges_when_every_closure_changed(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(repin, "_derived_identities", lambda _root: None)
    for revision in (2, 3):
        deployed = _git(repo, "rev-parse", "HEAD")
        expected = {f.path: repin.closure_digest(repo, f) for f in repin.FAMILIES}
        for f in repin.FAMILIES:
            _write(repo, f"sim/{f.key}_closure.py", f"# {f.key} v{revision}\n")
        source = _commit(repo, "change every closure")
        argv = ["--root", str(repo), "--deployed", deployed]
        assert repin.main([*argv, "--reason-file", str(_reason(tmp_path))]) == 0
        head = _git(repo, "rev-parse", "HEAD")
        assert _git(repo, "rev-list", "--count", f"{source}..{head}") == "2"
        assert json.loads((repo / repin.REGISTRATION).read_text())["registration_revision"] == revision
        for f in repin.FAMILIES:
            text = (repo / f.path).read_text()
            assert repin._literal(text, "AMENDED_RUNTIME_CONTRACT_SHA256") == expected[f.path]
            assert repin._literal(text, "EXPECTED_RUNTIME_CONTRACT_SHA256") == repin.closure_digest(repo, f)
        assert repin.main([*argv, "--check"]) == 0
        assert repin.main(argv) == 0
        assert _git(repo, "rev-parse", "HEAD") == head and not _git(repo, "status", "--porcelain")


def test_xs_closure_change_updates_the_literal_predecessor_test(repo):
    _write(repo, "sim/xs_closure.py", "# xs v2\n")
    _commit(repo, "change the xs closure")
    result = _plan(repo)
    assert result.changed_families == ["xs"]
    test = result.contract_edits[repin.XS_TEST]
    assert "def test_revision2_migration_requires_literal_revision1_predecessor(" in test
    published = json.loads((repo / "data/reports/forward/xs_momentum_12_1.json").read_text())
    assert published["frozen_runtime"]["runtime_contract_sha256"] in test


@pytest.mark.parametrize("change, message", [
    (lambda repo: _write(repo, "engine/forward_review.py", (repo / "engine/forward_review.py")
                         .read_text().replace("RUNTIME_CONTRACT_VERSION = 7",
                                              "RUNTIME_CONTRACT_VERSION = 8")),
     "frozen constants changed: RUNTIME_CONTRACT_VERSION"),
    (lambda repo: _write(repo, "farm/experiment_runner.py", (repo / "farm/experiment_runner.py")
                         .read_text().replace("SUPERSEDED_RUNTIME_CONTRACT_SHA256 = 'c",
                                              "SUPERSEDED_RUNTIME_CONTRACT_SHA256 = 'd")),
     "SUPERSEDED_RUNTIME_CONTRACT_SHA256"),
    (lambda repo: _seal(repo, {**json.loads((repo / repin.REGISTRATION).read_text()),
                               "books": {"config_sha256": "y"}}),
     "registered values changed since deployed: books"),
])
def test_refuses_registered_value_changes(repo, change, message):
    change(repo)
    _commit(repo, "tamper")
    with pytest.raises(repin.Refused, match=message):
        _plan(repo)


def _manifest(repo, family, files, extra=""):
    path = repo / family.path
    old = repin._literal(path.read_text(), "RUNTIME_CONTRACT_FILES")
    line = f"RUNTIME_CONTRACT_FILES = {old!r}"
    assert line in path.read_text()
    path.write_text(path.read_text().replace(line, f"RUNTIME_CONTRACT_FILES = {files!r}") + extra)


def _replay_guard(repo):
    _write(repo, "sim/session_replay.py", """from engine import forward_review, xs_forward_review

MONITOR_READERS = {
    'engine.forward_review': ('sim/session_replay.py',),
    'engine.xs_forward_review': ('sim/session_replay.py',),
}

def run():
    from importlib import import_module
    for module, required in MONITOR_READERS.items():
        monitor = import_module(module)
        for path in required:
            if path not in monitor.RUNTIME_CONTRACT_FILES:
                raise ValueError("replay reader not in approved runtime closure")
""")


@pytest.mark.parametrize("consumer_key", ["sector", "xs", "cycle"])
def test_plan_uses_final_bytes_of_any_manifest_peer(repo, consumer_key):
    sector, xs = repin.FAMILIES[1:]
    for consumer, dependency in ((sector, xs), (xs, sector)):
        if consumer_key in (consumer.key, "cycle"):
            old = repin._literal((repo / consumer.path).read_text(), "RUNTIME_CONTRACT_FILES")
            _manifest(repo, consumer, (*old, dependency.path),
                      f"\nimport {dependency.module}\n")
    for f in (sector, xs):
        _write(repo, f"sim/{f.key}_closure.py", "# revised input\n")
    head = _commit(repo, "record the peer dependency")
    if consumer_key == "cycle":
        with pytest.raises(repin.Refused, match="cycl"):
            _plan(repo)
        assert _git(repo, "rev-parse", "HEAD") == head and not _git(repo, "status", "--porcelain")
        return
    assert len(repin.apply(repo, _plan(repo))) == 2
    for f in (sector, xs):
        expected = repin._literal((repo / f.path).read_text(), "EXPECTED_RUNTIME_CONTRACT_SHA256")
        assert repin.closure_digest(repo, f) == expected
    assert not _plan(repo, None).needed


@pytest.mark.parametrize("key", ["sector", "xs"])
def test_manifest_additions_record_the_readers_and_reason(repo, key):
    family = next(f for f in repin.FAMILIES if f.key == key)
    old = repin._literal((repo / family.path).read_text(), "RUNTIME_CONTRACT_FILES")
    inputs, replay = "engine/inputs.py", "sim/session_replay.py"
    _write(repo, inputs, "# Dated inputs.\n")
    _write(repo, "engine/reader.py", "from engine import inputs\n")
    _replay_guard(repo)
    _manifest(repo, family, (inputs, old[0], replay, *old[1:]), "\nfrom engine import reader\n")
    _commit(repo, "add the transitive and replay readers")
    sentence = "Record the dated inputs and their replay reader."
    result = _plan(repo, sentence)
    assert result.changed_families == [key]
    repin.apply(repo, result)
    reason = json.loads((repo / repin.REGISTRATION).read_text())["revision_reason"]
    assert sentence in reason and inputs in reason and replay in reason
    assert not _plan(repo, None).needed


def test_manifest_accepts_e1_reader_imported_by_a_registered_member(repo):
    family = next(f for f in repin.FAMILIES if f.key == "e1")
    member, monitor = repin._literal((repo / family.path).read_text(), "RUNTIME_CONTRACT_FILES")
    _write(repo, "engine/inputs.py", "# Dated inputs.\n")
    _write(repo, member, "from engine import inputs\n")
    _manifest(repo, family, (member, monitor, "engine/inputs.py"))
    _commit(repo, "pin the input of a registered member")
    result = _plan(repo, "Record the confirmed dependency.")
    assert result.changed_families == ["e1"]
    repin.apply(repo, result)
    assert "engine/inputs.py" in json.loads((repo / repin.REGISTRATION).read_text())["revision_reason"]
    assert not _plan(repo, None).needed


@pytest.mark.parametrize("change", ["remove", "reorder"])
def test_manifest_refresh_keeps_previously_registered_additions_even_with_a_reason(repo, change):
    family = next(f for f in repin.FAMILIES if f.key == "sector")
    old = repin._literal((repo / family.path).read_text(), "RUNTIME_CONTRACT_FILES")
    added = ("engine/inputs.py", "engine/reader.py")
    for path in added:
        _write(repo, path, "# Dated inputs.\n")
    _manifest(repo, family, (*old, *added), "\nfrom engine import inputs, reader\n")
    _commit(repo, "add two readers")
    repin.apply(repo, _plan(repo, "Record both new readers."))
    keep = added[1:] if change == "remove" else tuple(reversed(added))
    _manifest(repo, family, (*old, *keep))
    head = _commit(repo, "modify a previously registered addition")
    with pytest.raises(repin.Refused):
        _plan(repo, "Record the latest review.")
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("target,old,new", [
    ("sector", SECTOR_OLD, "b" * 64),
    ("sector", "'engine/old.py'", "'engine/different.py'"),
    ("e1", SECTOR_OLD, "b" * 64),
], ids=["amended-digest", "amended-files", "other-monitor"])
def test_manifest_addition_cannot_edit_any_predecessor(repo, target, old, new):
    family = next(f for f in repin.FAMILIES if f.key == "sector")
    path = repo / family.path
    files = repin._literal(path.read_text(), "RUNTIME_CONTRACT_FILES")
    _write(repo, "engine/inputs.py", "# Dated inputs.\n")
    _manifest(repo, family, (*files, "engine/inputs.py"), "\nfrom engine import inputs\n")
    path = repo / next(f.path for f in repin.FAMILIES if f.key == target)
    assert old in path.read_text()
    path.write_text(path.read_text().replace(old, new))
    head = _commit(repo, "stage a reader with an altered predecessor")
    with pytest.raises(repin.Refused):
        _plan(repo)
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("change", [
    "remove", "reorder", "duplicate", "unreachable", "missing", "other-constant",
    "replay-text-only", "replay-does-not-check-e1",
])
def test_manifest_refusals_write_nothing(repo, change):
    key = "e1" if change == "replay-does-not-check-e1" else "sector"
    family = next(f for f in repin.FAMILIES if f.key == key)
    a, b = repin._literal((repo / family.path).read_text(), "RUNTIME_CONTRACT_FILES")
    name = "engine/inputs.py"
    _write(repo, name, "# Dated inputs.\n")
    extra = "\nfrom engine import inputs\n"
    files = (a, name, b)
    if change == "remove":
        files = (name, b)
    elif change == "reorder":
        files = (b, name, a)
    elif change == "duplicate":
        files = (a, name, name, b)
    elif change == "unreachable":
        extra = ""
    elif change == "missing":
        files = (a, "engine/absent.py", b)
    elif change == "other-constant":
        extra += "EXTRA_LIMIT = 9\n"
    elif change.startswith("replay-"):
        files = (a, "sim/session_replay.py", b)
        if key == "e1":
            _replay_guard(repo)
        else:
            _write(repo, "sim/session_replay.py", '"""sim/session_replay.py"""\n')
    _manifest(repo, family, files, extra)
    head = _commit(repo, "stage a disallowed membership transition")
    with pytest.raises(repin.Refused):
        _plan(repo)
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "status", "--porcelain") == ""


def test_new_manifest_addition_needs_a_reason_even_in_an_undeployed_revision(repo):
    _write(repo, "sim/pinned.py", "VALUE = 2\n")
    _commit(repo, "change a registered file")
    repin.apply(repo, _plan(repo, "Record the earlier change."))
    family = next(f for f in repin.FAMILIES if f.key == "sector")
    old = repin._literal((repo / family.path).read_text(), "RUNTIME_CONTRACT_FILES")
    _write(repo, "engine/inputs.py", "# Dated inputs.\n")
    _manifest(repo, family, (*old, "engine/inputs.py"), "\nfrom engine import inputs\n")
    head = _commit(repo, "add another reader")
    with pytest.raises(repin.Refused, match="reason"):
        _plan(repo, None)
    assert _git(repo, "rev-parse", "HEAD") == head


def test_refuses_an_invalid_published_report(repo):
    _write(repo, "data/reports/forward/sector_momentum.json", json.dumps(
        {"status": "INVALID", "frozen_runtime": {}}))
    _commit(repo, "invalid report")
    _git(repo, "tag", "-f", "deployed")
    with pytest.raises(repin.Refused, match="sector report at deployed is INVALID"):
        _plan(repo)


def test_refuses_when_derived_identities_fail_and_writes_nothing(repo, tmp_path, monkeypatch):
    _write(repo, "sim/pinned.py", "VALUE = 3\n")
    head = _commit(repo, "change")

    def failing(_root):
        raise repin.Refused("derived identities do not match the code")

    monkeypatch.setattr(repin, "_derived_identities", failing)
    assert repin.main(["--root", str(repo), "--deployed", "deployed",
                       "--reason-file", str(_reason(tmp_path))]) == 2
    assert _git(repo, "rev-parse", "HEAD") == head and _git(repo, "status", "--porcelain") == ""


def test_refuses_a_dirty_tree_and_a_missing_reason(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(repin, "_derived_identities", lambda _root: None)
    _write(repo, "sim/pinned.py", "VALUE = 4\n")
    assert repin.main(["--root", str(repo), "--deployed", "deployed"]) == 2
    _commit(repo, "change")
    with pytest.raises(repin.Refused, match="needs --reason-file"):
        _plan(repo, None)
    with pytest.raises(repin.Refused, match="one sentence"):
        repin.read_sentence(_reason(tmp_path, 'no full stop "quoted"'))


def test_reason_template_reproduces_the_revision_24_form():
    sentence = ("the league step no longer treats P15 window marks for a session as that "
                "session being stepped.")
    versions = {"e1": 8, "sector": 12, "xs": 23}
    assert repin.reason_text(24, 23, sentence, versions, ["sector", "xs"]) == REASON_24


def test_rehearsal_allows_only_runtime_identity_changes(repo, tmp_path, monkeypatch):
    engine_root = tmp_path / "live"
    (engine_root / "store/snapshots").mkdir(parents=True)
    (engine_root / "store/snapshots/market-20261101T000000Z.duckdb").write_bytes(b"")
    (engine_root / "data/reports/forward").mkdir(parents=True)
    sector = next(family for family in repin.FAMILIES if family.key == "sector")
    published = repo / sector.report
    (engine_root / sector.report).write_text(published.read_text())
    _write(repo, "sim/sector_closure.py", "# sector v2\n")
    result = repin.rehearse(repo, ["sector"], engine_root)
    assert result["families"] == ["sector"]
    assert (engine_root / sector.report).read_text() == published.read_text()
    monkeypatch.setenv("REHEARSAL_TAMPER", "1")
    with pytest.raises(repin.Refused, match="sector rehearsal changed status"):
        repin.rehearse(repo, ["sector"], engine_root)
    assert repin.rehearse(repo, [], engine_root)["families"] == []


@pytest.mark.slow  # about 15 s each: a shared clone, closure digests and one registration test
@pytest.mark.parametrize("pinned, sentence", [
    ("8a0d9baf504bb29a2bb5a0f5a4cfa5aa6b261b1b", True),   # revision 25 itself
    ("7698eb2f2ed1d1668c22eb537a3f301c681c14aa", False),  # a refresh keeping revision 25
])
def test_reproduces_revision_25_byte_for_byte(tmp_path, monkeypatch, pinned, sentence):
    deployed = "4534a88acfb8a03fc089c0b8c3f6033fd6c80635"
    for commit in (pinned, deployed):
        if subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=ROOT,
                          capture_output=True).returncode:
            pytest.skip("revision-25 history is not in this checkout")
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(ROOT), str(clone)],
                   check=True)
    _git(clone, "checkout", "-q", f"{pinned}^")
    argv = ["--root", str(clone), "--deployed", deployed]
    if sentence:
        reason = json.loads(_git(clone, "show", f"{pinned}:{repin.REGISTRATION}"))[
            "revision_reason"]
        text = reason.split(": ", 1)[1].split(" E1 v8, sector v12")[0]
        argv += ["--reason-file", str(_reason(tmp_path, text))]
    assert repin.main(argv) == 0
    assert _git(clone, "diff", pinned, "HEAD", "--stat") == ""


def test_refresh_within_an_undeployed_revision_keeps_number_and_reason(repo, tmp_path,
                                                                        monkeypatch):
    monkeypatch.setattr(repin, "_derived_identities", lambda _root: None)
    _write(repo, "sim/pinned.py", "VALUE = 5\n")
    _commit(repo, "first change")
    assert repin.main(["--root", str(repo), "--deployed", "deployed",
                       "--reason-file", str(_reason(tmp_path))]) == 0
    reason = json.loads((repo / repin.REGISTRATION).read_text())["revision_reason"]
    _write(repo, "sim/pinned.py", "VALUE = 6\n")
    fix = _commit(repo, "a fix inside the same batch")
    assert repin.main(["--root", str(repo), "--deployed", "deployed"]) == 0
    registration = json.loads((repo / repin.REGISTRATION).read_text())
    assert registration["registration_revision"] == 2
    assert registration["revision_reason"] == reason
    assert registration["code_identity"]["source_commit"] == fix
    assert _git(repo, "diff", "--name-only", "HEAD~1", "HEAD").split() == [repin.REGISTRATION]


def _stage_rule_versions(repo):
    calendar = "engine/p15_calendar.py"
    _write(repo, calendar, '"""Inactive setup:\nPROSPECTIVE_RULES_FROM = None\n"""\n'
                           "PROSPECTIVE_RULES_FROM = None\n")
    registration = json.loads((repo / repin.REGISTRATION).read_text())
    registration["code_identity"]["files"][calendar] = _sha(repo / calendar)
    _seal(repo, registration)
    for f in repin.FAMILIES[1:]:
        old = repin._literal((repo / f.path).read_text(), "RUNTIME_CONTRACT_FILES")
        _manifest(repo, f, (*old, calendar), "\nfrom engine import p15_calendar\n")
    return _commit(repo, "include the inactive rule versions")


def test_prospective_rule_activation_is_explicit_and_immutable(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(repin, "_derived_identities", lambda _root: None)
    source = _stage_rule_versions(repo)
    argv = ["--root", str(repo), "--deployed", "deployed"]
    reason = ["--reason-file", str(_reason(tmp_path))]
    day = (datetime.now(timezone.utc).date() + timedelta(days=10)).isoformat()
    select = ["--activate-rules-on", day]
    path = repo / "engine/p15_calendar.py"
    assert repin.main([*argv, *select, "--check"]) == 2
    assert _git(repo, "rev-parse", "HEAD") == source
    assert repin.main([*argv, *select]) == 2
    assert repin.main([*argv, *reason]) == 0
    assert repin._literal(path.read_text(), "PROSPECTIVE_RULES_FROM") is None
    assert repin.main([*argv, *select, *reason]) == 0
    head = _git(repo, "rev-parse", "HEAD")
    assert repin._literal(path.read_text(), "PROSPECTIVE_RULES_FROM") == day
    reg = json.loads((repo / repin.REGISTRATION).read_text())
    assert day in reg["revision_reason"] and "v2" in reg["revision_reason"]
    for f in repin.FAMILIES[1:]:
        assert repin.closure_digest(repo, f) == repin._literal((repo / f.path).read_text(),
                                                              "EXPECTED_RUNTIME_CONTRACT_SHA256")
    assert repin.main([*argv, "--check"]) == repin.main([*argv, *select, "--check"]) == 0
    assert repin.main([*argv, "--activate-rules-on", "2099-12-31", *reason]) == 2
    assert _git(repo, "rev-parse", "HEAD") == head
    _write(repo, "engine/p15_calendar.py", "PROSPECTIVE_RULES_FROM = None\n")
    tampered = _commit(repo, "clear the scheduled date")
    assert repin.main([*argv, *reason]) == repin.main(["--root", str(repo), "--deployed", head,
                                                      *reason]) == 2
    assert _git(repo, "rev-parse", "HEAD") == tampered


def test_prospective_rules_refuse_backdating_and_manual_activation(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(repin, "_derived_identities", lambda _root: None)
    source = _stage_rule_versions(repo)
    today = datetime.now(timezone.utc).date()
    argv = ["--root", str(repo), "--deployed", "deployed", "--reason-file", str(_reason(tmp_path))]
    for day in (today, today - timedelta(days=1)):
        assert repin.main([*argv, "--activate-rules-on", day.isoformat()]) == 2
    assert _git(repo, "rev-parse", "HEAD") == source
    _write(repo, "engine/p15_calendar.py", 'PROSPECTIVE_RULES_FROM = "2099-12-31"\n')
    tampered = _commit(repo, "hand edit the rule date")
    assert repin.main(argv) == 2
    assert _git(repo, "rev-parse", "HEAD") == tampered


def test_activation_plan_that_crosses_utc_midnight_writes_nothing(repo, monkeypatch):
    source = _stage_rule_versions(repo)
    day = datetime.now(timezone.utc).date() + timedelta(days=1)
    result = repin.plan(repo, "deployed", "Record the rule boundary.", activate_rules_on=day,
                        derived_check=lambda _root: None)

    class NextDay(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.combine(day, datetime.min.time(), tzinfo=tz)

    monkeypatch.setattr(repin, "datetime", NextDay)
    with pytest.raises(repin.Refused, match="future"):
        repin.apply(repo, result)
    assert _git(repo, "rev-parse", "HEAD") == source and not _git(repo, "status", "--porcelain")
