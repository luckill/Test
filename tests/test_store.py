import sqlite3

import pytest

from taskbot.cost import Spend, Usage
from taskbot.store import Handoff, RunOutcome, StepKind, Store
from taskbot.task import Draft, Task, TaskStatus, TaskType

DRAFT = Draft(
    story="As a customer, I want it fixed.", acceptance_criteria=["It works for EUR."],
    out_of_scope=["USD"], assumptions=["Full refunds only."],
)


def make_task(**changes):
    values = dict(
        source="jira", ticket_key="PAY-1", type=TaskType.BUG, story="Fix it.", repo="acme/payments",
        acceptance_criteria=["Works"], out_of_scope=["Rewrite"], pointers=["a.py"],
    )
    values.update(changes)
    return Task(**values)


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "tasks.db")
    yield store
    store.close()


def test_first_handoff_creates_a_received_task(store):
    assert store.record_handoff(make_task(), "101") is Handoff.CREATED
    stored = store.get_task("jira", "PAY-1")
    assert stored.task == make_task()
    assert stored.status is TaskStatus.RECEIVED
    assert not store.is_acknowledged("jira", "PAY-1", "101")


def test_same_status_change_is_a_duplicate_and_changes_nothing(store):
    store.record_handoff(make_task(), "101")
    assert store.record_handoff(make_task(story="Edited."), "101") is Handoff.DUPLICATE
    assert store.get_task("jira", "PAY-1").task.story == "Fix it."
    assert len(store.list_tasks()) == 1


def test_new_status_change_refreshes_the_same_task_and_keeps_its_status(store):
    store.record_handoff(make_task(), "101")
    store.set_status("jira", "PAY-1", TaskStatus.NEEDS_INFO)
    assert store.record_handoff(make_task(story="Clearer."), "102") is Handoff.REENTERED
    stored = store.get_task("jira", "PAY-1")
    assert (stored.task.story, stored.status) == ("Clearer.", TaskStatus.NEEDS_INFO)
    assert len(store.list_tasks()) == 1
    assert store.is_acknowledged("jira", "PAY-1", "102")


def test_acknowledgement(store):
    store.record_handoff(make_task(), "101")
    store.mark_acknowledged("jira", "PAY-1", "101")
    assert store.is_acknowledged("jira", "PAY-1", "101")
    assert not store.is_acknowledged("jira", "PAY-1", "999")


def test_tasks_are_kept_apart_by_ticket_and_survive_reopening(tmp_path):
    store = Store(tmp_path / "tasks.db")
    store.record_handoff(make_task(), "101")
    store.record_handoff(make_task(ticket_key="PAY-2"), "101")
    store.close()
    reopened = Store(tmp_path / "tasks.db")
    assert [stored.task.ticket_key for stored in reopened.list_tasks()] == ["PAY-1", "PAY-2"]
    assert reopened.record_handoff(make_task(), "101") is Handoff.DUPLICATE
    reopened.close()


def test_set_status_for_an_unknown_task_fails(store):
    with pytest.raises(KeyError):
        store.set_status("jira", "PAY-404", TaskStatus.DONE)


def test_triage_decision_is_saved_and_closed(store):
    store.record_handoff(make_task(), "101")
    handoff = store.get_handoff("jira", "PAY-1", "101")
    assert (handoff.decided, handoff.triaged, handoff.classification, handoff.reply) == (False, False, None, None)
    assert (handoff.outcome, handoff.reply_kind) == (Handoff.CREATED, None)

    store.save_decision("jira", "PAY-1", "101", "complete", "plan", "**Technical plan**", plan="Do it.")
    handoff = store.get_handoff("jira", "PAY-1", "101")
    assert (handoff.decided, handoff.triaged, handoff.classification) == (True, False, "complete")
    assert (handoff.reply_kind, handoff.reply) == ("plan", "**Technical plan**")
    assert store.get_task("jira", "PAY-1").plan == "Do it."

    store.mark_triaged("jira", "PAY-1", "101", TaskStatus.IN_PROGRESS)
    assert store.get_handoff("jira", "PAY-1", "101").triaged
    assert store.get_task("jira", "PAY-1").status is TaskStatus.IN_PROGRESS
    assert store.get_handoff("jira", "PAY-1", "999") is None


