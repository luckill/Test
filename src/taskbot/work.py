"""The coding step: turn a planned task into a commit on a local branch.

Each ticket gets a folder of its own with a fresh clone in it. The repo's tests
have to pass before the agent starts and again after it, and they are run here
rather than taken on the agent's word. When they fail, the agent is shown the
output and tries again.

Nothing leaves this computer here: `taskbot/submit.py` pushes the result.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Mapping

from .coder import CodingResult, write_code
from .config import Config
from .readiness import render_task
from .sandbox import Sandbox
from .store import Store, StoredTask
from .task import TaskStatus

log = logging.getLogger(__name__)

TITLE_LIMIT = 100

_PULL_REQUEST = re.compile(r"<pull_request>(.*?)</pull_request>", re.DOTALL)

RETRIES = 2  # further tries after the first one fails the tests
SETUP_TIMEOUT = 600
TEST_TIMEOUT = 600
AUTHOR = ("-c", "user.name=taskbot", "-c", "user.email=taskbot@localhost")


class WorkError(Exception):
    """The work could not be started or finished. The message says why."""


@dataclass(frozen=True)
class WorkResult:
    folder: Path
    branch: str
    commit: str
    summary: str
    diff_stat: str
    diff: str
    tries: int
    cost_usd: float


@dataclass(frozen=True)
class Workspace:
    """A ticket's folder.

    git's own data is kept beside the clone instead of inside it, where the
    agent could plant hooks or settings that git would later run.
    """

    root: Path

    @property
    def repo(self) -> Path:
        return self.root / "repo"

    @property
    def git_dir(self) -> Path:
        return self.root / "git"

    @property
    def state(self) -> Path:
        return self.root / "claude"

    def sandbox(self, localhost: bool = False) -> Sandbox:
        return Sandbox(
            folder=self.repo, home=self.root / "home", temp=self.root / "tmp",
            read_only=(self.git_dir, self.repo / ".git"), localhost=localhost,
        )

    def git(self, *args: str, extra_env: Mapping[str, str] | None = None) -> str:
        return _git(f"--git-dir={self.git_dir}", f"--work-tree={self.repo}", "-c", "core.hooksPath=/dev/null", *args,
                    cwd=self.repo, own_settings=False, extra_env=extra_env)


@dataclass(frozen=True)
class Finished:
    """What is known about finished work, kept in the ticket's folder until it is handed over."""

    branch: str
    base_branch: str
    commit: str
    title: str  # of the commit and the pull request
    description: str  # for the pull request
    summary: str  # for the ticket
    test_command: str

    def save(self, space: Workspace) -> None:
        _finished_file(space).write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, space: Workspace) -> Finished:
        try:
            return cls(**json.loads(_finished_file(space).read_text(encoding="utf-8")))
        except FileNotFoundError:
            raise WorkError(f"there is no finished work in {space.root}. Run taskbot work first") from None


def _finished_file(space: Workspace) -> Path:
    return space.root / "finished.json"


def work(
    ticket_key: str,
    config: Config,
    store: Store,
    *,
    fresh: bool = False,
    remote: str | None = None,
    coder: Callable[..., CodingResult] = write_code,
) -> WorkResult:
    """Implement a task whose plan is ready. Raises WorkError when that fails."""
    task = _planned_task(ticket_key, store)
    repo = config.repos.get(task.task.repo)
    if repo is None:
        raise WorkError(f'add a [repos."{task.task.repo}"] section with a test command to the config file')

    space = Workspace(config.work_folder / ticket_key)
    if space.root.exists():
        if not fresh:
            raise WorkError(f"{space.root} already has work in it. Use --fresh to delete it and start again")
        shutil.rmtree(space.root)
    branch = f"taskbot/{ticket_key}"
    base = _clone(space, remote or f"https://github.com/{task.task.repo}.git", branch)
    log.info("%s: cloned %s into %s", ticket_key, task.task.repo, space.repo)

    sandbox = space.sandbox(repo.localhost)
    if repo.setup:
        log.info("%s: setting up: %s", ticket_key, repo.setup)
        # The only command with internet access. It runs before the agent has changed anything.
        _require(sandbox.run(repo.setup, SETUP_TIMEOUT, network=True), "the setup command failed")
    log.info("%s: checking that the tests pass before the change", ticket_key)
    _require(sandbox.run(repo.test, TEST_TIMEOUT), "the tests already fail before any change")
    if space.git("status", "--porcelain", "--ignore-submodules=all"):
        raise WorkError("setup or the tests leave files behind that git does not ignore. Add them to .gitignore first")

    deadline = time.monotonic() + config.max_minutes * 60
    prompt, session_id, cost = _first_prompt(task, repo.test), None, 0.0
    for attempt in range(1, RETRIES + 2):
        seconds, budget = deadline - time.monotonic(), config.max_cost_usd - cost
        if seconds <= 0 or budget <= 0:
            raise WorkError(f"the {'time' if seconds <= 0 else 'cost'} limit was reached with the tests still failing. "
                            f"The unfinished change is in {space.repo}")
        log.info("%s: Claude is working (try %d of %d)", ticket_key, attempt, RETRIES + 1)
        coded = coder(prompt, sandbox, space.state, config.model, budget, seconds, session_id)
        cost, session_id = cost + coded.cost_usd, coded.session_id
        if not coded.ok:
            raise WorkError(f"Claude stopped: {coded.summary}. Any unfinished change is in {space.repo}")

        # Staged before the tests run, so files the tests write are not committed.
        space.git("add", "--all")
        if _embeds_repository(space):
            raise WorkError(f"the change contains a git repository of its own. It is in {space.repo}")
        if not space.git("diff", "--cached", "--name-only", "--ignore-submodules=all", base):
            raise WorkError(f"Claude changed nothing. It said:\n\n{coded.summary}")
        log.info("%s: running the tests", ticket_key)
        tests = sandbox.run(repo.test, TEST_TIMEOUT)
        if tests.ok:
            break
        log.info("%s: the tests failed", ticket_key)
        prompt = _retry_prompt(repo.test, tests.output)
    else:
        raise WorkError(f"the tests still fail after {attempt} tries. The change is in {space.repo}\n\n{tests.output}")

    title, description, summary = _closing_message(ticket_key, coded.summary)
    space.git(*AUTHOR, "commit", "--quiet", "--no-gpg-sign", "-m", title)
    finished = Finished(
        branch=branch,
        base_branch=space.git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").removeprefix("origin/"),
        commit=space.git("rev-parse", "HEAD"),
        title=title, description=description, summary=summary, test_command=repo.test,
    )
    finished.save(space)
    diff = ("diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all")
    return WorkResult(
        folder=space.repo,
        branch=branch,
        commit=finished.commit[:7],
        summary=f"{title}\n\n{description}\n\n{summary}",
        diff_stat=space.git(*diff, "--stat", base, "HEAD"),
        diff=space.git(*diff, base, "HEAD"),
        tries=attempt,
        cost_usd=cost,
    )


