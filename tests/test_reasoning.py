"""Reasoning-layer tests: prompt construction, schema, and response handling.

No network — the Claude client is stubbed. What is under test here is everything
around the call: that the prompt is cacheable, that the schema and the validating
model agree, and that refusals and malformed responses are handled rather than
crashing.
"""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from market_data_agent import config
from market_data_agent.ledger import CostLedger
from market_data_agent.models import Action, FxRate, LlmUsage
from market_data_agent.reasoning import (
    DECISION_SCHEMA,
    DecisionModel,
    Reasoner,
    ReasoningUnavailable,
    build_system_prompt,
    build_user_message,
)
from market_data_agent.validation import assess


def make_ledger() -> CostLedger:
    ledger = CostLedger(
        budget=config.Budget(),
        fx=FxRate(
            pair="USD/GBP",
            rate=Decimal("0.75"),
            live=True,
            as_of="2026-08-17",
            source="test",
        ),
    )
    ledger.start()
    return ledger


def make_reasoner(monkeypatch, responses) -> Reasoner:
    """A Reasoner whose Claude client returns canned responses."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    reasoner = Reasoner.__new__(Reasoner)
    reasoner.ledger = make_ledger()
    reasoner.verbose = False
    reasoner.system_prompt = build_system_prompt()
    reasoner.fallbacks_enabled = True
    reasoner.notes = []
    reasoner.captured: list[dict] = []

    queue = list(responses)

    class FakeMessages:
        def create(self, **kwargs):
            reasoner.captured.append(kwargs)
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    reasoner.client = SimpleNamespace(
        beta=SimpleNamespace(messages=FakeMessages())
    )
    return reasoner


def response(
    payload: dict | None = None,
    *,
    text: str | None = None,
    stop_reason: str = "end_turn",
    usage: LlmUsage | None = None,
    stop_details=None,
    iterations=None,
):
    usage = usage or LlmUsage(input_tokens=500, output_tokens=120)
    # Passing neither payload nor text models a response with no content blocks
    # at all, which is what a refusal or a truncated turn looks like.
    if text is not None:
        body = text
    elif payload is not None:
        body = json.dumps(payload)
    else:
        body = None
    content = [SimpleNamespace(type="text", text=body)] if body is not None else []
    return SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        stop_details=stop_details,
        model="claude-opus-5",
        usage=SimpleNamespace(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_creation_input_tokens=usage.cache_creation_input_tokens,
            cache_read_input_tokens=usage.cache_read_input_tokens,
            iterations=iterations,
        ),
    )


def bad_request(message: str):
    """A real `BadRequestError`. The SDK reads `response.request`, so a bare
    namespace will not do."""
    import anthropic
    import httpx

    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.BadRequestError(
        message=message,
        response=httpx.Response(400, request=request, json={"error": {}}),
        body=None,
    )


VALID_DECISION = {
    "action": "query_source",
    "target": "yahoo",
    "rationale": "No evidence yet; start with the highest-prior source.",
    "confidence": 0.95,
    "trusted_source": None,
    "trusted_price": None,
    "caveats": [],
}


def evidence():
    return assess([], ticker="AAPL", all_sources=("yahoo", "finnhub", "alpha_vantage"))


# --------------------------------------------------------------------- schema
def test_decision_schema_matches_the_model():
    """The schema is hand-written and the model does the validating, so they must
    not drift apart."""
    model_fields = set(DecisionModel.model_fields)
    schema_fields = set(DECISION_SCHEMA["properties"])

    assert model_fields == schema_fields
    # Structured outputs require every property to be listed as required.
    assert set(DECISION_SCHEMA["required"]) == schema_fields


def test_schema_stays_inside_the_supported_subset():
    """Structured outputs reject numeric/string constraints; using one would 400
    at runtime rather than at import."""
    assert DECISION_SCHEMA["additionalProperties"] is False

    unsupported = {"minimum", "maximum", "multipleOf", "minLength", "maxLength",
                   "minItems", "maxItems", "pattern"}
    for name, spec in DECISION_SCHEMA["properties"].items():
        assert not (unsupported & set(spec)), f"{name} uses an unsupported keyword"


def test_schema_actions_match_the_action_enum():
    assert set(DECISION_SCHEMA["properties"]["action"]["enum"]) == {
        a.value for a in Action
    }


# --------------------------------------------------------------------- prompt
def test_system_prompt_is_long_enough_to_cache():
    """Opus 5 will not cache a prefix under 512 tokens, and the cost model leans
    on cache reads at 0.1x."""
    prompt = build_system_prompt()
    approx_tokens = len(prompt) / 3.6
    assert approx_tokens > 512


def test_system_prompt_is_deterministic():
    """Any variation between calls breaks the prompt cache entirely."""
    assert build_system_prompt() == build_system_prompt()


def test_system_prompt_states_the_thresholds_it_expects_claude_to_apply():
    prompt = build_system_prompt()
    assert f"{config.AGREE_BPS:g} bps" in prompt
    assert f"{config.MATERIAL_BPS:g} bps" in prompt
    assert f"{config.STALENESS_HOURS:g} hours" in prompt


def test_system_prompt_documents_every_source_and_its_prior():
    prompt = build_system_prompt()
    for name in config.DEFAULT_SOURCE_ORDER:
        assert name in prompt
        assert f"{config.SOURCE_SPECS[name].trust_prior:.2f}" in prompt


def test_system_prompt_avoids_shouted_emphasis():
    """Opus 5 follows instructions closely; emphasis written for older models
    makes it over-trigger, which here means burning API calls."""
    prompt = build_system_prompt()
    for shouty in ("CRITICAL", "YOU MUST", "NEVER ", "ALWAYS "):
        assert shouty not in prompt


def test_user_message_carries_state_budget_and_history():
    message = build_user_message(
        evidence(), {"remaining_gbp": 0.1}, [], 1, rejections=()
    )
    payload = json.loads(message.split("```json")[1].split("```")[0])

    assert payload["iteration"] == 1
    assert "evidence" in payload
    assert payload["budget_remaining"]["remaining_gbp"] == 0.1
    assert "refused_actions" not in payload


def test_user_message_surfaces_refused_actions():
    message = build_user_message(
        evidence(), {}, [], 2, rejections=("your request to query 'x' was refused",)
    )
    assert "refused_actions" in message
    assert "was refused" in message


# ----------------------------------------------------------------- call shape
def test_call_uses_output_config_not_the_deprecated_output_format(monkeypatch):
    reasoner = make_reasoner(monkeypatch, [response(VALID_DECISION)])
    reasoner.decide(evidence(), [], 1)

    kwargs = reasoner.captured[0]
    assert "output_format" not in kwargs  # deprecated in the SDK
    assert kwargs["output_config"]["format"]["type"] == "json_schema"
    assert kwargs["output_config"]["effort"] == config.LLM_EFFORT


def test_call_marks_the_system_prompt_cacheable(monkeypatch):
    reasoner = make_reasoner(monkeypatch, [response(VALID_DECISION)])
    reasoner.decide(evidence(), [], 1)

    system = reasoner.captured[0]["system"]
    assert system[0]["cache_control"] == {"type": "ephemeral"}
    # Volatile run state must sit *after* the cached prefix, not inside it.
    assert "iteration" not in system[0]["text"]


def test_call_omits_parameters_that_opus_5_rejects(monkeypatch):
    """temperature/top_p/top_k and budget_tokens all 400 on Opus 5."""
    reasoner = make_reasoner(monkeypatch, [response(VALID_DECISION)])
    reasoner.decide(evidence(), [], 1)

    kwargs = reasoner.captured[0]
    for banned in ("temperature", "top_p", "top_k"):
        assert banned not in kwargs
    assert "budget_tokens" not in json.dumps(kwargs.get("thinking", {}))


def test_call_opts_into_refusal_fallback(monkeypatch):
    reasoner = make_reasoner(monkeypatch, [response(VALID_DECISION)])
    reasoner.decide(evidence(), [], 1)

    kwargs = reasoner.captured[0]
    assert kwargs["fallbacks"] == "default"
    assert kwargs["betas"] == ["server-side-fallback-2026-07-01"]


# ------------------------------------------------------------------- decoding
def test_valid_decision_is_returned_and_costed(monkeypatch):
    reasoner = make_reasoner(monkeypatch, [response(VALID_DECISION)])
    decision = reasoner.decide(evidence(), [], 1)

    assert decision.action is Action.QUERY_SOURCE
    assert decision.target == "yahoo"
    assert decision.confidence == 0.95
    assert decision.usage.total == 620
    # (500*$5 + 120*$25)/1e6 = $0.0055; x 0.75 = £0.004125
    assert decision.cost_gbp == Decimal("0.00412500")
    assert reasoner.ledger.llm_calls == 1


def test_accept_decision_carries_the_price_and_caveats(monkeypatch):
    payload = dict(
        VALID_DECISION,
        action="accept",
        target=None,
        trusted_source="yahoo",
        trusted_price=303.13,
        caveats=["single source"],
    )
    reasoner = make_reasoner(monkeypatch, [response(payload)])
    decision = reasoner.decide(evidence(), [], 1)

    assert decision.action is Action.ACCEPT
    assert decision.trusted_price == 303.13
    assert decision.caveats == ["single source"]


def test_refusal_is_detected_before_content_is_read(monkeypatch):
    """A refusal leaves content empty or partial; indexing it would raise the
    wrong error and lose the reason."""
    reasoner = make_reasoner(
        monkeypatch,
        [
            response(
                text=None,
                stop_reason="refusal",
                stop_details=SimpleNamespace(category="cyber", explanation="no"),
            )
        ],
    )
    with pytest.raises(ReasoningUnavailable, match="declined"):
        reasoner.decide(evidence(), [], 1)


def test_refused_call_is_still_charged(monkeypatch):
    """Tokens were spent whether or not a decision came back."""
    reasoner = make_reasoner(
        monkeypatch, [response(text=None, stop_reason="refusal")]
    )
    with pytest.raises(ReasoningUnavailable):
        reasoner.decide(evidence(), [], 1)
    assert reasoner.ledger.llm_cost_gbp > 0


def test_malformed_json_is_reported_clearly(monkeypatch):
    reasoner = make_reasoner(monkeypatch, [response(text="not json at all")])
    with pytest.raises(ReasoningUnavailable, match="could not decode|schema"):
        reasoner.decide(evidence(), [], 1)


def test_schema_violation_is_reported_clearly(monkeypatch):
    bad = dict(VALID_DECISION, action="teleport")
    reasoner = make_reasoner(monkeypatch, [response(bad)])
    with pytest.raises(ReasoningUnavailable, match="schema"):
        reasoner.decide(evidence(), [], 1)


def test_empty_response_is_reported_clearly(monkeypatch):
    reasoner = make_reasoner(monkeypatch, [response(text=None)])
    with pytest.raises(ReasoningUnavailable, match="no text block"):
        reasoner.decide(evidence(), [], 1)


def test_fallback_model_is_recorded_when_one_served_the_turn(monkeypatch):
    reasoner = make_reasoner(
        monkeypatch,
        [
            response(
                VALID_DECISION,
                iterations=[SimpleNamespace(type="fallback_message")],
            )
        ],
    )
    decision = reasoner.decide(evidence(), [], 1)
    assert decision.fallback_model_used == "claude-opus-5"


def test_no_fallback_recorded_on_a_normal_turn(monkeypatch):
    reasoner = make_reasoner(monkeypatch, [response(VALID_DECISION)])
    assert reasoner.decide(evidence(), [], 1).fallback_model_used is None


# -------------------------------------------------------- fallback beta retry
def test_rejected_fallback_beta_is_dropped_once_and_the_call_retried(monkeypatch):
    """An account without the fallback beta must not lose the whole run over a
    nicety — drop it, note it, carry on."""
    error = bad_request("unsupported beta: server-side-fallback")
    reasoner = make_reasoner(monkeypatch, [error, response(VALID_DECISION)])

    decision = reasoner.decide(evidence(), [], 1)

    assert decision.action is Action.QUERY_SOURCE
    assert reasoner.fallbacks_enabled is False
    assert any("fallback" in n for n in reasoner.notes)
    # Retried without the beta parameters.
    assert "fallbacks" not in reasoner.captured[1]
    assert "betas" not in reasoner.captured[1]


def test_an_unrelated_bad_request_is_not_retried(monkeypatch):
    error = bad_request("max_tokens must be positive")
    reasoner = make_reasoner(monkeypatch, [error])

    with pytest.raises(ReasoningUnavailable, match="rejected the request"):
        reasoner.decide(evidence(), [], 1)
    assert len(reasoner.captured) == 1
