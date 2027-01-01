"""Triage end to end: a fake Jira site, the real SDK with a local Claude, a real store."""

from functools import partial

import pytest

from helpers import STORY_DOC, FakeClaude, FakeJira, bullets, doc, drafted, field, heading, make_config, para, verdict
from taskbot.cost import Usage
from taskbot.intake import Outcome, poll
from taskbot.readiness import CriterionCheck, FieldCheck, FieldStatus, Readiness
from taskbot.store import Handoff, Store
from taskbot.task import Draft, TaskStatus
from taskbot.triage import APPROVED_COMMENT, Classification, classify, questions_comment, triage

PRESENT, MISSING, UNCLEAR = FieldStatus.PRESENT, FieldStatus.MISSING, FieldStatus.UNCLEAR
PLAN = "**Approach**\n\nUse the payment's currency when issuing the refund.\n\n**Steps**\n\n1. Read the currency from the payment."
ERRORS_QUESTION = "Which errors should be handled, and what should happen for each?"


class World:
    def __init__(self, tmp_path):
        self.config = make_config(tmp_path)
        self.site = FakeJira()
        self.site.add_issue("PAY-1")  # a story with two acceptance criteria
        self.jira = self.site.client(self.config)
        self.store = Store(self.config.database_path)
        self.claude = FakeClaude()
        self.started = []
        self.assess = partial(
            triage, jira=self.jira, store=self.store, claude=self.claude.client,
            start=lambda stored: self.started.append(stored.task.ticket_key),
        )

    def poll(self):
        return poll(self.jira, self.store, self.config, self.assess)

    def hand_over(self, key="PAY-1"):
        self.site.move(key, "Ready for agent")
        return self.poll()

    def status(self, key="PAY-1"):
        return self.site.issues[key]["status"]

    def task(self, key="PAY-1"):
        return self.store.get_task("jira", key)

    def handoff(self, key="PAY-1"):
        """The record of the ticket's latest move into "Ready for agent"."""
        moves = [
            history["id"] for history in self.site.issues[key]["histories"]
            if any(item.get("toString") == "Ready for agent" for item in history["items"])
        ]
        return self.store.get_handoff("jira", key, moves[-1])

    def drafts(self, key="PAY-1"):
        return [text for text in self.site.comment_texts(key) if text.startswith(DRAFT_OPENING)]

    def fail_jira_once(self, method, path_end, skip=0):
        """Make one matching Jira request fail, after letting `skip` of them through."""
        real = self.jira._transport
        state = {"seen": 0}

        def transport(m, url, headers, body):
            if m == method and url.split("?")[0].endswith(path_end):
                state["seen"] += 1
                if state["seen"] == skip + 1:
                    return 500, {}, b"simulated failure"
            return real(m, url, headers, body)

        self.jira._transport = transport


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    yield world
    world.store.close()


# -- classification ---------------------------------------------------------

def readiness(story=PRESENT, criteria=PRESENT, out_of_scope=MISSING, pointers=MISSING, checks=()):
    return Readiness(
        story=FieldCheck(story, "r", "What should change?"),
        acceptance_criteria=FieldCheck(criteria, "r", "What must be true for this to be done?"),
        out_of_scope=FieldCheck(out_of_scope, "r", "What does 'other stuff' cover?"),
        pointers=FieldCheck(pointers, "r", "Which file is 'the usual one'?"),
        criteria=tuple(checks),
    )


@pytest.mark.parametrize("result, expected", [
    (readiness(), Classification.COMPLETE),
    (readiness(out_of_scope=PRESENT, pointers=PRESENT), Classification.COMPLETE),
    (readiness(criteria=UNCLEAR), Classification.PARTIAL),
    (readiness(story=UNCLEAR), Classification.PARTIAL),
    (readiness(story=MISSING), Classification.PARTIAL),  # criteria alone are something to work from
    (readiness(pointers=UNCLEAR), Classification.PARTIAL),
    (readiness(criteria=MISSING), Classification.NONE),  # a clear story is not enough to start from
    (readiness(story=UNCLEAR, criteria=MISSING), Classification.NONE),
    (readiness(story=MISSING, criteria=MISSING), Classification.NONE),
    (readiness(story=MISSING, criteria=MISSING, pointers=PRESENT), Classification.NONE),
])
def test_classify(result, expected):
    assert classify(result) is expected


