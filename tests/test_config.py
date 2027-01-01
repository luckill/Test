import pytest

from taskbot.config import Column, ConfigError, RepoConfig, load_config, load_env_file
from taskbot.task import TaskType

ENV = {"JIRA_EMAIL": "bot@example.com", "JIRA_API_TOKEN": "token"}
MINIMAL = '[jira]\nbase_url = "https://example.atlassian.net/"\n[jira.projects]\nPAY = "acme/payments"\n'


def write(tmp_path, content):
    path = tmp_path / "config.toml"
    path.write_text(content)
    return path


def test_minimal_config_gets_defaults(tmp_path):
    config = load_config(write(tmp_path, MINIMAL), ENV)
    assert config.jira_base_url == "https://example.atlassian.net"
    assert config.projects == {"PAY": "acme/payments"}
    assert config.poll_interval_seconds == 180
    assert config.columns[Column.READY_FOR_AGENT] == "Ready for agent"
    assert config.task_type("Bug") is TaskType.BUG
    assert config.task_type("Spike") is None
    assert config.database_path == tmp_path / "tasks.db"
    assert config.webhook is None
    assert config.model == "claude-opus-5-5"


def test_overrides_and_webhook(tmp_path):
    # What counts as an absolute path differs between Windows and the rest, so use one from this machine.
    database = tmp_path / "elsewhere" / "tasks.db"
    content = MINIMAL + (
        '[jira.issue_types]\nSpike = "chore"\n[jira.columns]\nready_for_agent = "Agent queue"\n'
        f'[database]\npath = "{database.as_posix()}"\n[webhook]\nport = 9000\n'
        '[agent]\nmodel = "claude-haiku-5-5"\n'
    )
    config = load_config(write(tmp_path, content), {**ENV, "JIRA_WEBHOOK_SECRET": "s3cret"})
    assert config.task_type("spike") is TaskType.CHORE
    assert config.model == "claude-haiku-5-5"
    assert config.columns[Column.READY_FOR_AGENT] == "Agent queue"
    assert config.database_path == database  # an absolute path is used as written
    assert (config.webhook.host, config.webhook.port, config.webhook.secret) == ("0.0.0.0", 9000, "s3cret")


@pytest.mark.parametrize("content, env, message", [
    ('[jira]\nbase_url = "http://x"\n[jira.projects]\nPAY = "a/b"\n', ENV, "https://"),
    ('[jira]\nbase_url = "https://x"\n', ENV, "jira.projects is empty"),
    ('[jira]\nbase_url = "https://x"\n[jira.projects]\nPAY = "payments"\n', ENV, "owner/name"),
    ('[jira]\nbase_url = "https://x"\n[jira.projects]\npay = "a/b"\n', ENV, "not a Jira project key"),
    (MINIMAL + '[jira.issue_types]\nSpike = "research"\n', ENV, "bug, chore or feature"),
    (MINIMAL + '[jira.columns]\nreview = "Review"\n', ENV, "unknown column"),
    (MINIMAL, {"JIRA_EMAIL": "bot@example.com"}, "JIRA_API_TOKEN"),
    ("not toml [", ENV, "config.toml"),
])
def test_bad_config_is_rejected_with_a_reason(tmp_path, content, env, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, content), env)


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "absent.toml", ENV)


def test_example_config_loads():
    from pathlib import Path

    example = Path(__file__).parent.parent / "config.example.toml"
    assert load_config(example, ENV).projects == {"PAY": "your-org/payments"}


def test_env_file_fills_in_what_the_environment_lacks(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "\ufeff# the bot's account\n\nJIRA_EMAIL=bot@example.com\nexport JIRA_API_TOKEN = 'a=b#c'\n"
        'ANTHROPIC_API_KEY="key"\nJIRA_WEBHOOK_SECRET=\n',
        encoding="utf-8",
    )
    env = {"JIRA_API_TOKEN": ""}  # set but empty counts as unset
    load_env_file(path, env)
    assert env == {"JIRA_EMAIL": "bot@example.com", "JIRA_API_TOKEN": "a=b#c", "ANTHROPIC_API_KEY": "key"}


def test_environment_wins_over_the_env_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text("JIRA_API_TOKEN=from-file\n")
    env = {"JIRA_API_TOKEN": "from-environment"}
    load_env_file(path, env)
    assert env == {"JIRA_API_TOKEN": "from-environment"}


def test_missing_env_file_is_fine(tmp_path):
    env = {}
    load_env_file(tmp_path / ".env", env)
    assert env == {}


@pytest.mark.parametrize("line", ["hunter2", "JIRA API TOKEN=hunter2", "=hunter2"])
def test_malformed_env_line_is_reported_without_its_content(tmp_path, line):
    path = tmp_path / ".env"
    path.write_text(f"JIRA_EMAIL=bot@example.com\n{line}\n")
    with pytest.raises(ConfigError, match="line 2 is not NAME=value") as caught:
        load_env_file(path, {})
    assert "hunter2" not in str(caught.value)


def test_unreadable_env_file_is_a_config_error(tmp_path):
    path = tmp_path / ".env"
    path.write_bytes("JIRA_EMAIL=bot@example.com".encode("utf-16"))
    with pytest.raises(ConfigError, match="cannot read it"):
        load_env_file(path, {})


def test_repos_and_work_limits(tmp_path):
    content = MINIMAL + (
        '[repos."acme/payments"]\nsetup = "make deps"\ntest = "make test"\nlocalhost = true\n'
        '[work]\nmax_minutes = 5\nmax_cost_usd = 0.5\nreview_rounds = 0\nfolder = "clones"\n'
        'automatic = false\nskip_labels = ["by-hand"]\n'
    )
    config = load_config(write(tmp_path, content), ENV)
    assert config.repos["acme/payments"] == RepoConfig(test="make test", setup="make deps", localhost=True)
    assert (config.max_minutes, config.max_cost_usd, config.review_rounds) == (5, 0.5, 0)
    assert config.work_folder == tmp_path / "clones"
    assert (config.automatic, config.skip_labels) == (False, ("by-hand",))


@pytest.mark.parametrize("section, message", [
    ('[repos."acme/payments"]\nsetup = "make deps"\n', "set test"),
    ('[repos.payments]\ntest = "make test"\n', "owner/name"),
    ("[work]\nmax_cost_usd = 0\n", "max_cost_usd"),
    ("[work]\nreview_rounds = -1\n", "review_rounds"),
    ('[work]\nautomatic = "no"\n', "automatic"),
    ('[work]\nskip_labels = "by-hand"\n', "skip_labels"),
])
def test_mistakes_in_repos_and_work_are_reported(tmp_path, section, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, MINIMAL + section), ENV)
