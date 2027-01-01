import pytest

from taskbot import cli
from taskbot.cost import Spend, Usage
from taskbot.history import runs_report, ticket_report
from taskbot.lock import try_lock
from taskbot.store import RunOutcome, StepKind, Store
from taskbot.work import ticket_lock
from helpers import make_config

MODEL = "claude-opus-5-5"


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "tasks.db")
    yield store
    store.close()


def idle(key):
    return False


def add_step(store, key, kind, cost, run=None, **kwargs):
    step = store.start_step("jira", key, kind, MODEL, run)
    store.finish_step(step, Spend(2, Usage(1000, 50, 7000, 0, 500), cost), **kwargs)


def set_times(store, table, start, end):
    store._db.execute(f"UPDATE {table} SET started_at = ?, ended_at = ?", (start, end))


def test_the_runs_are_listed_with_their_planning_included(store, monkeypatch):
    add_step(store, "PAY-1", StepKind.PLAN, 0.05)
    first = store.start_run("jira", "PAY-1")
    add_step(store, "PAY-1", StepKind.CODING, 0.30, first)
    store.finish_run(first, RunOutcome.CODED, tries=1)
    store.set_run_outcome(first, RunOutcome.SUBMITTED, pull_request=9)
    second = store.start_run("jira", "PAY-22")
    add_step(store, "PAY-22", StepKind.CODING, 0.88, second, approximate=True)
    store.finish_run(second, RunOutcome.FAILED, error="the tests still fail after 3 tries:\n\nlots of output")
    add_step(store, "PAY-3", StepKind.READINESS, 0.01)
    set_times(store, "runs", "2027-01-02T09:00:00+00:00", "2027-01-02T09:02:05+00:00")
    monkeypatch.setattr("taskbot.history._when", lambda timestamp: timestamp[:16])

    assert runs_report(store, idle).splitlines() == [
        "RUN  TICKET  STARTED             TIME    COST  OUTCOME",
        "  2  PAY-22  2027-01-02T09:00  2m 05s  ~$0.88  failed: the tests still fail after 3 tries",
        "  1  PAY-1   2027-01-02T09:00  2m 05s   $0.35  pull request 9",
        "",
        "Planning that led to no run yet: $0.01 (PAY-3)",
        "Total: 2 runs, ~$1.24",
    ]


def test_one_ticket_is_shown_step_by_step(store):
    run = store.start_run("jira", "PAY-1")
    store.set_run_trace(run, "/traces/PAY-1/run-1")
    add_step(store, "PAY-1", StepKind.CODING, 0.30, run)
    store.finish_run(run, RunOutcome.FAILED, error="it broke\n\nwith details", tries=3, review_fixes=1)
    add_step(store, "PAY-1", StepKind.READINESS, None)
    set_times(store, "run_steps", "2027-01-02T09:00:00+00:00", "2027-01-02T09:00:45+00:00")
    add_step(store, "PAY-2", StepKind.PLAN, 5.0)

    report = ticket_report(store, "PAY-1", idle)
    assert "Run 1: failed" in report and "Test tries: 3. Rounds of review fixes: 1." in report
    assert "Trace: /traces/PAY-1/run-1" in report and "  it broke\n\n  with details" in report
    lines = [line.split() for line in report.splitlines()]
    assert ["coding", "45s", "2", "1,500", "7,000", "50", "$0.30", MODEL] in lines
    assert ["readiness", "45s", "2", "1,500", "7,000", "50", "?", MODEL] in lines
    assert report.endswith("PAY-1 in total: $0.30 + ?")


def test_a_run_without_an_end_is_running_or_was_cut_off(store):
    run = store.start_run("jira", "PAY-1")
    store.start_step("jira", "PAY-1", StepKind.CODING, MODEL, run)
    assert runs_report(store, lambda key: True).splitlines()[1].split()[-3:] == ["-", "$0.00", "running"]
    assert runs_report(store, idle).splitlines()[1].endswith("interrupted")


def test_nothing_recorded(store):
    assert "Nothing is recorded yet" in runs_report(store, idle)
    assert ticket_report(store, "PAY-1", idle) == "Nothing is recorded for PAY-1."


def test_the_command_sees_that_a_ticket_is_being_worked_on(tmp_path, capsys):
    pytest.importorskip("fcntl")
    config = make_config(tmp_path, work_folder=tmp_path / "work")
    store = Store(config.database_path)
    store.start_run("jira", "PAY-1")
    store.close()
    with try_lock(ticket_lock(config, "PAY-1")):
        cli.show_runs(None, config)
    cli.show_runs("PAY-1", config)
    listed, detailed = capsys.readouterr().out.split("Total: 1 run")
    assert listed.rstrip().endswith("running") and "Run 1: interrupted" in detailed
