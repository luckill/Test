"""Task records in SQLite.

`tasks` holds one row per ticket. `handoffs` holds one row per move of a
ticket into "Ready for agent", which is what makes a repeat trigger for the
same move a no-op, and records how that hand-off was triaged. `bot_comments`
remembers which comments on a ticket the service posted itself. `jobs` is the
queue of tickets to code. `runs` and `run_steps` are the history of what Claude
did, how it ended and what it cost.

A database made by an earlier version gains the newer columns when it is opened.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path

from .cost import Spend, Usage
from .task import Draft, Task, TaskStatus, TaskType

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id                  INTEGER PRIMARY KEY,
    source              TEXT NOT NULL,
    ticket_key          TEXT NOT NULL,
    type                TEXT NOT NULL CHECK (type IN ('bug', 'chore', 'feature')),
    story               TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL,  -- JSON array of strings
    out_of_scope        TEXT NOT NULL,  -- JSON array of strings
    pointers            TEXT NOT NULL,  -- JSON array of strings
    repo                TEXT NOT NULL,
    status              TEXT NOT NULL,
    plan                TEXT,           -- the technical plan, once one is posted
    draft               TEXT,           -- JSON: the drafted specification awaiting approval, if any
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (source, ticket_key)
);
CREATE TABLE IF NOT EXISTS handoffs (
    source           TEXT NOT NULL,
    ticket_key       TEXT NOT NULL,
    status_change_id TEXT NOT NULL,
    outcome          TEXT NOT NULL,  -- created | reentered | approved
    received_at      TEXT NOT NULL,
    acknowledged_at  TEXT,           -- when the ticket was told; NULL until then
    classification   TEXT,           -- complete | partial | none; NULL if the story was not assessed
    reply            TEXT,           -- the comment to post in answer; NULL until decided
    reply_kind       TEXT,           -- plan | questions | draft | approved | failed: what the reply is
    triaged_at       TEXT,           -- when the answer was carried out
    PRIMARY KEY (source, ticket_key, status_change_id)
);
CREATE TABLE IF NOT EXISTS bot_comments (
    source           TEXT NOT NULL,
    ticket_key       TEXT NOT NULL,
    status_change_id TEXT NOT NULL,
    kind             TEXT NOT NULL,  -- received, or the reply_kind of the hand-off
    comment_id       TEXT NOT NULL,
    PRIMARY KEY (source, ticket_key, status_change_id, kind)
);
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    ticket_key  TEXT NOT NULL,
    state       TEXT NOT NULL,            -- see taskbot/worker.py
    attempts    INTEGER NOT NULL DEFAULT 0,  -- at the current state
    not_before  REAL NOT NULL DEFAULT 0,  -- Unix time of the next attempt
    report      TEXT,                     -- what to tell the ticket when the job failed
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,
    ticket_key    TEXT NOT NULL,
    job_id        INTEGER,        -- NULL when it was started by hand
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    outcome       TEXT,           -- NULL while it runs
    error         TEXT,           -- why it failed
    tries         INTEGER,        -- how often the tests were run on the change
    review_fixes  INTEGER,        -- rounds of fixes after a review
    pull_request  INTEGER,
    trace         TEXT            -- the folder with the full record
);
CREATE TABLE IF NOT EXISTS run_steps (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER REFERENCES runs (id),  -- NULL for planning that belongs to no run
    source          TEXT NOT NULL,
    ticket_key      TEXT NOT NULL,
    kind            TEXT NOT NULL,  -- readiness | draft | plan | coding | review
    model           TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    ended_at        TEXT,           -- NULL while it runs
    calls           INTEGER NOT NULL DEFAULT 0,
    input           INTEGER NOT NULL DEFAULT 0,  -- tokens, here and below
    output          INTEGER NOT NULL DEFAULT 0,
    cache_read      INTEGER NOT NULL DEFAULT 0,
    cache_write_5m  INTEGER NOT NULL DEFAULT 0,
    cache_write_1h  INTEGER NOT NULL DEFAULT 0,
    cost_usd        REAL,           -- NULL when it is not known
    approximate     INTEGER NOT NULL DEFAULT 0  -- 1 when worked out from the trace of a session that was cut off
);
"""

