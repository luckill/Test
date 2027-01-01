"""What `taskbot runs` prints: the runs with their cost, or everything known about one ticket."""

from __future__ import annotations

from datetime import datetime
from typing import Callable, Iterable, Sequence

from .store import Run, RunOutcome, Step, Store

_OUTCOMES = {
    RunOutcome.CODED: "finished, not submitted",
    RunOutcome.HELD: "held back by the review",
    RunOutcome.FAILED: "failed",
    RunOutcome.CANCELLED: "cancelled",
    RunOutcome.INTERRUPTED: "interrupted",
}
_REASON_WIDTH = 70


def runs_report(store: Store, is_running: Callable[[str], bool]) -> str:
    """A line for each run, the latest first. `is_running` says whether a ticket is being worked on right now."""
    runs, steps = store.list_runs(), store.list_steps()
    if not steps and not runs:
        return "Nothing is recorded yet. Runs are recorded from the next ticket on."
    lines = []
    if runs:
        rows = [("RUN", "TICKET", "STARTED", "TIME", "COST", "OUTCOME")]
        for run in runs:
            outcome = _outcome(run, is_running)
            if run.error:
                outcome += f": {_shorten(run.error)}"
            own = [step for step in steps if step.run_id == run.id]
            rows.append((str(run.id), run.ticket_key, _when(run.started_at), _time(run), _cost(own), outcome))
        lines += [*_table(rows, right=(0, 3, 4)), ""]
    loose = [step for step in steps if step.run_id is None]
    if loose:
        tickets = ", ".join(dict.fromkeys(step.ticket_key for step in loose))
        lines.append(f"Planning that led to no run yet: {_cost(loose)} ({tickets})")
    lines.append(f"Total: {len(runs)} {'run' if len(runs) == 1 else 'runs'}, {_cost(steps)}")
    return "\n".join(lines)


def ticket_report(store: Store, ticket_key: str, is_running: Callable[[str], bool]) -> str:
    """Every run of one ticket, step by step."""
    runs, steps = store.list_runs(ticket_key), store.list_steps(ticket_key)
    if not steps and not runs:
        return f"Nothing is recorded for {ticket_key}."
    parts = []
    for run in runs:
        own = [step for step in steps if step.run_id == run.id]
        lines = [
            f"Run {run.id}: {_outcome(run, is_running)}",
            f"Started {_when(run.started_at)}, took {_time(run)}, cost {_cost(own)}",
        ]
        if run.tries:
            lines.append(f"Test tries: {run.tries}. Rounds of review fixes: {run.review_fixes or 0}.")
        if run.paused:
            lines.append("It was interrupted and went on later. The pause is not counted in its time.")
        if run.trace:
            lines.append(f"Trace: {run.trace}")
        if run.error:
            lines += ["", *(f"  {line}".rstrip() for line in run.error.strip().splitlines())]
        parts.append("\n".join([*lines, "", *_steps(own)]))
    loose = [step for step in steps if step.run_id is None]
    if loose:
        parts.append("\n".join(["Planning that led to no run yet", "", *_steps(loose)]))
    return "\n\n\n".join([*parts, f"{ticket_key} in total: {_cost(steps)}"])


def _steps(steps: Sequence[Step]) -> list[str]:
    rows = [("STEP", "TIME", "CALLS", "INPUT", "CACHED", "OUTPUT", "COST", "MODEL")]
    for step in steps:
        usage = step.spend.usage
        rows.append((
            str(step.kind), _time(step), str(step.spend.calls), f"{usage.prompt - usage.cache_read:,}",
            f"{usage.cache_read:,}", f"{usage.output:,}", _cost([step]), step.model,
        ))
    return [f"  {line}" for line in _table(rows, right=(1, 2, 3, 4, 5, 6))]


def _outcome(run: Run, is_running: Callable[[str], bool]) -> str:
    if run.outcome is None:
        # A run that was cut off is only marked when taskbot next works.
        return "running" if is_running(run.ticket_key) else _OUTCOMES[RunOutcome.INTERRUPTED]
    if run.outcome is RunOutcome.SUBMITTED:
        return f"pull request {run.pull_request}"
    return _OUTCOMES[run.outcome]


def _cost(steps: Iterable[Step]) -> str:
    """The cost of some steps. "~" marks one that is not exact, and "?" that a part of it is not known."""
    ended = [step for step in steps if step.ended_at]
    known = [step.spend.cost_usd for step in ended if step.spend.cost_usd is not None]
    if ended and not known:
        return "?"
    mark = "~" if any(step.approximate for step in ended) else ""
    return f"{mark}${sum(known):.2f}{' + ?' if len(known) < len(ended) else ''}"


def _when(timestamp: str) -> str:
    return datetime.fromisoformat(timestamp).astimezone().strftime("%Y-%m-%d %H:%M")


def _time(item: Run | Step) -> str:
    if item.ended_at is None:
        return "-"
    seconds = (datetime.fromisoformat(item.ended_at) - datetime.fromisoformat(item.started_at)).total_seconds()
    seconds = max(0, round(seconds - getattr(item, "paused", 0)))
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}m {seconds:02}s" if minutes else f"{seconds}s"


def _shorten(text: str) -> str:
    line = text.strip().partition("\n")[0].rstrip(":")
    return line if len(line) <= _REASON_WIDTH else f"{line[:_REASON_WIDTH - 3].rstrip()}..."


def _table(rows: Sequence[Sequence[str]], right: Sequence[int]) -> list[str]:
    widths = [max(len(row[n]) for row in rows) for n in range(len(rows[0]))]
    return [
        "  ".join(cell.rjust(widths[n]) if n in right else cell.ljust(widths[n]) for n, cell in enumerate(row)).rstrip()
        for row in rows
    ]
