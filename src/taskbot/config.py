"""Load and validate the config file. Secrets come from the environment or a .env file."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Iterable, Mapping, MutableMapping

from .llm import DEFAULT_MODEL
from .task import TaskType


class Column(StrEnum):
    """The board columns. A ticket's column is its Jira status."""

    BACKLOG = "backlog"
    READY_FOR_AGENT = "ready_for_agent"
    NEEDS_INFO = "needs_info"
    PLAN_REVIEW = "plan_review"
    IN_PROGRESS = "in_progress"
    IN_REVIEW = "in_review"
    DONE = "done"


DEFAULT_COLUMN_NAMES = {
    Column.BACKLOG: "Backlog",
    Column.READY_FOR_AGENT: "Ready for agent",
    Column.NEEDS_INFO: "Needs info",
    Column.PLAN_REVIEW: "Plan review",
    Column.IN_PROGRESS: "In progress",
    Column.IN_REVIEW: "In review",
    Column.DONE: "Done",
}

# Jira work types, lower case. Override or extend under [jira.issue_types].
DEFAULT_ISSUE_TYPES = {
    "bug": TaskType.BUG,
    "story": TaskType.FEATURE,
    "feature": TaskType.FEATURE,
    "new feature": TaskType.FEATURE,
    "improvement": TaskType.FEATURE,
    "epic": TaskType.FEATURE,
    "task": TaskType.CHORE,
    "chore": TaskType.CHORE,
    "sub-task": TaskType.CHORE,
    "subtask": TaskType.CHORE,
}

# Outside the folders that iCloud syncs.
DEFAULT_WORK_FOLDER = Path.home() / ".taskbot" / "work"
DEFAULT_TRACE_FOLDER = Path.home() / ".taskbot" / "traces"

ENV_FILE = ".env"  # looked for next to the config file

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PROJECT_KEY = re.compile(r"[A-Z][A-Z0-9_]+")
_REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9._-]+")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class WebhookConfig:
    host: str
    port: int
    secret: str | None


@dataclass(frozen=True)
class RepoConfig:
    """How to work in a repository. `test` and `setup` are shell commands run in a fresh clone."""

    test: str
    setup: str | None = None  # run once, with internet access, to install what the tests need
    localhost: bool = False  # whether the tests need servers on this computer


@dataclass(frozen=True)
class Config:
    jira_base_url: str
    jira_email: str
    jira_api_token: str
    poll_interval_seconds: int
    columns: Mapping[Column, str]
    projects: Mapping[str, str]  # Jira project key -> GitHub "owner/name"
    issue_types: Mapping[str, TaskType]  # lower-case Jira work type -> task type
    database_path: Path
    webhook: WebhookConfig | None
    model: str = DEFAULT_MODEL  # the Claude model that reads tickets, writes plans and writes code
    repos: Mapping[str, RepoConfig] = field(default_factory=dict)  # GitHub "owner/name" -> its commands
    work_folder: Path = DEFAULT_WORK_FOLDER
    trace_folder: Path = DEFAULT_TRACE_FOLDER  # the full record of each run; it may quote tickets
    github_token: str | None = field(default=None, repr=False)  # for pushing branches and opening pull requests
    max_minutes: float = 30  # for the agent's work on one ticket
    max_cost_usd: float = 5  # the same, as Claude Code estimates it
    automatic: bool = True  # whether `taskbot run` codes planned tickets and opens their pull requests by itself
    skip_labels: tuple[str, ...] = ()  # Jira labels of tickets that are never coded by themselves
    review_rounds: int = 2  # how often review findings go back to be fixed; 0 turns the review off

    def task_type(self, issue_type: str) -> TaskType | None:
        return self.issue_types.get(issue_type.casefold())

    def skipped_labels(self, labels: Iterable[str]) -> set[str]:
        """Those of a ticket's labels that keep it from being coded by itself."""
        return {label.casefold() for label in labels} & {label.casefold() for label in self.skip_labels}


def load_env_file(path: str | Path, env: MutableMapping[str, str] | None = None) -> None:
    """Fill in unset environment variables from the NAME=value lines of a file.

    A variable that already has a value keeps it. A missing file is not an error.
    """
    env = os.environ if env is None else env
    path = Path(path)
    try:
        # Notepad may put a byte order mark at the start of the file.
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError(f"{path}: cannot read it: {error}") from None

    for number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.removeprefix("export ").partition("=")
        name, value = name.strip(), value.strip()
        if not separator or not _ENV_NAME.fullmatch(name):
            # The line may hold a secret, so the message does not repeat it.
            raise ConfigError(f"{path}: line {number} is not NAME=value")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value and not env.get(name):
            env[name] = value


