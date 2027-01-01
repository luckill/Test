"""Triage: decide what to do with a ticket that was handed to the agent.

The readiness check classifies the ticket's story, and the classification
picks the path:

- complete: post the technical plan, move the ticket to "In progress", start.
- partial:  post questions about the gaps only, move the ticket to "Needs
            info". Moving it back to "Ready for agent" is a new hand-off, so
            the check runs again.
- none:     a feature has no acceptance criteria. Draft a story, acceptance
            criteria and a plan, post them in one comment and move the ticket
            to "Plan review". Nothing starts until the draft is approved.

Moving a ticket back from "Plan review" unchanged approves its draft. Intake
recognises that hand-off, and the work starts without asking the model
anything. A reply in the comments or an edited description is not approval:
the check runs again, and a new draft is written with the replies in front
of it.

Bugs and chores can start without acceptance criteria, so they are only ever
complete or partial.

A feature that has no acceptance criteria and does not say what is wanted
either leaves nothing to draft from. It is asked that one question and goes
to "Needs info".
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Callable, Iterator

import anthropic

from .config import Column
from .cost import Spend, call_spend
from .draft import write_draft
from .jira import JiraClient
from .llm import DEFAULT_MODEL, ModelError, OnUsage
from .plan import write_plan
from .readiness import FieldStatus, Readiness, check_readiness
from .store import Handoff, StepKind, Store, StoredTask
from .task import Draft, Task, TaskStatus

log = logging.getLogger(__name__)


class Classification(StrEnum):
    COMPLETE = "complete"  # ready to start as written
    PARTIAL = "partial"  # there are gaps to ask about
    NONE = "none"  # a feature without acceptance criteria: the agent drafts the specification


# What the agent answers a hand-off with. The same word is the kind of the
# comment it posts, and it decides where the ticket and the task go next.
PLAN, QUESTIONS, DRAFT, APPROVED, FAILED = "plan", "questions", "draft", "approved", "failed"

_NEXT = {
    PLAN: (Column.IN_PROGRESS, TaskStatus.IN_PROGRESS),
    QUESTIONS: (Column.NEEDS_INFO, TaskStatus.NEEDS_INFO),
    DRAFT: (Column.PLAN_REVIEW, TaskStatus.PLAN_REVIEW),
    APPROVED: (Column.IN_PROGRESS, TaskStatus.IN_PROGRESS),
    FAILED: (Column.NEEDS_INFO, TaskStatus.NEEDS_INFO),
}
_STARTS_WORK = {PLAN, APPROVED}

APPROVED_COMMENT = "The draft is approved. This is ready to be worked on."


@dataclass(frozen=True)
class Decision:
    """How a hand-off is answered."""

    classification: Classification | None  # None when the story was not assessed
    kind: str  # plan | questions | draft | approved | failed
    reply: str  # the comment to post
    plan: str | None = None
    draft: Draft | None = None


def classify(readiness: Readiness) -> Classification:
    if readiness.ready:
        return Classification.COMPLETE
    if readiness.criteria_required and readiness.acceptance_criteria.status is FieldStatus.MISSING:
        return Classification.NONE
    return Classification.PARTIAL


def questions_comment(readiness: Readiness) -> str:
    """The comment that asks about the gaps: one question per gap, and nothing else.

    The answers are asked for in the description, because that is the only
    place acceptance criteria are read from. Missing criteria do not raise a
    question: the author is told where to put them, and the agent drafts them
    if there are none.
    """
    sections: list[tuple[str, list[str]]] = []
    if readiness.story.status is not FieldStatus.PRESENT:
        sections.append(("Story", [readiness.story.question]))
    asked = [
        f'"{_one_line(check.criterion)}": {check.question}'
        for check in readiness.criteria
        if not check.testable
    ]
    if asked:
        sections.append(("Acceptance criteria", asked))
    # The optional fields only raise a question when what they say is unclear.
    for title, check in (("Out of scope", readiness.out_of_scope), ("Pointers", readiness.pointers)):
        if check.status is FieldStatus.UNCLEAR:
            sections.append((title, [check.question]))

    lines = [
        "I can't start on this yet. Please answer the questions below in the ticket's "
        "description, not in a comment, then move the ticket back to **Ready for agent**."
    ]
    if readiness.criteria_required and readiness.acceptance_criteria.status is FieldStatus.MISSING:
        lines += [
            "",
            "If you have acceptance criteria, list them in the description under the heading "
            "**Acceptance criteria**. If not, I will draft them.",
        ]
    for title, questions in sections:
        lines += ["", f"**{title}**", ""] + [f"- {question}" for question in questions]
    return "\n".join(lines)


def plan_comment(plan: str) -> str:
    return f"**Technical plan**\n\n{plan}\n\nThis is ready to be worked on."


def draft_comment(draft: Draft, plan: str) -> str:
    """The comment for a ticket without acceptance criteria: the drafted specification and its plan."""
    lines = [
        "The ticket's description has no acceptance criteria, so I drafted them, with a story and a plan. "
        "I have not started.",
        "", "**Story**", "", draft.story,
    ]
    for title, items in (
        ("Acceptance criteria", draft.acceptance_criteria),
        ("Out of scope", draft.out_of_scope),
        ("Assumptions", draft.assumptions),
    ):
        if items:
            lines += ["", f"**{title}**", ""] + [f"- {_one_line(item)}" for item in items]
    lines += [
        "", "**Technical plan**", "", plan,
        "",
        "To approve this, move the ticket back to **Ready for agent**. To change "
        "it, first write the story and acceptance criteria you want in the ticket's description, "
        "not in a comment, then move the ticket back.",
    ]
    return "\n".join(lines)


def failure_comment(error: Exception) -> str:
    return (
        "I could not assess this ticket automatically, so I have not started.\n\n"
        f"Reason: {error}\n\n"
        "Move the ticket back to **Ready for agent** to try again."
    )


def not_started_comment(ticket_key: str, reason: str) -> str:
    return (
        f"The plan is ready, but I can't start coding.\n\nReason: {reason}\n\n"
        "Once that is fixed and taskbot is restarted, move the ticket back to **Ready for agent**. I will plan it "
        f"again and start. To keep this plan, run `taskbot work {ticket_key}` and then `taskbot submit {ticket_key}` "
        "instead."
    )


def start_work(task: StoredTask) -> None:
    """Called when a task is ready to implement and coding does not start by itself. See `queue_work` in cli.py."""
    log.info("%s: ready to implement in %s; run: taskbot work %s", task.task.ticket_key, task.task.repo, task.task.ticket_key)


def triage(
    task: Task,
    status_change_id: str,
    *,
    jira: JiraClient,
    store: Store,
    claude: anthropic.Anthropic,
    model: str = DEFAULT_MODEL,
    start: Callable[[StoredTask], str | None] = start_work,
) -> Classification | None:
    """Answer a hand-off and carry the answer out.

    Returns the story's classification, or None when the story was not
    assessed: the model gave no usable answer, or the hand-off approved a
    draft.

    `start` is called with a task that is ready to implement. If something in
    the setup keeps it from being coded, it returns what, and the ticket is told.

    The decision is saved before anything is done on the ticket, and each
    step is skipped if it already happened, so a run that fails part-way is
    finished by the next trigger without asking the model again or posting
    a comment twice.
    """
    key = (task.source, task.ticket_key, status_change_id)
    handoff = store.get_handoff(*key)
    if handoff is None:
        raise KeyError(f"no hand-off recorded for {task.ticket_key} ({status_change_id})")
    classification = Classification(handoff.classification) if handoff.classification else None
    if handoff.triaged:
        return classification

    if handoff.decided:
        kind, reply = handoff.reply_kind, handoff.reply
    else:
        if handoff.outcome is Handoff.APPROVED:
            # Intake has already made the approved draft the task.
            decision = Decision(None, APPROVED, APPROVED_COMMENT)
        else:
            decision = _decide(task, claude, model, store)
        store.save_decision(*key, decision.classification, decision.kind, decision.reply, decision.plan, decision.draft)
        classification, kind, reply = decision.classification, decision.kind, decision.reply

    column, status = _NEXT[kind]
    if not store.has_comment(*key, kind):
        store.record_comment(*key, kind, jira.post_comment(task.ticket_key, reply))
    jira.move_ticket(task.ticket_key, column)
    if kind in _STARTS_WORK:
        obstacle = start(store.get_task(task.source, task.ticket_key))
        if obstacle and not store.has_comment(*key, "not_started"):
            text = not_started_comment(task.ticket_key, obstacle)
            store.record_comment(*key, "not_started", jira.post_comment(task.ticket_key, text))
    store.mark_triaged(*key, status)
    log.info("%s: story is %s; answered with %s", task.ticket_key, classification or "not assessed", kind)
    return classification


def _decide(task: Task, claude: anthropic.Anthropic, model: str, store: Store) -> Decision:
    """Ask the model about the story and choose the answer."""
    try:
        with _recorded(store, task, StepKind.READINESS, model) as on_usage:
            readiness = check_readiness(task, claude, model, on_usage)
        classification = classify(readiness)
        if classification is Classification.COMPLETE:
            with _recorded(store, task, StepKind.PLAN, model) as on_usage:
                plan = write_plan(task, claude, model, on_usage)
            return Decision(classification, PLAN, plan_comment(plan), plan=plan)
        if classification is Classification.NONE and readiness.story.status is not FieldStatus.MISSING:
            with _recorded(store, task, StepKind.DRAFT, model) as on_usage:
                draft = write_draft(task, claude, model, on_usage)
            # The plan is written for the task as it will be once the draft is approved.
            with _recorded(store, task, StepKind.PLAN, model) as on_usage:
                plan = write_plan(draft.apply(task), claude, model, on_usage)
            return Decision(classification, DRAFT, draft_comment(draft, plan), plan=plan, draft=draft)
        # A story with gaps, or a ticket that says nothing to draft from.
        return Decision(classification, QUESTIONS, questions_comment(readiness))
    except ModelError as error:
        # Retrying would ask the same question again and pay for it again.
        log.warning("%s: could not be assessed: %s", task.ticket_key, error)
        return Decision(None, FAILED, failure_comment(error))


@contextmanager
def _recorded(store: Store, task: Task, kind: StepKind, model: str) -> Iterator[OnUsage]:
    """Save a model call in the history with what it cost, also when its answer is of no use.

    A call that got no answer leaves nothing: it has no known cost, and it is
    made again on every poll until it succeeds.
    """
    step = store.start_step(task.source, task.ticket_key, kind, model)
    spend, answered_by = Spend(), None

    def on_usage(answering_model: str, usage: Any) -> None:
        nonlocal spend, answered_by
        spend += call_spend(answering_model, usage)
        answered_by = answering_model

    try:
        yield on_usage
    finally:
        if spend.calls:
            store.finish_step(step, spend, model=answered_by)
        else:
            store.drop_step(step)


def _one_line(text: str) -> str:
    return " ".join(text.split())
