#!/usr/bin/env python3
"""Write the next P15 registration revision for pinned-file changes that alter no registered value.

``python -m tools.repin [--root DIR] [--deployed REF] [--reason-file FILE] [--check]
[--activate-rules-on YYYY-MM-DD] [--rehearse]`` compares the checkout with the deployed revision ``REF`` (default: the SHA the
deployer recorded in its state file, else ``origin/main``) and writes at most two commits:

(b) only when a forward-record closure digest changed (E1, sector or XS): the new
    ``EXPECTED_RUNTIME_CONTRACT_SHA256``; ``AMENDED_RUNTIME_CONTRACT_SHA256``, the AMENDED file
    list and the "revision N, installed DATE" comment taken from the deployed predecessor's
    published report at ``REF``; the deployed-runtime test fixtures and the XS literal test.
(c) the registration: pinned file hashes, ``source_commit`` (the last commit touching a pinned
    file, after (b)), revision ``REF``'s plus one, ``revision_reason`` (boilerplate around the
    one sentence in ``--reason-file``) and ``registration_sha256``; plus the two literals in
    ``tests/test_p15_registration.py``. When the checkout already carries that undeployed
    revision, omitting ``--reason-file`` refreshes the pins and keeps its number and reason.

By default the prospective XS execution and P15 session rules stay inactive. An explicit
``--activate-rules-on`` records a future UTC date in their pinned source and revision reason.
Once registered the date cannot be changed. Existing rules still apply before that date.

It refuses (exit 2, nothing written) when the tree is dirty; when a registration key other
than the code identity, revision, reason and self-hash differs from ``REF``; when any
module-level constant of the three forward-record modules other than the expected and amended
identities changed (versions, migration text, config and profile hashes, baselines, kill
criteria). Forward file lists may only add reachable or replay-required readers, with the
additions recorded in the revision reason. It also refuses when a report at ``REF`` is INVALID or
when ``test_p15_registered_derived_identities_match_code`` fails. ``--check`` writes nothing and
exits 2 when a re-pin is needed, 0 when the checkout is already pinned.

``--rehearse`` runs the digest-only rehearsal: the changed families' ``--migrate-runtime-contract``
commands against the newest published snapshot (read-only) and a temporary copy of the live
``data/``, asserting that only runtime identity fields change in the reports.
"""
from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from engine.lib.provenance import canonical_sha256
from engine.lib.resources import write_text_atomic
from tools.affected_tests import import_closure

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRATION = "server/p15-registration.json"
REGISTRATION_TEST = "tests/test_p15_registration.py"
XS_TEST = "tests/test_xs_forward_review.py"
RULE_SOURCE = "engine/p15_calendar.py"
RULE_DATE = "PROSPECTIVE_RULES_FROM"
DERIVED_TEST = f"{REGISTRATION_TEST}::test_p15_registered_derived_identities_match_code"
DEPLOYER_STATE = Path.home() / ".local/state/trading-engine/auto-deploy/state.json"
DEFAULT_ENGINE_ROOT = Path.home() / "trading-engine"
REVISION_KEYS = {"code_identity", "registration_revision", "registration_sha256",
                 "revision_reason"}
MUTABLE_CONSTANTS = {"EXPECTED_RUNTIME_CONTRACT_SHA256", "AMENDED_RUNTIME_CONTRACT_SHA256",
                     "AMENDED_RUNTIME_CONTRACT_FILES"}
# Stands in for a module's own expected digest while the final digest is computed.
PENDING_DIGEST = hashlib.sha256(b"tools.repin pending closure digest").hexdigest()
BOILERPLATE = ("No admission gate, label rule, fetch limit, frozen statistic, strategy, model, "
               "schedule or retained outcome is tuned. The deployed revision-20 model amendment "
               "and revision-21 to revision-{deployed} collection, storage and recovery behavior "
               "remain in force.")


@dataclass(frozen=True)
class Family:
    key: str
    label: str
    module: str
    path: str
    report: str
    fixture: str
    frozen_key: str | None  # where the report keeps its runtime identity