def _planned_task(ticket_key: str, store: Store) -> StoredTask:
    task = find_task(ticket_key, store)
    if task.status is not TaskStatus.IN_PROGRESS or not task.plan:
        raise WorkError(f"{ticket_key} is {task.status}, not in_progress with a plan, so it is not ready to be worked on")
    return task


def find_task(ticket_key: str, store: Store) -> StoredTask:
    task = next((item for item in store.list_tasks() if item.task.ticket_key == ticket_key), None)
    if task is None:
        raise WorkError(f"no task is recorded for {ticket_key}. Move the ticket to Ready for agent first")
    return task


def _clone(space: Workspace, remote: str, branch: str) -> str:
    """Clone the default branch, start `branch` from it and return its commit."""
    for folder in (space.root, space.root / "home", space.root / "tmp", space.state):
        folder.mkdir(parents=True, exist_ok=True)
    # The person's own git settings apply here, so a private repo they can clone works.
    _git("clone", "--quiet", f"--separate-git-dir={space.git_dir}", "--", remote, str(space.repo), cwd=space.root)
    space.git("switch", "--quiet", "--create", branch)
    return space.git("rev-parse", "HEAD")


def _closing_message(ticket_key: str, text: str) -> tuple[str, str, str]:
    """Split the agent's closing message into a title, a description and the summary for the ticket."""
    found = _PULL_REQUEST.search(text)
    title, _, description = (found.group(1) if found else "").strip().partition("\n")
    # Without the public part there is nothing safe to publish but the ticket's key.
    title = " ".join(title.strip("# ").split())[:TITLE_LIMIT] or "Changes for this ticket"
    summary = _PULL_REQUEST.sub("", text).strip()
    return f"{ticket_key}: {title}", description.strip(), summary


def _embeds_repository(space: Workspace) -> bool:
    changes = space.git("diff", "--cached", "--raw", "--ignore-submodules=none", "--no-renames", "HEAD").splitlines()
    return any(line.split()[1] == "160000" for line in changes)


def _git(*args: str, cwd: Path, own_settings: bool = True, extra_env: Mapping[str, str] | None = None) -> str:
    # Tracing would write out the sign-in.
    env = {name: value for name, value in os.environ.items() if not name.startswith(("GIT_TRACE", "GIT_CURL"))}
    env |= {"GIT_TERMINAL_PROMPT": "0", **(extra_env or {})}
    if not own_settings:
        env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, errors="replace")
    if done.returncode:
        raise WorkError(f"git failed: {done.stderr.strip()}")
    return done.stdout.strip()


def _require(result, problem: str) -> None:
    if not result.ok:
        reason = "it took too long" if result.exit_code is None else f"exit code {result.exit_code}"
        raise WorkError(f"{problem} ({reason}):\n\n{result.output}")


def _first_prompt(task: StoredTask, test_command: str) -> str:
    return (
        f"Implement this task.\n\n{render_task(task.task)}\n\n<plan>\n{task.plan}\n</plan>\n\n"
        f"The repository's tests are run with `{test_command}`. They pass now, and they have to pass when you finish."
    )


def _retry_prompt(test_command: str, output: str) -> str:
    return (
        f"The tests fail with your change. This is the end of the output of `{test_command}`:\n\n"
        f"<output>\n{output}\n</output>\n\nFix the change, then end with the full message in two parts again."
    )
