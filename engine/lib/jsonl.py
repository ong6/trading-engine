"""Append-only JSON-lines receipts that survive a killed writer."""
from __future__ import annotations

import json
import os
from pathlib import Path

from engine.lib.resources import open_private_file


def append(path: Path, row: dict, *, private: bool = False) -> None:
    """Write one whole line and force it to disk before returning."""
    line = (json.dumps(row, sort_keys=True) + "\n").encode()
    with open(path, "ab", opener=open_private_file if private else None) as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def read(path: Path, *, private: bool = False) -> list[dict]:
    """Every whole row. A last line without its newline was cut by a crash and is removed.

    Call this while holding the writer's lock: it may shorten the file.
    """
    opener = open_private_file if private else None
    try:
        with open(path, "rb", opener=opener) as handle:
            body = handle.read()
    except FileNotFoundError:
        return []
    whole = body.rfind(b"\n") + 1
    if whole < len(body):
        with open(path, "r+b", opener=opener) as handle:
            handle.truncate(whole)
    return [json.loads(line) for line in body[:whole].splitlines()]
