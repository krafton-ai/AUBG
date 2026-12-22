"""Adapters report the provider's own token counts; a price table prices them."""

import json
from types import SimpleNamespace as NS

import httpx
import pytest

from aubg.adapters.anthropic import AnthropicAdapter
from aubg.adapters.base import DecisionInput
from aubg.adapters.gemini import GeminiAdapter
from aubg.adapters.openai import OpenAIAdapter
from aubg.adapters.openai_compat import OpenAICompatAdapter
from aubg.adapters.scripted import ScriptedAdapter
from aubg.harness import HarnessConfig, run_session
from aubg.usage import ModelPrice, PriceTable, merge_usage
from aubg.wire.models import Usage

#: USD per million tokens, for the synthetic model ids these tests use.
PRICES = PriceTable(
    "test-prices",
    {
        "example-openai": ModelPrice(
            input=2, cached_input=0.1, output=10, max_input_tokens=272000
        ),
        "example-anthropic": ModelPrice(
            input=2, cached_input=0.1, cache_write=2.5, output=10
        ),
        "example-gemini": ModelPrice(input=0.3, cached_input=0.03, output=2.5),
    },
)


def test_the_sample_harness_sends_counts_and_no_price_by_default():
    assert HarnessConfig(label="test").prices is None


def test_pricing_preserves_subscription_billing():
    prices = PRICES
    usage = Usage(
        model="example-openai",
        provider="openai",
        billing="subscription",
        calls=1,
        input_tokens=1000,
        cached_input_tokens=800,
        output_tokens=100,
        reasoning_tokens=60,
    )
    priced = prices.price(usage)
    assert priced.usd_estimate == pytest.approx(0.00148)
    assert priced.billing == "subscription"
    assert priced.price_source


@pytest.mark.parametrize("counts", [dict(input_tokens=100), dict(output_tokens=10), {}])
def test_incomplete_provider_counts_do_not_become_a_price(counts):
    prices = PriceTable("test", {"m": ModelPrice(input=2, output=10)})
    assert prices.price(Usage(model="m", **counts)).usd_estimate is None


def test_merging_unpriced_call_does_not_turn_it_into_zero_dollars():
    a = Usage(calls=1, input_tokens=100, output_tokens=10, usd_estimate=0.1)
    b = Usage(calls=1, input_tokens=200, output_tokens=20)
    total = merge_usage(a, b)
    assert total.calls == 2
    assert total.input_tokens == 300
    assert total.usd_estimate is None


def test_openai_usage_prices_cached_and_reasoning_tokens_once():
    adapter = OpenAIAdapter("example-openai", client=object())
    usage = adapter._usage(
        NS(
            usage=NS(
                input_tokens=1000,
                output_tokens=100,
                input_tokens_details=NS(cached_tokens=800),
                output_tokens_details=NS(reasoning_tokens=60),
            )
        ),
        1,
        0,
    )
    assert usage.input_tokens == 1000 and usage.reasoning_tokens == 60
    assert PRICES.price(usage).usd_estimate == pytest.approx(0.00148)


def test_anthropic_usage_includes_cache_read_and_write():
    adapter = AnthropicAdapter("example-anthropic", client=object())
    usage = adapter._usage(
        NS(
            usage=NS(
                input_tokens=200,
                output_tokens=100,
                cache_read_input_tokens=800,
                cache_creation_input_tokens=100,
            )
        ),
        1,
        0,
    )
    assert usage.input_tokens == 1100
    assert PRICES.price(usage).usd_estimate == pytest.approx(0.00173)


def test_gemini_usage_includes_thinking_in_output_once(rules):
    response = NS(
        candidates=[
            NS(content=NS(parts=[NS(thought=False, text='{"chunk": [{"repeat": 5}]}')]))
        ],
        usage_metadata=NS(
            prompt_token_count=1000,
            cached_content_token_count=800,
            candidates_token_count=40,
            thoughts_token_count=60,
        ),
    )
    adapter = object.__new__(GeminiAdapter)
    adapter.model = "example-gemini"
    adapter._budget = None
    adapter._send_audio = False
    adapter._types = NS(ThinkingConfig=NS, GenerateContentConfig=NS, HttpOptions=NS)
    adapter._client = NS(models=NS(generate_content=lambda **kwargs: response))
    usage = adapter.decide(
        DecisionInput(system="test", text="test", images=[], rules=rules)
    ).usage
    assert usage.input_tokens == 1000 and usage.output_tokens == 100
    assert usage.reasoning_tokens == 60
    assert PRICES.price(usage).usd_estimate == pytest.approx(0.000334)


