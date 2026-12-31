import subprocess
from dataclasses import replace

import pytest

from taskbot import review as review_module
from taskbot.agent import AgentResult
from taskbot.review import DIFF_LIMIT, Finding, Review, review_change
from taskbot.work import Finished, Workspace, work
from test_work import CLOSING, Coder, answer, config, plain_commands, remote, store  # noqa: F401  (fixtures)

BUG = Finding("answer.txt:1", "The answer is wrong.", "Say 42.", True)
NIT = Finding("answer.txt:1", "There is no comment.", "Add one.", False)


class Reviewer:
    def __init__(self, *reviews):
        self.reviews, self.calls = list(reviews), []

    def __call__(self, task, diff, sandbox, state, model, budget, timeout, earlier):
        self.calls.append((diff, budget, earlier))
        return self.reviews.pop(0)


@pytest.fixture
def run(config, store, remote):  # noqa: F811
    def run(coder, reviewer, **settings):
        settings = {"review_rounds": 2, **settings}
        result = work("PAY-1", replace(config, **settings), store, remote=remote, coder=coder, reviewer=reviewer)
        committed = subprocess.run(["git", "show", "HEAD:answer.txt"], cwd=result.folder, capture_output=True, text=True)
        return result, committed.stdout.strip()

    return run


def commented(value, note):
    """An answer that passes the tests, with a second line that tells versions apart."""
    return lambda folder: (folder / "answer.txt").write_text(f"{value}\n{note}\n") and None


def test_a_clean_review_ends_the_work(run):
    reviewer = Reviewer(Review((NIT,), 0.5))
    result, committed = run(Coder(answer(42)), reviewer)
    assert (committed, result.tries, result.cost_usd) == ("42", 1, 1.5)
    assert "no blocking problems." in result.review and "There is no comment." in result.review
    diff, budget, earlier = reviewer.calls[0]
    assert "-41\n+42" in diff and (budget, earlier) == (4.0, None)


def test_blocking_problems_are_fixed_and_reviewed_again(run):
    coder, reviewer = Coder(commented(42, "a"), commented(42, "b")), Reviewer(Review((BUG, NIT)), Review())
    result, committed = run(coder, reviewer)
    assert committed == "42\nb"
    assert "after 1 round of fixes" in result.review and "The answer is wrong." not in result.review
    prompt, _, session = coder.calls[1]
    assert "The answer is wrong." in prompt and "no comment" not in prompt and session == "session-1"
    assert reviewer.calls[1][2] == (Review((BUG, NIT)), CLOSING)


def test_problems_that_remain_are_reported(run):
    versions = [commented(42, note) for note in "abc"]
    result, committed = run(Coder(*versions), Reviewer(*[Review((BUG,))] * 3))
    assert committed == "42\nc"
    assert "still sees these problems" in result.review and "The answer is wrong." in result.review


def test_an_answer_without_a_change_is_not_reviewed_again(run):
    reviewer = Reviewer(Review((BUG,)))
    result, _ = run(Coder(answer(42), answer(42)), reviewer)
    assert len(reviewer.calls) == 1 and "still sees these problems" in result.review


def test_a_fix_that_breaks_the_tests_is_not_committed(run):
    result, committed = run(Coder(answer(42), answer(7), answer(8), answer(9)), Reviewer(Review((BUG,))))
    assert committed == "42"
    assert "They were not fixed: the tests still fail" in result.review


@pytest.mark.parametrize("review, settings, reason", [
    (Review(error="error_max_turns"), {}, "error_max_turns"),
    (None, {"max_cost_usd": 1}, "cost limit"),
])
def test_a_change_that_could_not_be_reviewed_says_so(run, review, settings, reason):
    result, committed = run(Coder(answer(42)), Reviewer(review), **settings)
    assert committed == "42"
    assert "was not reviewed" in result.review and reason in result.review


def test_work_finished_before_there_were_reviews_can_still_be_loaded(tmp_path):
    (tmp_path / "finished.json").write_text(
        '{"branch": "b", "base_branch": "main", "commit": "c", "title": "t", "description": "d",'
        ' "summary": "s", "test_command": "make test"}'
    )
    assert Finished.load(Workspace(tmp_path)).review == ""


@pytest.fixture
def ask(store, tmp_path, monkeypatch):  # noqa: F811
    """Review a diff with an agent that gives a set answer. Returns the review and what the agent was given."""
    space = Workspace(tmp_path / "space")
    (space.root / "tmp").mkdir(parents=True)

    def ask(data, diff="+42", ok=True, earlier=None):
        seen = {}

        def run_agent(prompt, sandbox, **options):
            seen.update(options, prompt=prompt, sandbox=sandbox)
            return AgentResult(ok, "stopped", "s", 0.25, data)

        monkeypatch.setattr(review_module, "run_agent", run_agent)
        task = store.get_task("jira", "PAY-1")
        return review_change(task, diff, space.sandbox(), space.state, "model", 1, 60, earlier), seen

    return ask


def test_the_reviewer_can_change_nothing_in_the_clone(ask):
    review, seen = ask({"findings": [vars(BUG)]})
    assert review == Review((BUG,), 0.25)
    assert seen["edits"] is False and seen["sandbox"].folder in seen["sandbox"].read_only
    assert "It says 42." in seen["prompt"] and "+42" in seen["prompt"]


def test_the_next_review_is_shown_the_last_one(ask):
    _, seen = ask({"findings": []}, earlier=(Review((BUG,)), "I fixed it."))
    assert "The answer is wrong." in seen["prompt"] and "I fixed it." in seen["prompt"]


def test_a_long_change_is_read_from_a_file(ask):
    diff = "+x\n" * DIFF_LIMIT
    _, seen = ask({"findings": []}, diff=diff)
    assert len(seen["prompt"]) < DIFF_LIMIT
    assert (seen["sandbox"].temp / "change.diff").read_text() == diff


def test_an_unusable_answer_is_not_a_clean_review(ask):
    assert ask(None)[0].error and ask({"findings": [{"problem": "?"}]})[0].error
    assert ask({"findings": []}, ok=False)[0].error == "stopped"
