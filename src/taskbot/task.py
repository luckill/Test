"""The internal task format. Its JSON form is described by schemas/task.schema.json."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum


class TaskType(StrEnum):
    BUG = "bug"
    CHORE = "chore"
    FEATURE = "feature"


class TaskStatus(StrEnum):
    """Where a task is in the pipeline. Intake only ever sets RECEIVED."""

    RECEIVED = "received"
    NEEDS_INFO = "needs_info"
    PLAN_REVIEW = "plan_review"
    IN_PROGRESS = "in_progress"
    IN_REVIEW = "in_review"
    DONE = "done"


@dataclass
class Task:
    source: str
    ticket_key: str
    type: TaskType
    story: str
    repo: str
    acceptance_criteria: list[str] = field(default_factory=list)
    out_of_scope: list[str] = field(default_factory=list)
    pointers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {**asdict(self), "type": str(self.type)}


@dataclass(frozen=True)
class Draft:
    """A specification the agent wrote for a ticket that came without acceptance criteria.

    It is posted on the ticket and waits there. Once the ticket's author
    approves it, it takes the place of the task's own fields.
    """

    story: str
    acceptance_criteria: list[str] = field(default_factory=list)
    out_of_scope: list[str] = field(default_factory=list)
    # What the draft decided that the ticket does not state.
    assumptions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    def apply(self, task: Task) -> Task:
        """`task` with the draft as its specification. The pointers are the ticket's own.

        The task format has no field for assumptions, so they close the story:
        whoever plans or implements the task has to keep to them.
        """
        story = self.story
        if self.assumptions:
            story += "\n\n## Assumptions\n\n" + "\n".join(f"- {item}" for item in self.assumptions)
        return replace(
            task,
            story=story,
            acceptance_criteria=list(self.acceptance_criteria),
            out_of_scope=list(self.out_of_scope),
        )
