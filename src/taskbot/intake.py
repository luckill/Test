"""Jira intake: a ticket in "Ready for agent" becomes a task record."""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import Callable, Mapping, Sequence

import anthropic

from .config import Column, Config
from .jira import Comment, JiraClient, JiraError, Ticket
from .store import Handoff, Store
from .story import parse_story
from .task import Task, TaskStatus, TaskType

log = logging.getLogger(__name__)

SOURCE = "jira"
RECEIVED_COMMENT = "Task received"
# Used for a Jira work type the config does not map.
FALLBACK_TYPE = TaskType.CHORE
# The ticket is told after this many failures in a row, so that a short outage passes without a comment.
FAILURES_BEFORE_COMMENT = 3

# What happens to a task after it is recorded: called with the task and the
# id of the hand-off. taskbot.triage provides the real one.
Triage = Callable[[Task, str], object]


class Outcome(StrEnum):
    CREATED = "created"
    REENTERED = "reentered"
    APPROVED = "approved"  # back from "Plan review" unchanged: the agent's draft is now the task
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"  # not in "Ready for agent", or its project is not configured


def task_from_ticket(ticket: Ticket, config: Config, clarifications: str = "") -> Task:
    """Build a task from a ticket whose project is in the config."""
    task_type = config.task_type(ticket.issue_type)
    if task_type is None:
        log.warning(
            "%s: work type %r is not mapped under [jira.issue_types]; treating it as a %s",
            ticket.key, ticket.issue_type, FALLBACK_TYPE,
        )
        task_type = FALLBACK_TYPE
    sections = parse_story(ticket.description)
    # The task format has no title, so the summary leads the story. Answers
    # given in the comments have no field of their own either, so they close it.
    story = "\n\n".join(filter(None, [ticket.summary.strip(), sections.story, clarifications]))
    return Task(
        source=SOURCE,
        ticket_key=ticket.key,
        type=task_type,
        story=story,
        repo=config.projects[ticket.project_key],
        acceptance_criteria=sections.acceptance_criteria,
        out_of_scope=sections.out_of_scope,
        pointers=sections.pointers,
    )


def clarifications(comments: Sequence[Comment], bot_comments: Mapping[str, str]) -> str:
    """The agent's questions and drafts and the replies to them, as Markdown for the story.

    The thread starts at the first comment in which the agent asked questions
    or posted a draft. The agent's other comments are left out. So is a draft
    with no reply after it: it adds nothing the ticket's author said, and
    leaving it out keeps a ticket that comes back untouched equal to the task
    its draft was written from. Returns "" when nobody has replied.
    """
    parts: list[tuple[str, str]] = []  # (kind, text); a reply has the kind ""
    for comment in comments:
        kind = bot_comments.get(comment.id)
        if kind == "questions":
            parts.append((kind, f"**The agent asked:**\n\n{comment.body}"))
        elif kind == "draft":
            parts.append((kind, f"**The agent drafted:**\n\n{comment.body}"))
        elif parts and kind is None and comment.body.strip():
            parts.append(("", f"**{comment.author} replied:**\n\n{comment.body}"))
    while parts and parts[-1][0] == "draft":
        parts.pop()
    if not any(kind == "" for kind, _ in parts):
        return ""
    return "## Clarifications from the ticket's comments\n\n" + "\n\n".join(text for _, text in parts)


def handle_ticket(
    key: str, jira: JiraClient, store: Store, config: Config, triage: Triage | None = None
) -> Outcome:
    """Process one trigger for a ticket.

    The trigger only names the ticket. Everything else is read from Jira
    here, so a stale or repeated trigger is harmless. With `triage`, a
    recorded task is passed on to it once per hand-off.

    A ticket that comes back from "Plan review" exactly as it was when the
    agent drafted its specification has had that draft approved: the draft
    becomes the task. A reply or an edit in between makes it an ordinary
    hand-off, and the draft is not used.
    """
    ticket = jira.get_ticket(key)
    ready = config.columns[Column.READY_FOR_AGENT]
    if ticket.status.casefold() != ready.casefold():
        return Outcome.SKIPPED
    if ticket.project_key not in config.projects:
        log.warning("%s: project %s has no repo under [jira.projects]; ignored", ticket.key, ticket.project_key)
        return Outcome.SKIPPED

    try:
        return _handle_handoff(ticket, jira, store, config, triage)
    except Exception as error:
        _count_failure(ticket, error, jira, store)
        raise


