"""Following a pull request after the review, with a fake Jira site and a fake GitHub."""

import pytest

from taskbot import cli
from taskbot.merged import follow_pull_requests
from taskbot.store import Store
from taskbot.task import Task, TaskStatus, TaskType
from helpers import FakeJira, make_config
from test_submit import FakeGitHub

URL = "https://github.com/acme/payments/pull/1"


class World:
    def __init__(self, tmp_path):
        self.config = make_config(tmp_path)
        self.store = Store(self.config.database_path)
        self.site, self.github = FakeJira(), FakeGitHub()
        self.jira = self.site.client(self.config)
        self.add("PAY-1")

    def add(self, key):
        """A ticket whose pull request is open."""
        number = len(self.github.pulls) + 1
        self.site.add_issue(key, status="In review")
        self.store.record_handoff(Task("jira", key, TaskType.CHORE, "Story", "acme/payments"), "1")
        self.store.save_pull_request("jira", key, number, f"https://github.com/acme/payments/pull/{number}")
        self.store.set_status("jira", key, TaskStatus.IN_REVIEW)
        self.github.pulls.append({})

    def end(self, merged, number=1):
        self.github.pulls[number - 1] = {"state": "closed", "merged": merged}

    def follow(self):
        follow_pull_requests(self.config, self.jira, self.store, self.github.client)

    def status(self, key="PAY-1"):
        return self.site.issues[key]["status"], self.store.get_task("jira", key).status


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    yield world
    world.store.close()


def test_a_merged_pull_request_takes_its_ticket_to_done_once(world):
    world.follow()
    assert world.status() == ("In review", TaskStatus.IN_REVIEW) and world.site.requests == []  # still open
    world.end(merged=True)
    world.follow()
    assert world.status() == ("Done", TaskStatus.DONE)
    assert world.site.comment_texts("PAY-1") == [f"Merged in [pull request 1]({URL})."]
    world.site.requests.clear()
    world.follow()
    assert world.site.requests == []


def test_a_pull_request_closed_without_merging_needs_info(world):
    world.end(merged=False)
    world.follow()
    assert world.status() == ("Needs info", TaskStatus.NEEDS_INFO)
    [told] = world.site.comment_texts("PAY-1")
    assert "was closed without being merged" in told and "**Ready for agent**" in told


def test_a_ticket_that_someone_moved_is_left_where_it_is(world):
    world.end(merged=True)
    world.site.move("PAY-1", "Backlog")
    world.follow()
    assert world.status() == ("Backlog", TaskStatus.IN_REVIEW)
    world.site.move("PAY-1", "Done")
    world.follow()
    assert world.status() == ("Done", TaskStatus.DONE)
    assert world.site.comments("PAY-1") == []


def test_a_failed_move_is_finished_on_the_next_poll_without_a_second_comment(world):
    world.end(merged=True)
    real, seen = world.jira._transport, []

    def transport(method, url, headers, body):
        if method == "POST" and url.endswith("/transitions") and not seen:
            seen.append(1)
            return 500, {}, b"down"
        return real(method, url, headers, body)

    world.jira._transport = transport
    world.follow()
    assert world.status() == ("In review", TaskStatus.IN_REVIEW)
    world.follow()
    assert world.status() == ("Done", TaskStatus.DONE) and len(world.site.comments("PAY-1")) == 1


def test_one_failure_does_not_stop_the_rest(world):
    world.add("PAY-2")
    world.end(merged=True)
    world.end(merged=True, number=2)
    world.github.fail_next = [500]
    world.follow()
    assert [world.status(key)[0] for key in ("PAY-1", "PAY-2")] == ["In review", "Done"]


def test_the_service_follows_them_when_it_has_a_token(world):
    world.end(merged=True)
    cli.run(world.config, world.jira, world.store, once=True)
    assert world.status()[0] == "In review"
    cli.run(world.config, world.jira, world.store, once=True, github=world.github.client)
    assert world.status()[0] == "Done"
