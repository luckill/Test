"""Command line: `taskbot run`, `check`, `work`, `submit` and `runs`."""

from __future__ import annotations

import argparse
import logging
import queue
import signal
import sys
import threading
import time
from functools import partial
from pathlib import Path

import anthropic

from .agent import AgentError, require_sdk
from .config import ENV_FILE, Column, Config, ConfigError, load_config, load_env_file
from .github import GitHubClient, GitHubError
from .history import runs_report, ticket_report
from .intake import Triage, handle_ticket, poll
from .jira import JiraClient, JiraError
from .lock import try_lock
from .merged import follow_pull_requests
from .sandbox import SandboxError
from .store import Store, StoredTask
from .submit import submit
from .triage import start_work, triage
from .webhook import PATH, make_server
from .work import WorkError, ticket_lock, work
from .worker import Worker, run_forever, run_once, why_not

log = logging.getLogger("taskbot")


def run(
    config: Config, jira: JiraClient, store: Store, once: bool = False, triage: Triage | None = None,
    github: GitHubClient | None = None,
) -> None:
    """Poll on a timer and, if the webhook is configured, react to deliveries.

    All handling happens on this thread. The webhook server only queues keys.
    Without `triage`, tickets are recorded and acknowledged but not assessed.
    Without `github`, pull requests are not followed to their end.
    """
    signals: queue.Queue[str] = queue.Queue()
    if config.webhook and not once:
        server = make_server(config.webhook.host, config.webhook.port, signals.put, config.webhook.secret)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log.info("webhook listening on %s:%s%s", config.webhook.host, server.server_port, PATH)
        if not config.webhook.secret:
            log.warning("JIRA_WEBHOOK_SECRET is not set: webhook deliveries are not verified")

    next_poll = time.monotonic()
    while True:
        try:
            key = signals.get(timeout=max(0.0, next_poll - time.monotonic()))
        except queue.Empty:
            key = None
        try:
            if key is None:
                next_poll = time.monotonic() + config.poll_interval_seconds
                poll(jira, store, config, triage)
                if github:
                    follow_pull_requests(config, jira, store, github)
                if once:
                    return
            else:
                handle_ticket(key, jira, store, config, triage)
        except Exception:
            log.exception("intake failed%s; will retry on the next poll", f" for {key}" if key else "")
            if once:
                raise


def queue_work(
    task: StoredTask, config: Config, store: Store, jira: JiraClient, wake: threading.Event, problem: str | None = None
) -> str | None:
    """Called when a task is ready to implement: hand it to the worker.

    Returns why it can't be coded, if it can't. `problem` is one that holds for every ticket.
    """
    key, repo = task.task.ticket_key, task.task.repo
    if problem is None and repo not in config.repos:
        problem = f'there is no `[repos."{repo}"]` section with a test command in the config file'
    if problem is None:
        store.add_job(task.task.source, key)
        log.info("%s: queued for coding", key)
        wake.set()
        return None
    log.warning("%s: not coded: %s", key, problem)
    # A ticket that is never to be coded misses nothing.
    return None if config.skipped_labels(jira.get_ticket(key).labels) else problem


def check(config: Config, jira: JiraClient, github: GitHubClient | None = None) -> bool:
    """Verify the Jira side of the setup, and the GitHub token if there is one. Prints a line per finding."""
    ok = True
    try:
        print(f"Signed in to {config.jira_base_url} as {jira.myself()}")
    except JiraError as error:
        print(f"Cannot sign in to {config.jira_base_url}: {error}")
        return False
    for project, repo in config.projects.items():
        try:
            statuses = {name.casefold() for name in jira.project_statuses(project)}
        except JiraError as error:
            print(f"{project}: cannot read the project: {error}")
            ok = False
            continue
        missing = [name for name in config.columns.values() if name.casefold() not in statuses]
        if missing:
            print(f"{project} -> {repo}: missing columns: {', '.join(missing)}")
            ok = False
        else:
            print(f"{project} -> {repo}: all {len(config.columns)} columns found")
        if github:
            try:
                pushes = github.can_push(repo)
            except GitHubError as error:
                print(f"{project} -> {repo}: {error}")
                ok = False
                continue
            print(f"{project} -> {repo}: GITHUB_TOKEN {'can' if pushes else 'cannot'} push")
            ok = ok and pushes
    problem = why_not(config)
    print(f"Coding does not start by itself: {problem}" if problem else "Coding starts by itself when a plan is ready")
    return ok