CRITERIA_HINT = (
    "If you have acceptance criteria, list them in the description under the heading "
    "**Acceptance criteria**. If not, I will draft them."
)


def test_questions_cover_the_gaps_and_nothing_else():
    result = readiness(
        criteria=UNCLEAR, pointers=UNCLEAR, out_of_scope=PRESENT,
        checks=[
            CriterionCheck("Returns 404 for unknown IDs", True, "r"),
            CriterionCheck("Handles errors\nwell", False, "r", ERRORS_QUESTION),
        ],
    )
    assert questions_comment(result) == (
        "I can't start on this yet. Please answer the questions below in the ticket's "
        "description, not in a comment, then move the ticket back to **Ready for agent**.\n"
        "\n**Acceptance criteria**\n\n"
        f'- "Handles errors well": {ERRORS_QUESTION}\n'
        "\n**Pointers**\n\n"
        "- Which file is 'the usual one'?"
    )
    nothing_given = questions_comment(readiness(story=MISSING, criteria=MISSING))
    # Missing criteria are not a question: the author is told where they go, or the agent drafts them.
    assert nothing_given.endswith(f"**Ready for agent**.\n\n{CRITERIA_HINT}\n\n**Story**\n\n- What should change?")


# -- the complete path ------------------------------------------------------

def test_complete_story_gets_a_plan_moves_to_in_progress_and_starts(world):
    world.claude.verdict = verdict([True, True])
    world.claude.plan = PLAN
    assert world.hand_over() == [("PAY-1", Outcome.CREATED)]

    assert world.site.comment_texts("PAY-1") == [
        "Task received",
        f"**Technical plan**\n\n{PLAN}\n\nThis is ready to be worked on.",
    ]
    assert world.status() == "In progress"
    assert world.task().status is TaskStatus.IN_PROGRESS
    assert world.task().plan == PLAN
    assert world.started == ["PAY-1"]
    assert world.claude.kinds == ["readiness", "plan"]
    kind, sent = world.claude.requests[1]
    assert sent.startswith("Repository: acme/payments\nTask type: bug\n\n<story>\nWrong refund currency")

    assert world.poll() == []  # the ticket has left the column
    assert world.claude.kinds == ["readiness", "plan"]


# -- the partial path -------------------------------------------------------

def test_partial_story_gets_questions_and_moves_to_needs_info(world):
    world.claude.verdict = verdict([True, ERRORS_QUESTION])
    world.hand_over()

    received, questions = world.site.comment_texts("PAY-1")
    assert received == "Task received"
    assert questions == (
        "I can't start on this yet. Please answer the questions below in the ticket's "
        "description, not in a comment, then move the ticket back to **Ready for agent**.\n"
        "\n**Acceptance criteria**\n\n"
        f'- "A test covers it.": {ERRORS_QUESTION}'
    )
    assert world.status() == "Needs info"
    assert world.task().status is TaskStatus.NEEDS_INFO
    assert world.task().plan is None
    assert world.started == []
    assert world.claude.kinds == ["readiness"]  # no plan is written for a partial story


def test_moving_the_ticket_back_runs_the_check_again_with_the_replies(world):
    world.claude.verdict = verdict([True, ERRORS_QUESTION])
    world.hand_over()

    world.site.add_comment("PAY-1", "A refund in EUR must show `EUR` on the receipt.", author="Dana")
    world.claude.verdict = verdict([True, True])
    world.claude.plan = PLAN
    assert world.hand_over() == [("PAY-1", Outcome.REENTERED)]

    assert world.claude.kinds == ["readiness", "readiness", "plan"]
    _, second_check = world.claude.requests[1]
    assert "## Clarifications from the ticket's comments" in second_check
    assert f"**The agent asked:**\n\nI can't start on this yet." in second_check
    assert ERRORS_QUESTION in second_check
    assert "**Dana replied:**\n\nA refund in EUR must show `EUR` on the receipt." in second_check
    assert "Task received" not in second_check  # the agent's other comments are not replies

    assert world.status() == "In progress"
    assert world.task().status is TaskStatus.IN_PROGRESS
    assert "Dana replied" in world.task().task.story
    assert world.started == ["PAY-1"]
    texts = world.site.comment_texts("PAY-1")
    assert texts.count("Task received") == 1
    assert texts[-1].startswith("**Technical plan**")


