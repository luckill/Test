"""Locks between processes. The system drops them when their process ends, however it ends."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # Windows, where nothing is coded yet because there is no sandbox
    fcntl = None


@contextmanager
def try_lock(path: Path) -> Iterator[bool]:
    """Hold the lock for the block. Yields False, without waiting, when someone else has it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as file:
        if fcntl:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        yield True