def test_compatible_provider_usage_is_priced_without_guessing_tokens(rules):
    def reply(request):
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"chunk": [{"repeat": 5}]}'}}],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 100,
                    "prompt_tokens_details": {"cached_tokens": 800},
                    "completion_tokens_details": {"reasoning_tokens": 60},
                },
            },
        )

    adapter = OpenAICompatAdapter(
        "example-openai",
        base_url="https://provider.example/v1",
        self_hosted=False,
        provider="openai",
        http=httpx.Client(transport=httpx.MockTransport(reply)),
    )
    usage = adapter.decide(
        DecisionInput(system="test", text="test", images=[], rules=rules)
    ).usage
    assert usage.input_tokens == 1000 and usage.reasoning_tokens == 60
    assert PRICES.price(usage).usd_estimate == pytest.approx(0.00148)


def test_tool_turns_are_priced_before_merging(client, server, tmp_path):
    class ProviderFixture(ScriptedAdapter):
        def converse(self, inp):
            turn = super().converse(inp)
            turn.usage = Usage(
                model="example-openai",
                provider="openai",
                calls=1,
                input_tokens=150000,
                output_tokens=100,
            )
            return turn

    adapter = ProviderFixture(
        lambda inp, i: {"chunk": [{"dx": 1500 if i == 0 else 0, "repeat": 5}]}
    )
    run_session(
        client,
        adapter,
        HarnessConfig(label="cost test", max_acts=1, runs_root=tmp_path, prices=PRICES),
    )
    sent = [json.loads(body) for body in server.act_bodies]
    assert sent
    assert sent[0]["usage"]["calls"] == 2
    assert sent[0]["usage"]["usd_estimate"] == pytest.approx(0.602)


def test_unknown_models_and_excess_context_are_not_guessed():
    prices = PRICES
    for model, tokens in (("unlisted-model", 100), ("example-openai", 300000)):
        assert (
            prices.price(
                Usage(model=model, input_tokens=tokens, output_tokens=100)
            ).usd_estimate
            is None
        )


def test_a_scripted_act_keeps_zero_calls_when_merged():
    zero = Usage(provider="scripted", calls=0, usd_estimate=0.0)
    assert merge_usage(zero, zero).calls == 0
    assert merge_usage(Usage(input_tokens=1, output_tokens=1), zero).calls == 1


def test_a_turn_without_usage_makes_the_act_counts_unknown(client, server, tmp_path):
    class HalfReported(ScriptedAdapter):
        def converse(self, inp):
            turn = super().converse(inp)
            self.turns = getattr(self, "turns", 0) + 1
            turn.usage = (
                None
                if self.turns == 1
                else Usage(
                    model="example-openai", calls=1, input_tokens=10, output_tokens=1
                )
            )
            return turn

    adapter = HalfReported(
        lambda inp, i: {"chunk": [{"dx": 1500 if i == 0 else 0, "repeat": 5}]}
    )
    run_session(
        client, adapter, HarnessConfig(label="half", max_acts=1, runs_root=tmp_path)
    )
    usage = json.loads(server.act_bodies[0])["usage"]
    assert usage["calls"] == 2
    assert "input_tokens" not in usage and "usd_estimate" not in usage


def test_a_refused_act_keeps_its_usage_and_the_retry_sends_only_its_own(
    client, server, tmp_path
):
    """Every call is on exactly one sent act: the board sums acts."""
    made = []

    class Counted(ScriptedAdapter):
        def converse(self, inp):
            turn = super().converse(inp)
            made.append(1)
            turn.usage = Usage(
                model="example-openai", calls=1, input_tokens=10, output_tokens=1
            )
            return turn

    real_act, refused = server._act, []

    def refuse_first(sid, content):
        if not refused:
            refused.append(content)
            server.act_bodies.append(content)
            return httpx.Response(
                422, json={"error": {"code": "bad_chunk", "detail": "no"}}
            )
        return real_act(sid, content)

    server._act = refuse_first
    adapter = Counted(lambda inp, i: {"chunk": [{"repeat": 5}]})
    run_session(
        client, adapter, HarnessConfig(label="retry", max_acts=1, runs_root=tmp_path)
    )
    sent = [json.loads(b)["usage"] for b in server.act_bodies]
    assert len(sent) == 2
    assert sum(u["calls"] for u in sent) == len(made)
    assert sum(u["input_tokens"] for u in sent) == 10 * len(made)