def test_a_story_that_is_still_partial_is_asked_about_again(world):
    world.claude.verdict = verdict([True, ERRORS_QUESTION])
    world.hand_over()
    world.site.add_comment("PAY-1", "Not sure yet.")
    world.claude.verdict = verdict([True, "What exactly must the test check?"])
    world.hand_over()

    assert world.status() == "Needs info"
    asked = [text for text in world.site.comment_texts("PAY-1") if text.startswith("I can't start")]
    assert len(asked) == 2 and "What exactly must the test check?" in asked[1]


def test_an_edited_description_is_checked_without_reading_comments(world):
    world.claude.verdict = verdict([True, ERRORS_QUESTION])
    world.hand_over()
    world.site.edit("PAY-1", description=doc(heading(2, "Story"), para("Now with detail.")))
    world.claude.verdict = verdict([], story=field())
    world.hand_over()
    _, second_check = world.claude.requests[1]
    assert "Now with detail." in second_check
    assert "Clarifications" not in second_check  # nobody replied in the comments


# -- no acceptance criteria: the agent drafts and waits for approval ---------

DRAFT_OPENING = "The ticket's description has no acceptance criteria, so I drafted them"
DRAFT = Draft(**drafted())
APPROVED_STORY = (
    "As a customer, I want a refund in the currency I paid in, so that I get back what I paid.\n\n"
    "## Assumptions\n\n- Refunds are issued for the full amount."
)


def hand_over_without_criteria(world, summary="Refund in the currency of the payment", description=None):
    """PAY-2 has a title and no acceptance criteria; the agent drafts for it."""
    world.site.add_issue("PAY-2", issue_type="Story", summary=summary, description=description)
    world.claude.verdict = verdict([], story=field("unclear", "Which refunds are meant?"))
    world.claude.plan = PLAN
    return world.hand_over("PAY-2")


def test_ticket_without_criteria_gets_a_draft_and_waits_in_plan_review(world):
    assert hand_over_without_criteria(world) == [("PAY-2", Outcome.CREATED)]

    received, draft = world.site.comment_texts("PAY-2")
    assert received == "Task received"
    assert draft == (
        "The ticket's description has no acceptance criteria, so I drafted them, with a story and a plan. "
        "I have not started.\n"
        "\n**Story**\n\n"
        "As a customer, I want a refund in the currency I paid in, so that I get back what I paid.\n"
        "\n**Acceptance criteria**\n\n"
        "- A refund of a EUR payment is issued in EUR.\n"
        "- A refund never changes the payment's currency.\n"
        "\n**Out of scope**\n\n- Partial refunds.\n"
        "\n**Assumptions**\n\n- Refunds are issued for the full amount.\n"
        f"\n**Technical plan**\n\n{PLAN}\n\n"
        "To approve this, move the ticket back to **Ready for agent**. To change "
        "it, first write the story and acceptance criteria you want in the ticket's description, "
        "not in a comment, then move the ticket back."
    )
    assert world.status("PAY-2") == "Plan review"
    stored = world.task("PAY-2")
    assert stored.status is TaskStatus.PLAN_REVIEW
    assert (stored.draft, stored.plan) == (DRAFT, PLAN)
    assert stored.task.acceptance_criteria == []  # the task is the ticket's own until the draft is approved
    assert world.started == []
    assert (world.handoff("PAY-2").classification, world.handoff("PAY-2").reply_kind) == ("none", "draft")

    assert world.claude.kinds == ["readiness", "draft", "plan"]
    _, draft_request = world.claude.requests[1]
    assert draft_request.startswith("Task type: feature\n\n<story>\nRefund in the currency of the payment\n</story>")
    _, plan_request = world.claude.requests[2]  # the plan is written for the task as drafted
    assert f"<story>\n{APPROVED_STORY}\n</story>" in plan_request
    assert "<acceptance_criteria>\n1. A refund of a EUR payment is issued in EUR.\n2. A refund never" in plan_request
    assert "<out_of_scope>\n- Partial refunds.\n</out_of_scope>" in plan_request

    assert world.poll() == []  # the ticket has left the column
    assert world.claude.kinds == ["readiness", "draft", "plan"]


