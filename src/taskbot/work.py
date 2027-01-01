"""The coding step: turn a planned task into a commit on a local branch.

Each ticket gets a folder of its own with a fresh clone in it. The repo's tests
have to pass before the agent starts and again after it, and they are run here
rather than taken on the agent's word. When they fail, the agent is shown the
output and tries again.

What has been done is saved after every step (`taskbot/progress.py`), so work that
was cut off goes on from there instead of being paid for again.

Nothing leaves this computer here: `taskbot/submit.py` pushes the result.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Mapping

from .agent import AgentResult
from .coder import write_code
from .config import Config, RepoConfig
from .cost import Spend, session_spend
from .leftovers import running_folder
from .lock import try_lock
from .progress import Progress, Version
from .readiness import render_task
from .review import Review, review_change
from .sandbox import Sandbox
from .store import RunOutcome, StepKind, Store, StoredTask
from .task import TaskStatus
from .trace import RunRecord, close_interrupted, session_files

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
            read_only=(self.git_dir, self.repo / ".git"), localhost=localhost, running=running_folder(self.root),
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


def progress_file(space: Workspace) -> Path:
    return space.root / "progress.json"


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
    """Implement a task whose plan is ready. Raises WorkError when that fails.

    Work that was interrupted goes on where it stopped. With `fresh`, it only
    does so for the job it belongs to, and is deleted otherwise.
    """
    with try_lock(ticket_lock(config, ticket_key)) as alone:
        if not alone:
            raise TemporaryError(f"{ticket_key} is already being worked on")
        close_interrupted(store, config, ticket_key)
        task, repo, space, progress = _prepare(ticket_key, config, store, fresh, job_id)
        if progress:
            log.info("%s: going on with the work that was interrupted", ticket_key)
        record = RunRecord(store, config, task, space.state, job_id, progress.run_id if progress else None)
        try:
            result = _work(task, repo, space, config, record, progress, remote, coder, reviewer)
        except Exception as error:
            record.finish(RunOutcome.FAILED, str(error) or type(error).__name__)
            if not isinstance(error, TemporaryError):
                progress_file(space).unlink(missing_ok=True)  # going on would only fail again
            raise
        except BaseException:  # stopped by the person or the system
            record.finish(RunOutcome.INTERRUPTED)
            raise
        record.finish(RunOutcome.CODED)
        return result


def ticket_lock(config: Config, ticket_key: str) -> Path:
    """Held by whoever works in the ticket's folder."""
    return config.work_folder / f"{ticket_key}.lock"


def _prepare(
    ticket_key: str, config: Config, store: Store, fresh: bool, job_id: int | None
) -> tuple[StoredTask, RepoConfig, Workspace, Progress | None]:
    """Check that the work can start, and find what there is to go on with or clear its place."""
    task = _planned_task(ticket_key, store)
    repo = config.repos.get(task.task.repo)
    if repo is None:
        raise WorkError(f'add a [repos."{task.task.repo}"] section with a test command to the config file')

    space = Workspace(config.work_folder / ticket_key)
    if not space.root.exists():
        return task, repo, space, None
    progress = Progress.load(progress_file(space))
    if progress and progress.task == _fingerprint(task) and any(run.id == progress.run_id for run in store.list_runs(ticket_key)):
        ours = progress.job_id == job_id if job_id is not None else not fresh and progress.result is None
        if ours and _restore(space, progress):
            return task, repo, space, progress
    if not fresh:
        raise WorkError(f"{space.root} already has work in it. Use --fresh to delete it and start again")
    shutil.rmtree(space.root)
    return task, repo, space, None


def _fingerprint(task: StoredTask) -> str:
    """Changes when the task or its plan does."""
    return hashlib.sha256(json.dumps([task.task.to_dict(), task.plan], sort_keys=True).encode()).hexdigest()


