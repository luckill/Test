"""Work that was cut off goes on where it was."""

import os
import signal
import subprocess
import sys
from dataclasses import replace

import pytest

from taskbot.agent import AgentResult
from taskbot.cost import Spend, Usage, session_spend, session_total
from taskbot.leftovers import running_folder, stop_leftovers
from taskbot.progress import Progress
from taskbot.review import Finding, Review
from taskbot.sandbox import CommandResult, Sandbox
from taskbot.store import RunOutcome
from taskbot.work import TemporaryError, WorkError, Workspace, progress_file, work
from test_trace import message, session, total
from test_work import CLOSING, answer, config, plain_commands, remote, store  # noqa: F401  (fixtures)

BAD = Finding("answer.txt:1", "It is wrong.", "Fix it.", True)


class Crash(BaseException):
    pass


class Claude:
    """The coding agent and the reviewer. `crash_at` is the call, counted from 1, in which the service is stopped."""

    def __init__(self, values, reviews=(), crash_at=None):
        self.values, self.reviews, self.crash_at = list(values), list(reviews), crash_at
        self.calls = []  # (kind, prompt or diff, budget, session)

    def _called(self, *call):
        self.calls.append(call)
        if len(self.calls) == self.crash_at:
            raise Crash

    def code(self, prompt, sandbox, state, model, budget, timeout, session_id):
        session(state, "coding", *[message(f"m{n}", 50_000) for n in range(len(self.calls) + 1)])  # $1 each
        (sandbox.folder / "answer.txt").write_text("half done")
        self._called("code", prompt, budget, session_id)
        answer(self.values.pop(0))(sandbox.folder)
        return AgentResult(True, CLOSING, "coding", 1.0)

    def review(self, task, diff, sandbox, state, model, budget, timeout, earlier):
        self._called("review", diff, budget, earlier)
        return Review(tuple(self.reviews.pop(0)), 0.5)

    @property
    def kinds(self):
        return [call[0] for call in self.calls]


@pytest.fixture
def run(config, store, remote):  # noqa: F811
    config = replace(config, review_rounds=2, max_cost_usd=20)

    def run(claude, **options):
        return work("PAY-1", config, store, remote=remote, coder=claude.code, reviewer=claude.review, **options)

    run.space, run.store, run.config = Workspace(config.work_folder / "PAY-1"), store, config
    return run


def test_a_conversation_that_was_cut_off_goes_on(run):
    with pytest.raises(Crash):
        run(Claude([], crash_at=1))
    assert (run.space.repo / "answer.txt").read_text() == "half done"
    claude = Claude([42], [[]])
    result = run(claude)
    kind, prompt, budget, session_id = claude.calls[0]
    assert session_id == "coding" and "You were cut off" in prompt and "1. It says 42." in prompt
    assert budget == pytest.approx(run.config.max_cost_usd - 1)  # the part that was cut off counts
    assert "-41\n+42" in result.diff and result.cost_usd == pytest.approx(2.5)
    [record] = run.store.list_runs()
    assert (record.outcome, record.tries) == (RunOutcome.CODED, 1)


def test_tests_that_were_cut_off_are_run_again_on_the_same_change(run, monkeypatch):
    real, seen = Sandbox.run, []

    def stop_third(self, command, timeout, **options):  # setup, the check before the change, then the tests
        seen.append(command)
        if len(seen) == 3:
            (self.folder / "left-by-the-tests").write_text("x")
            raise Crash
        return real(self, command, timeout, **options)

    monkeypatch.setattr(Sandbox, "run", stop_third)
    with pytest.raises(Crash):
        run(Claude([42]))
    claude = Claude([], [[]])
    result = run(claude)
    assert claude.kinds == ["review"]
    assert "left-by-the-tests" not in result.diff and not (run.space.repo / "left-by-the-tests").exists()


def test_a_review_that_was_cut_off_is_done_again_without_coding(run):
    with pytest.raises(Crash):
        run(Claude([42], crash_at=2))
    claude = Claude([], [[]])
    assert run(claude).review_passed and claude.kinds == ["review"]