def _handle_handoff(
    ticket: Ticket, jira: JiraClient, store: Store, config: Config, triage: Triage | None
) -> Outcome:
    handoff_key = (SOURCE, ticket.key, ticket.status_change_id)
    if store.get_handoff(*handoff_key) is None:
        answers = ""
        bot_comments = store.bot_comments(SOURCE, ticket.key)
        if {"questions", "draft"} & set(bot_comments.values()):
            # The agent asked or drafted something earlier, so the replies are part of the task.
            answers = clarifications(jira.get_comments(ticket.key), bot_comments)
        task = task_from_ticket(ticket, config, answers)
        waiting = store.get_task(SOURCE, ticket.key)
        approved = (
            waiting is not None
            and waiting.draft is not None
            and waiting.status is TaskStatus.PLAN_REVIEW
            and task == waiting.task
        )
        if approved:
            task = waiting.draft.apply(task)
        handoff = store.record_handoff(task, ticket.status_change_id, approves_draft=approved)
        log.info("%s: task %s (%s, %s)", ticket.key, handoff, task.type, task.repo)
    else:
        handoff = Handoff.DUPLICATE
        task = store.get_task(SOURCE, ticket.key).task

    # The comment is posted after the record is saved. If posting fails, the
    # next trigger for the same move finds it unacknowledged and tries again.
    if not store.is_acknowledged(*handoff_key):
        store.record_comment(*handoff_key, "received", jira.post_comment(ticket.key, RECEIVED_COMMENT))
        store.mark_acknowledged(*handoff_key)
    # Triage follows the same rule: unfinished work is picked up again.
    if triage and not store.get_handoff(*handoff_key).triaged:
        triage(task, ticket.status_change_id)
    return Outcome(handoff)


def _count_failure(ticket: Ticket, error: Exception, jira: JiraClient, store: Store) -> None:
    """Tell the ticket, once for each hand-off, when handling it keeps failing. It is still tried again."""
    handoff_key = (SOURCE, ticket.key, ticket.status_change_id)
    failures = store.count_failure(*handoff_key)
    if failures < FAILURES_BEFORE_COMMENT or store.has_comment(*handoff_key, "delayed"):
        return
    try:
        comment_id = jira.post_comment(ticket.key, delay_comment(error, failures))
    except Exception as refused:  # most likely what failed is Jira
        log.warning("%s: the ticket could not be told about the failure: %s", ticket.key, refused)
        return
    store.record_comment(*handoff_key, "delayed", comment_id)


def delay_comment(error: Exception, failures: int) -> str:
    return (
        f"I have not been able to plan this ticket yet, after {failures} attempts.\n\n"
        f"Reason: {_reason(error)}\n\n"
        "You don't need to move the ticket. I will keep trying, and go on as soon as it works."
    )


def _reason(error: Exception) -> str:
    """What went wrong, for the ticket. Claude's own message stays in the log, as it may be about the account."""
    if isinstance(error, anthropic.APIConnectionError):
        return "I can't reach Claude. The service it runs through may be down."
    if isinstance(error, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return f"Claude refused my credentials (error {error.status_code})."
    if isinstance(error, anthropic.APIStatusError):
        return f"Claude answered with an error ({error.status_code})."
    if isinstance(error, JiraError):
        return f"Jira did not accept a change. {str(error)[:300]}"
    return f"unexpected error ({type(error).__name__}). The service's log has the details."


def poll(
    jira: JiraClient, store: Store, config: Config, triage: Triage | None = None
) -> list[tuple[str, Outcome]]:
    """Handle every ticket now in "Ready for agent". One failure does not stop the rest."""
    results = []
    for key in jira.tickets_in_column(Column.READY_FOR_AGENT, config.projects):
        try:
            results.append((key, handle_ticket(key, jira, store, config, triage)))
        except Exception:
            log.exception("%s: failed; will retry on the next trigger", key)
    return results
