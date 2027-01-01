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

from .agent import AgentResult
from .coder import write_code
from .config import Config, RepoConfig
from .cost import Spend
from .lock import try_lock
from .readiness import render_task
from .review import Review, review_change
from .sandbox import Sandbox
from .store import RunOutcome, StepKind, Store, StoredTask
from .task import TaskStatus
from .trace import RunRecord, close_interrupted

log = logging.getLogger(__name__)

TITLE_LIMIT = 100

_PULL_REQUEST = re.compile(r"<pull_request>(.*?)</pull_request>", re.DOTALL)

RETRIES = 2  # further tries after the first one fails the tests
SETUP_TIMEOUT = 600
TEST_TIMEOUT = 600
DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all")
AUTHOR = ("-c", "user.name=taskbot", "-c", "user.email=taskbot@localhost")


class WorkError(Exception):
    """The work could not be started or finished. The message says why."""


class TemporaryError(WorkError):
    """The same, for a reason that may pass: the network, GitHub or the Claude API."""


@dataclass(frozen=True)
class WorkResult:
    folder: Path
    branch: str
    commit: str
    summary: str
    review: str
    diff_stat: str
    diff: str
    tries: int
    cost_usd: float
    review_passed: bool  # also True when the review is turned off
    run_id: int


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
    review: str = ""  # what the review found, for the ticket
    run_id: int | None = None  # the run it came from

    def save(self, space: Workspace) -> None:
        finished_file(space).write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, space: Workspace) -> Finished:
        try:
            return cls(**json.loads(finished_file(space).read_text(encoding="utf-8")))
        except FileNotFoundError:
            raise WorkError(f"there is no finished work in {space.root}. Run taskbot work first") from None


def finished_file(space: Workspace) -> Path:
    return space.root / "finished.json"


def work(
    ticket_key: str,
    config: Config,
    store: Store,
    *,
    fresh: bool = False,
    remote: str | None = None,
    job_id: int | None = None,
    coder: Callable[..., AgentResult] = write_code,
    reviewer: Callable[..., Review] = review_change,
) -> WorkResult:
    """Implement a task whose plan is ready. Raises WorkError when that fails."""
    with try_lock(ticket_lock(config, ticket_key)) as alone:
        if not alone:
            raise TemporaryError(f"{ticket_key} is already being worked on")
        close_interrupted(store, config, ticket_key)
        task, repo, space = _prepare(ticket_key, config, store, fresh)
        record = RunRecord(store, config, task, space.state, job_id)
        try:
            result = _work(task, repo, space, config, record, remote, coder, reviewer)
        except Exception as error:
            record.finish(RunOutcome.FAILED, str(error) or type(error).__name__)
            raise
        except BaseException:  # stopped by the person or the system
            record.finish(RunOutcome.INTERRUPTED)
            raise
        record.finish(RunOutcome.CODED)
        return result


def ticket_lock(config: Config, ticket_key: str) -> Path:
    """Held by whoever works in the ticket's folder."""
    return config.work_folder / f"{ticket_key}.lock"


def _prepare(ticket_key: str, config: Config, store: Store, fresh: bool) -> tuple[StoredTask, RepoConfig, Workspace]:
    """Check that the work can start, and clear its place."""
    task = _planned_task(ticket_key, store)
    repo = config.repos.get(task.task.repo)
    if repo is None:
        raise WorkError(f'add a [repos."{task.task.repo}"] section with a test command to the config file')

    space = Workspace(config.work_folder / ticket_key)
    if space.root.exists():
        if not fresh:
            raise WorkError(f"{space.root} already has work in it. Use --fresh to delete it and start again")
        shutil.rmtree(space.root)
    return task, repo, space