def test_fixes_that_were_cut_off_go_on_and_are_reviewed_with_what_was_found(run):
    with pytest.raises(Crash):
        run(Claude([42], [[BAD]], crash_at=3))
    claude = Claude([41.5, 42], [[]])  # the first answer fails the tests
    (run.space.repo / ".gitignore").write_text("installed\n*.log\n")  # an edit made before it was cut off
    result = run(claude)
    assert claude.kinds == ["code", "code", "review"]
    assert "You were cut off" in claude.calls[0][1] and "It is wrong." in claude.calls[0][1]
    assert "You were cut off" not in claude.calls[1][1]
    earlier, said = claude.calls[2][3]
    assert earlier.findings == (BAD,) and said == CLOSING
    assert "after 1 round of fixes" in result.review and "*.log" in result.diff


def test_work_that_was_all_done_is_not_done_again_for_its_job(run):
    job = dict(fresh=True, job_id=7)
    first = run(Claude([42], [[]]), **job)
    claude = Claude([])
    assert run(claude, **job) == first and claude.calls == []
    with pytest.raises(WorkError, match="--fresh"):
        run(claude)  # by hand, finished work is there to be looked at


def test_another_job_or_fresh_starts_again(run):
    for options in (dict(fresh=True, job_id=8), dict(fresh=True)):
        with pytest.raises(Crash):
            run(Claude([], crash_at=1), fresh=True, job_id=7)
        claude = Claude([42], [[]])
        run(claude, **options)
        assert "You were cut off" not in claude.calls[0][1] and claude.calls[0][3] is None


@pytest.mark.parametrize("damage", [
    lambda space: progress_file(space).write_text('{"task": '),
    lambda space: [file.unlink() for file in space.git_dir.rglob("*") if file.is_file() and "objects" in file.parts],
])
def test_damaged_work_is_started_again(run, damage):
    job = dict(fresh=True, job_id=7)
    with pytest.raises(Crash):
        run(Claude([42], crash_at=2), **job)
    damage(run.space)
    claude = Claude([42], [[]])
    run(claude, **job)
    assert claude.kinds == ["code", "review"]


def test_a_lost_connection_goes_on_and_a_failure_does_not(run):
    job = dict(fresh=True, job_id=7)
    lost = Claude([])
    lost.code = lambda *a: (Claude.code(Claude([1]), *a), AgentResult(False, "no connection", None, 1.0, temporary=True))[1]
    with pytest.raises(TemporaryError):
        run(lost, **job)
    assert Progress.load(progress_file(run.space)).spent == 1.0
    claude = Claude([1, 2, 3])
    with pytest.raises(WorkError, match="after 3 tries"):
        run(claude, **job)
    assert claude.calls[0][3] == "coding" and not progress_file(run.space).exists()


def test_a_git_that_was_cut_off_does_not_stand_in_the_way(run):
    with pytest.raises(Crash):
        run(Claude([42], crash_at=2))
    (run.space.git_dir / "index.lock").touch()
    assert run(Claude([], [[]])).review_passed


# -- costs of a session that was killed ---------------------------------------

def test_a_total_that_leaves_out_what_was_killed_does_not_hide_it(tmp_path):
    session(tmp_path, "s", message("a", 1000), message("b", 500), total(600, 0.0125))
    [file] = tmp_path.glob("projects/*/*.jsonl")
    assert session_spend(file) == Spend(2, Usage(output=1500), pytest.approx(0.03))
    assert session_total(file).cost_usd == 0.0125


# -- what a killed service leaves running ---------------------------------------

def orphan(folder):
    """A process in a session of its own whose parent has ended."""
    code = ("import subprocess, sys; print(subprocess.Popen(['/bin/sleep', '60'], cwd=sys.argv[1], start_new_session=True,"
            " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)")
    return int(subprocess.run([sys.executable, "-c", code, str(folder)], capture_output=True, text=True).stdout)


def alive(pid):
    return subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode == 0


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS has the sandbox")
def test_only_noted_commands_in_the_tickets_folder_are_stopped(tmp_path):
    root, other = tmp_path / "PAY-1", tmp_path / "other"
    for folder in (root / "repo", running_folder(root), other):
        folder.mkdir(parents=True)
    noted, not_noted, elsewhere = orphan(root / "repo"), orphan(root / "repo"), orphan(other)
    for pid in (noted, elsewhere):
        (running_folder(root) / str(pid)).touch()
    try:
        stop_leftovers(root)
        assert [alive(pid) for pid in (noted, not_noted, elsewhere)] == [False, True, True]
        assert list(running_folder(root).iterdir()) == []
    finally:
        for pid in (not_noted, elsewhere):
            os.kill(pid, signal.SIGKILL)