def test_a_reply_without_a_classification_still_counts_as_decided(store):
    store.record_handoff(make_task(), "101")
    store.save_decision("jira", "PAY-1", "101", None, "failed", "I could not assess this ticket.")
    handoff = store.get_handoff("jira", "PAY-1", "101")
    assert handoff.decided and handoff.classification is None


def test_a_draft_waits_with_the_task_until_another_decision_replaces_it(store):
    store.record_handoff(make_task(acceptance_criteria=[]), "101")
    assert store.get_task("jira", "PAY-1").draft is None
    store.save_decision("jira", "PAY-1", "101", "none", "draft", "Here is a draft.", plan="Do it.", draft=DRAFT)
    stored = store.get_task("jira", "PAY-1")
    assert (stored.draft, stored.plan) == (DRAFT, "Do it.")
    assert stored.task.acceptance_criteria == []  # the task itself is not touched

    store.record_handoff(make_task(acceptance_criteria=["Now given."]), "102")
    assert store.get_task("jira", "PAY-1").draft == DRAFT  # a new hand-off alone does not drop it
    store.save_decision("jira", "PAY-1", "102", "partial", "questions", "Which currency?")
    stored = store.get_task("jira", "PAY-1")
    assert (stored.draft, stored.plan) == (None, "Do it.")


def test_a_handoff_that_approves_the_draft_is_recorded_as_approved(store):
    store.record_handoff(make_task(acceptance_criteria=[]), "101")
    approved = DRAFT.apply(make_task(acceptance_criteria=[]))
    assert store.record_handoff(approved, "102", approves_draft=True) is Handoff.APPROVED
    assert store.get_handoff("jira", "PAY-1", "102").outcome is Handoff.APPROVED
    assert store.is_acknowledged("jira", "PAY-1", "102")  # "Task received" is not posted again
    assert store.get_task("jira", "PAY-1").task == approved
    assert store.record_handoff(approved, "102", approves_draft=True) is Handoff.DUPLICATE


