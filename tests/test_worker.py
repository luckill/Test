"""The worker: a fake Jira site and a real store, with stand-ins for coding and submitting."""

from dataclasses import replace
from functools import partial
from types import SimpleNamespace

import pytest

from helpers import FakeClaude, FakeJira, make_config, verdict
from taskbot import cli
from taskbot.config import RepoConfig
from taskbot.intake import poll
from taskbot.lock import try_lock
from taskbot.store import JobState, RunOutcome, Store
from taskbot.task import TaskStatus
from taskbot.triage import triage
from taskbot.work import Finished, TemporaryError, WorkError, Workspace, finished_file
from taskbot.worker import Worker, lock_path, run_once, why_not


class World:
    def __init__(self, tmp_path):
        self.config = make_config(
            tmp_path, repos={"acme/payments": RepoConfig(test="true")}, work_folder=tmp_path / "work",
            skip_labels=("by-hand",),
        )
        self.site = FakeJira()
        self.site.add_issue("PAY-1")
        self.jira = self.site.client(self.config)
        self.store = Store(self.config.database_path)
        self.clock = 1000.0
        self.coded, self.submitted = [], []
        self.code_steps, self.submit_steps = [], []  # errors to raise, or functions to call
        self.review_passed = True
        self.problem = None
        self.restart()

    def restart(self):
        self.worker = Worker(self.config, self.store, self.jira, None,
                             work=self.work, submit=self.submit, now=lambda: self.clock)

    def work(self, key, config, store, fresh, job_id):
        self.coded.append(key)
        space = Workspace(config.work_folder / key)
        space.root.mkdir(parents=True, exist_ok=True)
        run = store.start_run("jira", key, job_id)
        self._next(self.code_steps)
        store.finish_run(run, RunOutcome.CODED)
        Finished("b", "main", "abc", "T", "D", "What I did.", "true", "**Code review**\n\nStill wrong.").save(space)
        return SimpleNamespace(commit="abc", cost_usd=1.0, review_passed=self.review_passed)

    def submit(self, key, config, store, jira, github):
        self.submitted.append(key)
        self._next(self.submit_steps)
        store.set_status("jira", key, TaskStatus.IN_REVIEW)
        return SimpleNamespace(url="https://github.com/acme/payments/pull/1")

    def _next(self, steps):
        step = steps.pop(0) if steps else None
        if isinstance(step, BaseException):
            raise step
        if step:
            step()

    def plan(self, key="PAY-1"):
        """Hand the ticket over and let triage plan it."""
        import threading
        start = partial(cli.queue_work, config=self.config, store=self.store, jira=self.jira, wake=threading.Event(),
                        problem=self.problem)
        self.site.move(key, "Ready for agent")
        poll(self.jira, self.store, self.config,
             partial(triage, jira=self.jira, store=self.store, claude=FakeClaude(verdict=verdict([True, True])).client, start=start))
        assert self.site.issues[key]["status"] == "In progress"

    def drain(self):
        while self.worker.step():
            pass

    def jobs(self):
        return [state for state in JobState for _ in self.store.jobs_in(state)]

    def status(self, key="PAY-1"):
        return self.site.issues[key]["status"], self.store.get_task("jira", key).status


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    yield world
    world.store.close()


def test_a_planned_ticket_is_coded_and_submitted(world):
    world.plan()
    world.drain()
    assert (world.coded, world.submitted, world.jobs()) == (["PAY-1"], ["PAY-1"], [JobState.DONE])
    world.drain()
    assert world.coded == ["PAY-1"]


def test_a_ticket_that_was_in_progress_already_is_left_alone(world):
    world.plan()
    world.store._db.execute("DELETE FROM jobs")  # as planned by a version without the queue
    world.worker.recover()
    world.drain()
    assert world.coded == []


@pytest.mark.parametrize("change", [
    lambda world: world.site.issues["PAY-1"].update(labels=["By-Hand"]),
    lambda world: world.site.move("PAY-1", "Backlog"),
])
def test_a_ticket_with_a_skip_label_or_moved_away_is_not_coded(world, change):
    world.plan()
    change(world)
    world.drain()
    assert (world.coded, world.jobs()) == ([], [JobState.CANCELLED])