def test_a_clear_story_without_criteria_gets_a_draft_too(world):
    world.site.add_issue("PAY-2", issue_type="Story", description=doc(heading(2, "Story"), para("Refunds use the wrong currency.")))
    world.claude.verdict = verdict([], story=field())  # the story is present
    world.hand_over("PAY-2")
    assert world.status("PAY-2") == "Plan review"
    assert world.claude.kinds == ["readiness", "draft", "plan"]


def test_moving_the_ticket_back_unchanged_approves_the_draft_without_asking_the_model(world):
    hand_over_without_criteria(world)
    assert world.hand_over("PAY-2") == [("PAY-2", Outcome.APPROVED)]

    assert world.claude.kinds == ["readiness", "draft", "plan"]  # nothing new was asked
    assert world.site.comment_texts("PAY-2")[2:] == [APPROVED_COMMENT]
    assert world.status("PAY-2") == "In progress"
    stored = world.task("PAY-2")
    assert stored.status is TaskStatus.IN_PROGRESS
    assert stored.task.story == APPROVED_STORY
    assert stored.task.acceptance_criteria == DRAFT.acceptance_criteria
    assert stored.task.out_of_scope == DRAFT.out_of_scope
    assert (stored.draft, stored.plan) == (None, PLAN)
    assert world.started == ["PAY-2"]
    handoff = world.handoff("PAY-2")
    assert (handoff.outcome, handoff.classification, handoff.reply_kind) == (Handoff.APPROVED, None, "approved")

    assert world.poll() == []
    assert world.started == ["PAY-2"]


def test_a_reply_to_the_draft_gets_a_new_draft_and_does_not_start(world):
    hand_over_without_criteria(world)
    world.site.add_comment("PAY-2", "Partial refunds must work too.", author="Dana")
    world.claude.draft = drafted(
        criteria=["A refund of a EUR payment is issued in EUR.", "A partial refund is issued in the payment's currency."],
        out_of_scope=[],
    )
    assert world.hand_over("PAY-2") == [("PAY-2", Outcome.REENTERED)]

    assert world.claude.kinds == ["readiness", "draft", "plan"] * 2
    for _, request in world.claude.requests[3:5]:  # the check and the new draft both see the thread
        assert "## Clarifications from the ticket's comments" in request
        assert f"**The agent drafted:**\n\n{DRAFT_OPENING}" in request
        assert "**Dana replied:**\n\nPartial refunds must work too." in request
    assert world.status("PAY-2") == "Plan review"
    assert world.started == []
    first, second = world.drafts("PAY-2")
    assert "- A partial refund is issued in the payment's currency." in second
    assert "**Out of scope**" not in second  # an empty section is left out
    assert APPROVED_COMMENT not in world.site.comment_texts("PAY-2")
    assert world.task("PAY-2").draft.acceptance_criteria[1] == "A partial refund is issued in the payment's currency."

    # Moved back with nothing more said, the second draft is the one approved.
    assert world.hand_over("PAY-2") == [("PAY-2", Outcome.APPROVED)]
    assert world.claude.kinds == ["readiness", "draft", "plan"] * 2
    assert world.task("PAY-2").task.acceptance_criteria == [
        "A refund of a EUR payment is issued in EUR.",
        "A partial refund is issued in the payment's currency.",
    ]
    assert world.task("PAY-2").task.out_of_scope == []
    assert world.started == ["PAY-2"]


def test_an_edited_description_is_checked_as_written_and_the_draft_is_dropped(world):
    hand_over_without_criteria(world)
    world.site.edit("PAY-2", description=STORY_DOC)  # the author wrote the story after all
    world.claude.verdict = verdict([True, True])
    assert world.hand_over("PAY-2") == [("PAY-2", Outcome.REENTERED)]

    assert world.claude.kinds == ["readiness", "draft", "plan", "readiness", "plan"]
    assert world.status("PAY-2") == "In progress"
    stored = world.task("PAY-2")
    assert stored.draft is None
    assert stored.task.acceptance_criteria == ["Refund uses the payment currency.", "A test covers it."]
    assert world.site.comment_texts("PAY-2")[-1].startswith("**Technical plan**")
    assert APPROVED_COMMENT not in world.site.comment_texts("PAY-2")
    assert world.started == ["PAY-2"]


