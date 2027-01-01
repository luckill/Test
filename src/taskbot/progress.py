"""How far the work on a ticket has got, kept in the ticket's folder so that it can go on after a crash."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .review import Finding, Review


@dataclass(frozen=True)
class Version:
    """A state of the change."""

    tree: str  # git's id for the files
    message: str  # what the agent said about it


@dataclass
class Progress:
    """Saved before and after each step. A step that was cut off is done again, or gone on with.

    The change is either being worked on, for as long as there is a `prompt`,
    or its latest `version` passes the tests and is being reviewed.
    """

    file: Path
    task: str  # a fingerprint of the task and its plan
    run_id: int
    job_id: int | None  # the worker's job it belongs to
    base: str  # the commit the change is made on

    spent: float = 0.0  # dollars
    seconds: float = 0.0
    tries: int = 0  # how often the coding agent was put to work
    test_runs: int = 0
    session_id: str | None = None  # the coding agent's conversation

    prompt: str | None = None  # what the coding agent was last asked
    attempt: int = 0  # at what the first prompt of this round asked for
    coded: Version | None = None  # its answer, if the tests have not passed on it yet

    version: Version | None = None  # the latest one whose tests passed
    fixes: int = 0  # rounds of fixes after a review
    review: Review | None = None  # of `version`
    earlier: Review | None = None  # the one before, which `version` answers

    result: dict[str, Any] | None = None  # what came out, once everything is done
    saved_at: float = 0.0
    _since: float = field(default_factory=time.monotonic)

    def used_seconds(self) -> float:
        return self.seconds + time.monotonic() - self._since

    def save(self) -> None:
        self.seconds, self._since, self.saved_at = self.used_seconds(), time.monotonic(), time.time()
        data = {name: value for name, value in asdict(self).items() if name not in ("file", "_since")}
        for name in ("review", "earlier"):
            if data[name]:
                data[name] = {"findings": data[name]["findings"], "error": data[name]["error"]}
        # Replaced in one step, so that a crash leaves the old one or the new one.
        draft = self.file.with_suffix(".new")
        with open(draft, "w", encoding="utf-8") as out:
            json.dump(data, out, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.replace(draft, self.file)

    @classmethod
    def load(cls, file: Path) -> Progress | None:
        """What was saved, or None when there is nothing that can be used."""
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
            for name in ("coded", "version"):
                data[name] = Version(**data[name]) if data[name] else None
            for name in ("review", "earlier"):
                if data[name]:
                    findings = tuple(Finding(**finding) for finding in data[name]["findings"])
                    data[name] = Review(findings, error=data[name]["error"])
            known = {item.name for item in fields(cls)}
            return cls(file=file, **{name: value for name, value in data.items() if name in known})
        except (OSError, ValueError, KeyError, TypeError):
            return None
