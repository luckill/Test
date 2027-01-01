"""What Claude's work costs, worked out from the tokens it used.

The prices are Anthropic's list prices. A proxy or another platform may charge
something else, so every cost here is an estimate.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Usage:
    """Tokens, by what they are charged as. `input` leaves out what went through the cache."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(*(getattr(self, field.name) + getattr(other, field.name) for field in fields(Usage)))

    def __sub__(self, other: Usage) -> Usage:
        return Usage(*(max(0, getattr(self, field.name) - getattr(other, field.name)) for field in fields(Usage)))

    @property
    def prompt(self) -> int:
        """Everything that was sent to the model."""
        return self.input + self.cache_read + self.cache_write_5m + self.cache_write_1h


@dataclass(frozen=True)
class Spend:
    """What a number of model calls used. `cost_usd` is None when one of the models has no known price."""

    calls: int = 0
    usage: Usage = Usage()
    cost_usd: float | None = 0.0

    def __add__(self, other: Spend) -> Spend:
        known = self.cost_usd is not None and other.cost_usd is not None
        return Spend(
            self.calls + other.calls, self.usage + other.usage, self.cost_usd + other.cost_usd if known else None
        )

    def __sub__(self, other: Spend) -> Spend:
        """What was added since `other`."""
        known = self.cost_usd is not None and other.cost_usd is not None
        return Spend(
            max(0, self.calls - other.calls), self.usage - other.usage,
            max(0.0, self.cost_usd - other.cost_usd) if known else None,
        )


@dataclass(frozen=True)
class _Price:
    """Dollars per million tokens. Writing to the cache costs 1.25 or 2 times the input price."""

    input: float
    output: float
    cache_read: float


# From https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-31.
_PRICES = {
    "claude-fable-5-2": _Price(8, 40, 0.20),
    "claude-fable-5-1": _Price(10, 50, 0.25),
    "claude-fable-5": _Price(10, 50, 1),
    "claude-opus-5-6": _Price(4, 20, 0.20),
    "claude-opus-5-5": _Price(4, 20, 0.20),
    "claude-opus-5": _Price(5, 25, 0.50),
    "claude-opus-4-8": _Price(5, 25, 0.50),
    "claude-opus-4-7": _Price(5, 25, 0.50),
    "claude-opus-4-6": _Price(5, 25, 0.50),
    "claude-opus-4-5": _Price(5, 25, 0.50),
    "claude-sonnet-5-6": _Price(2, 10, 0.10),
    "claude-sonnet-5-5": _Price(2, 10, 0.10),
    "claude-sonnet-5": _Price(2, 10, 0.20),
    "claude-sonnet-4-6": _Price(3, 15, 0.30),
    "claude-haiku-5-5": _Price(0.10, 0.50, 0.01),
    "claude-haiku-4-5": _Price(1, 5, 0.10),
}
# Models that charge more for a call whose prompt is over a number of tokens.
_LONG_PROMPTS = {"claude-haiku-5-5": (100_000, _Price(0.50, 2.50, 0.05))}

_SUFFIX = re.compile(r"(-\d{8})?(\[1m\])?$")  # a release date, and Claude Code's mark for the long context window


def call_cost(model: str, usage: Usage) -> float | None:
    """What one model call costs in dollars, or None for a model that is not in the table."""
    name = _SUFFIX.sub("", model)
    price = _PRICES.get(name)
    if price is None:
        return None
    if name in _LONG_PROMPTS and usage.prompt > _LONG_PROMPTS[name][0]:
        price = _LONG_PROMPTS[name][1]
    return (
        usage.input * price.input
        + usage.output * price.output
        + usage.cache_read * price.cache_read
        + usage.cache_write_5m * price.input * 1.25
        + usage.cache_write_1h * price.input * 2
    ) / 1_000_000


def call_spend(model: str, api_usage: Any) -> Spend:
    """What one model call used, from the `usage` of its response, as an object or as JSON."""
    usage = _usage(api_usage)
    # Every call uses tokens, so none at all means that they were not reported.
    return Spend(1, usage, call_cost(model, usage) if usage != Usage() else None)


def reported_spend(calls: int, by_model: dict[str, dict[str, Any]], cost_usd: float | None) -> Spend:
    """What Claude Code says a session used so far. `by_model` is its `modelUsage`."""
    usage = Usage()
    for used in by_model.values():
        written, hour = used.get("cacheCreationInputTokens", 0), used.get("cacheCreationEphemeral1hInputTokens", 0)
        usage += Usage(
            used.get("inputTokens", 0), used.get("outputTokens", 0), used.get("cacheReadInputTokens", 0),
            written - hour, hour,
        )
    return Spend(calls, usage, cost_usd)


def session_spend(file: Path) -> Spend:
    """What a Claude Code session used in all, from the file it is saved in.

    Claude Code saves a total when it closes a session, and again each time the
    session is continued and closed. What came after the last total is added
    from the messages. That leaves out a reply that was cut off and some small
    calls Claude Code makes for itself, so it is a little low.

    A session that was killed has no total for its last part. Claude Code does
    not know of that part when the session is continued, so the next total
    leaves it out. The messages show it, and then they are what counts.
    """
    used, messages, calls = Spend(), {}, set()
    total = Spend()
    for row in _rows(file):
        if row["type"] == "assistant":
            message = row["message"]
            # A message has a row for each of its parts, all with the usage of the whole message.
            messages[message["id"]] = call_spend(message["model"], message["usage"])
            calls.add(message["id"])
        else:
            closed = _total(row)
            used += _larger(closed - total, sum(messages.values(), Spend()))
            total, messages = closed, {}
    used = sum(messages.values(), used)
    return Spend(len(calls), used.usage, used.cost_usd)


def session_total(file: Path) -> Spend:
    """The last total Claude Code saved for a session. It goes on counting from there."""
    totals = [_total(row) for row in _rows(file) if row["type"] == "cost-state"]
    return totals[-1] if totals else Spend()


def _rows(file: Path) -> list[dict[str, Any]]:
    """The rows of a session file that say what was used."""
    found = []
    for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
            if row["type"] == "assistant" and row["message"]["model"] != "<synthetic>":  # one by Claude Code itself
                row["message"]["id"], row["message"]["usage"]
            elif row["type"] == "cost-state":
                row["totalCostUSD"], row["modelUsage"]
            else:
                continue
            found.append(row)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue  # some other row, or one that was only partly written
    return found


def _total(row: dict[str, Any]) -> Spend:
    return reported_spend(0, row["modelUsage"], None if row.get("hasUnknownModelCost") else row["totalCostUSD"])


def _larger(one: Spend, other: Spend) -> Spend:
    if one.cost_usd is None or other.cost_usd is None:
        return max(one, other, key=lambda spend: spend.usage.output)
    return max(one, other, key=lambda spend: spend.cost_usd)


def _usage(api_usage: Any) -> Usage:
    def read(source: Any, name: str) -> int:
        value = source.get(name) if isinstance(source, dict) else getattr(source, name, None)
        return value or 0

    details = read(api_usage, "cache_creation")
    written, hour = read(api_usage, "cache_creation_input_tokens"), read(details, "ephemeral_1h_input_tokens")
    return Usage(
        input=read(api_usage, "input_tokens"),
        output=read(api_usage, "output_tokens"),
        cache_read=read(api_usage, "cache_read_input_tokens"),
        cache_write_5m=written - hour,
        cache_write_1h=hour,
    )
