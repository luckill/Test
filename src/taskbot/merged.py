"""After the review: a ticket follows its pull request to where it ends.

Every poll asks GitHub about the pull requests of the tickets in review. A
merged one takes its ticket to "Done". One that was closed without being
merged takes it to "Needs info". Nothing has to reach this computer from
GitHub, so what happened while the service was stopped is seen when it runs
again.
"""

from __future__ import annotations

import logging

from .config import Column, Config
from .github import GitHubClient, PullState
from .jira import JiraClient
from .store import Store, StoredTask
from .task import TaskStatus

log = logging.getLogger(__name__)


def follow_pull_requests(config: Config, jira: JiraClient, store: Store, github: GitHubClient) -> None:
    """Move the tickets whose pull request is merged or closed. One failure does not stop the rest."""
    for stored in store.list_tasks():
        if stored.status is not TaskStatus.IN_REVIEW or stored.pull_request is None:
            continue
        try:
            _follow(stored, config, jira, store, github)
        except Exception as error:
            log.warning("%s: pull request %d was not followed up; will retry on the next poll: %s",
                        stored.task.ticket_key, stored.pull_request, error)


def _follow(stored: StoredTask, config: Config, jira: JiraClient, store: Store, github: GitHubClient) -> None:
    source, key, number = stored.task.source, stored.task.ticket_key, stored.pull_request
    state = github.pull_request_state(stored.task.repo, number)
    if state is PullState.OPEN:
        return
    link = f"[pull request {number}]({stored.pull_request_url})"
    if state is PullState.MERGED:
        column, status, text = Column.DONE, TaskStatus.DONE, f"Merged in {link}."
    else:
        column, status, text = Column.NEEDS_INFO, TaskStatus.NEEDS_INFO, (
            f"The {link} was closed without being merged.\n\nTo have this written again, say in the ticket's "
            "description what should be different, then move the ticket back to **Ready for agent**."
        )

    where = jira.get_ticket(key).status.casefold()
    if where == config.columns[Column.IN_REVIEW].casefold():
        comment_key = (source, key, f"pull-request-{number}", str(state))
        if not store.has_comment(*comment_key):
            store.record_comment(*comment_key, jira.post_comment(key, text))
        jira.move_ticket(key, column)
        log.info('%s: pull request %d is %s; moved to "%s"', key, number, state, config.columns[column])
    elif where != config.columns[column].casefold():
        return  # someone took the ticket elsewhere, and it is theirs to move
    store.set_status(source, key, status)
