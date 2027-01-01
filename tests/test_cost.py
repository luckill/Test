import json
from types import SimpleNamespace

import pytest

from taskbot.cost import Spend, Usage, call_cost, call_spend, session_spend

MILLION = 1_000_000


@pytest.mark.parametrize("usage, dollars", [
    (Usage(input=MILLION), 4),
    (Usage(output=MILLION), 20),
    (Usage(cache_read=MILLION), 0.20),
    (Usage(cache_write_5m=MILLION), 5),
    (Usage(cache_write_1h=MILLION), 8),
])
def test_each_kind_of_token_has_its_own_price(usage, dollars):
    assert call_cost("claude-opus-5-5", usage) == pytest.approx(dollars)


@pytest.mark.parametrize("model", ["claude-haiku-4-5", "claude-haiku-4-5-20251001", "claude-haiku-4-5[1m]"])
def test_a_date_or_a_context_mark_does_not_change_the_model(model):
    assert call_cost(model, Usage(output=MILLION)) == pytest.approx(5)


def test_a_long_prompt_costs_more_where_the_model_says_so():
    assert call_cost("claude-haiku-5-5", Usage(input=100_000)) == pytest.approx(0.01)
    assert call_cost("claude-haiku-5-5", Usage(input=1, cache_read=100_000)) == pytest.approx(0.0050005)
    assert call_cost("claude-opus-5-5", Usage(input=200_000)) == pytest.approx(0.80)


def test_an_unknown_model_has_tokens_but_no_cost():
    spend = call_spend("my-own-model", {"input_tokens": 7, "output_tokens": 3})
    assert spend == Spend(1, Usage(input=7, output=3), None)
    assert call_spend("claude-opus-5-5", {}).cost_usd is None  # the endpoint did not say
    known = call_spend("claude-opus-5-5", {"input_tokens": 1, "output_tokens": 1})
    assert (spend + known).cost_usd is None and (spend + known).calls == 2


def test_usage_is_read_from_a_response_of_the_api():
    usage = SimpleNamespace(
        input_tokens=10, output_tokens=20, cache_read_input_tokens=None, cache_creation_input_tokens=50,
        cache_creation=SimpleNamespace(ephemeral_5m_input_tokens=20, ephemeral_1h_input_tokens=30),
    )
    assert call_spend("claude-opus-5-5", usage).usage == Usage(10, 20, 0, 20, 30)
    usage.cache_creation = None
    assert call_spend("claude-opus-5-5", usage).usage == Usage(10, 20, 0, 50, 0)


def test_a_session_that_was_cut_off_is_added_up_from_its_file(tmp_path):
    def row(id, output, model="claude-opus-5-5"):
        return json.dumps({"type": "assistant", "message": {"id": id, "model": model, "usage": {
            "input_tokens": 0, "output_tokens": output}}})

    file = tmp_path / "session.jsonl"
    file.write_text("\n".join([
        '{"type": "user", "message": {"content": "hi"}}',
        row("a", 100), row("a", 100),  # two parts of one message
        row("b", 200), row("c", 999, model="<synthetic>"),
        '[1]', row("d", 400)[:40],  # cut off while it was written
    ]))
    assert session_spend(file) == Spend(2, Usage(output=300), pytest.approx(0.006))


def message(id, output):
    usage = {"input_tokens": 0, "output_tokens": output}
    return {"type": "assistant", "message": {"id": id, "model": "claude-opus-5-5", "usage": usage}}


def total(output, cost):
    used = {"inputTokens": 1, "outputTokens": output, "cacheReadInputTokens": 2, "cacheCreationInputTokens": 7,
            "cacheCreationEphemeral1hInputTokens": 4}
    return {"type": "cost-state", "totalCostUSD": cost, "modelUsage": {"claude-opus-5-5": used}}


def test_claude_codes_own_total_wins_and_later_messages_are_added(tmp_path):
    file = tmp_path / "session.jsonl"
    rows = [message("a", 100), total(130, 0.5)]
    file.write_text("\n".join(map(json.dumps, rows)))
    assert session_spend(file) == Spend(1, Usage(1, 130, 2, 3, 4), 0.5)
    # Continued and closed again: the new total has everything in it.
    rows += [message("b", 50), total(190, 0.7)]
    file.write_text("\n".join(map(json.dumps, rows)))
    assert session_spend(file) == Spend(2, Usage(1, 190, 2, 3, 4), 0.7)
    # Continued and cut off.
    rows += [message("c", 1000)]
    file.write_text("\n".join(map(json.dumps, rows)))
    assert session_spend(file) == Spend(3, Usage(1, 1190, 2, 3, 4), pytest.approx(0.72))


def test_what_was_added_since():
    later, earlier = Spend(3, Usage(10, 20), 0.5), Spend(1, Usage(4, 5), 0.2)
    assert later - earlier == Spend(2, Usage(6, 15), pytest.approx(0.3))
    assert (earlier - later) == Spend()
    assert (later - Spend(cost_usd=None)).cost_usd is None
