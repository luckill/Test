"""Hand finished work over for review: push its branch, open a pull request, tell the ticket.

Each step is skipped if it already happened, so a run that fails part-way is
finished by running it again. Nothing is ever merged here.

The pull request may be public while the ticket is not. So it carries only the
ticket's key and what the agent wrote for it, and the agent's longer summary
and the review go on the ticket.
"""

from __future__ import annotations

import base64
import logging

from .config import Column, Config
from .github import GitHubClient, PullRequest
from .jira import JiraClient
from .store import RunOutcome, Store, StoredTask
from .task import TaskStatus
from .work import Finished, TemporaryError, WorkError, Workspace, find_task

log = logging.getLogger(__name__)

COMMENT = "pull_request"  # the kind of the comment that links the pull request


def submit(
    ticket_key: str, config: Config, store: Store, jira: JiraClient, github: GitHubClient, *, remote: str | None = None
) -> PullRequest:
    """Open or update the ticket's pull request and move the ticket to "In review"."""
    stored = find_task(ticket_key, store)
    source, repo = stored.task.source, stored.task.repo
    if stored.status not in (TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW):
        raise WorkError(f"{ticket_key} is {stored.status}, not in_progress, so its work is not handed over")
    # Someone may have moved the ticket since, to stop the work.
    status = jira.get_ticket(ticket_key).status
    allowed = [config.columns[column] for column in (Column.IN_PROGRESS, Column.IN_REVIEW)]
    if status.casefold() not in [name.casefold() for name in allowed]:
        raise WorkError(f'{ticket_key} is in "{status}" on the board. Its work is only handed over from "{allowed[0]}"')

    space = Workspace(config.work_folder / ticket_key)
    finished = Finished.load(space)
    if space.git("rev-parse", f"refs/heads/{finished.branch}") != finished.commit:
        raise WorkError(f"{finished.branch} in {space.repo} has changed since the tests passed. "
                        "Put it back, or push it yourself")

    _push(space, finished, stored, store, config.github_token or "", remote or f"https://github.com/{repo}.git")
    pull = github.open_pull_request(repo, finished.branch)
    if pull is None:
        body = pull_request_body(ticket_key, finished)
        pull = github.create_pull_request(repo, finished.branch, finished.base_branch, finished.title, body)
        log.info("%s: opened %s", ticket_key, pull.url)
    store.save_pull_request(source, ticket_key, pull.number, pull.url)
    if finished.run_id is not None:
        store.set_run_outcome(finished.run_id, RunOutcome.SUBMITTED, pull_request=pull.number)

    # One comment for each version of the change that is handed over.
    comment_key = (source, ticket_key, f"pull-request-{pull.number}-{finished.commit}", COMMENT)
    if not store.has_comment(*comment_key):
        text = f"This is ready for review: [pull request {pull.number}]({pull.url})\n\n{finished.summary}\n\n{finished.review}".strip()
        store.record_comment(*comment_key, jira.post_comment(ticket_key, text))
    jira.move_ticket(ticket_key, Column.IN_REVIEW)
    store.set_status(source, ticket_key, TaskStatus.IN_REVIEW)
    return pull


def pull_request_body(ticket_key: str, finished: Finished) -> str:
    return (
        f"{finished.description}\n\n---\n\nTicket: {ticket_key}\n\n"
        f"Written by taskbot. The tests passed with `{finished.test_command}`."
    ).strip()


def _push(space: Workspace, finished: Finished, stored: StoredTask, store: Store, token: str, remote: str) -> None:
    ref = f"refs/heads/{finished.branch}"
    try:
        listed = space.git("ls-remote", "--", remote, ref, extra_env=_sign_in(token))
    except WorkError as error:
        raise TemporaryError(str(error)) from None
    there = listed.split()[0] if listed else ""
    if there == finished.commit:
        return
    if there and there != stored.pushed_commit:
        raise WorkError(f"{finished.branch} on GitHub has commits that taskbot did not push, so it was left alone. "
                        "Merge or delete that branch first")
    # The lease makes git refuse if the branch changes between the check and the push.
    space.git("push", "--quiet", f"--force-with-lease={ref}:{there}", "--", remote, f"{finished.commit}:{ref}",
              extra_env=_sign_in(token))
    store.save_pushed_commit(stored.task.source, stored.task.ticket_key, finished.commit)


def _sign_in(token: str) -> dict[str, str]:
    """Settings that sign git in to GitHub, passed where neither the disk nor the process list shows them."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        "GIT_CONFIG_KEY_1": "credential.helper",
        "GIT_CONFIG_VALUE_1": "",
    }
