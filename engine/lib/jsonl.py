"""Append-only JSON-lines receipts that survive a killed writer."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path


def append(path: Path, row: dict, *, private: bool = False) -> None:
    """Write one whole line and force it to disk before returning."""
    line = (json.dumps(row, sort_keys=True) + "\n").encode()
    def open_private(name, flags):
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            os.close(fd)
            raise PermissionError("private receipts require an owner-only regular file")
        return fd

    with open(path, "ab", opener=open_private if private else None) as handle:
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