def _restore(space: Workspace, progress: Progress) -> bool:
    """Put the ticket's folder in the state that `progress` describes. Returns False when that can't be done."""
    if progress.result:
        return True
    talked = {file.stem: file for file in session_files(space.state) if session_spend(file).calls}
    if progress.session_id is None and talked and not progress.version and progress.attempt == 1:
        # It was cut off in the first session, before its id was known. There are no others yet.
        progress.session_id = max(talked, key=lambda name: talked[name].stat().st_mtime)
    if progress.session_id not in talked:
        if progress.version or progress.coded or progress.attempt > 1:
            return False  # what Claude would go on from is gone
        progress.session_id = None
    try:
        for lock in space.git_dir.rglob("*.lock"):
            lock.unlink()  # left by a git that was cut off
        space.git("reset", "--quiet", "--soft", progress.base)
        being_coded = progress.prompt is not None and progress.coded is None
        good = None if being_coded else progress.coded or progress.version
        if good:
            # What tests or a reviewer's commands were in the middle of is undone. Ignored files stay.
            space.git("read-tree", "--reset", "-u", good.tree)
            space.git("clean", "--quiet", "-d", "--force")
    except (WorkError, OSError) as error:
        log.warning("%s: the interrupted work can't be used: %s", space.root.name, error)
        return False
    # The part that was cut off was paid for and took time as well.
    progress.spent = max(progress.spent, sum(session_spend(file).cost_usd or 0 for file in talked.values()))
    last = max((file.stat().st_mtime for file in talked.values()), default=0)
    progress.seconds += max(0.0, last - progress.saved_at)
    return True


def _start(
    task: StoredTask, repo: RepoConfig, space: Workspace, record: RunRecord, job_id: int | None, remote: str | None
) -> Progress:
    """Make the clone, and check that the tests pass in it."""
    ticket_key = task.task.ticket_key
    base = _clone(space, remote or f"https://github.com/{task.task.repo}.git", _branch(ticket_key))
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
    return Progress(progress_file(space), _fingerprint(task), record.id, job_id, base)


def _branch(ticket_key: str) -> str:
    return f"taskbot/{ticket_key}"


def _work(
    task: StoredTask, repo: RepoConfig, space: Workspace, config: Config, record: RunRecord,
    interrupted: Progress | None, remote: str | None, coder, reviewer,
) -> WorkResult:
    ticket_key, branch = task.task.ticket_key, _branch(task.task.ticket_key)
    progress = interrupted or _start(task, repo, space, record, record.job_id, remote)
    record.tries, record.review_fixes = progress.test_runs, progress.fixes
    if progress.result:  # it was cut off after the last step
        return WorkResult(**{**progress.result, "folder": space.repo})

    base = progress.base
    limits = _Limits(config.max_minutes * 60, config.max_cost_usd, progress)
    coding = _Coding(ticket_key, space, space.sandbox(repo.localhost), repo.test, config.model, limits, coder, record, progress,
                     resumed=interrupted is not None and progress.prompt is not None and progress.coded is None)
    if progress.version is None:
        progress.version = coding.run(_first_prompt(task, repo.test))
        progress.save()
    problem = None
    while config.review_rounds:
        try:
            if progress.prompt is None:  # otherwise it was cut off while the findings were being fixed
                if progress.review is None:
                    log.info("%s: reviewing the change", ticket_key)
                    progress.review = _review(task, coding, reviewer)
                    progress.save()
                review = progress.review
                if review.error or not review.blocking or progress.fixes >= config.review_rounds:
                    break
                log.info("%s: the review found %d blocking problem(s)", ticket_key, len(review.blocking))
                progress.fixes += 1
                record.review_fixes = progress.fixes
            fixed = coding.run(_fix_prompt(progress.review))
        except WorkError as error:
            # A version whose tests pass is worth more than an unfinished fix.
            problem = str(error).splitlines()[0]
            break
        unchanged = fixed.tree == progress.version.tree
        progress.version = fixed
        if unchanged:
            break  # Nothing was changed, only answered, so there is nothing new to review.
        progress.earlier, progress.review = progress.review, None
        progress.save()

    version, review = progress.version, progress.review
    space.git("read-tree", version.tree)
    title, description, summary = _closing_message(ticket_key, version.message)
    notes = _review_notes(review, progress.fixes, problem, enabled=config.review_rounds > 0)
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
    result = WorkResult(
        folder=space.repo,
        branch=branch,
        commit=finished.commit[:7],
        summary=f"{title}\n\n{description}\n\n{summary}",
        review=notes,
        diff_stat=space.git(*DIFF, "--stat", base, "HEAD"),
        diff=diff,
        tries=progress.tries,
        cost_usd=progress.spent,
        review_passed=not config.review_rounds or (review is not None and not review.error and not review.blocking),
        run_id=record.id,
    )
    progress.result = {**asdict(result), "folder": str(result.folder)}
    progress.save()
    return result


@dataclass
class _Limits:
    """The time and money for one ticket, for every agent run together."""

    max_seconds: float
    max_cost_usd: float
    progress: Progress

    def left(self, doing: str) -> tuple[float, float]:
        budget, seconds = self.max_cost_usd - self.progress.spent, self.max_seconds - self.progress.used_seconds()
        if budget <= 0 or seconds <= 0:
            raise WorkError(f"the {'cost' if budget <= 0 else 'time'} limit was reached {doing}")
        return budget, seconds


