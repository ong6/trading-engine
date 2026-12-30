"""Replayable filing inputs. This module has no price or outcome reader."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from engine.lib.provenance import canonical_sha256
from farm.textlab import fetch_8k
from server.local_model_client import ContractMismatch, NoReply


def digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def capture_index(records: Path, expected: set[str], registration: str) -> dict:
    """Missing terminal receipts are unfinished work, not missing text."""
    index = {}
    with records.open() as f:
        for line in f:
            if not line.endswith("\n"):
                raise ValueError("unfinished capture; resume download")
            row = json.loads(line)
            key = row["accession"]
            if (not re.fullmatch(r"\d{10}-\d{2}-\d{6}", key) or key in index or key not in expected
                    or row["parser_version"] != fetch_8k.PARSER_VERSION or row["registration_sha256"] != registration):
                raise ContractMismatch("capture identity differs")
            index[key] = row
    if expected != index.keys():
        raise ValueError("unfinished capture; resume download")
    return index


def score_groups(groups: dict[str, list[str]], index: dict, root: Path, client) -> tuple[list[dict], set[str]]:
    """One final reply per distinct model input; map it back to every accession.

    The local client's durable cache survives a killed writer. No partial group is scored.
    In particular a missing exhibit file on disk is corruption, not a text-coverage exclusion.
    """
    scores, readable = [], set()
    for event, keys in sorted(groups.items()):
        if not keys or len(set(keys)) != len(keys):
            raise ValueError("empty or duplicate filing in event")
        parts = []
        for key in keys:
            row = index[key]
            if row["status"] != "ok":
                continue
            if row.get("form") != "8-K" or not row.get("sgml_acceptance"):
                raise ContractMismatch("original filing or acceptance identity differs")
            file = root / "text" / f"{key}.json"
            if not file.is_file():
                raise ContractMismatch("missing text artifact")
            docs = json.loads(file.read_bytes())
            if not isinstance(docs, list) or not any(docs) or canonical_sha256(docs) != row["parts_sha256"]:
                raise ContractMismatch("text artifact hash differs")
            parts.append(docs)
            readable.add(key)
        result = {"event": event, "accessions": keys, "status": "missing_text", "score": None}
        if len(parts) == len(keys):
            text, kept = fetch_8k.joined_text(parts)
            receipt = client.score(event, text)
            if receipt["status"] == "no_reply":
                raise NoReply(receipt["reason"])
            if receipt["input_sha256"] != hashlib.sha256(text.encode()).hexdigest():
                raise ContractMismatch("score input differs")
            result.update({k: receipt[k] for k in ("status", "score", "input_sha256", "request_sha256", "contract_sha256")},
                          receipt_id=receipt["input_id"], kept=kept)
        scores.append(result)
    return scores, readable
