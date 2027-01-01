"""What is kept of a run: its steps and costs in the store, and its trace on disk."""

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from taskbot.agent import AgentResult, run_agent
from taskbot.cost import Spend, Usage
from taskbot.review import Finding, Review
from taskbot.sandbox import Sandbox
from taskbot.store import RunOutcome, StepKind
from taskbot.trace import RunRecord, close_interrupted
from taskbot.work import WorkError, find_task, work
from test_cost import message, total
from test_submit import world  # noqa: F401  (fixtures)
from test_work import CLOSING, Coder, answer, config, plain_commands, remote, store  # noqa: F401

SPEND = Spend(4, Usage(1, 2, 3, 4, 5), 0.25)


def session(state, name, *rows):
    folder = state / "projects" / "repo"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.jsonl").write_text("\n".join(map(json.dumps, rows)))


def test_a_run_is_recorded_with_its_planning_and_trace(config, store, remote):  # noqa: F811
    plan = store.start_step("jira", "PAY-1", StepKind.PLAN, "claude-opus-5-5")
    store.finish_step(plan, Spend(1, Usage(output=9), 0.01))

    def coder(prompt, sandbox, state, *_):
        (sandbox.folder / "answer.txt").write_text("42\n")
        session(state, "coding", {"type": "user"})
        return AgentResult(True, CLOSING, "coding", 0.25, spend=SPEND)

    from dataclasses import replace
    minor = Finding("answer.txt:1", "No newline.", "Add one.", False)
    result = work("PAY-1", replace(config, review_rounds=1), store, remote=remote, coder=coder,
                  reviewer=lambda *_: Review((minor,), 0.1, spend=Spend(2, Usage(output=1), 0.1)))

    [run] = store.list_runs()
    assert (run.id, run.outcome, run.error, run.tries, run.review_fixes) == (result.run_id, RunOutcome.CODED, None, 1, 0)
    assert [(step.run_id, step.kind, step.spend.cost_usd) for step in store.list_steps()] == [
        (run.id, StepKind.PLAN, 0.01), (run.id, StepKind.CODING, 0.25), (run.id, StepKind.REVIEW, 0.1),
    ]
    folder = config.trace_folder / "PAY-1" / f"run-{run.id}"
    assert run.trace == str(folder)
    assert sorted(path.name for path in folder.iterdir()) == [
        "01-coding-prompt.md", "02-tests.txt", "03-review.md", "04-change.diff", "sessions",
    ]
    assert "Change answer.txt." in (folder / "01-coding-prompt.md").read_text()
    assert "Minor: `answer.txt:1`" in (folder / "03-review.md").read_text()
    assert (folder / "sessions" / "coding.jsonl").exists()


def test_a_failed_run_keeps_its_cause_cost_and_trace(config, store, remote):  # noqa: F811
    with pytest.raises(WorkError):
        work("PAY-1", config, store, remote=remote, coder=Coder(answer(1), answer(2), answer(3)))
    [run] = store.list_runs()
    assert run.outcome is RunOutcome.FAILED and "the tests still fail after 3 tries" in run.error and run.tries == 3
    assert [step.spend.cost_usd for step in store.list_steps()] == [1.0, 1.0, 1.0]
    assert "wrong answer" in (config.trace_folder / "PAY-1" / f"run-{run.id}" / "02-tests.txt").read_text()


def test_a_mistake_before_the_start_is_not_a_run(config, store, remote):  # noqa: F811
    work("PAY-1", config, store, remote=remote, coder=Coder(answer(42)))
    with pytest.raises(WorkError, match="--fresh"):
        work("PAY-1", config, store, remote=remote, coder=Coder(answer(42)))
    assert len(store.list_runs()) == 1


