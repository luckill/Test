import json

import anthropic
import httpx2
import pytest
from anthropic import DefaultHttpxClient

from helpers import FakeClaude
from taskbot.llm import ModelError
from taskbot.plan import SYSTEM_PROMPT, write_plan
from taskbot.task import Task, TaskType

TASK = Task(
    source="jira", ticket_key="PAY-1", type=TaskType.BUG, repo="acme/api",
    story="Lookups for unknown IDs return 500.", acceptance_criteria=["Returns 404 for unknown IDs"],
    out_of_scope=["Changing the ID format"], pointers=["api/lookup.py"],
)


def test_plan_is_requested_for_the_task_and_returned_as_written():
    claude = FakeClaude(plan="\n**Approach**\n\nReturn 404.\n")
    assert write_plan(TASK, claude.client, model="claude-sonnet-5-5") == "**Approach**\n\nReturn 404."

    [(kind, sent)] = claude.requests
    assert kind == "plan"
    assert sent == (
        "Repository: acme/api\nTask type: bug\n\n"
        "<story>\nLookups for unknown IDs return 500.\n</story>\n\n"
        "<acceptance_criteria>\n1. Returns 404 for unknown IDs\n</acceptance_criteria>\n\n"
        "<out_of_scope>\n- Changing the ID format\n</out_of_scope>\n\n"
        "<pointers>\n- api/lookup.py\n</pointers>"
    )
    [request] = claude.http
    body = json.loads(request.content)
    assert body["model"] == "claude-sonnet-5-5"
    assert body["system"] == SYSTEM_PROMPT
    assert body["output_config"] == {"effort": "medium"}
    assert body["fallbacks"] == "default"
    assert request.headers["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert "thinking" not in body


def test_no_plan_is_an_error():
    with pytest.raises(ModelError, match="empty plan"):
        write_plan(TASK, FakeClaude(plan="  ").client)
    refusing = FakeClaude()
    refusing.refuse = True
    with pytest.raises(ModelError, match=r"declined the request \(cyber\)"):
        write_plan(TASK, refusing.client)


def test_an_endpoint_that_leaves_out_the_usage_still_gets_a_plan():
    message = {"type": "message", "role": "assistant", "stop_reason": "end_turn",
               "content": [{"type": "text", "text": "Do it."}]}
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=message))
    client = anthropic.Anthropic(api_key="test", http_client=DefaultHttpxClient(transport=transport))
    used = []
    assert write_plan(TASK, client, "my-own-model", lambda *args: used.append(args)) == "Do it."
    assert used == [("my-own-model", {})]
