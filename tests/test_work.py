import subprocess

import pytest

from helpers import make_config
from taskbot import cli
from taskbot.agent import AgentResult
from taskbot.config import RepoConfig
from taskbot.sandbox import CommandResult, Sandbox
from taskbot.store import Store
from taskbot.task import Task, TaskStatus, TaskType
from taskbot.work import WorkError, work


CLOSING = """\
<pull_request>
Correct the answer

`answer.txt` now holds 42.
</pull_request>

Done. The criterion about 42 is met."""


@pytest.fixture(autouse=True)
def plain_commands(monkeypatch):
    """Run commands without the sandbox, which has its own tests and only exists on macOS."""

    def run(self, command, timeout, network=False):
        done = subprocess.run(["sh", "-c", command], cwd=self.folder, capture_output=True, text=True)
        return CommandResult(done.returncode, done.stdout + done.stderr)

    monkeypatch.setattr(Sandbox, "run", run)


@pytest.fixture
def remote(tmp_path):
    folder = tmp_path / "remote"
    folder.mkdir()
    (folder / "answer.txt").write_text("41\n")
    (folder / ".gitignore").write_text("installed\n")
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "--no-gpg-sign", "-m", "Start"]):
        subprocess.run(["git", *args], cwd=folder, check=True)
    return str(folder)


@pytest.fixture
def config(tmp_path):
    # Passes on the untouched repo and on the right answer, and fails on any other.
    repo = RepoConfig(test="grep -qE '^4[12]$' answer.txt || { echo wrong answer; exit 1; }", setup="touch installed")
    return make_config(tmp_path, repos={"acme/payments": repo}, work_folder=tmp_path / "work", review_rounds=0)


@pytest.fixture
def store(config):
    store = Store(config.database_path)
    task = Task("jira", "PAY-1", TaskType.BUG, "Fix the answer\n\nIt is wrong.", "acme/payments", ["It says 42."])
    store.record_handoff(task, "1")
    store.save_decision("jira", "PAY-1", "1", "complete", "plan", "reply", plan="Change answer.txt.")
    store.mark_triaged("jira", "PAY-1", "1", TaskStatus.IN_PROGRESS)
    yield store
    store.close()


class Coder:
    """Stands in for Claude: each step edits the clone and may replace the result."""

    def __init__(self, *steps):
        self.steps, self.calls = list(steps), []

    def __call__(self, prompt, sandbox, state, model, budget, timeout, session_id):
        self.calls.append((prompt, budget, session_id))
        result = self.steps.pop(0)(sandbox.folder)
        return result if isinstance(result, AgentResult) else AgentResult(True, CLOSING, "session-1", 1.0)


def answer(value):
    return lambda folder: (folder / "answer.txt").write_text(f"{value}\n") and None


def test_the_change_is_committed_on_a_branch_of_its_own(config, store, remote):
    coder = Coder(answer(42))
    result = work("PAY-1", config, store, remote=remote, coder=coder)
    assert (result.branch, result.tries) == ("taskbot/PAY-1", 1)
    assert "-41\n+42" in result.diff and "installed" not in result.diff
    log = subprocess.run(["git", "log", "--format=%an %D %s"], cwd=result.folder, capture_output=True, text=True).stdout
    assert log.splitlines()[0] == "taskbot HEAD -> taskbot/PAY-1 PAY-1: Correct the answer"
    prompt = coder.calls[0][0]
    assert "1. It says 42." in prompt and "Change answer.txt." in prompt


def test_without_text_for_the_public_nothing_from_the_ticket_is_used(config, store, remote):
    def quiet(folder):
        answer(42)(folder)
        return AgentResult(True, "Dana at Acme asked for 42.", "s", 1.0)

    result = work("PAY-1", config, store, remote=remote, coder=Coder(quiet))
    message = subprocess.run(["git", "log", "-1", "--format=%B"], cwd=result.folder, capture_output=True, text=True)
    assert message.stdout.strip() == "PAY-1: Changes for this ticket"


def test_failing_tests_are_shown_to_the_agent_which_continues(config, store, remote):
    coder = Coder(answer(7), answer(42))
    result = work("PAY-1", config, store, remote=remote, coder=coder)
    assert (result.tries, result.cost_usd) == (2, 2.0)
    prompt, budget, session = coder.calls[1]
    assert "wrong answer" in prompt and (budget, session) == (4.0, "session-1")


def test_it_gives_up_after_three_tries_and_commits_nothing(config, store, remote):
    with pytest.raises(WorkError, match="still fail after 3 tries"):
        work("PAY-1", config, store, remote=remote, coder=Coder(answer(7), answer(8), answer(9)))
    folder = config.work_folder / "PAY-1" / "repo"
    assert (folder / "answer.txt").read_text() == "9\n"
    assert subprocess.run(["git", "log", "--format=%s"], cwd=folder, capture_output=True, text=True).stdout == "Start\n"