# Columns added after the first version, for databases that already exist.
_ADDED_COLUMNS = (
    ("handoffs", "failures", "INTEGER NOT NULL DEFAULT 0"),  # how often handling it failed
    ("tasks", "draft", "TEXT"),
    ("handoffs", "reply_kind", "TEXT"),
    ("tasks", "pushed_commit", "TEXT"),
    ("tasks", "pull_request", "INTEGER"),
    ("tasks", "pull_request_url", "TEXT"),
    ("runs", "paused", "REAL NOT NULL DEFAULT 0"),  # seconds between an interruption and going on
)

# What a reply saved before `reply_kind` existed was, going by the classification.
_EARLIER_REPLY_KINDS = {"complete": "plan", "partial": "questions", None: "failed"}


class Handoff(StrEnum):
    CREATED = "created"  # first time the ticket was handed over: a new task
    REENTERED = "reentered"  # the ticket came back to the column: same task
    APPROVED = "approved"  # it came back unchanged from "Plan review": the draft is now the task
    DUPLICATE = "duplicate"  # this move was already recorded


@dataclass(frozen=True)
class StoredTask:
    task: Task
    status: TaskStatus
    created_at: str
    updated_at: str
    plan: str | None = None
    draft: Draft | None = None  # the specification awaiting approval, if any
    pushed_commit: str | None = None  # what taskbot last pushed to the ticket's branch
    pull_request: int | None = None
    pull_request_url: str | None = None


@dataclass(frozen=True)
class HandoffRecord:
    outcome: Handoff
    acknowledged: bool
    classification: str | None
    reply: str | None
    reply_kind: str | None
    triaged: bool

    @property
    def decided(self) -> bool:
        """Whether triage has already chosen how to answer this hand-off."""
        return self.reply_kind is not None


class JobState(StrEnum):
    QUEUED = "queued"
    CODING = "coding"
    SUBMITTING = "submitting"
    HOLDING = "holding"
    STUCK = "stuck"
    FAILING = "failing"
    DONE = "done"
    HELD = "held"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Job:
    id: int
    source: str
    ticket_key: str
    state: JobState
    attempts: int
    report: str | None


class StepKind(StrEnum):
    READINESS = "readiness"
    DRAFT = "draft"
    PLAN = "plan"
    CODING = "coding"
    REVIEW = "review"


class RunOutcome(StrEnum):
    CODED = "coded"  # finished, with nothing published yet
    SUBMITTED = "submitted"  # its pull request was opened or updated
    HELD = "held"  # written, but not published because of its review
    FAILED = "failed"
    CANCELLED = "cancelled"  # the ticket was moved or handed over again
    INTERRUPTED = "interrupted"  # the service stopped


@dataclass(frozen=True)
class Step:
    """One use of Claude for a ticket."""

    id: int
    run_id: int | None
    source: str
    ticket_key: str
    kind: StepKind
    model: str
    started_at: str
    ended_at: str | None
    spend: Spend
    approximate: bool


@dataclass(frozen=True)
class Run:
    """One attempt at the code for a ticket."""

    id: int
    source: str
    ticket_key: str
    job_id: int | None
    started_at: str
    ended_at: str | None
    outcome: RunOutcome | None
    error: str | None
    tries: int | None
    review_fixes: int | None
    pull_request: int | None
    trace: str | None
    paused: float = 0.0  # seconds in which nothing was done, between an interruption and going on