FAMILIES = (
    Family("e1", "E1", "farm.experiment_runner", "farm/experiment_runner.py",
           "data/reports/experiments/e1-spy-monday-forward.json",
           "tests/fixtures/e1_deployed_runtime.json", None),
    Family("sector", "sector", "engine.forward_review", "engine/forward_review.py",
           "data/reports/forward/sector_momentum.json",
           "tests/fixtures/sector_momentum_deployed_frozen_runtime.json", "frozen_runtime"),
    Family("xs", "XS", "engine.xs_forward_review", "engine/xs_forward_review.py",
           "data/reports/forward/xs_momentum_12_1.json",
           "tests/fixtures/xs_momentum_12_1_deployed_frozen_runtime.json", "frozen_runtime"),
)
# Report fields a digest-only migration may change (dotted paths below the runtime identity).
IDENTITY_FIELDS = ("runtime_contract_sha256", "runtime_contract_files",
                   "signal_boundary.protocol_contract.runtime_contract_sha256")


class Refused(RuntimeError):
    """The checkout cannot be re-pinned mechanically."""


@dataclass
class Plan:
    deployed_ref: str
    deployed_revision: int
    revision: int
    changed_families: list[str] = field(default_factory=list)
    additions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    contract_edits: dict[str, str] = field(default_factory=dict)  # path -> new text
    registration_text: str | None = None
    reason: str | None = None
    rules_from: date | None = None

    @property
    def needed(self) -> bool:
        return bool(self.contract_edits or self.registration_text)