def test_a_draft_cannot_be_approved_after_the_agent_has_answered_something_else(world):
    hand_over_without_criteria(world)
    world.site.edit("PAY-2", description=doc(heading(2, "Acceptance criteria"), bullets("Handles errors well")))
    world.claude.verdict = verdict([ERRORS_QUESTION])
    world.hand_over("PAY-2")
    assert world.status("PAY-2") == "Needs info"
    assert world.task("PAY-2").draft is None

    assert world.hand_over("PAY-2") == [("PAY-2", Outcome.REENTERED)]  # unchanged, but there is no draft to approve
    assert world.status("PAY-2") == "Needs info"
    assert world.started == []


def test_a_ticket_that_says_nothing_is_asked_what_is_wanted_and_then_drafted_from_the_reply(world):
    world.site.add_issue("PAY-2", issue_type="Story", description=None, summary="Do the thing")
    world.claude.verdict = verdict([], story=field("missing", "What should change?"))
    assert world.hand_over("PAY-2") == [("PAY-2", Outcome.CREATED)]

    received, asked = world.site.comment_texts("PAY-2")
    assert asked == (
        "I can't start on this yet. Please answer the questions below in the ticket's "
        "description, not in a comment, then move the ticket back to **Ready for agent**.\n"
        f"\n{CRITERIA_HINT}\n"
        "\n**Story**\n\n- What should change?"
    )
    assert world.status("PAY-2") == "Needs info"
    assert world.task("PAY-2").status is TaskStatus.NEEDS_INFO
    assert (world.handoff("PAY-2").classification, world.handoff("PAY-2").reply_kind) == ("none", "questions")
    assert world.claude.kinds == ["readiness"]  # nothing to draft from, so no draft was asked for

    world.site.add_comment("PAY-2", "Refunds must use the currency of the payment.", author="Dana")
    world.claude.verdict = verdict([], story=field())
    world.hand_over("PAY-2")
    assert world.claude.kinds == ["readiness", "readiness", "draft", "plan"]
    _, draft_request = world.claude.requests[2]
    assert "**Dana replied:**\n\nRefunds must use the currency of the payment." in draft_request
    assert world.status("PAY-2") == "Plan review"

    # The replies are part of the task the draft was written from, so it can still be approved.
    assert world.hand_over("PAY-2") == [("PAY-2", Outcome.APPROVED)]
    assert world.started == ["PAY-2"]


def test_a_draft_the_model_cannot_write_is_reported_and_leaves_nothing_to_approve(world):
    world.claude.draft = drafted(criteria=[" "])
    hand_over_without_criteria(world)

    failure = world.site.comment_texts("PAY-2")[-1]
    assert failure.startswith("I could not assess this ticket automatically, so I have not started.")
    assert "the model's draft has no story or no acceptance criteria" in failure
    assert world.status("PAY-2") == "Needs info"
    assert world.task("PAY-2").draft is None
    assert world.claude.kinds == ["readiness", "draft"]

    assert world.hand_over("PAY-2") == [("PAY-2", Outcome.REENTERED)]  # a retry, not an approval


@pytest.mark.parametrize("path_end, skip", [
    ("/comment", 1),      # "Task received" goes through; posting the draft fails
    ("/transitions", 0),  # the draft is posted; moving the ticket fails
])
def test_a_jira_failure_while_drafting_is_finished_later_without_asking_or_posting_twice(world, path_end, skip):
    world.fail_jira_once("POST", path_end, skip=skip)
    assert hand_over_without_criteria(world) == []  # the failure is logged
    assert world.status("PAY-2") == "Ready for agent"
    assert world.claude.kinds == ["readiness", "draft", "plan"]

    assert world.poll() == [("PAY-2", Outcome.DUPLICATE)]
    assert world.claude.kinds == ["readiness", "draft", "plan"]  # the saved draft is reused
    assert world.status("PAY-2") == "Plan review"
    assert world.task("PAY-2").status is TaskStatus.PLAN_REVIEW
    assert len(world.drafts("PAY-2")) == 1
    assert world.started == []