def work_on(ticket_key: str, config: Config, fresh: bool) -> int:
    """Implement one planned ticket on a local branch and show the change."""
    store = Store(config.database_path)
    try:
        require_sdk()
        result = work(ticket_key, config, store, fresh=fresh)
    except (WorkError, AgentError, SandboxError) as error:
        print(f"{ticket_key}: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"Stopped. To go on from here: taskbot work {ticket_key}", file=sys.stderr)
        return 130
    finally:
        store.close()
    print(f"\n{result.diff}\n\n{result.summary}\n\n{result.diff_stat}\n")
    if result.review:
        print(f"{result.review}\n")
    print(f"Tests pass. Tries: {result.tries}. Estimated cost: ${result.cost_usd:.2f}.")
    print(f"Commit {result.commit} on branch {result.branch} in {result.folder}")
    print(f"Nothing was pushed, and the ticket was not changed. To open a pull request: taskbot submit {ticket_key}")
    return 0


def submit_work(ticket_key: str, config: Config, jira: JiraClient, github: GitHubClient | None) -> int:
    """Push one ticket's finished work, open its pull request and move the ticket."""
    if github is None:
        print("Set GITHUB_TOKEN, in the environment or in .env", file=sys.stderr)
        return 1
    store = Store(config.database_path)
    try:
        pull = submit(ticket_key, config, store, jira, github)
    except (WorkError, GitHubError, JiraError) as error:
        print(f"{ticket_key}: {error}", file=sys.stderr)
        return 1
    finally:
        store.close()
    print(f'{pull.url}\n{ticket_key} is in "{config.columns[Column.IN_REVIEW]}"')
    return 0


def show_runs(ticket_key: str | None, config: Config) -> None:
    """Print what was done and what it cost, for every ticket or for one in detail."""
    def is_running(key: str) -> bool:
        with try_lock(ticket_lock(config, key)) as free:
            return not free

    store = Store(config.database_path)
    try:
        print(ticket_report(store, ticket_key, is_running) if ticket_key else runs_report(store, is_running))
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="taskbot")
    parser.add_argument("--config", default="config.toml", help="path to the config file")
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run", help="watch Jira, plan the tickets and code them")
    run_parser.add_argument("--once", action="store_true", help="poll once, do the coding that is due, and exit")
    commands.add_parser("check", help="verify the Jira credentials and board columns")
    work_parser = commands.add_parser("work", help="write the code for one planned ticket, on a local branch")
    work_parser.add_argument("ticket", type=str.upper, help="the ticket's key, such as PAY-123")
    work_parser.add_argument("--fresh", action="store_true", help="delete earlier work on this ticket and start again")
    submit_parser = commands.add_parser("submit", help="open a pull request for a ticket's finished work")
    submit_parser.add_argument("ticket", type=str.upper, help="the ticket's key, such as PAY-123")
    runs_parser = commands.add_parser("runs", help="list past runs and what they cost")
    runs_parser.add_argument("ticket", type=str.upper, nargs="?", help="show this ticket's runs step by step")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        load_env_file(Path(args.config).parent / ENV_FILE)
        config = load_config(args.config)
    except ConfigError as error:
        print(f"Config error: {error}", file=sys.stderr)
        return 2
    if args.command == "work":
        return work_on(args.ticket, config, args.fresh)
    if args.command == "runs":
        show_runs(args.ticket, config)
        return 0
    jira = JiraClient(config.jira_base_url, config.jira_email, config.jira_api_token, config.columns)
    github = GitHubClient(config.github_token) if config.github_token else None

    if args.command == "check":
        return 0 if check(config, jira, github) else 1
    if args.command == "submit":
        return submit_work(args.ticket, config, jira, github)
    store = Store(config.database_path)
    # The Claude client reads its credentials from the environment
    # (ANTHROPIC_API_KEY, which load_env_file may have filled in) when the first
    # ticket is assessed.
    assess = partial(triage, jira=jira, store=store, claude=anthropic.Anthropic(), model=config.model)
    # Stopped this way, Python would skip the cleanup that ends a running Claude and its commands.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    wake = threading.Event()
    problem = why_not(config)
    if problem:
        log.warning("coding does not start by itself: %s", problem)
    if config.automatic:
        start = partial(queue_work, config=config, store=store, jira=jira, wake=wake, problem=problem)
    else:
        start = start_work
    assess = partial(assess, start=start)
    if not problem and not args.once:
        # A SQLite connection belongs to the thread that opens it.
        make_worker = lambda: Worker(config, Store(config.database_path), jira, github)
        threading.Thread(target=run_forever, args=(make_worker, config, wake), daemon=True).start()
    try:
        run(config, jira, store, once=args.once, triage=assess, github=github)
        if not problem:
            run_once(Worker(config, store, jira, github), config)
    except KeyboardInterrupt:
        pass
    except Exception:
        return 1
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