def _work(
    task: StoredTask, repo: RepoConfig, space: Workspace, config: Config, record: RunRecord, remote: str | None,
    coder, reviewer,
) -> WorkResult:
    ticket_key = task.task.ticket_key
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

    limits = _Limits(time.monotonic() + config.max_minutes * 60, config.max_cost_usd)
    coding = _Coding(ticket_key, space, sandbox, base, repo.test, config.model, limits, coder, record)
    version, fixes = coding.run(_first_prompt(task, repo.test)), 0
    review, earlier, problem = None, None, None
    while config.review_rounds:
        log.info("%s: reviewing the change", ticket_key)
        try:
            review = _review(task, version, coding, reviewer, earlier)
            if review.error or not review.blocking or fixes == config.review_rounds:
                break
            log.info("%s: the review found %d blocking problem(s)", ticket_key, len(review.blocking))
            fixes += 1
            record.review_fixes = fixes
            fixed = coding.run(_fix_prompt(review))
        except WorkError as error:
            # A version whose tests pass is worth more than an unfinished fix.
            problem = str(error).splitlines()[0]
            break
        if fixed.tree == version.tree:
            version = fixed  # Nothing was changed, only answered, so there is nothing new to review.
            break
        version, earlier, review = fixed, (review, fixed.message), None

    space.git("read-tree", version.tree)
    title, description, summary = _closing_message(ticket_key, version.message)
    notes = _review_notes(review, fixes, problem, enabled=config.review_rounds > 0)
    space.git(*AUTHOR, "commit", "--quiet", "--no-gpg-sign", "-m", title)
    if not problem:  # otherwise the unfinished fix is left there to look at
        space.git("reset", "--quiet", "--hard", "HEAD")
    finished = Finished(
        branch=branch,
        base_branch=space.git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").removeprefix("origin/"),
        commit=space.git("rev-parse", "HEAD"),
        title=title, description=description, summary=summary, test_command=repo.test, review=notes,
        run_id=record.id,
    )
    finished.save(space)
    diff = space.git(*DIFF, base, "HEAD")
    record.save("change.diff", diff)
    return WorkResult(
        folder=space.repo,
        branch=branch,
        commit=finished.commit[:7],
        summary=f"{title}\n\n{description}\n\n{summary}",
        review=notes,
        diff_stat=space.git(*DIFF, "--stat", base, "HEAD"),
        diff=diff,
        tries=coding.tries,
        cost_usd=limits.spent,
        review_passed=not config.review_rounds or (review is not None and not review.error and not review.blocking),
        run_id=record.id,
    )


@dataclass
class _Limits:
    """What is left of the time and money for one ticket, for every agent run together."""

    deadline: float
    max_cost_usd: float
    spent: float = 0.0

    def left(self, doing: str) -> tuple[float, float]:
        budget, seconds = self.max_cost_usd - self.spent, self.deadline - time.monotonic()
        if budget <= 0 or seconds <= 0:
            raise WorkError(f"the {'cost' if budget <= 0 else 'time'} limit was reached {doing}")
        return budget, seconds


@dataclass(frozen=True)
class _Version:
    """A state of the change whose tests passed."""

    tree: str  # git's id for the files
    message: str  # what the agent said about it


