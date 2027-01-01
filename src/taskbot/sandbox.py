"""Run a command where it can do little harm: the repo's setup, its tests, and what the agent runs.

The commands come from a repository and from a model, so they are not trusted.
A sandboxed command

- writes only to the folders it is given,
- cannot read home folders, other disks or temporary files, except those folders,
- reaches no network, unless it is run with `network=True`, and no server on
  this computer, unless the sandbox is made with `localhost=True`,
- cannot ask other programs, such as the keychain or Finder, to act for it,
- sees none of the service's environment variables, which hold its secrets.

It uses the sandbox built into macOS. There is none for other systems yet, and
nothing is run without one.
"""

from __future__ import annotations

import atexit
import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from functools import partial
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
MAX_OUTPUT = 20_000  # characters kept, from the end, where test runners put the failures

_PROFILE = """\
(version 1)
(deny default)
(allow process-exec process-fork)
(allow process-info* (target same-sandbox))
(allow signal (target same-sandbox))
(allow sysctl-read)
(allow ipc-posix-shm* ipc-posix-sem*)
(allow pseudo-tty)
(allow file-ioctl)
(allow system-socket)
(allow mach-lookup
  (global-name "com.apple.system.opendirectoryd.libinfo")
  (global-name "com.apple.system.logger")
  (global-name "com.apple.system.notification_center")
  (global-name "com.apple.SystemConfiguration.configd")
  (global-name "com.apple.trustd")
  (global-name "com.apple.trustd.agent"))

(allow file-read*)
(deny file-read-data
  (subpath "/Users") (subpath "/Volumes") (subpath "/private/tmp") (subpath "/private/var/folders"))
"""


class SandboxError(Exception):
    pass


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None  # None when the command was stopped for taking too long
    output: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


@dataclass(frozen=True)
class Sandbox:
    folder: Path  # where commands run
    home: Path  # stands in for the home folder
    temp: Path
    read_only: tuple[Path, ...] = ()  # readable, never writable, also inside the folders above
    # Whether commands may start and call servers on this computer. This covers every
    # local server: the sandbox does not reliably single out one port.
    localhost: bool = False
    # A folder to note running commands in, so that they can be found if the service is killed.
    running: Path | None = None

    def run(self, command: str, timeout: float, network: bool = False) -> CommandResult:
        """Run a shell command. stdout and stderr come back together."""
        if sys.platform != "darwin" or not os.path.exists(SANDBOX_EXEC):
            raise SandboxError("commands can only be run on macOS for now: there is no sandbox for this system")
        process = subprocess.Popen(
            [SANDBOX_EXEC, "-p", self._profile(network), "/bin/bash", "-c", command],
            cwd=self.folder,
            env={
                "PATH": PATH, "HOME": str(self.home), "TMPDIR": str(self.temp),
                "LANG": "en_US.UTF-8", "CI": "1", "NO_COLOR": "1",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        # The command has a session of its own, so it would outlive the service.
        stop = partial(_kill_group, process)
        atexit.register(stop)
        note = self.running / str(process.pid) if self.running else None
        if note:
            self.running.mkdir(parents=True, exist_ok=True)
            note.touch()
        exit_code = None
        try:
            output, _ = process.communicate(timeout=max(timeout, 0.1))
            exit_code = process.returncode
        except subprocess.TimeoutExpired:
            _kill_group(process)
            output, _ = process.communicate()
        finally:
            # Nothing the command left behind keeps running.
            stop()
            atexit.unregister(stop)
            if note:
                note.unlink(missing_ok=True)
        text = output.decode("utf-8", "replace")
        if len(text) > MAX_OUTPUT:
            text = f"[{len(text) - MAX_OUTPUT} earlier characters left out]\n{text[-MAX_OUTPUT:]}"
        return CommandResult(exit_code, text)

    def _profile(self, network: bool) -> str:
        writable = [_subpath(path) for path in (self.folder, self.home, self.temp)]
        read_only = [_subpath(path) for path in self.read_only]
        lines = [_PROFILE, f"(allow file-read-data {' '.join(writable + read_only)})"]
        lines.append(f"(allow file-write* {' '.join(writable)} (literal \"/dev/null\") (literal \"/dev/tty\"))")
        if read_only:
            lines.append(f"(deny file-write* {' '.join(read_only)})")
        if network:
            lines.append("(allow network-outbound (remote ip))")
            lines.append('(allow network-outbound (literal "/private/var/run/mDNSResponder"))')
        if self.localhost:
            lines.append('(allow network-bind network-inbound (local ip "localhost:*"))')
            lines.append('(allow network-outbound (remote ip "localhost:*"))')
        return "\n".join(lines)


def _subpath(path: Path) -> str:
    # The sandbox compares real paths, and /tmp and /var are links.
    escaped = str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"')
    return f'(subpath "{escaped}")'


def _kill_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
