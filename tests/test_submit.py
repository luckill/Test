import json
import subprocess

import pytest

from helpers import FakeJira
from taskbot.github import API, GitHubClient, GitHubError
from taskbot.jira import JiraError
from taskbot.submit import _sign_in, submit
from taskbot.task import TaskStatus
from taskbot.work import WorkError, work
from test_work import Coder, answer, config, plain_commands, remote, store  # noqa: F401  (fixtures)

BRANCH = "taskbot/PAY-1"


class FakeGitHub:
    """Pull requests of acme/payments, in memory."""

    def __init__(self):
        self.pulls, self.fail_next = [], []
        self.client = GitHubClient("secret-token", self._handle)

    def _handle(self, method, url, headers, body):
        assert headers["Authorization"] == "Bearer secret-token"
        path = url.removeprefix(API)
        if self.fail_next:
            return self.fail_next.pop(0), b'{"message": "simulated failure"}'
        if method == "GET" and path == "/repos/acme/payments/pulls?head=acme%3Ataskbot%2FPAY-1&state=open":
            return 200, json.dumps(self.pulls).encode()
        if method == "POST" and path == "/repos/acme/payments/pulls":
            number = len(self.pulls) + 1
            pull = {**json.loads(body), "number": number, "html_url": f"https://github.com/acme/payments/pull/{number}"}
            self.pulls.append(pull)
            return 201, json.dumps(pull).encode()
        number = path.removeprefix("/repos/acme/payments/pulls/")
        if method == "GET" and number.isdigit():
            return 200, json.dumps({"state": "open", "merged": False, **self.pulls[int(number) - 1]}).encode()
        raise AssertionError((method, path))


class World:
    def __init__(self, config, store, remote):
        self.config, self.store, self.remote = config, store, remote
        self.site, self.github = FakeJira(), FakeGitHub()
        self.site.add_issue("PAY-1", status="In progress")
        self.jira = self.site.client(config)

    def work(self, value=42, **kwargs):
        return work("PAY-1", self.config, self.store, remote=self.remote, coder=Coder(answer(value)), **kwargs)

    def submit(self):
        return submit("PAY-1", self.config, self.store, self.jira, self.github.client, remote=self.remote)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.remote, capture_output=True, text=True, check=True).stdout.strip()

    @property
    def status(self):
        return self.store.get_task("jira", "PAY-1").status


@pytest.fixture
def world(config, store, remote, monkeypatch):  # noqa: F811
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "T")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")
    return World(config, store, remote)


def test_the_branch_is_pushed_and_the_ticket_goes_to_review(world):
    world.work()
    pull = world.submit()

    assert world.git("show", f"{BRANCH}:answer.txt") == "42"
    assert world.git("show", "main:answer.txt") == "41"
    [opened] = world.github.pulls
    assert (opened["head"], opened["base"], opened["title"]) == (BRANCH, "main", "PAY-1: Correct the answer")
    assert "`answer.txt` now holds 42." in opened["body"] and "Ticket: PAY-1" in opened["body"]
    [comment] = world.site.comment_texts("PAY-1")
    assert pull.url in comment and "The criterion about 42 is met." in comment
    assert world.site.issues["PAY-1"]["status"] == "In review"
    task = world.store.get_task("jira", "PAY-1")
    assert (task.status, task.pull_request, task.pull_request_url) == (TaskStatus.IN_REVIEW, 1, pull.url)


def test_the_tickets_own_text_stays_out_of_the_pull_request(world):
    world.work()
    world.submit()
    [opened] = world.github.pulls
    for private in ("It is wrong.", "It says 42.", "The criterion"):
        assert private not in opened["title"] + opened["body"]


def test_a_failed_step_is_finished_by_running_it_again(world, monkeypatch):
    world.work()
    world.github.fail_next = [500]
    with pytest.raises(GitHubError):
        world.submit()
    assert (world.status, world.site.comments("PAY-1")) == (TaskStatus.IN_PROGRESS, [])

    # The comment is posted, and then the ticket cannot be moved.
    with monkeypatch.context() as patch:
        def fail(*args):
            raise JiraError("simulated failure")

        patch.setattr(world.jira, "move_ticket", fail)
        with pytest.raises(JiraError):
            world.submit()
    world.submit()
    world.submit()
    assert (len(world.github.pulls), len(world.site.comments("PAY-1"))) == (1, 1)
    assert world.status is TaskStatus.IN_REVIEW


def test_more_work_updates_the_same_pull_request(world):
    world.work()
    world.submit()
    world.store.set_status("jira", "PAY-1", TaskStatus.IN_PROGRESS)
    world.site.move("PAY-1", "In progress")
    world.git("commit", "-q", "--no-gpg-sign", "--allow-empty", "-m", "Later", "--author", "T <t@example.com>")
    world.work(fresh=True)
    world.submit()
    assert world.git("log", "-1", "--format=%s", f"{BRANCH}~1") == "Later"
    assert (len(world.github.pulls), len(world.site.comments("PAY-1"))) == (1, 2)


def test_someone_elses_commits_are_not_overwritten(world):
    world.work()
    world.git("branch", BRANCH, "main")
    with pytest.raises(WorkError, match="did not push"):
        world.submit()
    assert world.git("show", f"{BRANCH}:answer.txt") == "41"
    assert world.github.pulls == []


def test_work_is_not_handed_over_when_the_ticket_was_moved_away(world):
    world.work()
    world.site.move("PAY-1", "Backlog")
    with pytest.raises(WorkError, match="Backlog"):
        world.submit()
    assert world.git("branch", "--list", BRANCH) == ""


def test_only_the_commit_that_passed_the_tests_is_pushed(world):
    result = world.work()
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "--no-gpg-sign",
                    "--allow-empty", "-m", "Untested"], cwd=result.folder, check=True)
    with pytest.raises(WorkError, match="has changed since"):
        world.submit()


def test_there_must_be_finished_work(world):
    with pytest.raises(WorkError):
        world.submit()


def test_the_token_is_not_in_a_failed_calls_message():
    client = GitHubClient("secret-token", lambda *args: (401, b'{"message": "Bad credentials"}'))
    with pytest.raises(GitHubError) as error:
        client.can_push("acme/payments")
    assert "GITHUB_TOKEN" in str(error.value) and "secret-token" not in str(error.value)
    assert "secret-token" not in str(_sign_in("secret-token"))
