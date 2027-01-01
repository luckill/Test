"""The worker: code each ticket whose plan is ready, and open its pull request.

Triage puts a job in the queue when it starts a ticket, and the worker takes
the jobs one at a time, on a thread of its own, so a long job does not hold up
other tickets. Only triage adds jobs. A ticket that merely sits in
"In progress" is never picked up.

A job goes through these states, saved in the database:

    queued -> coding -> submitting -> done
                     -> holding    -> held       written, but not fit to publish unread
                        submitting -> stuck      -> failed     written, but it could not be published
           any state -> failing    -> failed     the ticket is told and moves to "Needs info"
                     -> cancelled                the ticket was moved or handed over again

Coding that was cut off, because the service stopped, goes on where it was. The
later states only finish what is left, so nothing is coded or posted twice.
"""

from __future__ import annotations

import logging
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from .agent import AgentError, require_sdk
from .config import Column, Config
from .github import GitHubClient, GitHubError
from .jira import JiraClient, JiraError
from .lock import try_lock
from .progress import Progress
from .sandbox import SandboxError
from .store import Job, JobState, RunOutcome, Store
from .submit import submit
from .task import TaskStatus
from .trace import close_interrupted
from .work import Finished, TemporaryError, WorkError, Workspace, finished_file, progress_file, ticket_lock, work

log = logging.getLogger(__name__)

ATTEMPTS = 3  # for coding, and again for submitting
RETRY_DELAYS = (60, 300, 900)  # seconds; the last one repeats
IDLE_WAIT = 5
REASON_LIMIT = 3000

_TEMPORARY = (TemporaryError, JiraError, GitHubError)


def why_not(config: Config) -> str | None:
    """Why coding cannot start by itself, or None when it can."""
    if not config.automatic:
        return "it is turned off under [work] in the config file"
    if sys.platform != "darwin":
        return "it needs macOS, for the sandbox"
    try:
        require_sdk()
    except AgentError as error:
        return str(error)
    if not config.github_token:
        return "GITHUB_TOKEN is not set, and it is needed to open pull requests"
    return None


