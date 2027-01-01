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
    assert session_spend([file]) == Spend(2, Usage(output=300), pytest.approx(0.006))
    assert session_spend([]) == Spend()