@dataclass
class _Coding:
    """The coding agent's work on one ticket, as one conversation."""

    ticket_key: str
    space: Workspace
    sandbox: Sandbox
    test: str
    model: str
    limits: _Limits
    coder: Callable[..., AgentResult]
    record: RunRecord
    progress: Progress
    resumed: bool = False  # whether the agent was cut off in the middle of its work

    def run(self, prompt: str) -> Version:
        """Have the agent do what the prompt asks, until the tests pass. A round that was cut off goes on instead.

        The round is over in `progress` then, and it is for the caller to save that with what follows from it.
        """
        progress = self.progress
        if progress.prompt is None:
            progress.prompt, progress.attempt = prompt, 1
            progress.save()
        while True:
            if progress.coded is None:
                self._code()
            log.info("%s: running the tests", self.ticket_key)
            tests = self.sandbox.run(self.test, TEST_TIMEOUT)
            progress.test_runs += 1
            self.record.tries = progress.test_runs
            ended, output = f"exit code {tests.exit_code}", tests.output
            if tests.exit_code is None:
                ended = f"stopped: the tests took longer than {TEST_TIMEOUT // 60} minutes"
                output = f"{output}\n\n{ended}".strip()
            self.record.save("tests.txt", f"$ {self.test}\n{ended}\n\n{tests.output}")
            coded, progress.coded = progress.coded, None
            if tests.ok:
                progress.prompt = None
                return coded
            log.info("%s: the tests failed", self.ticket_key)
            if progress.attempt > RETRIES:
                raise WorkError(f"the tests still fail after {progress.attempt} tries. "
                                f"The change is in {self.space.repo}\n\n{output}")
            progress.prompt = _retry_prompt(self.test, output)
            progress.attempt += 1
            progress.save()

    def _code(self) -> None:
        """Put the agent to work on the prompt, and keep what it made of it."""
        progress = self.progress
        budget, seconds = self.limits.left(f"before the tests passed. The unfinished change is in {self.space.repo}")
        prompt = _go_on_prompt(progress.prompt) if self.resumed and progress.session_id else progress.prompt
        self.resumed = False
        log.info("%s: Claude is working (try %d of %d)", self.ticket_key, progress.attempt, RETRIES + 1)
        self.record.save("coding-prompt.md", prompt)
        with self.record.step(StepKind.CODING, self.model) as step:
            coded = self.coder(prompt, self.sandbox, self.space.state, self.model, budget, seconds, progress.session_id)
            step.spend, step.approximate = coded.spend or Spend(cost_usd=coded.cost_usd), coded.approximate
        progress.tries += 1
        progress.spent += coded.cost_usd
        progress.session_id = coded.session_id
        progress.save()
        if not coded.ok:
            error = TemporaryError if coded.temporary else WorkError
            raise error(f"Claude stopped: {coded.text}. Any unfinished change is in {self.space.repo}")

        # Staged before the tests run, so files the tests write are not committed.
        self.space.git("add", "--all")
        if _embeds_repository(self.space):
            raise WorkError(f"the change contains a git repository of its own. It is in {self.space.repo}")
        tree = self.space.git("write-tree")
        if tree == self.space.git("rev-parse", f"{progress.base}^{{tree}}"):
            raise WorkError(f"Claude changed nothing. It said:\n\n{_PULL_REQUEST.sub('', coded.text).strip()}")
        progress.coded = Version(tree, coded.text)
        progress.save()


def _review(task: StoredTask, coding: _Coding, reviewer) -> Review:
    progress = coding.progress
    budget, seconds = coding.limits.left("before the change was reviewed")
    diff = coding.space.git(*DIFF, progress.base, progress.version.tree)
    earlier = (progress.earlier, progress.version.message) if progress.earlier else None
    with coding.record.step(StepKind.REVIEW, coding.model) as step:
        review = reviewer(task, diff, coding.sandbox, coding.space.state, coding.model, budget, seconds, earlier)
        step.spend, step.approximate = review.spend or Spend(cost_usd=review.cost_usd), review.approximate
    found = [f"- {'Blocking' if finding.blocking else 'Minor'}: {finding}" for finding in review.findings]
    coding.record.save("review.md", review.error or "\n".join(found) or "Nothing was found.")
    progress.spent += review.cost_usd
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


def _go_on_prompt(prompt: str) -> str:
    return (
        "You were cut off while you worked on this, and now you can go on. The files are as you left them. A command or "
        "an edit that you had just started may have been done, done in part or not done, so check that first. Then "
        f"finish what you were asked:\n\n<request>\n{prompt}\n</request>"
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