class Store:
    def __init__(self, path: str | Path):
        # Autocommit mode; transactions are opened explicitly below.
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        for table, column, kind in _ADDED_COLUMNS:
            if column not in {row["name"] for row in self._db.execute(f"PRAGMA table_info({table})")}:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    def close(self) -> None:
        self._db.close()

    # -- hand-offs ---------------------------------------------------------

    def record_handoff(self, task: Task, status_change_id: str, approves_draft: bool = False) -> Handoff:
        """Record that a ticket was handed over, creating or refreshing its task.

        A repeat of a move already recorded changes nothing. `approves_draft`
        marks a hand-off that approves the draft the task is waiting on; the
        caller passes the task with that draft applied.
        """
        now = _now()
        key = (task.source, task.ticket_key)
        lists = [json.dumps(items) for items in (task.acceptance_criteria, task.out_of_scope, task.pointers)]
        self._db.execute("BEGIN IMMEDIATE")
        try:
            seen = self._db.execute(
                "SELECT 1 FROM handoffs WHERE source = ? AND ticket_key = ? AND status_change_id = ?",
                (*key, status_change_id),
            ).fetchone()
            if seen:
                self._db.execute("ROLLBACK")
                return Handoff.DUPLICATE
            exists = self._db.execute(
                "SELECT 1 FROM tasks WHERE source = ? AND ticket_key = ?", key
            ).fetchone()
            if exists:
                outcome = Handoff.APPROVED if approves_draft else Handoff.REENTERED
                self._db.execute(
                    "UPDATE tasks SET type = ?, story = ?, acceptance_criteria = ?, out_of_scope = ?,"
                    " pointers = ?, repo = ?, updated_at = ? WHERE source = ? AND ticket_key = ?",
                    (str(task.type), task.story, *lists, task.repo, now, *key),
                )
            else:
                outcome = Handoff.CREATED
                self._db.execute(
                    "INSERT INTO tasks (source, ticket_key, type, story, acceptance_criteria, out_of_scope,"
                    " pointers, repo, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (*key, str(task.type), task.story, *lists, task.repo, str(TaskStatus.RECEIVED), now, now),
                )
            self._db.execute(
                "INSERT INTO handoffs (source, ticket_key, status_change_id, outcome, received_at,"
                " acknowledged_at) VALUES (?, ?, ?, ?, ?, ?)",
                # Only a new task is announced on the ticket.
                (*key, status_change_id, str(outcome), now, None if outcome is Handoff.CREATED else now),
            )
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        return outcome

    def get_handoff(self, source: str, ticket_key: str, status_change_id: str) -> HandoffRecord | None:
        row = self._db.execute(
            "SELECT * FROM handoffs WHERE source = ? AND ticket_key = ? AND status_change_id = ?",
            (source, ticket_key, status_change_id),
        ).fetchone()
        if row is None:
            return None
        reply_kind = row["reply_kind"]
        if reply_kind is None and row["reply"] is not None:
            reply_kind = _EARLIER_REPLY_KINDS.get(row["classification"])
        return HandoffRecord(
            outcome=Handoff(row["outcome"]),
            acknowledged=row["acknowledged_at"] is not None,
            classification=row["classification"],
            reply=row["reply"],
            reply_kind=reply_kind,
            triaged=row["triaged_at"] is not None,
        )

    def is_acknowledged(self, source: str, ticket_key: str, status_change_id: str) -> bool:
        handoff = self.get_handoff(source, ticket_key, status_change_id)
        return handoff is not None and handoff.acknowledged

    def mark_acknowledged(self, source: str, ticket_key: str, status_change_id: str) -> None:
        self._db.execute(
            "UPDATE handoffs SET acknowledged_at = ? WHERE source = ? AND ticket_key = ?"
            " AND status_change_id = ? AND acknowledged_at IS NULL",
            (_now(), source, ticket_key, status_change_id),
        )

    def count_failure(self, source: str, ticket_key: str, status_change_id: str) -> int:
        """Note that handling this hand-off failed. Returns how often that has happened, or 0 if it is not recorded."""
        key = (source, ticket_key, status_change_id)
        where = "WHERE source = ? AND ticket_key = ? AND status_change_id = ?"
        self._db.execute(f"UPDATE handoffs SET failures = failures + 1 {where}", key)
        row = self._db.execute(f"SELECT failures FROM handoffs {where}", key).fetchone()
        return row["failures"] if row else 0

    def save_decision(
        self,
        source: str,
        ticket_key: str,
        status_change_id: str,
        classification: str | None,
        reply_kind: str,
        reply: str,
        plan: str | None = None,
        draft: Draft | None = None,
    ) -> None:
        """Remember what triage decided, so a retry acts on the same decision.

        `draft` becomes the specification the task is waiting on. Any other
        decision clears one saved earlier, so a draft can only be approved
        while it is the agent's latest answer.
        """
        now = _now()
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._db.execute(
                "UPDATE handoffs SET classification = ?, reply = ?, reply_kind = ? WHERE source = ?"
                " AND ticket_key = ? AND status_change_id = ?",
                (classification, reply, reply_kind, source, ticket_key, status_change_id),
            )
            self._db.execute(
                "UPDATE tasks SET draft = ?, updated_at = ? WHERE source = ? AND ticket_key = ?",
                (json.dumps(draft.to_dict()) if draft else None, now, source, ticket_key),
            )
            if plan is not None:
                self._db.execute(
                    "UPDATE tasks SET plan = ?, updated_at = ? WHERE source = ? AND ticket_key = ?",
                    (plan, now, source, ticket_key),
                )
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def mark_triaged(self, source: str, ticket_key: str, status_change_id: str, status: TaskStatus) -> None:
        """Close the hand-off and set the task's status in one step."""
        now = _now()
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._db.execute(
                "UPDATE handoffs SET triaged_at = ? WHERE source = ? AND ticket_key = ? AND status_change_id = ?",
                (now, source, ticket_key, status_change_id),
            )
            self._db.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE source = ? AND ticket_key = ?",
                (str(status), now, source, ticket_key),
            )
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    # -- comments the service posted ---------------------------------------

    def record_comment(self, source: str, ticket_key: str, status_change_id: str, kind: str, comment_id: str) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO bot_comments (source, ticket_key, status_change_id, kind, comment_id)"
            " VALUES (?, ?, ?, ?, ?)",
            (source, ticket_key, status_change_id, kind, comment_id),
        )

    def has_comment(self, source: str, ticket_key: str, status_change_id: str, kind: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM bot_comments WHERE source = ? AND ticket_key = ? AND status_change_id = ? AND kind = ?",
            (source, ticket_key, status_change_id, kind),
        ).fetchone() is not None

    def bot_comments(self, source: str, ticket_key: str) -> dict[str, str]:
        """Every comment the service posted on a ticket, as comment id -> kind."""
        rows = self._db.execute(
            "SELECT comment_id, kind FROM bot_comments WHERE source = ? AND ticket_key = ?", (source, ticket_key)
        )
        return {row["comment_id"]: row["kind"] for row in rows}

    # -- tasks -------------------------------------------------------------

    def get_task(self, source: str, ticket_key: str) -> StoredTask | None:
        row = self._db.execute(
            "SELECT * FROM tasks WHERE source = ? AND ticket_key = ?", (source, ticket_key)
        ).fetchone()
        return _stored(row) if row else None

    def list_tasks(self) -> list[StoredTask]:
        return [_stored(row) for row in self._db.execute("SELECT * FROM tasks ORDER BY id")]

    def set_status(self, source: str, ticket_key: str, status: TaskStatus) -> None:
        changed = self._db.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE source = ? AND ticket_key = ?",
            (str(status), _now(), source, ticket_key),
        ).rowcount
        if not changed:
            raise KeyError(f"no task for {source} {ticket_key}")

    def save_pushed_commit(self, source: str, ticket_key: str, commit: str) -> None:
        self._db.execute(
            "UPDATE tasks SET pushed_commit = ?, updated_at = ? WHERE source = ? AND ticket_key = ?",
            (commit, _now(), source, ticket_key),
        )

    def save_pull_request(self, source: str, ticket_key: str, number: int, url: str) -> None:
        self._db.execute(
            "UPDATE tasks SET pull_request = ?, pull_request_url = ?, updated_at = ?"
            " WHERE source = ? AND ticket_key = ?",
            (number, url, _now(), source, ticket_key),
        )

    # -- jobs --------------------------------------------------------------

    def add_job(self, source: str, ticket_key: str) -> None:
        """Queue a ticket to be coded, unless it is queued already."""
        now = _now()
        self._db.execute(
            "INSERT INTO jobs (source, ticket_key, state, created_at, updated_at) SELECT ?, ?, ?, ?, ?"
            " WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE source = ? AND ticket_key = ? AND state = ?)",
            (source, ticket_key, str(JobState.QUEUED), now, now, source, ticket_key, str(JobState.QUEUED)),
        )

    def next_job(self, now: float) -> Job | None:
        """The oldest job that is due. One that is queued waits until triage is through with its ticket."""
        row = self._db.execute(
            "SELECT jobs.* FROM jobs JOIN tasks USING (source, ticket_key) WHERE not_before <= ?"
            " AND (state IN (?, ?, ?, ?) OR (state = ? AND status = ?)) ORDER BY jobs.id LIMIT 1",
            (now, str(JobState.SUBMITTING), str(JobState.HOLDING), str(JobState.STUCK), str(JobState.FAILING),
             str(JobState.QUEUED), str(TaskStatus.IN_PROGRESS)),
        ).fetchone()
        return _job(row) if row else None

    def jobs_in(self, state: JobState) -> list[Job]:
        return [_job(row) for row in self._db.execute("SELECT * FROM jobs WHERE state = ? ORDER BY id", (str(state),))]

    def has_newer_job(self, job: Job) -> bool:
        return self._db.execute(
            "SELECT 1 FROM jobs WHERE source = ? AND ticket_key = ? AND id > ?", (job.source, job.ticket_key, job.id)
        ).fetchone() is not None

    def update_job(
        self, job_id: int, state: JobState, *, attempts: int = 0, not_before: float = 0, report: str | None = None
    ) -> None:
        self._db.execute(
            "UPDATE jobs SET state = ?, attempts = ?, not_before = ?, report = ?, updated_at = ? WHERE id = ?",
            (str(state), attempts, not_before, report, _now(), job_id),
        )

    # -- history -----------------------------------------------------------

    def start_run(self, source: str, ticket_key: str, job_id: int | None = None) -> int:
        """Record that work on a ticket's code begins. Returns the run's id.

        The planning since the ticket's last run becomes part of this one.
        """
        self._db.execute("BEGIN IMMEDIATE")
        try:
            run_id = self._db.execute(
                "INSERT INTO runs (source, ticket_key, job_id, started_at) VALUES (?, ?, ?, ?)",
                (source, ticket_key, job_id, _now()),
            ).lastrowid
            self._db.execute(
                "UPDATE run_steps SET run_id = ? WHERE source = ? AND ticket_key = ? AND run_id IS NULL"
                " AND ended_at IS NOT NULL",
                (run_id, source, ticket_key),
            )
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        return run_id

    def set_run_trace(self, run_id: int, trace: str) -> None:
        self._db.execute("UPDATE runs SET trace = ? WHERE id = ?", (trace, run_id))

    def finish_run(
        self, run_id: int, outcome: RunOutcome, *, error: str | None = None, tries: int | None = None,
        review_fixes: int | None = None, ended_at: str | None = None,
    ) -> None:
        self._db.execute(
            "UPDATE runs SET ended_at = ?, outcome = ?, error = ?, tries = ?, review_fixes = ? WHERE id = ?",
            (ended_at or _now(), str(outcome), error, tries, review_fixes, run_id),
        )

    def reopen_run(self, run_id: int) -> None:
        """Go on with a run that was interrupted."""
        row = self._db.execute("SELECT ended_at FROM runs WHERE id = ?", (run_id,)).fetchone()
        ended = row["ended_at"] or _now()
        pause = (datetime.fromisoformat(_now()) - datetime.fromisoformat(ended)).total_seconds()
        self._db.execute(
            "UPDATE runs SET ended_at = NULL, outcome = NULL, error = NULL, paused = paused + ? WHERE id = ?",
            (max(0.0, pause), run_id),
        )

    def set_run_outcome(
        self, run_id: int, outcome: RunOutcome, *, error: str | None = None, pull_request: int | None = None
    ) -> None:
        """Record what became of a run whose code was finished."""
        self._db.execute(
            "UPDATE runs SET outcome = ?, error = ?, pull_request = COALESCE(?, pull_request) WHERE id = ?",
            (str(outcome), error, pull_request, run_id),
        )

    def list_runs(self, ticket_key: str | None = None) -> list[Run]:
        """The runs, the latest first."""
        rows = self._db.execute(
            "SELECT * FROM runs WHERE ? IS NULL OR ticket_key = ? ORDER BY id DESC", (ticket_key, ticket_key)
        )
        return [
            Run(**{**dict(row), "outcome": RunOutcome(row["outcome"]) if row["outcome"] else None}) for row in rows
        ]

    def start_step(self, source: str, ticket_key: str, kind: StepKind, model: str, run_id: int | None = None) -> int:
        """Record that Claude is put to work. Returns the step's id."""
        return self._db.execute(
            "INSERT INTO run_steps (run_id, source, ticket_key, kind, model, started_at) VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, source, ticket_key, str(kind), model, _now()),
        ).lastrowid

    def finish_step(
        self, step_id: int, spend: Spend, *, model: str | None = None, approximate: bool = False,
        ended_at: str | None = None,
    ) -> None:
        """Record what a step used. `model` is the one that answered, if that is not the one that was asked."""
        usage = spend.usage
        self._db.execute(
            "UPDATE run_steps SET ended_at = ?, calls = ?, input = ?, output = ?, cache_read = ?, cache_write_5m = ?,"
            " cache_write_1h = ?, cost_usd = ?, approximate = ?, model = COALESCE(?, model) WHERE id = ?",
            (ended_at or _now(), spend.calls, usage.input, usage.output, usage.cache_read, usage.cache_write_5m,
             usage.cache_write_1h, spend.cost_usd, int(approximate), model, step_id),
        )

    def drop_step(self, step_id: int) -> None:
        """Forget a step in which Claude was never reached."""
        self._db.execute("DELETE FROM run_steps WHERE id = ?", (step_id,))

    def list_steps(self, ticket_key: str | None = None) -> list[Step]:
        """The steps in the order they were taken, with those that belong to no run."""
        rows = self._db.execute(
            "SELECT * FROM run_steps WHERE ? IS NULL OR ticket_key = ? ORDER BY id", (ticket_key, ticket_key)
        )
        return [_step(row) for row in rows]