def load_config(path: str | Path, env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{path}: not found. Copy config.example.toml to start.") from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path}: {error}") from None

    jira = _table(data, "jira")
    base_url = str(jira.get("base_url", "")).rstrip("/")
    if not base_url.startswith("https://"):
        raise ConfigError("jira.base_url must be an https:// URL, e.g. https://your-site.atlassian.net")

    projects = {str(key): str(repo) for key, repo in _table(jira, "projects").items()}
    if not projects:
        raise ConfigError("jira.projects is empty: map at least one Jira project key to a GitHub repo")
    for key, repo in projects.items():
        if not _PROJECT_KEY.fullmatch(key):
            raise ConfigError(f"jira.projects: {key!r} is not a Jira project key")
        if not _REPO.fullmatch(repo):
            raise ConfigError(f"jira.projects.{key}: {repo!r} is not a repo in owner/name form")

    columns = dict(DEFAULT_COLUMN_NAMES)
    for name, status in _table(jira, "columns").items():
        try:
            columns[Column(name)] = str(status)
        except ValueError:
            known = ", ".join(Column)
            raise ConfigError(f"jira.columns: unknown column {name!r}; expected one of {known}") from None

    issue_types = dict(DEFAULT_ISSUE_TYPES)
    for name, kind in _table(jira, "issue_types").items():
        try:
            issue_types[str(name).casefold()] = TaskType(kind)
        except ValueError:
            raise ConfigError(f"jira.issue_types.{name}: {kind!r} is not bug, chore or feature") from None

    interval = jira.get("poll_interval_seconds", 180)
    if not isinstance(interval, int) or interval < 10:
        raise ConfigError("jira.poll_interval_seconds must be a whole number of at least 10")

    webhook = None
    if "webhook" in data:
        section = _table(data, "webhook")
        webhook = WebhookConfig(
            host=str(section.get("host", "0.0.0.0")),
            port=int(section.get("port", 8080)),
            secret=env.get("JIRA_WEBHOOK_SECRET") or None,
        )

    repos = {}
    for name, section in _table(data, "repos").items():
        if not _REPO.fullmatch(name):
            raise ConfigError(f'repos: {name!r} is not a repo in owner/name form. Quote it: [repos."owner/name"]')
        section = _table(data["repos"], name)
        test, setup = section.get("test"), section.get("setup")
        if not isinstance(test, str) or not test.strip():
            raise ConfigError(f'repos."{name}": set test to the command that runs the tests')
        if setup is not None and not isinstance(setup, str):
            raise ConfigError(f'repos."{name}": setup must be a command')
        localhost = section.get("localhost", False)
        if not isinstance(localhost, bool):
            raise ConfigError(f'repos."{name}": localhost must be true or false')
        repos[name] = RepoConfig(test=test, setup=setup or None, localhost=localhost)

    work = _table(data, "work")
    limits = {name: work.get(name, default) for name, default in (("max_minutes", 30), ("max_cost_usd", 5))}
    for name, value in limits.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < float("inf"):
            raise ConfigError(f"work.{name} must be a number above 0")

    review_rounds = work.get("review_rounds", 2)
    if isinstance(review_rounds, bool) or not isinstance(review_rounds, int) or review_rounds < 0:
        raise ConfigError("work.review_rounds must be a whole number, 0 or more")

    automatic = work.get("automatic", True)
    if not isinstance(automatic, bool):
        raise ConfigError("work.automatic must be true or false")
    skip_labels = work.get("skip_labels", [])
    if not isinstance(skip_labels, list) or not all(isinstance(label, str) for label in skip_labels):
        raise ConfigError('work.skip_labels must be a list of labels, such as ["by-hand"]')

    missing = [name for name in ("JIRA_EMAIL", "JIRA_API_TOKEN") if not env.get(name)]
    if missing:
        raise ConfigError(f"set the environment variable(s) {', '.join(missing)}")

    database = Path(str(_table(data, "database").get("path", "tasks.db")))
    return Config(
        jira_base_url=base_url,
        jira_email=env["JIRA_EMAIL"],
        jira_api_token=env["JIRA_API_TOKEN"],
        poll_interval_seconds=interval,
        columns=columns,
        projects=projects,
        issue_types=issue_types,
        database_path=database if database.is_absolute() else path.parent / database,
        webhook=webhook,
        model=str(_table(data, "agent").get("model", DEFAULT_MODEL)),
        repos=repos,
        github_token=env.get("GITHUB_TOKEN") or None,
        work_folder=path.parent / Path(str(work.get("folder", DEFAULT_WORK_FOLDER))).expanduser(),
        trace_folder=path.parent / Path(str(work.get("traces", DEFAULT_TRACE_FOLDER))).expanduser(),
        review_rounds=review_rounds,
        automatic=automatic,
        skip_labels=tuple(skip_labels),
        **limits,
    )


def _table(data: Mapping, name: str) -> Mapping:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be a table")
    return value