class Worker:
    """Does the jobs. It has to be used on the thread that opened its store."""

    def __init__(
        self, config: Config, store: Store, jira: JiraClient, github: GitHubClient,
        *, work: Callable = work, submit: Callable = submit, now: Callable[[], float] = time.time,
    ):
        self._config, self._store, self._jira, self._github = config, store, jira, github
        self._work, self._submit, self._now = work, submit, now

    def recover(self) -> None:
        """Queue the coding that an earlier run of the service did not finish, to go on with it."""
        for run in self._store.list_runs():
            if run.outcome is None:
                with try_lock(ticket_lock(self._config, run.ticket_key)) as alone:
                    if alone:  # otherwise someone is at it by hand
                        close_interrupted(self._store, self._config, run.ticket_key)
        for job in self._store.jobs_in(JobState.CODING):
            if job.attempts >= ATTEMPTS:
                self._fail(job, "taskbot was stopped each time while it worked on this.", attempts=job.attempts)
            else:
                log.info("%s: coding was interrupted and will go on", job.ticket_key)
                self._store.update_job(job.id, JobState.QUEUED, attempts=job.attempts)

    def step(self) -> bool:
        """Take the next job one state further. Returns False when nothing is due."""
        job = self._store.next_job(self._now())
        if job is None:
            return False
        try:
            {
                JobState.QUEUED: self._code,
                JobState.SUBMITTING: self._open_pull_request,
                JobState.HOLDING: self._hold,
                JobState.STUCK: self._report_stuck,
                JobState.FAILING: self._report_failure,
            }[job.state](job)
        except _TEMPORARY as error:
            self._retry(job, error)
        except (WorkError, AgentError, SandboxError) as error:
            self._fail(job, str(error))
        except Exception as error:
            log.exception("%s: unexpected error", job.ticket_key)
            if job.state in (JobState.HOLDING, JobState.STUCK, JobState.FAILING):
                self._retry(job, error)
            else:
                self._fail(job, f"unexpected error ({type(error).__name__}). The service's log has the details.")
        return True

    # -- the states --------------------------------------------------------

    def _code(self, job: Job) -> None:
        # Counted first, so that a run that is cut off counts too.
        self._store.update_job(job.id, JobState.CODING, attempts=job.attempts + 1)
        if not self._wanted(job):
            return
        self._keep_earlier_work(job)
        log.info("%s: coding starts (attempt %d of %d)", job.ticket_key, job.attempts + 1, ATTEMPTS)
        result = self._work(job.ticket_key, self._config, self._store, fresh=True, job_id=job.id)
        log.info("%s: coded as %s, estimated cost $%.2f", job.ticket_key, result.commit, result.cost_usd)
        self._store.update_job(job.id, JobState.SUBMITTING if result.review_passed else JobState.HOLDING)

    def _open_pull_request(self, job: Job) -> None:
        if not self._wanted(job):
            return
        pull = self._submit(job.ticket_key, self._config, self._store, self._jira, self._github)
        log.info("%s: ready for review: %s", job.ticket_key, pull.url)
        self._store.update_job(job.id, JobState.DONE)

    def _hold(self, job: Job) -> None:
        if not self._wanted(job):
            return
        finished = Finished.load(Workspace(self._config.work_folder / job.ticket_key))
        self._comment(job, (
            "The code is written and the tests pass, but I have not opened a pull request, because the change did not "
            f"get through its review.\n\n{finished.summary}\n\n{finished.review}\n\n"
            f"To open the pull request anyway, run `taskbot submit {job.ticket_key}`. To have it written again, move "
            "the ticket back to **Ready for agent**."
        ))
        self._set_outcome(job, RunOutcome.HELD)
        self._store.update_job(job.id, JobState.HELD)

    def _report_failure(self, job: Job) -> None:
        if not self._wanted(job):
            return
        self._comment(job, (
            f"{job.report}\n\nMove the ticket back to **Ready for agent** to try again. On the computer that runs "
            f"taskbot, `taskbot runs {job.ticket_key}` shows what was done."
        ))
        self._jira.move_ticket(job.ticket_key, Column.NEEDS_INFO)
        self._store.set_status(job.source, job.ticket_key, TaskStatus.NEEDS_INFO)
        self._store.update_job(job.id, JobState.FAILED)

    def _report_stuck(self, job: Job) -> None:
        """Say that only the publishing failed. The ticket stays where it is, because that is where submit needs it."""
        if not self._wanted(job):
            return
        self._comment(job, (
            f"{job.report}\n\nThe code is kept. Once the cause is fixed, run `taskbot submit {job.ticket_key}` to finish "
            "this without writing it again. To have it written again, move the ticket back to **Ready for agent**."
        ))
        self._store.update_job(job.id, JobState.FAILED)

    # -- helpers -----------------------------------------------------------

    def _wanted(self, job: Job) -> bool:
        """Whether the ticket still waits for this job. If not, the job is cancelled."""
        stored = self._store.get_task(job.source, job.ticket_key)
        ticket = self._jira.get_ticket(job.ticket_key)
        column = lambda name: ticket.status.casefold() == self._config.columns[name].casefold()
        skipped = self._config.skipped_labels(ticket.labels)
        # The last step of a state moves the ticket, and may have happened just before the service stopped.
        moved = {JobState.SUBMITTING: Column.IN_REVIEW, JobState.STUCK: Column.IN_REVIEW, JobState.FAILING: Column.NEEDS_INFO}.get(job.state)
        if skipped:
            reason = f"it has the label {', '.join(sorted(skipped))}"
        elif self._store.has_newer_job(job):
            reason = "it was handed over again"
        elif not (column(Column.IN_PROGRESS) or (moved and column(moved))):
            reason = f'it is in "{ticket.status}"'
        elif stored.status not in (TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW):
            reason = f"its task is {stored.status}"
        else:
            return True
        log.info("%s: not worked on: %s", job.ticket_key, reason)
        self._set_outcome(job, RunOutcome.CANCELLED)
        self._store.update_job(job.id, JobState.CANCELLED)
        return False

    def _set_outcome(self, job: Job, outcome: RunOutcome, error: str | None = None) -> None:
        """Record what became of the code, if the job got as far as finishing it."""
        if job.state in (JobState.SUBMITTING, JobState.HOLDING):
            run = next((run for run in self._store.list_runs(job.ticket_key) if run.job_id == job.id), None)
            if run:
                self._store.set_run_outcome(run.id, outcome, error=error)

    def _comment(self, job: Job, text: str) -> None:
        key = (job.source, job.ticket_key, f"job-{job.id}", str(job.state))
        if not self._store.has_comment(*key):
            self._store.record_comment(*key, self._jira.post_comment(job.ticket_key, text))

    def _retry(self, job: Job, error: Exception) -> None:
        attempts = job.attempts + 1
        # Telling the ticket is tried for as long as it takes. There is no other way to report.
        if attempts >= ATTEMPTS and job.state in (JobState.QUEUED, JobState.SUBMITTING):
            self._fail(job, str(error))
            return
        delay = RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1]
        log.warning("%s: %s; will retry in %d seconds", job.ticket_key, str(error).partition("\n")[0], delay)
        self._store.update_job(job.id, job.state, attempts=attempts, not_before=self._now() + delay, report=job.report)

    def _fail(self, job: Job, reason: str, attempts: int | None = None) -> None:
        """Give up on the job. `attempts` is how often it was tried, if the job already counts the last one."""
        log.warning("%s: could not be finished: %s", job.ticket_key, reason)
        self._set_outcome(job, RunOutcome.FAILED, reason)
        first, _, details = reason.strip().partition("\n\n")
        attempts = attempts or job.attempts + 1
        after = f", after {attempts} attempts" if attempts > 1 else ""
        written = job.state is JobState.SUBMITTING
        report = (
            f"The code is written and the tests pass, but I could not hand it over for review{after}." if written
            else f"I could not finish writing the code for this ticket{after}."
        ) + f"\n\nReason: {first}"
        if details:
            fence = "`" * 8  # longer than any the details are likely to have
            report += f"\n\n{fence}\n{details[-REASON_LIMIT:]}\n{fence}"
        self._store.update_job(job.id, JobState.STUCK if written else JobState.FAILING, report=report)

    def _keep_earlier_work(self, job: Job) -> None:
        """Move the ticket's folder aside, because someone may have worked in it.

        What this job's own earlier attempt left is not moved: the work goes on
        from it, or starts again in its place.
        """
        ticket_key = job.ticket_key
        space = Workspace(self._config.work_folder / ticket_key)
        progress = Progress.load(progress_file(space))
        if progress and progress.job_id == job.id:
            return
        if not space.root.exists() or (job.attempts and not finished_file(space).exists()):
            return
        kept = Workspace(space.root.with_name(f"{ticket_key}.previous"))
        shutil.rmtree(kept.root, ignore_errors=True)
        space.root.rename(kept.root)
        if kept.repo.exists():
            # The clone names the place of its git data in full.
            (kept.repo / ".git").write_text(f"gitdir: {kept.git_dir}\n", encoding="utf-8")
        log.info("%s: moved the earlier work to %s", ticket_key, kept.root)


def lock_path(config: Config) -> Path:
    return config.work_folder / "worker.lock"


def run_once(worker: Worker, config: Config) -> None:
    """Do every job that is due, then return."""
    with try_lock(lock_path(config)) as alone:
        if not alone:
            log.info("another taskbot is doing the coding")
            return
        worker.recover()
        while worker.step():
            pass


def run_forever(make_worker: Callable[[], Worker], config: Config, wake: threading.Event) -> None:
    """The body of the worker's thread. `wake` is set when a job is added."""
    worker = make_worker()
    while True:
        with try_lock(lock_path(config)) as alone:
            if alone:
                worker.recover()
                while True:
                    wake.clear()
                    try:
                        while worker.step():
                            pass
                    except Exception:
                        log.exception("the worker failed; it will go on")
                    wake.wait(IDLE_WAIT)
        log.info("another taskbot is doing the coding; waiting for it to stop")
        time.sleep(IDLE_WAIT)
