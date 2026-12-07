"""The draft step, run through the SDK with the HTTP layer mocked."""

import json

import anthropic
import httpx2
import pytest
from anthropic import DefaultHttpxClient

from helpers import FakeClaude, drafted
from taskbot.draft import SYSTEM_PROMPT, DraftError, write_draft
from taskbot.llm import ModelError
from taskbot.task import Draft, Task, TaskType

TASK = Task(
    source="jira", ticket_key="PAY-2", type=TaskType.FEATURE, repo="acme/payments",
    story="Refund in the currency of the payment", pointers=["src/payments/refund_service.py"],
)


def test_draft_is_requested_for_the_task_and_returned_tidied():
    answer = drafted(
        story="  As a customer, I want a refund in the currency I paid in.\n",
        criteria=[" A refund of a EUR payment is issued in EUR. ", "", "A refund of a EUR payment is issued in EUR.", "No rounding."],
        out_of_scope=[],
        assumptions=["  "],
    )
    claude = FakeClaude(draft=answer)
    assert write_draft(TASK, claude.client, model="claude-sonnet-5-5") == Draft(
        story="As a customer, I want a refund in the currency I paid in.",
        acceptance_criteria=["A refund of a EUR payment is issued in EUR.", "No rounding."],  # trimmed, none twice
        out_of_scope=[],
        assumptions=[],
    )

    [(kind, sent)] = claude.requests
    assert kind == "draft"
    assert sent == (
        "Task type: feature\n\n"
        "<story>\nRefund in the currency of the payment\n</story>\n\n"
        "<acceptance_criteria>\n(none)\n</acceptance_criteria>\n\n"
        "<out_of_scope>\n(none)\n</out_of_scope>\n\n"
        "<pointers>\n- src/payments/refund_service.py\n</pointers>"
    )
    [request] = claude.http
    body = json.loads(request.content)
    assert body["model"] == "claude-sonnet-5-5"
    assert body["system"] == SYSTEM_PROMPT
    assert body["output_config"]["effort"] == "medium"
    schema = body["output_config"]["format"]["schema"]
    assert set(schema["properties"]) == {"story", "acceptance_criteria", "out_of_scope", "assumptions"}
    assert body["fallbacks"] == "default"
    assert request.headers["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert "thinking" not in body

    assert '"Returns 404 for unknown IDs" is right' in SYSTEM_PROMPT
    assert '"Handles errors well" is not' in SYSTEM_PROMPT


def test_an_approved_draft_replaces_the_story_criteria_and_scope_but_not_the_pointers():
    draft = Draft(**drafted())
    task = draft.apply(TASK)
    assert task.story == (
        "As a customer, I want a refund in the currency I paid in, so that I get back what I paid.\n\n"
        "## Assumptions\n\n- Refunds are issued for the full amount."
    )
    assert task.acceptance_criteria == draft.acceptance_criteria
    assert task.out_of_scope == ["Partial refunds."]
    assert (task.pointers, task.repo, task.type) == (TASK.pointers, TASK.repo, TASK.type)
    assert TASK.acceptance_criteria == []  # the task it was applied to is unchanged

    no_assumptions = Draft(**drafted(assumptions=[])).apply(TASK)
    assert "Assumptions" not in no_assumptions.story


@pytest.mark.parametrize("answer", [
    drafted(story=" "),
    drafted(criteria=[]),
    drafted(criteria=["", "  "]),
])
def test_a_draft_without_a_story_or_criteria_is_an_error(answer):
    with pytest.raises(DraftError, match="no story or no acceptance criteria"):
        write_draft(TASK, FakeClaude(draft=answer).client)


def test_refused_and_cut_off_drafts_are_errors():
    refusing = FakeClaude()
    refusing.refuse = True
    with pytest.raises(DraftError, match=r"declined the request \(cyber\)"):
        write_draft(TASK, refusing.client)

    def cut_off(request):
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": '{"story": "As a customer, I wa'}],
            "stop_reason": "max_tokens", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 20},
        })

    transport = httpx2.MockTransport(cut_off)
    client = anthropic.Anthropic(api_key="test", http_client=DefaultHttpxClient(transport=transport), max_retries=0)
    with pytest.raises(DraftError, match="cut off"):
        write_draft(TASK, client)

    assert issubclass(DraftError, ModelError)  # so triage reports it on the ticket