@pytest.mark.parametrize("path_end", ["/comment", "/transitions"])
def test_a_jira_failure_during_approval_is_finished_later_and_starts_once(world, path_end):
    hand_over_without_criteria(world)
    world.fail_jira_once("POST", path_end)
    assert world.hand_over("PAY-2") == []  # the failure is logged
    assert world.status("PAY-2") == "Ready for agent"
    assert world.started == []

    assert world.poll() == [("PAY-2", Outcome.DUPLICATE)]
    assert world.claude.kinds == ["readiness", "draft", "plan"]
    assert world.status("PAY-2") == "In progress"
    assert world.site.comment_texts("PAY-2").count(APPROVED_COMMENT) == 1
    assert world.task("PAY-2").task.acceptance_criteria == DRAFT.acceptance_criteria
    assert world.started == ["PAY-2"]


# -- a model that gives no answer ---------------------------------------------

def test_a_refusal_is_reported_on_the_ticket_once_and_not_retried(world):
    world.claude.refuse = True
    world.hand_over()

    received, failure = world.site.comment_texts("PAY-1")
    assert failure.startswith("I could not assess this ticket automatically, so I have not started.")
    assert "the model declined the request (cyber)" in failure
    assert world.status() == "Needs info"
    assert world.task().status is TaskStatus.NEEDS_INFO
    assert world.started == []
    assert world.claude.kinds == ["readiness"]


# -- failures part-way ------------------------------------------------------

def test_an_api_error_leaves_the_ticket_for_the_next_poll(world):
    world.claude.verdict = verdict([True, True])
    world.claude.fail_next = [500]
    assert world.hand_over() == []  # logged, not raised
    assert world.status() == "Ready for agent"
    assert world.site.comment_texts("PAY-1") == ["Task received"]

    assert world.poll() == [("PAY-1", Outcome.DUPLICATE)]
    assert world.status() == "In progress"
    assert world.site.comment_texts("PAY-1")[0] == "Task received"
    assert len(world.site.comments("PAY-1")) == 2


@pytest.mark.parametrize("path_end, skip", [
    ("/comment", 1),      # "Task received" goes through; posting the plan fails
    ("/transitions", 0),  # the plan is posted; moving the ticket fails
])
def test_a_jira_failure_is_finished_later_without_asking_or_posting_twice(world, path_end, skip):
    world.claude.verdict = verdict([True, True])
    world.fail_jira_once("POST", path_end, skip=skip)
    assert world.hand_over() == []  # the failure is logged
    assert world.status() == "Ready for agent"
    assert world.claude.kinds == ["readiness", "plan"]

    assert world.poll() == [("PAY-1", Outcome.DUPLICATE)]
    assert world.claude.kinds == ["readiness", "plan"]  # the saved decision is reused
    assert world.status() == "In progress"
    assert world.task().status is TaskStatus.IN_PROGRESS
    texts = world.site.comment_texts("PAY-1")
    assert texts.count("Task received") == 1
    assert len([text for text in texts if text.startswith("**Technical plan**")]) == 1
    assert world.started == ["PAY-1"]


def test_a_planning_failure_that_goes_on_is_told_once_and_still_retried(world):
    world.claude.verdict = verdict([True, True])
    world.claude.fail_next = [500] * 5
    world.hand_over()
    world.poll()
    assert world.site.comment_texts("PAY-1") == ["Task received"]
    for _ in range(3):
        world.poll()
    received, told = world.site.comment_texts("PAY-1")
    assert "not been able to plan this ticket yet, after 3 attempts" in told
    assert "Claude answered with an error (500)" in told and "simulated failure" not in told
    assert world.status() == "Ready for agent"

    world.poll()
    assert world.status() == "In progress" and world.started == ["PAY-1"]
    assert len(world.site.comments("PAY-1")) == 3  # the plan

    # Another hand-off starts to count again.
    world.claude.fail_next = [500] * 2
    world.hand_over()
    world.poll()
    assert len(world.site.comments("PAY-1")) == 3


def test_a_change_jira_keeps_refusing_is_told_too(world):
    world.claude.verdict = verdict([True, True])
    real = world.jira._transport
    refuse = lambda m, url, h, b: (403, {}, b"no permission") if url.endswith("/transitions") else real(m, url, h, b)
    world.jira._transport = refuse
    world.hand_over()
    for _ in range(4):
        world.poll()
    told = world.site.comment_texts("PAY-1")
    assert len(told) == 3 and "Jira did not accept a change" in told[-1] and "no permission" in told[-1]