@dataclass
class _Coding:
    """The coding agent's work on one ticket, as one conversation."""

    ticket_key: str
    space: Workspace
    sandbox: Sandbox
    base: str
    test: str
    model: str
    limits: _Limits
    coder: Callable[..., AgentResult]
    record: RunRecord
    session_id: str | None = None
    tries: int = 0

    def run(self, prompt: str) -> _Version:
        """Have the agent do what the prompt asks, until the tests pass."""
        for attempt in range(1, RETRIES + 2):
            budget, seconds = self.limits.left(f"before the tests passed. The unfinished change is in {self.space.repo}")
            self.tries += 1
            log.info("%s: Claude is working (try %d of %d)", self.ticket_key, attempt, RETRIES + 1)
            self.record.save("coding-prompt.md", prompt)
            with self.record.step(StepKind.CODING, self.model) as step:
                coded = self.coder(prompt, self.sandbox, self.space.state, self.model, budget, seconds, self.session_id)
                step.spend, step.approximate = coded.spend or Spend(cost_usd=coded.cost_usd), coded.approximate
            self.limits.spent += coded.cost_usd
            self.session_id = coded.session_id
            if not coded.ok:
                error = TemporaryError if coded.temporary else WorkError
                raise error(f"Claude stopped: {coded.text}. Any unfinished change is in {self.space.repo}")

            # Staged before the tests run, so files the tests write are not committed.
            self.space.git("add", "--all")
            if _embeds_repository(self.space):
                raise WorkError(f"the change contains a git repository of its own. It is in {self.space.repo}")
            tree = self.space.git("write-tree")
            if tree == self.space.git("rev-parse", f"{self.base}^{{tree}}"):
                raise WorkError(f"Claude changed nothing. It said:\n\n{_PULL_REQUEST.sub('', coded.text).strip()}")
            log.info("%s: running the tests", self.ticket_key)
            tests = self.sandbox.run(self.test, TEST_TIMEOUT)
            self.record.tries += 1
            ended, output = f"exit code {tests.exit_code}", tests.output
            if tests.exit_code is None:
                ended = f"stopped: the tests took longer than {TEST_TIMEOUT // 60} minutes"
                output = f"{output}\n\n{ended}".strip()
            self.record.save("tests.txt", f"$ {self.test}\n{ended}\n\n{tests.output}")
            if tests.ok:
                return _Version(tree, coded.text)
            log.info("%s: the tests failed", self.ticket_key)
            prompt = _retry_prompt(self.test, output)
        raise WorkError(f"the tests still fail after {attempt} tries. The change is in {self.space.repo}\n\n{output}")


def _review(task: StoredTask, version: _Version, coding: _Coding, reviewer, earlier) -> Review:
    budget, seconds = coding.limits.left("before the change was reviewed")
    diff = coding.space.git(*DIFF, coding.base, version.tree)
    with coding.record.step(StepKind.REVIEW, coding.model) as step:
        review = reviewer(task, diff, coding.sandbox, coding.space.state, coding.model, budget, seconds, earlier)
        step.spend, step.approximate = review.spend or Spend(cost_usd=review.cost_usd), review.approximate
    found = [f"- {'Blocking' if finding.blocking else 'Minor'}: {finding}" for finding in review.findings]
    coding.record.save("review.md", review.error or "\n".join(found) or "Nothing was found.")
    coding.limits.spent += review.cost_usd
    return review


def _review_notes(review: Review | None, fixes: int, problem: str | None, enabled: bool) -> str:
    """What the review came to, as Markdown for the ticket's author."""
    if not enabled:
        return ""
    lines = ["**Code review**", ""]
    if review is None or review.error:
        lines.append(f"This version was not reviewed: {problem or (review.error if review else 'unknown')}")
    elif review.blocking:
        lines.append("The reviewer still sees these problems. Look at them before you merge:")
        lines += ["", *(f"- {finding}" for finding in review.blocking)]
        if problem:
            lines += ["", f"They were not fixed: {problem}"]
    else:
        lines.append("The reviewer found no blocking problems" + (f", after {fixes} {'round' if fixes == 1 else 'rounds'} of fixes." if fixes else "."))
    minor = [finding for finding in review.findings if not finding.blocking] if review else []
    if minor:
        lines += ["", "Smaller points, left as they are:", "", *(f"- {finding}" for finding in minor)]
    return "\n".join(lines)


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
    try:
        _git("clone", "--quiet", f"--separate-git-dir={space.git_dir}", "--", remote, str(space.repo), cwd=space.root)
    except WorkError as error:
        raise TemporaryError(str(error)) from None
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


def _fix_prompt(review: Review) -> str:
    findings = "\n".join(f"- {finding}" for finding in review.blocking)
    return (
        "The tests pass. Someone reviewed your change and found these problems:\n\n"
        f"<findings>\n{findings}\n</findings>\n\n"
        "Check each one. Fix it where the reviewer is right, with a test where that makes sense. Where the reviewer is "
        "wrong, leave the code as it is and say why. Then end with the full message in two parts again, for the whole "
        "change. The review is not public, so mention it only in the second part."
    )