def _step(row: sqlite3.Row) -> Step:
    usage = Usage(row["input"], row["output"], row["cache_read"], row["cache_write_5m"], row["cache_write_1h"])
    return Step(
        id=row["id"],
        run_id=row["run_id"],
        source=row["source"],
        ticket_key=row["ticket_key"],
        kind=StepKind(row["kind"]),
        model=row["model"],
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        spend=Spend(row["calls"], usage, row["cost_usd"]),
        approximate=bool(row["approximate"]),
    )


def _job(row: sqlite3.Row) -> Job:
    return Job(row["id"], row["source"], row["ticket_key"], JobState(row["state"]), row["attempts"], row["report"])


def _stored(row: sqlite3.Row) -> StoredTask:
    return StoredTask(
        task=Task(
            source=row["source"],
            ticket_key=row["ticket_key"],
            type=TaskType(row["type"]),
            story=row["story"],
            repo=row["repo"],
            acceptance_criteria=json.loads(row["acceptance_criteria"]),
            out_of_scope=json.loads(row["out_of_scope"]),
            pointers=json.loads(row["pointers"]),
        ),
        status=TaskStatus(row["status"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        plan=row["plan"],
        draft=Draft(**json.loads(row["draft"])) if row["draft"] else None,
        pushed_commit=row["pushed_commit"],
        pull_request=row["pull_request"],
        pull_request_url=row["pull_request_url"],
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