def test_a_crashed_run_is_closed_from_what_is_left(config, store):  # noqa: F811
    state = config.work_folder / "PAY-1" / "claude"
    record = RunRecord(store, config, find_task("PAY-1", store), state, None)
    with record.step(StepKind.CODING, "claude-opus-5-5") as step:
        session(state, "coding", message("a", 100), total(100, 0.3))
        step.spend = Spend(1, Usage(output=100), 0.3)
    store.start_step("jira", "PAY-1", StepKind.REVIEW, "claude-opus-5-5", record.id)
    session(state, "review", message("b", 1000))  # and then the power went out

    close_interrupted(store, config, "PAY-1")
    [run] = store.list_runs()
    assert run.outcome is RunOutcome.INTERRUPTED and run.ended_at
    coding, review = store.list_steps()
    assert (coding.spend.cost_usd, coding.approximate) == (0.3, False)
    assert (review.spend.cost_usd, review.approximate) == (pytest.approx(0.02), True)
    assert sorted(path.name for path in (config.trace_folder / "PAY-1" / f"run-{run.id}" / "sessions").iterdir()) == [
        "coding.jsonl", "review.jsonl",
    ]


def test_stopping_it_by_hand_is_an_interruption(config, store, remote):  # noqa: F811
    def stop(folder):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        work("PAY-1", config, store, remote=remote, coder=Coder(stop))
    assert store.list_runs()[0].outcome is RunOutcome.INTERRUPTED
    assert store.list_steps()[0].ended_at


def test_submitting_is_recorded_on_the_run(world):  # noqa: F811
    world.work()
    world.submit()
    [run] = world.store.list_runs()
    assert (run.outcome, run.pull_request, run.tries) == (RunOutcome.SUBMITTED, 1, 1)


# -- what Claude Code reports ------------------------------------------------

@pytest.fixture
def sdk(monkeypatch):
    """A stand-in for the Claude Agent SDK. `sdk.play` is the query it answers."""
    class AssistantMessage(SimpleNamespace):
        pass

    class ResultMessage(SimpleNamespace):
        pass

    fake = SimpleNamespace(
        AssistantMessage=AssistantMessage, ResultMessage=ResultMessage, ClaudeSDKError=type("E", (Exception,), {}),
        ClaudeAgentOptions=SimpleNamespace, create_sdk_mcp_server=lambda *_, **__: None,
        tool=lambda *_: lambda function: function, query=lambda prompt, options: fake.play(),
    )
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake)
    monkeypatch.setattr("taskbot.agent.require_sdk", lambda: None)
    return fake


def run(tmp_path, **options):
    sandbox = Sandbox(folder=tmp_path, home=tmp_path, temp=tmp_path)
    values = dict(system_prompt="", state=tmp_path, model="claude-opus-5-5", budget_usd=5, timeout=5, edits=True)
    return run_agent("go", sandbox, **{**values, **options})


def test_a_continued_session_is_only_charged_for_what_is_new(sdk, tmp_path):
    session(tmp_path, "s1", message("a", 100), total(100, 0.3))
    after = total(150, 0.5)

    async def play():
        yield sdk.AssistantMessage(message_id="b")
        yield sdk.ResultMessage(subtype="success", is_error=False, result="done", errors=None, session_id="s1",
                                total_cost_usd=0.5, model_usage=after["modelUsage"], structured_output=None)

    sdk.play = play
    result = run(tmp_path, session_id="s1")
    assert result.ok and not result.approximate
    assert result.cost_usd == pytest.approx(0.2)
    assert result.spend == Spend(1, Usage(output=50), pytest.approx(0.2))


def test_a_session_that_runs_out_of_time_is_charged_from_its_file(sdk, tmp_path):
    session(tmp_path, "other", message("x", 5000))  # an earlier session of the same ticket

    async def play():
        session(tmp_path, "s2", message("a", 1000))
        await asyncio.sleep(60)
        yield

    sdk.play = play
    result = run(tmp_path, timeout=0.2)
    assert (result.ok, result.text, result.approximate) == (False, "the time limit was reached", True)
    assert result.cost_usd == pytest.approx(0.02) and result.spend.calls == 1
    assert not result.temporary