def test_a_failure_that_cannot_be_told_is_told_later(world):
    world.claude.verdict = verdict([True, True])
    world.claude.fail_next = [500] * 4
    world.hand_over()
    world.poll()
    world.fail_jira_once("POST", "/comment")
    world.poll()
    assert len(world.site.comments("PAY-1")) == 1
    world.poll()
    assert "after 4 attempts" in world.site.comment_texts("PAY-1")[-1]


# -- bugs and chores --------------------------------------------------------

@pytest.mark.parametrize("issue_type, done_when", [
    ("Bug", "done when the steps to reproduce no longer show the problem"),
    ("Task", "done when the change in the story is made"),
    ("Sub-task", "done when the change in the story is made"),
])
def test_a_clear_bug_or_chore_starts_without_criteria(world, issue_type, done_when):
    world.site.add_issue("PAY-2", issue_type=issue_type, description=doc(para("What is wanted, in full.")))
    world.claude.verdict = verdict([], story=field())
    world.hand_over("PAY-2")
    assert world.claude.kinds == ["readiness", "plan"]  # no draft
    assert done_when in world.claude.requests[1][1]
    assert world.status("PAY-2") == "In progress"
    assert world.started == ["PAY-2"]
    assert world.handoff("PAY-2").classification == "complete"


@pytest.mark.parametrize("issue_type", ["Bug", "Task"])
@pytest.mark.parametrize("status", ["unclear", "missing"])
def test_a_bug_or_chore_with_a_gap_is_asked_only_about_the_gap(world, issue_type, status):
    world.site.add_issue("PAY-2", issue_type=issue_type, description=doc(para("It is broken.")))
    world.claude.verdict = verdict([], story=field(status, "Which steps show the problem?"))
    world.hand_over("PAY-2")
    assert world.claude.kinds == ["readiness"]
    asked = world.site.comment_texts("PAY-2")[-1]
    assert asked.endswith("**Ready for agent**.\n\n**Story**\n\n- Which steps show the problem?")
    assert world.status("PAY-2") == "Needs info"
    assert world.started == []


def test_criteria_on_a_bug_are_still_checked(world):
    world.claude.verdict = verdict([True, ERRORS_QUESTION])
    world.hand_over()  # PAY-1 is a bug with two criteria
    assert world.status() == "Needs info"


# -- the history of what was spent -------------------------------------------

def steps(world, key="PAY-1"):
    return [(str(step.kind), step.run_id, step.spend.calls, step.spend.usage) for step in world.store.list_steps(key)]


def test_planning_calls_are_recorded_with_their_cost(world):
    world.claude.verdict = verdict([True, True])
    world.hand_over()
    used = Usage(input=10, output=20)
    assert steps(world) == [("readiness", None, 1, used), ("plan", None, 1, used)]
    for step in world.store.list_steps():
        assert step.model == "claude-opus-5-5" and step.ended_at and not step.approximate
        assert step.spend.cost_usd == pytest.approx(0.00044)


def test_a_draft_is_recorded_too_and_approving_it_costs_nothing(world):
    hand_over_without_criteria(world)
    kinds = ["readiness", "draft", "plan"]
    assert [step[0] for step in steps(world, "PAY-2")] == kinds
    world.hand_over("PAY-2")
    assert world.status("PAY-2") == "In progress"
    assert [step[0] for step in steps(world, "PAY-2")] == kinds


@pytest.mark.parametrize("spoil", [
    lambda claude: setattr(claude, "refuse", True),
    lambda claude: setattr(claude, "verdict", {"story": "not what was asked for"}),
])
def test_an_answer_that_cannot_be_used_was_still_paid_for(world, spoil):
    spoil(world.claude)
    world.hand_over()
    assert world.status() == "Needs info"
    assert steps(world) == [("readiness", None, 1, Usage(input=10, output=20))]


def test_a_call_without_an_answer_leaves_nothing_behind(world):
    world.claude.verdict = verdict([True, True])
    world.claude.fail_next = [500]
    world.hand_over()
    assert steps(world) == []
    world.poll()
    assert [step[0] for step in steps(world)] == ["readiness", "plan"]
