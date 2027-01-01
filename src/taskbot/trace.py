"""The record of one run: what it did and used, in the database, and its full trace in a folder.

The folder holds what taskbot sent and saw, numbered in order, and the files in
which Claude Code saves its sessions: every message, tool call and result.
Traces quote the ticket, so they stay on this computer.
"""

from __future__ import annotations

import logging
import shutil
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import Config
from .cost import Spend, session_spend
from .leftovers import stop_leftovers
from .store import Run, RunOutcome, StepKind, Store, StoredTask

log = logging.getLogger(__name__)


def session_files(state: Path) -> list[Path]:
    """Where Claude Code keeps its sessions inside its settings folder."""
    return sorted(state.glob("projects/*/*.jsonl"))


class StepRecord:
    """One use of Claude. `spend` stays None when Claude was not reached."""

    def __init__(self) -> None:
        self.spend: Spend | None = None
        self.approximate = False


class RunRecord:
    """The record of a run. `run_id` names an interrupted one to go on with."""

    def __init__(
        self, store: Store, config: Config, task: StoredTask, state: Path, job_id: int | None, run_id: int | None = None
    ):
        self._store, self._source, self._ticket_key = store, task.task.source, task.task.ticket_key
        self._state = state
        self.job_id = job_id
        self.tries = self.review_fixes = 0
        if run_id is None:
            self.id = store.start_run(self._source, self._ticket_key, job_id)
        else:
            self.id = run_id
            store.reopen_run(run_id)
        self._folder = config.trace_folder / self._ticket_key / f"run-{self.id}"
        store.set_run_trace(self.id, str(self._folder))
        self._files = len(list(self._folder.glob("[0-9]*-*")))  # those of the part before the interruption

    @contextmanager
    def step(self, kind: StepKind, model: str) -> Iterator[StepRecord]:
        step_id, step = self._store.start_step(self._source, self._ticket_key, kind, model, self.id), StepRecord()
        try:
            yield step
        except Exception:
            self._store.drop_step(step_id)
            raise
        # Ended from outside, a step stays open here, and is closed from its session files with the run.
        self._store.finish_step(step_id, step.spend or Spend(), approximate=step.approximate)
        _copy_sessions(self._state, self._folder)

    def save(self, name: str, text: str) -> None:
        """Add a file to the trace, after the ones that are there."""
        self._files += 1
        try:
            _private(self._folder)
            (self._folder / f"{self._files:02}-{name}").write_text(text, encoding="utf-8")
        except OSError as error:
            log.warning("%s: part of the trace could not be saved: %s", self._ticket_key, error)

    def finish(self, outcome: RunOutcome, error: str | None = None) -> None:
        _close(self._store, self.id, self._ticket_key, self._state, self._folder)
        self._store.finish_run(self.id, outcome, error=error, tries=self.tries, review_fixes=self.review_fixes)


def close_interrupted(store: Store, config: Config, ticket_key: str) -> None:
    """Finish the record of a run that was cut off. The ticket's folder has to be as the run left it."""
    for run in store.list_runs(ticket_key):
        if run.outcome is None:
            log.info("%s: run %d was interrupted", ticket_key, run.id)
            root = config.work_folder / ticket_key
            stop_leftovers(root)
            ended_at = _last_sign_of_life(run, root, store)
            _close(store, run.id, ticket_key, root / "claude", Path(run.trace or ""), ended_at)
            store.finish_run(run.id, RunOutcome.INTERRUPTED, ended_at=ended_at)


def _last_sign_of_life(run: Run, root: Path, store: Store) -> str:
    """About when a run was cut off, going by what it wrote last."""
    times = [run.started_at, *(step.ended_at for step in store.list_steps(run.ticket_key) if step.run_id == run.id and step.ended_at)]
    for file in (*session_files(root / "claude"), root / "progress.json"):
        if file.exists():
            written = datetime.fromtimestamp(file.stat().st_mtime, timezone.utc)
            times.append(written.isoformat(timespec="seconds"))
    return max(times)


def _close(
    store: Store, run_id: int, ticket_key: str, state: Path, folder: Path, ended_at: str | None = None
) -> None:
    """Save what is still to be saved: the sessions, and what a step that did not end has used."""
    _copy_sessions(state, folder)
    steps = [step for step in store.list_steps(ticket_key) if step.run_id == run_id]
    used = sum((session_spend(file) for file in session_files(state)), Spend())
    # Planning is part of the run, but it is not in the sessions.
    known = sum((step.spend for step in steps if step.ended_at and step.kind in (StepKind.CODING, StepKind.REVIEW)), Spend())
    for step in steps:
        if not step.ended_at:
            store.finish_step(step.id, used - known, approximate=True, ended_at=ended_at)
            used = known  # only one step is open at a time


def _copy_sessions(state: Path, folder: Path) -> None:
    try:
        for file in session_files(state):
            _private(folder / "sessions")
            shutil.copyfile(file, folder / "sessions" / file.name)
    except OSError as error:
        log.warning("the sessions could not be copied to %s: %s", folder, error)


def _private(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