def git(root: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          check=False)
    if check and done.returncode:
        raise Refused(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout.strip() if done.returncode == 0 else ""


def _python(root: Path) -> str:
    venv = root / ".venv/bin/python"
    return str(venv) if venv.exists() else sys.executable


def _env(root: Path, **extra: str) -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1", **extra}


def default_deployed(root: Path, state_file: Path = DEPLOYER_STATE) -> str:
    """The deployer's recorded SHA when it is known here, else ``origin/main``."""
    try:
        sha = json.loads(state_file.read_text()).get("deployed_sha")
    except (OSError, ValueError, AttributeError):
        sha = None
    known = isinstance(sha, str) and subprocess.run(
        ["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=root, capture_output=True,
    ).returncode == 0
    return sha if known else "origin/main"


def _constants(text: str) -> dict[str, str]:
    """Module-level UPPER_CASE assignments, by name, as a structural dump of the value."""
    found = {}
    for node in ast.parse(text).body:
        targets = node.targets if isinstance(node, ast.Assign) else (
            [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value else [])
        for target in targets:
            if isinstance(target, ast.Name) and target.id.isupper():
                if target.id in found or isinstance(node, ast.AugAssign):
                    raise Refused(f"ambiguous module constant {target.id}")
                found[target.id] = ast.dump(node.value)
    return found


def _literal(text: str, name: str):
    for node in ast.parse(text).body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name):
            return ast.literal_eval(node.value)
    raise Refused(f"{name} is not a literal assignment")


def _replay_members(root: Path, family: Family) -> set[str]:
    """The same per-monitor requirements that replay.run enforces."""
    path = root / "sim/session_replay.py"
    if family.key not in ("sector", "xs") or not path.is_file():
        return set()
    try:
        paths = _literal(path.read_text(), "MONITOR_READERS")[family.module]
        if not isinstance(paths, tuple) or not all(isinstance(p, str) for p in paths):
            raise ValueError
    except (KeyError, TypeError, ValueError, SyntaxError) as exc:
        raise Refused(f"invalid replay reader declaration for {family.module}") from exc
    return set(paths)


def _manifest_additions(root: Path, family: Family, before: str, after: str) -> tuple[str, ...]:
    name = "RUNTIME_CONTRACT_FILES"
    try:
        old, new = (_literal(text, name) for text in (before, after))
        if not all(isinstance(seq, tuple) and all(isinstance(s, str) for s in seq)
                   for seq in (old, new)):
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise Refused(f"{family.path}: {name} must be a literal tuple of paths") from exc
    existing = set(old)
    if tuple(p for p in new if p in existing) != old or len(set(new)) != len(new):
        raise Refused(f"{family.path}: {name} removed, reordered or duplicated a file")
    additions = tuple(p for p in new if p not in existing)
    if not additions:
        return ()
    reachable = set(import_closure(old, root))
    required = _replay_members(root, family) if set(additions) - reachable else set()
    for p in additions:
        path = root / p
        if (p not in reachable | required or not path.is_file() or path.resolve() != path
                or not path.is_relative_to(root) or path.relative_to(root).as_posix() != p
                or not git(root, "ls-files", "--error-unmatch", "--", p, check=False)):
            raise Refused(f"{family.path}: {p!r} is not a tracked reachable or replay-required file")
    return additions


def closure_digest(root: Path, family: Family, edited: str | None = None, *,
                   peers: dict[str, str] | None = None) -> str:
    """The family's runtime-contract digest of the checkout's bytes, by its own code.

    With ``edited``, the digest the checkout will have once the family's module holds that
    text. The module hashes itself with only its expected digest masked, so ``edited`` must
    already carry the amended predecessor, and ``PENDING_DIGEST`` as its expected digest.
    Peer modules in the manifest are hashed verbatim, including their final expected digests.
    """
    script = f"import {family.module} as m; print(m._runtime_contract_sha256())"
    with tempfile.TemporaryDirectory(prefix="repin-closure-") as scratch:
        if edited is not None or peers:
            overlay = dict(peers or {})
            if edited is not None:
                overlay[family.path] = edited
            for name in _literal(edited or (root / family.path).read_text(), "RUNTIME_CONTRACT_FILES"):
                staged = Path(scratch) / name
                staged.parent.mkdir(parents=True, exist_ok=True)
                if name in overlay:
                    write_text_atomic(staged, overlay[name])
                else:
                    shutil.copyfile(root / name, staged)
            mask = f"m.EXPECTED_RUNTIME_CONTRACT_SHA256 = {PENDING_DIGEST!r}; " if edited else ""
            script = (f"import pathlib, {family.module} as m; {mask}"
                      f"print(m._runtime_contract_sha256(pathlib.Path({scratch!r})))")
        done = subprocess.run([_python(root), "-c", script], cwd=root, env=_env(root),
                              capture_output=True, text=True, check=False)
    if done.returncode or not re.fullmatch(r"[0-9a-f]{64}", done.stdout.strip()):
        raise Refused(f"{family.key} closure digest failed: {done.stderr.strip()[-400:]}")
    return done.stdout.strip()


def _report_identity(report: dict, family: Family) -> dict:
    return report[family.frozen_key] if family.frozen_key else report


def _deployed_identity(published: dict, module: str) -> dict:
    """The identity the live report carries once ``ref`` (with this module text) is deployed.

    A deploy migrates the live report, but git holds it only after the next nightly's data sync.
    Until then the report at ``ref`` shows an older digest, by one revision for each shipped since
    that sync, and the next revision would name a predecessor the store no longer has.
    """
    expected = _literal(module, "EXPECTED_RUNTIME_CONTRACT_SHA256")
    if published["runtime_contract_sha256"] == expected:
        return published
    return {**published, "runtime_contract_sha256": expected,
            "runtime_contract_files": list(_literal(module, "RUNTIME_CONTRACT_FILES"))}


def _install_date(root: Path, ref: str, family: Family, digest: str) -> str:
    """The UTC date the deployed digest first appeared at ``ref``: in the published report, or in
    the module when the report's migration is not synced yet."""
    done = subprocess.run(
        ["git", "log", "--reverse", "--date=format-local:%Y-%m-%d", "--format=%cd",
         f"-S{digest}", ref, "--", family.report, family.path],
        cwd=root, env={**os.environ, "TZ": "UTC"}, capture_output=True, text=True, check=False)
    dates = done.stdout.split()
    if done.returncode or not dates:
        raise Refused(f"no install date for the deployed {family.key} digest at {ref}")
    return dates[0]


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def reason_text(revision: int, deployed: int, sentence: str, versions: dict[str, int],
                changed: list[str]) -> str:
    named = {family.key: f"{family.label} v{versions[family.key]}" for family in FAMILIES}
    moved = [named[f.key] for f in FAMILIES if f.key in changed]
    still = [named[f.key] for f in FAMILIES if f.key not in changed]
    parts = []
    if moved:
        verb = (f"keep their contract versions and migrate only the literal deployed "
                f"revision-{deployed} digests" if len(moved) > 1 else
                f"keeps its contract version and migrates only the literal deployed "
                f"revision-{deployed} digest")
        parts.append(f"{_join(moved)} {verb}")
    if still:
        parts.append(f"{_join(still)} {'are' if len(still) > 1 else 'is'} unchanged")
    clause = "; ".join(parts) + "."
    clause = clause[0].upper() + clause[1:]
    return (f"Revision {revision} after deployed revision {deployed}: {sentence} {clause} "
            + BOILERPLATE.format(deployed=deployed))


def read_sentence(path: Path) -> str:
    sentence = " ".join(path.read_text().split())
    if not sentence or not sentence.endswith(".") or '"' in sentence:
        raise Refused("the reason file must hold one sentence ending in a full stop, no quotes")
    return sentence


def _dump(payload: dict) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _replace_once(text: str, pattern: str, replacement, label: str) -> str:
    updated, count = re.subn(pattern, replacement, text, count=1, flags=re.MULTILINE)
    if count != 1:
        raise Refused(f"cannot find {label}")
    return updated


def _module_edit(text: str, family: Family, computed: str, deployed: dict | None,
                 deployed_revision: int, revision: int, installed: str | None) -> str:
    text = _replace_once(
        text, r'^(EXPECTED_RUNTIME_CONTRACT_SHA256 = \(\n    ")[0-9a-f]{64}("\n\))',
        lambda m: m.group(1) + computed + m.group(2), f"{family.key} expected digest")
    if deployed is None:
        return text
    text = _replace_once(
        text, r"^(AMENDED_RUNTIME_CONTRACT_SHA256 = ')[0-9a-f]{64}(')",
        lambda m: m.group(1) + deployed["runtime_contract_sha256"] + m.group(2),
        f"{family.key} amended digest")
    if "AMENDED_RUNTIME_CONTRACT_FILES" in _constants(text):
        rendered = "".join(f"    '{name}',\n" for name in deployed["runtime_contract_files"])
        text = _replace_once(
            text, r"^AMENDED_RUNTIME_CONTRACT_FILES = \(\n(?:    '[^'\n]*',\n)*\)",
            lambda _m: f"AMENDED_RUNTIME_CONTRACT_FILES = (\n{rendered})",
            f"{family.key} amended file list")
    return _replace_once(
        text,
        r"^(# The deployed code identity of this same contract version \(revision )\d+"
        r"(, installed\n# )\d{4}-\d{2}-\d{2}(\)\. Revision )\d+ [^\n]*;$",
        lambda m: (f"{m.group(1)}{deployed_revision}{m.group(2)}{installed}{m.group(3)}"
                   f"{revision} changes code inside this closure;"),
        f"{family.key} deployed-identity comment")


def _replace_strings(value, old: str, new: str):
    if isinstance(value, dict):
        return {key: _replace_strings(item, old, new) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_strings(item, old, new) for item in value]
    return new if value == old else value


def _fixture_edit(text: str, deployed: dict) -> str:
    fixture = json.loads(text)
    fixture = _replace_strings(fixture, fixture["runtime_contract_sha256"],
                               deployed["runtime_contract_sha256"])
    fixture["runtime_contract_files"] = list(deployed["runtime_contract_files"])
    return json.dumps(fixture, indent=2) + "\n"


def _xs_test_edit(text: str, old: str, new: str, deployed_revision: int, revision: int) -> str:
    text = _replace_once(
        text, r"^def test_revision\d+_migration_requires_literal_revision\d+_predecessor\(",
        f"def test_revision{revision}_migration_requires_literal_revision"
        f"{deployed_revision}_predecessor(", "the XS literal-predecessor test")
    if old not in text:
        raise Refused("the XS literal-predecessor test does not cite the amended digest")
    return text.replace(old, new)


def _check_clean(root: Path, ignore: set[str]) -> None:
    dirty = [line[3:] for line in git(root, "status", "--porcelain",
                                      "--untracked-files=normal").splitlines()
             if line[3:] not in ignore]
    if dirty:
        raise Refused(f"uncommitted or untracked changes: {', '.join(dirty[:5])}")


def _derived_identities(root: Path) -> None:
    done = subprocess.run(
        [_python(root), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "0", DERIVED_TEST],
        cwd=root, env=_env(root), capture_output=True, text=True, check=False)
    if done.returncode:
        tail = "\n".join((done.stdout + done.stderr).splitlines()[-8:])
        raise Refused(f"derived identities do not match the code:\n{tail}")


def _rule_date(text: str) -> date | None:
    if RULE_DATE not in _constants(text):
        return None  # before the versioned implementation
    try:
        value = _literal(text, RULE_DATE)
        if value is None:
            return None
        day = date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError
        return day
    except (ValueError, TypeError) as exc:
        raise Refused("invalid prospective rule date") from exc


def _plan_rules(root: Path, result: Plan, current: dict, requested: date | None,
                sentence: str | None, check: bool) -> None:
    deployed = git(root, "show", f"{result.deployed_ref}:{RULE_SOURCE}", check=False)
    registered = (git(root, "show", f"{current['code_identity']['source_commit']}:{RULE_SOURCE}",
                      check=False) if current["registration_revision"] == result.revision else deployed)
    path = root / RULE_SOURCE
    text = path.read_text() if path.is_file() else ""
    prior, existing, candidate = map(_rule_date, (deployed, registered, text))
    if ((prior and existing != prior) or candidate != existing
            or (RULE_DATE in _constants(registered) and RULE_DATE not in _constants(text))):
        raise Refused("prospective rule date changed outside re-pin or after registration")
    result.rules_from = existing
    if not requested and not existing:
        return
    if RULE_DATE not in _constants(text) or RULE_SOURCE not in current["code_identity"]["files"]:
        raise Refused("prospective rules require their registered implementation")
    if any(RULE_SOURCE not in _literal((root / f.path).read_text(), "RUNTIME_CONTRACT_FILES")
           for f in FAMILIES if f.key in ("xs", "sector")):
        raise Refused("prospective rule selection is missing from a forward manifest")
    if existing:
        if requested and requested != existing:
            raise Refused("registered prospective rule date cannot move")
        return
    if requested <= datetime.now(timezone.utc).date():
        raise Refused("prospective rules require a future UTC activation date")
    if not check and not sentence:
        raise Refused("prospective rule activation needs --reason-file")
    lines = text.splitlines(keepends=True)
    assignment = next((n for n in ast.parse(text).body if isinstance(n, ast.Assign)
                       and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                       and n.targets[0].id == RULE_DATE), None)
    if assignment is None or lines[assignment.lineno - 1].rstrip("\n") != f"{RULE_DATE} = None":
        raise Refused("cannot locate the inactive rule-date assignment")
    lines[assignment.lineno - 1] = f'{RULE_DATE} = "{requested.isoformat()}"\n'
    result.contract_edits[RULE_SOURCE] = "".join(lines)
    result.rules_from = requested


def plan(root: Path, ref: str, sentence: str | None, *, check: bool = False,
         derived_check=None, activate_rules_on: date | None = None) -> Plan:
    """Validate the checkout against ``ref`` and compute every edit; writes nothing.

    ``check`` plans without a reason sentence (a placeholder stands in; nothing is written).
    """
    ref_sha = git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    before = json.loads(git(root, "show", f"{ref_sha}:{REGISTRATION}"))
    current = json.loads((root / REGISTRATION).read_text())
    moved = sorted(key for key in set(before) | set(current)
                   if key not in REVISION_KEYS and before.get(key) != current.get(key))
    if moved:
        raise Refused(f"registered values changed since {ref}: {', '.join(moved)}")
    deployed_revision = before["registration_revision"]
    revision = deployed_revision + 1
    if current["registration_revision"] > revision:
        raise Refused(f"revision {current['registration_revision']} is past {revision}")
    result = Plan(ref_sha, deployed_revision, revision)
    _plan_rules(root, result, current, activate_rules_on, sentence, check)
    versions = {}
    manual_identity_edits = []
    inputs, dependencies = {}, {}
    for family in FAMILIES:
        text = (root / family.path).read_text()
        deployed_module = git(root, "show", f"{ref_sha}:{family.path}")
        old = _constants(deployed_module)
        new = _constants(text)
        registered_module = (git(root, "show", f"{current['code_identity']['source_commit']}:"
                                 f"{family.path}") if current["registration_revision"] == revision
                             else deployed_module)
        registered = _constants(registered_module)
        manifest = "RUNTIME_CONTRACT_FILES"
        if registered != old and registered[manifest] != new.get(manifest):
            _manifest_additions(root, family, registered_module, text)
        for name in MUTABLE_CONSTANTS:
            previous = registered.get(name)
            if name == "AMENDED_RUNTIME_CONTRACT_FILES" and previous is None and name in new:
                previous = registered[manifest]  # E1 originally used the current list.
            if new.get(name) != previous:
                manual_identity_edits.append(f"{family.path}:{name}")
        frozen = sorted(name for name in set(old) | set(new)
                        if name not in MUTABLE_CONSTANTS and old.get(name) != new.get(name))
        if frozen == [manifest]:
            if "AMENDED_RUNTIME_CONTRACT_FILES" not in new:
                raise Refused(f"{family.path}: missing exact predecessor file list")
            result.additions[family.key] = _manifest_additions(root, family, deployed_module, text)
        elif frozen:
            raise Refused(f"{family.path}: frozen constants changed: {', '.join(frozen)}")
        versions[family.key] = _literal(text, "RUNTIME_CONTRACT_VERSION")
        report = json.loads(git(root, "show", f"{ref_sha}:{family.report}"))
        if report.get("status") == "INVALID":
            raise Refused(f"the published {family.key} report at {ref} is INVALID")
        published = _deployed_identity(_report_identity(report, family), deployed_module)
        if published.get("runtime_contract_version") != versions[family.key]:
            raise Refused(f"the published {family.key} report at {ref} is not contract "
                          f"v{versions[family.key]}")
        inputs[family] = (text, published)
        members = _literal(text, manifest)
        dependencies[family] = [peer for peer in FAMILIES if peer != family and peer.path in members]
    if result.additions and manual_identity_edits:
        raise Refused("manually changed runtime identity with forward manifest: "
                      + ", ".join(sorted(manual_identity_edits)))
    try:
        order = tuple(TopologicalSorter(dependencies).static_order())
    except CycleError as exc:
        raise Refused("cyclic forward monitor membership: "
                      + " -> ".join(f.key for f in exc.args[1])) from exc
    for family in order:
        text, published = inputs[family]
        peers = {p: result.contract_edits[p] for p in _literal(text, manifest)
                 if p in result.contract_edits}
        computed = closure_digest(root, family, peers=peers)
        expected = _literal(text, "EXPECTED_RUNTIME_CONTRACT_SHA256")
        amended = _literal(text, "AMENDED_RUNTIME_CONTRACT_SHA256")
        migrate = computed != published["runtime_contract_sha256"]
        if migrate:
            result.changed_families.append(family.key)
        if computed == expected and (not migrate or amended == published[
                "runtime_contract_sha256"]):
            continue
        installed = (_install_date(root, ref_sha, family, published["runtime_contract_sha256"])
                     if migrate else None)
        edited = _module_edit(
            text, family, PENDING_DIGEST, published if migrate else None, deployed_revision,
            revision, installed)
        result.contract_edits[family.path] = edited.replace(
            PENDING_DIGEST, closure_digest(root, family, edited, peers=peers))
        if migrate:
            fixture = (root / family.fixture).read_text()
            result.contract_edits[family.fixture] = _fixture_edit(fixture, published)
            if family.key == "xs":
                result.contract_edits[XS_TEST] = _xs_test_edit(
                    (root / XS_TEST).read_text(), amended,
                    published["runtime_contract_sha256"], deployed_revision, revision)
    (derived_check or _derived_identities)(root)
    _plan_registration(root, result, current, sentence, versions, check)
    return result


def _plan_registration(root: Path, result: Plan, current: dict, sentence: str | None,
                       versions: dict[str, int], check: bool) -> None:
    files = current["code_identity"]["files"]
    contents = {path: (result.contract_edits[path].encode() if path in result.contract_edits
                       else (root / path).read_bytes()) for path in files}
    hashes = {path: hashlib.sha256(contents[path]).hexdigest() for path in files}
    pinned_edit = bool(set(result.contract_edits) & set(files))
    source = None if pinned_edit else git(root, "rev-list", "-1", "HEAD", "--", *sorted(files))
    identity_same = hashes == files and source == current["code_identity"]["source_commit"]
    already = current["registration_revision"] == result.revision
    membership = (" Forward manifest additions: " + "; ".join(
        f"{key}: {', '.join(paths)}" for key, paths in result.additions.items()) + "."
        if result.additions else "")
    activation = (f" XS execution audit v2 and P15 rejected-session clock v2 apply from "
                  f"{result.rules_from.isoformat()} inclusive." if result.rules_from else "")
    recorded = ((not membership or (already and current["revision_reason"].endswith(membership)))
                and (not activation or activation in current["revision_reason"]))
    if not recorded and not sentence and not check:
        raise Refused("unrecorded forward additions or activation need --reason-file with one sentence")
    if identity_same and recorded and (not already or sentence is None):
        return  # pinned bytes are registered; nothing to revise (or only a reason to keep)
    if sentence is None and not already and not check:
        raise Refused(f"revision {result.revision} needs --reason-file with one sentence")
    reason = (reason_text(result.revision, result.deployed_revision, sentence, versions,
                          result.changed_families) + activation + membership if sentence
              else current["revision_reason"] if already and recorded else "<reason pending>")
    if identity_same and reason == current["revision_reason"]:
        return
    result.reason = reason
    result.registration_text = "pending" if source is None else _render_registration(
        current, hashes, source, result.revision, reason)


def _render_registration(current: dict, hashes: dict, source: str, revision: int,
                         reason: str) -> str:
    payload = copy.deepcopy(current)
    payload["code_identity"]["files"] = {path: hashes[path] for path in current[
        "code_identity"]["files"]}
    payload["code_identity"]["source_commit"] = source
    payload["registration_revision"] = revision
    payload["revision_reason"] = reason
    payload.pop("registration_sha256")
    payload["registration_sha256"] = canonical_sha256(payload)
    ordered = {key: payload[key] for key in current}  # keep the published key order
    return _dump(ordered)


def _registration_test(text: str, revision: int, reason: str) -> str:
    text = _replace_once(text, r'^(    assert registration\["registration_revision"\] == )\d+$',
                         lambda m: f"{m.group(1)}{revision}", "the revision literal")
    return _replace_once(text, r'^(    assert registration\["revision_reason"\] == ).*$',
                         lambda m: m.group(1) + json.dumps(reason, ensure_ascii=False),
                         "the reason literal")


def _commit(root: Path, paths: list[str], message: str) -> str:
    git(root, "add", "--", *paths)
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD")


def apply(root: Path, result: Plan, message: str | None = None) -> list[str]:
    """Write and commit the planned edits: (b) contract digests, then (c) the registration."""
    commits = []
    if result.contract_edits:
        for path, text in result.contract_edits.items():
            write_text_atomic(root / path, text)
        labels = [f.label for f in FAMILIES if f.key in result.changed_families] or ["closure"]
        commits.append(_commit(root, sorted(result.contract_edits), (
            f"Accept the published revision-{result.deployed_revision} {_join(labels)} "
            "identities for migration")))
    if result.registration_text:
        current = json.loads((root / REGISTRATION).read_text())
        files = current["code_identity"]["files"]
        hashes = {path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in files}
        source = git(root, "rev-list", "-1", "HEAD", "--", *sorted(files))
        write_text_atomic(root / REGISTRATION, _render_registration(
            current, hashes, source, result.revision, result.reason))
        test = root / REGISTRATION_TEST
        write_text_atomic(test, _registration_test(test.read_text(), result.revision,
                                                   result.reason))
        commits.append(_commit(root, [REGISTRATION, REGISTRATION_TEST],
                               message or f"Pin registration revision {result.revision}"))
    return commits


def migration_argv(python: str, family: Family) -> list[str]:
    """The family's explicit digest migration (its module is a string literal in FAMILIES)."""
    return [python, "-m", family.module, "--migrate-runtime-contract"]


def _differences(before, after, prefix: str = "") -> list[str]:
    if isinstance(before, dict) and isinstance(after, dict):
        found = []
        for key in sorted(set(before) | set(after)):
            found += _differences(before.get(key), after.get(key), f"{prefix}{key}.")
        return found
    return [] if before == after else [prefix.rstrip(".")]


def rehearse(root: Path, changed: list[str], engine_root: Path = DEFAULT_ENGINE_ROOT) -> dict:
    """Digest-only rehearsal of the changed families' migrations; never touches live state."""
    families = [family for family in FAMILIES if family.key in changed]
    if not families:
        return {"status": "ok", "families": [], "detail": "no closure digest changed"}
    snapshots = sorted((engine_root / "store/snapshots").glob("market-2*.duckdb"))
    if not snapshots:
        raise Refused("no published store snapshot to rehearse against")
    with tempfile.TemporaryDirectory(prefix="repin-rehearsal-") as scratch:
        data = Path(scratch) / "data"
        shutil.copytree(engine_root / "data", data, symlinks=True)
        env = _env(root, TRADING_ENGINE_DB=str(snapshots[-1]), TRADING_ENGINE_DATA_DIR=str(data))
        result = {"status": "ok", "snapshot": snapshots[-1].name, "families": []}
        for family in families:
            report = data / Path(family.report).relative_to("data")
            before = json.loads(report.read_text())
            done = subprocess.run(migration_argv(_python(root), family), cwd=root, env=env,
                                  capture_output=True, text=True, check=False, timeout=1800)
            if done.returncode:
                raise Refused(f"{family.key} rehearsal failed: "
                              f"{(done.stderr or done.stdout).strip()[-400:]}")
            after = json.loads(report.read_text())
            prefix = f"{family.frozen_key}." if family.frozen_key else ""
            allowed = {prefix + name for name in IDENTITY_FIELDS}
            unexpected = [path for path in _differences(before, after) if path not in allowed]
            if unexpected:
                raise Refused(f"{family.key} rehearsal changed {', '.join(unexpected)}")
            result["families"].append(family.key)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--deployed", help="deployed revision (default: deployer state, "
                        "else origin/main)")
    parser.add_argument("--reason-file", type=Path, help="one sentence: why this revision")
    parser.add_argument("--activate-rules-on", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="schedule both prospective v2 rules once, on a future UTC date")
    parser.add_argument("--message", help="commit message for the registration commit")
    parser.add_argument("--check", action="store_true", help="report only; exit 2 if needed")
    parser.add_argument("--rehearse", action="store_true",
                        help="also run the digest-only migration rehearsal")
    parser.add_argument("--engine-root", type=Path, default=DEFAULT_ENGINE_ROOT)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        ref = args.deployed or default_deployed(root)
        ignore = set()
        if args.reason_file and args.reason_file.resolve().is_relative_to(root):
            ignore.add(str(args.reason_file.resolve().relative_to(root)))
        _check_clean(root, ignore)
        sentence = read_sentence(args.reason_file) if args.reason_file else None
        result = plan(root, ref, sentence, check=args.check, activate_rules_on=args.activate_rules_on)
        print(f"deployed {ref} ({result.deployed_ref[:12]}) is revision "
              f"{result.deployed_revision}; closures changed: "
              f"{', '.join(result.changed_families) or 'none'}")
        if result.rules_from:
            print(f"  prospective v2 rules from {result.rules_from.isoformat()} inclusive")
        for path in sorted(result.contract_edits):
            print(f"  contract edit: {path}")
        if result.registration_text:
            print(f"  registration revision {result.revision}")
        if args.rehearse:
            rehearsal = rehearse(root, result.changed_families, args.engine_root.expanduser())
            print(f"rehearsal: {json.dumps(rehearsal, sort_keys=True)}")
        if args.check or not result.needed:
            print("re-pin needed" if result.needed else "registration is current")
            return 2 if result.needed else 0
        for commit in apply(root, result, args.message):
            print(f"committed {commit}")
        return 0
    except Refused as exc:
        print(f"REFUSED  {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