def test_the_cost_limit_covers_all_tries(tmp_path, store, remote, config):
    config = make_config(tmp_path, repos=config.repos, work_folder=config.work_folder, max_cost_usd=1)
    with pytest.raises(WorkError, match="cost limit"):
        work("PAY-1", config, store, remote=remote, coder=Coder(answer(7), answer(42)))


def test_tests_that_hang_are_named_as_the_cause(config, store, remote, monkeypatch):
    run, checks = Sandbox.run, []

    def hang(self, command, timeout, **options):
        checks.append(command)
        # The first two are the setup and the check of the code before the change.
        return run(self, command, timeout, **options) if len(checks) <= 2 else CommandResult(None, "")

    monkeypatch.setattr(Sandbox, "run", hang)
    coder = Coder(answer(1), answer(2), answer(3))
    with pytest.raises(WorkError, match="the tests took longer than 10 minutes"):
        work("PAY-1", config, store, remote=remote, coder=coder)


def test_the_reason_for_changing_nothing_leaves_out_the_pull_request(config, store, remote):
    def coder(*_):
        return AgentResult(True, "It cannot be done.\n\n<pull_request>\nNo change\n</pull_request>\n\nPlease decide.", "s", 0.1)

    with pytest.raises(WorkError) as failure:
        work("PAY-1", config, store, remote=remote, coder=coder)
    assert "It cannot be done." in str(failure.value) and "Please decide." in str(failure.value)
    assert "pull_request" not in str(failure.value) and "No change" not in str(failure.value)


@pytest.mark.parametrize("step, message", [
    (lambda folder: None, "changed nothing"),
    (lambda folder: AgentResult(False, "error_max_budget_usd", "s", 5.0), "error_max_budget_usd"),
])
def test_an_agent_that_stops_or_does_nothing_is_a_failure(config, store, remote, step, message):
    with pytest.raises(WorkError, match=message):
        work("PAY-1", config, store, remote=remote, coder=Coder(step))


def test_tests_that_already_fail_stop_the_work_before_the_agent_starts(tmp_path, store, remote, config):
    config = make_config(tmp_path, repos={"acme/payments": RepoConfig(test="false")}, work_folder=config.work_folder)
    coder = Coder()
    with pytest.raises(WorkError, match="already fail"):
        work("PAY-1", config, store, remote=remote, coder=coder)
    assert coder.calls == []


def test_earlier_work_is_only_deleted_when_asked(config, store, remote):
    work("PAY-1", config, store, remote=remote, coder=Coder(answer(42)))
    with pytest.raises(WorkError, match="--fresh"):
        work("PAY-1", config, store, remote=remote, coder=Coder())
    assert work("PAY-1", config, store, fresh=True, remote=remote, coder=Coder(answer(42))).tries == 1


def test_git_settings_planted_by_the_agent_are_not_used(config, store, remote, tmp_path):
    ran = tmp_path / "ran"

    def plant(folder):
        answer(42)(folder)
        # Replace the link to git's data with a repository whose settings run a program.
        (folder / ".git").unlink()
        subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
        subprocess.run(["git", "config", "core.fsmonitor", f"touch '{ran}'; false"], cwd=folder, check=True)

    work("PAY-1", config, store, remote=remote, coder=Coder(plant))
    assert not ran.exists()


def test_a_repository_inside_the_change_is_refused(config, store, remote):
    def nest(folder):
        answer(42)(folder)
        inner = folder / "inner"
        inner.mkdir()
        for args in (["init", "-q"], ["-c", "user.name=T", "-c", "user.email=t@example.com",
                                     "commit", "-q", "--no-gpg-sign", "--allow-empty", "-m", "x"]):
            subprocess.run(["git", *args], cwd=inner, check=True)

    with pytest.raises(WorkError, match="git repository of its own"):
        work("PAY-1", config, store, remote=remote, coder=Coder(nest))


def test_only_a_planned_task_can_be_worked_on(config, store):
    with pytest.raises(WorkError, match="no task is recorded"):
        work("PAY-2", config, store, coder=Coder())
    store.set_status("jira", "PAY-1", TaskStatus.NEEDS_INFO)
    with pytest.raises(WorkError, match="needs_info"):
        work("PAY-1", config, store, coder=Coder())


def test_the_command_reports_a_failure(config, store, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise WorkError("the tests already fail")

    monkeypatch.setattr(cli, "require_sdk", lambda: None)
    monkeypatch.setattr(cli, "work", fail)
    assert cli.work_on("PAY-1", config, fresh=False) == 1
    assert "PAY-1: the tests already fail" in capsys.readouterr().err
