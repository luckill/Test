"""Stop what a taskbot that was killed left running in a ticket's folder.

Claude Code and the commands it runs outlive a service that had no chance to
stop them. They would go on to change files and to cost money.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

log = logging.getLogger(__name__)

_CLAUDE = "claude_agent_sdk/_bundled/claude"
PATIENCE = 5  # seconds for the system to end them


def running_folder(root: Path) -> Path:
    """Where the sandbox notes the commands that run for this ticket. They cannot write there."""
    return root / "running"


def stop_leftovers(root: Path) -> None:
    """Call it only while holding the ticket's lock, so that nobody is at work in the folder."""
    if sys.platform != "darwin" or not root.exists():
        return
    notes = running_folder(root)
    noted = [int(note.name) for note in notes.iterdir() if note.name.isdigit()] if notes.is_dir() else []
    agents = [pid for pid in _orphans(root, ["-c", "claude"]) if _CLAUDE in _ps("command", pid)]
    # A number may have been given to another program since, so the folder is checked too.
    commands = _orphans(root, ["-p", ",".join(map(str, noted))]) if noted else []
    for pid in commands:
        _signal(os.killpg, pid, signal.SIGKILL)
    for pid in agents:
        _signal(os.kill, pid, signal.SIGKILL)
    deadline = time.monotonic() + PATIENCE
    while any(map(_alive, agents + commands)) and time.monotonic() < deadline:
        time.sleep(0.05)
    if agents or commands:
        log.info("%s: stopped %d process(es) that an earlier taskbot left running", root.name, len(agents + commands))
    for pid in noted:
        (notes / str(pid)).unlink(missing_ok=True)


def _orphans(root: Path, which: list[str]) -> list[int]:
    """Those of the processes that are at work in the folder and whose parent is gone."""
    listed = subprocess.run(["/usr/sbin/lsof", "-w", "-a", *which, "-d", "cwd", "-Fpn"], capture_output=True, text=True)
    found, pid, folder = [], 0, root.resolve()
    for line in listed.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and Path(line[1:]).is_relative_to(folder) and _ps("ppid", pid) == "1":
            found.append(pid)
    return found


def _ps(what: str, pid: int) -> str:
    return subprocess.run(["/bin/ps", "-ww", "-o", f"{what}=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _signal(send, pid: int, number: int) -> None:
    try:
        send(pid, number)
    except (ProcessLookupError, PermissionError):
        pass
