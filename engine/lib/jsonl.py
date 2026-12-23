"""Append-only JSON-lines receipts that survive a killed writer."""
from __future__ import annotations

import json
import os
from pathlib import Path


def append(path: Path, row: dict) -> None:
    """Write one whole line and force it to disk before returning."""
    line = (json.dumps(row, sort_keys=True) + "\n").encode()
    with path.open("ab") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def read(path: Path) -> list[dict]:
    """Every whole row. A last line without its newline was cut by a crash and is removed.

    Call this while holding the writer's lock: it may shorten the file.
    """
    if not path.exists():
        return []
    body = path.read_bytes()
    whole = body.rfind(b"\n") + 1
    if whole < len(body):
        with path.open("r+b") as handle:
            handle.truncate(whole)
    return [json.loads(line) for line in body[:whole].splitlines()]