def test_a_ticket_moved_away_during_the_coding_is_not_submitted(world):
    world.plan()
    world.code_steps = [lambda: world.site.move("PAY-1", "Backlog")]
    before = len(world.site.comments("PAY-1"))
    world.drain()
    assert (world.submitted, world.jobs()) == ([], [JobState.CANCELLED])
    assert world.store.list_runs()[0].outcome is RunOutcome.CANCELLED
    assert (world.site.issues["PAY-1"]["status"], len(world.site.comments("PAY-1"))) == ("Backlog", before)


def test_a_ticket_handed_over_again_during_the_coding_is_coded_again(world):
    world.plan()
    world.code_steps = [world.plan]
    world.drain()
    assert (world.coded, world.submitted) == (["PAY-1", "PAY-1"], ["PAY-1"])
    assert world.jobs() == [JobState.DONE, JobState.CANCELLED]


def test_a_change_that_fails_its_review_is_not_published(world):
    world.plan()
    world.review_passed = False
    world.drain()
    comment = world.site.comment_texts("PAY-1")[-1]
    assert "Still wrong." in comment and "What I did." in comment and "taskbot submit PAY-1" in comment
    assert world.submitted == [] and world.jobs() == [JobState.HELD]
    assert world.status() == ("In progress", TaskStatus.IN_PROGRESS)
    assert world.store.list_runs()[0].outcome is RunOutcome.HELD


def test_a_failure_is_reported_once_and_the_ticket_moves_to_needs_info(world):
    world.plan()
    before = len(world.site.comments("PAY-1"))
    world.code_steps = [WorkError("the tests still fail after 3 tries\n\n1 failed ``` in test_x")]
    world.drain()
    comments = world.site.comment_texts("PAY-1")
    assert len(comments) == before + 1
    assert "the tests still fail after 3 tries" in comments[-1] and "1 failed ``` in test_x" in comments[-1]
    assert world.status() == ("Needs info", TaskStatus.NEEDS_INFO)
    assert world.jobs() == [JobState.FAILED]
    world.plan()  # handing it over again tries again
    world.drain()
    assert world.coded == ["PAY-1", "PAY-1"] and world.submitted == ["PAY-1"]


def test_a_temporary_failure_is_retried_later_and_not_forever(world):
    world.plan()
    world.code_steps = [TemporaryError("git failed: no network")] * 3
    for tries in (1, 2, 3):
        world.drain()
        assert len(world.coded) == tries
        world.clock += 1000
    world.drain()
    assert len(world.coded) == 3 and world.jobs() == [JobState.FAILED]
    told = world.site.comment_texts("PAY-1")[-1]
    assert "I could not finish writing the code for this ticket, after 3 attempts." in told and "no network" in told


def test_a_failed_submit_is_retried_without_coding_again(world):
    world.plan()
    world.submit_steps = [TemporaryError("GitHub is down")]
    world.drain()
    world.clock += 1000
    world.drain()
    assert (len(world.coded), len(world.submitted), world.jobs()) == (1, 2, [JobState.DONE])


def test_finished_code_that_cannot_be_handed_over_is_kept_and_the_ticket_says_how_to_go_on(world):
    world.plan()
    before = len(world.site.comments("PAY-1"))
    world.submit_steps = [TemporaryError("GitHub is down")] * 3
    for _ in range(4):
        world.drain()
        world.clock += 1000
    assert (len(world.coded), len(world.submitted), world.jobs()) == (1, 3, [JobState.FAILED])
    [told] = world.site.comment_texts("PAY-1")[before:]
    assert "could not hand it over for review, after 3 attempts" in told and "GitHub is down" in told
    assert "taskbot submit PAY-1" in told
    assert world.status() == ("In progress", TaskStatus.IN_PROGRESS)  # where submit takes it from
    assert world.store.list_runs()[0].outcome is RunOutcome.FAILED