def test_a_database_from_before_drafts_gains_the_new_columns_when_opened(tmp_path):
    path = tmp_path / "tasks.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY, source TEXT NOT NULL, ticket_key TEXT NOT NULL, type TEXT NOT NULL,
            story TEXT NOT NULL, acceptance_criteria TEXT NOT NULL, out_of_scope TEXT NOT NULL,
            pointers TEXT NOT NULL, repo TEXT NOT NULL, status TEXT NOT NULL, plan TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (source, ticket_key)
        );
        CREATE TABLE handoffs (
            source TEXT NOT NULL, ticket_key TEXT NOT NULL, status_change_id TEXT NOT NULL,
            outcome TEXT NOT NULL, received_at TEXT NOT NULL, acknowledged_at TEXT,
            classification TEXT, reply TEXT, triaged_at TEXT,
            PRIMARY KEY (source, ticket_key, status_change_id)
        );
        INSERT INTO tasks VALUES (1, 'jira', 'PAY-1', 'bug', 'Fix it.', '["Works"]', '[]', '[]',
            'acme/payments', 'received', NULL, '2026-11-12T00:00:00+00:00', '2026-11-12T00:00:00+00:00');
        INSERT INTO handoffs VALUES ('jira', 'PAY-1', '101', 'created', 't', 't', 'complete', 'A plan', NULL);
        INSERT INTO handoffs VALUES ('jira', 'PAY-1', '102', 'reentered', 't', 't', 'partial', 'Questions', NULL);
        INSERT INTO handoffs VALUES ('jira', 'PAY-1', '103', 'reentered', 't', 't', NULL, 'It failed', NULL);
        INSERT INTO handoffs VALUES ('jira', 'PAY-1', '104', 'reentered', 't', 't', 'none', NULL, 't');
    """)
    old.commit()
    old.close()

    store = Store(path)
    assert store.get_task("jira", "PAY-1").draft is None
    # A reply saved by the earlier version still says what kind of reply it was.
    kinds = [store.get_handoff("jira", "PAY-1", change).reply_kind for change in ("101", "102", "103", "104")]
    assert kinds == ["plan", "questions", "failed", None]
    store.save_decision("jira", "PAY-1", "104", "none", "draft", "Here is a draft.", draft=DRAFT)
    assert store.get_task("jira", "PAY-1").draft == DRAFT
    assert store.get_handoff("jira", "PAY-1", "104").reply_kind == "draft"
    store.close()
    Store(path).close()  # opening it a second time changes nothing


def test_posted_comments_are_remembered_per_handoff(store):
    store.record_handoff(make_task(), "101")
    store.record_comment("jira", "PAY-1", "101", "received", "5001")
    store.record_comment("jira", "PAY-1", "101", "questions", "5002")
    store.record_comment("jira", "PAY-1", "102", "plan", "5003")
    assert store.has_comment("jira", "PAY-1", "101", "questions")
    assert not store.has_comment("jira", "PAY-1", "102", "questions")
    assert store.bot_comments("jira", "PAY-1") == {"5001": "received", "5002": "questions", "5003": "plan"}
    assert store.bot_comments("jira", "PAY-2") == {}


def test_runs_and_their_steps_are_remembered(store):
    planning = store.start_step("jira", "PAY-1", StepKind.PLAN, "claude-opus-5-5")
    store.finish_step(planning, Spend(1, Usage(input=5, output=6), 0.01))
    first = store.start_run("jira", "PAY-1", job_id=7)
    coding = store.start_step("jira", "PAY-1", StepKind.CODING, "claude-opus-5-5", first)
    store.set_run_trace(first, "/traces/PAY-1/run-1")

    # What a crash leaves behind: both are there, and neither has ended.
    [run], [_, step] = store.list_runs(), store.list_steps()
    assert (run.id, run.job_id, run.outcome, run.ended_at, run.trace) == (first, 7, None, None, "/traces/PAY-1/run-1")
    assert (step.run_id, step.kind, step.ended_at, step.spend) == (first, StepKind.CODING, None, Spend(cost_usd=None))

    spend = Spend(3, Usage(1, 2, 3, 4, 5), 0.25)
    store.finish_step(coding, spend, approximate=True)
    store.finish_run(first, RunOutcome.FAILED, error="the tests still fail", tries=3, review_fixes=1)
    second = store.start_run("jira", "PAY-2")
    store.finish_run(second, RunOutcome.CODED)
    store.set_run_outcome(second, RunOutcome.SUBMITTED, pull_request=9)
    assert [(run.outcome, run.pull_request) for run in store.list_runs("PAY-2")] == [(RunOutcome.SUBMITTED, 9)]

    assert [run.id for run in store.list_runs()] == [second, first]
    [run] = store.list_runs("PAY-1")
    assert (run.outcome, run.error, run.tries, run.review_fixes) == (RunOutcome.FAILED, "the tests still fail", 3, 1)
    assert run.trace == "/traces/PAY-1/run-1" and run.ended_at
    assert [(step.run_id, step.spend, step.approximate) for step in store.list_steps("PAY-1")] == [
        (first, Spend(1, Usage(input=5, output=6), 0.01), False), (first, spend, True),
    ]
    assert store.list_steps("PAY-2") == []


def test_a_step_with_an_unknown_price_keeps_its_tokens(store):
    step = store.start_step("jira", "PAY-1", StepKind.PLAN, "my-own-model")
    store.finish_step(step, Spend(1, Usage(output=6), None))
    assert store.list_steps()[0].spend == Spend(1, Usage(output=6), None)


def test_a_step_remembers_which_model_answered(store):
    step = store.start_step("jira", "PAY-1", StepKind.PLAN, "claude-opus-5-5")
    store.finish_step(step, Spend(1), model="claude-opus-4-8")
    store.drop_step(store.start_step("jira", "PAY-1", StepKind.PLAN, "claude-opus-5-5"))
    assert [step.model for step in store.list_steps()] == ["claude-opus-4-8"]