def test_a_report_that_jira_refuses_is_sent_later_and_once(world):
    world.plan()
    before = len(world.site.comments("PAY-1"))

    def fail():
        # The ticket is read and the comment posted, and then the move fails.
        real, seen = world.jira._transport, []

        def transport(method, url, headers, body):
            if method == "POST" and url.endswith("/transitions") and not seen:
                seen.append(1)
                return 500, {}, b"down"
            return real(method, url, headers, body)

        world.jira._transport = transport
        raise WorkError("no luck")

    world.code_steps = [fail]
    world.drain()
    assert world.jobs() == [JobState.FAILING]
    world.clock += 1000
    world.drain()
    assert world.jobs() == [JobState.FAILED] and len(world.site.comments("PAY-1")) == before + 1
    assert "no luck" in world.site.comment_texts("PAY-1")[-1]


def test_coding_that_was_cut_off_starts_again_up_to_three_times(world):
    world.plan()
    world.code_steps = [KeyboardInterrupt()] * 3
    for _ in range(3):
        world.restart()
        world.worker.recover()
        with pytest.raises(KeyboardInterrupt):
            world.worker.step()
        assert world.jobs() == [JobState.CODING]
    world.worker.recover()
    assert [run.outcome for run in world.store.list_runs()] == [RunOutcome.INTERRUPTED] * 3
    world.drain()
    assert len(world.coded) == 3 and world.jobs() == [JobState.FAILED]
    assert "after 3 attempts" in world.site.comment_texts("PAY-1")[-1]


def test_earlier_work_is_moved_aside(world):
    space = Workspace(world.config.work_folder / "PAY-1")
    space.repo.mkdir(parents=True)
    (space.repo / "mine.txt").write_text("edited by hand")
    world.plan()
    world.code_steps = [TemporaryError("network")]
    world.drain()
    world.clock += 1000
    world.drain()
    kept = Workspace(world.config.work_folder / "PAY-1.previous")
    assert (kept.repo / "mine.txt").read_text() == "edited by hand"
    assert (kept.repo / ".git").read_text() == f"gitdir: {kept.git_dir}\n"
    assert finished_file(space).exists()


def test_a_repo_without_a_test_command_is_not_queued(world):
    world.config = replace(world.config, repos={})
    world.plan()
    assert world.jobs() == []
    told = world.site.comment_texts("PAY-1")[-1]
    assert "I can't start coding" in told and '[repos."acme/payments"]' in told and "taskbot work PAY-1" in told


def test_a_problem_with_the_setup_is_told_to_each_ticket_but_those_with_a_skip_label(world):
    world.problem = "GITHUB_TOKEN is not set"
    world.plan()
    assert world.jobs() == [] and "GITHUB_TOKEN is not set" in world.site.comment_texts("PAY-1")[-1]
    assert world.status() == ("In progress", TaskStatus.IN_PROGRESS)
    world.site.add_issue("PAY-2")
    world.site.issues["PAY-2"]["labels"] = ["by-hand"]
    world.plan("PAY-2")
    assert not [text for text in world.site.comment_texts("PAY-2") if "start coding" in text]


def test_only_one_worker_runs_at_a_time(world):
    pytest.importorskip("fcntl")
    world.plan()
    with try_lock(lock_path(world.config)) as alone:
        assert alone
        run_once(world.worker, world.config)
        assert world.coded == []
    run_once(world.worker, world.config)
    assert world.coded == ["PAY-1"]


def test_why_not_names_what_is_missing(world, monkeypatch):
    monkeypatch.setattr("taskbot.worker.require_sdk", lambda: None)
    monkeypatch.setattr("taskbot.worker.sys.platform", "darwin")
    assert "GITHUB_TOKEN" in why_not(world.config)
    assert why_not(replace(world.config, github_token="t")) is None
    assert "turned off" in why_not(replace(world.config, github_token="t", automatic=False))
    monkeypatch.setattr("taskbot.worker.sys.platform", "win32")
    assert "macOS" in why_not(world.config)
