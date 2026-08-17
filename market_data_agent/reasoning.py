"""The reasoning step: Claude decides what to do next, and says why.

Every decision in a run comes from here. The agent has no rule-based fallback —
if Claude is unreachable the run stops rather than quietly degrading into
if-statements, because a "decision log" produced by hardcoded rules would
misrepresent what the agent actually did.

Three things this module is careful about:

**Measurement and judgement stay separate.** Claude never sees raw payloads, only
the figures `validation.py` measured. So every rationale can be checked against
numbers the model did not produce.

**The prompt is built for caching.** The rubric and source catalog are static and
go in a cached system block; only the run state varies per call. On Opus 5 the
minimum cacheable prefix is 512 tokens, which this comfortably clears, so
iteration 2 onward reads the prefix at 0.1x instead of paying full input rate.

**Tone is plain.** No "CRITICAL — YOU MUST". Opus 5 follows instructions closely,
and emphasis written for older models makes it over-trigger — here that would mean
burning API calls it was told were expensive.
"""

from __future__ import annotations

import json
import time
from typing import Any, Literal

import anthropic
from pydantic import BaseModel, Field, ValidationError

from . import config
from .ledger import CostLedger
from .models import Action, Decision, LlmUsage
from .validation import Evidence


class ReasoningUnavailable(Exception):
    """Claude could not be reached or could not produce a usable decision."""


# ---------------------------------------------------------------------------
# Structured decision
# ---------------------------------------------------------------------------
class DecisionModel(BaseModel):
    """The shape every decision must take.

    Constrained via structured outputs rather than parsed out of prose, so a
    malformed decision is impossible instead of merely unlikely.
    """

    action: Literal["query_source", "retry_source", "accept", "stop"] = Field(
        description=(
            "query_source: call a source not yet queried. "
            "retry_source: re-attempt a source that failed transiently. "
            "accept: enough evidence to report an answer. "
            "stop: give up without an answer."
        )
    )
    target: str | None = Field(
        description=(
            "Source name for query_source/retry_source. Null for accept/stop."
        )
    )
    rationale: str = Field(
        description=(
            "Why this action, in 1-3 sentences, citing the specific figures "
            "that drove it (divergence in bps, ages, coverage, budget left)."
        )
    )
    confidence: float = Field(
        description="Confidence in this decision, 0.0 to 1.0."
    )
    trusted_source: str | None = Field(
        description=(
            "On accept: which source's price is being reported, or 'consensus' "
            "for the median. Null otherwise."
        )
    )
    trusted_price: float | None = Field(
        description="On accept: the price being reported. Null otherwise."
    )
    caveats: list[str] = Field(
        description=(
            "Reservations a reader should know about the accepted figure "
            "(staleness, single-source, unresolved conflict). Empty if none."
        )
    )


#: JSON Schema sent to the API, written out rather than derived.
#:
#: Two reasons it is explicit. The SDK's `output_format=<PydanticModel>` shortcut
#: is deprecated in favour of `output_config.format`, and the helper that
#: converts a model into a schema is a private SDK module — depending on either
#: would age badly. `test_decision_schema_matches_the_model` keeps this in step
#: with `DecisionModel`, which still does the validating.
#:
#: Constrained to what structured outputs support: no numeric bounds, no string
#: length limits, `additionalProperties: false`, and every property required
#: (nullable via anyOf rather than optional).
DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "action",
        "target",
        "rationale",
        "confidence",
        "trusted_source",
        "trusted_price",
        "caveats",
    ],
    "properties": {
        "action": {
            "type": "string",
            "enum": ["query_source", "retry_source", "accept", "stop"],
            "description": (
                "query_source: call a source not yet queried. "
                "retry_source: re-attempt a source that failed transiently. "
                "accept: enough evidence to report an answer. "
                "stop: give up without an answer."
            ),
        },
        "target": {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "description": (
                "Source name for query_source/retry_source. Null for accept/stop."
            ),
        },
        "rationale": {
            "type": "string",
            "description": (
                "Why this action, in 1-3 sentences, citing the specific figures "
                "that drove it (divergence in bps, ages, coverage, budget left)."
            ),
        },
        "confidence": {
            "type": "number",
            "description": "Confidence in this decision, between 0.0 and 1.0.",
        },
        "trusted_source": {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "description": (
                "On accept: which source's price is being reported, or "
                "'consensus' for the median. Null otherwise."
            ),
        },
        "trusted_price": {
            "anyOf": [{"type": "number"}, {"type": "null"}],
            "description": "On accept: the price being reported. Null otherwise.",
        },
        "caveats": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Reservations a reader should know about the accepted figure "
                "(staleness, single-source, unresolved conflict). Empty if none."
            ),
        },
    },
}


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------
def _source_catalog() -> str:
    """Render the source table. Deterministic — it must be byte-identical across
    calls or the prompt cache never hits."""
    lines = []
    for name in config.DEFAULT_SOURCE_ORDER:
        spec = config.SOURCE_SPECS[name]
        lines.append(
            f"- {name} (trust prior {spec.trust_prior:.2f}, "
            f"timeout {spec.timeout_s:g}s, quota: {spec.quota})\n"
            f"  {spec.rationale}"
        )
    return "\n".join(lines)


def build_system_prompt() -> str:
    return f"""\
You are the decision-making component of an agent that sources and validates
equity market data under a hard budget. On each turn you receive the measured
state of the run and choose one action.

# Your actions

- `query_source` — call a source that has not been queried yet.
- `retry_source` — re-attempt a source that failed for a transient reason
  (timeout, network, 5xx). Only sources listed as retryable are eligible.
- `accept` — stop gathering and report an answer. Name the source and price you
  are reporting, plus any caveats.
- `stop` — end without an answer, because no usable data can be obtained within
  the remaining budget.

# What the numbers mean

Divergence is measured in basis points (1 bp = 0.01%) between pairs of sources on
the same field, denominated on the midpoint so it is order-independent. Bands:

- `agree` — at or under {config.AGREE_BPS:g} bps. Normal quote skew; not a conflict.
- `minor` — {config.AGREE_BPS:g} to {config.MATERIAL_BPS:g} bps. Usable, but say so in caveats.
- `material` — above {config.MATERIAL_BPS:g} bps. Something is wrong; resolve it or report the
  conflict explicitly.

A quote older than {config.STALENESS_HOURS:g} hours is marked stale. The threshold is above 24h
deliberately, because over a weekend or holiday every honest source returns the
last close.

Coverage is the fraction of tracked fields a source populated. Low coverage is a
completeness signal, not an error — some providers simply return fewer fields.

# The sources

{_source_catalog()}

# How to decide

Trust priors are a starting point, not a verdict; the evidence in front of you
can override them. Some specifics worth holding onto:

Alpha Vantage disagreeing with Yahoo and Finnhub mid-session is usually
staleness rather than error — its free tier reports the last settled trading day.
Check whether its price matches the others' `previous_close` before treating it
as a bad source. When two sources agree closely and a third sits apart, the
agreeing pair is the better answer, and the outlier belongs in caveats with the
reason.

One usable source is enough to accept only when the budget cannot afford
corroboration; otherwise a second source is worth one call, because a single
uncorroborated quote is exactly what this agent exists to avoid. Two agreeing
sources are normally sufficient — spending a third call to confirm what is
already agreed is waste. A third call is worth it to break a genuine tie, when
two sources conflict materially and you cannot tell which is right.

Do not retry a source that failed permanently — an exhausted quota, a rejected
key, or an unknown symbol will fail again and the call is gone.

# Budget

You are told what remains on each ceiling: data-source calls, LLM tokens, spend
in GBP, and wall-clock seconds. Every decision you make also consumes tokens, so
deliberating has a cost of its own. When the evidence already supports an answer,
accept it rather than gathering more. If a ceiling is nearly exhausted, prefer
accepting what you have — with caveats — over risking a stop with no answer at
all. Note the enforcement is external: a gate refuses actions that would breach a
ceiling, so a call you request may not happen.

# Your rationale

The rationale is the audit trail for this run, and it is read by someone deciding
whether to trust the output. Cite the figures that actually drove the choice
rather than restating the situation. Two or three sentences is right; if the
decision was obvious, one is enough. Do not pad it with a summary of the state
you were given.
"""


def build_user_message(
    evidence: Evidence,
    budget: dict,
    history: list[Decision],
    iteration: int,
    rejections: tuple[str, ...] = (),
) -> str:
    """The volatile half of the prompt. Sits after the cached prefix."""
    payload: dict[str, Any] = {
        "iteration": iteration,
        "evidence": evidence.to_digest(),
        "budget_remaining": budget,
        "decisions_so_far": [
            {
                "iteration": d.iteration,
                "action": d.action.value,
                "target": d.target,
                "rationale": d.rationale,
            }
            for d in history
        ],
    }
    # Surfaced so a refused action is corrected rather than repeated.
    if rejections:
        payload["refused_actions"] = list(rejections)

    return (
        "Current state of the run:\n\n"
        f"```json\n{json.dumps(payload, indent=2, sort_keys=True)}\n```\n\n"
        "Choose the next action."
    )


# ---------------------------------------------------------------------------
# Reasoner
# ---------------------------------------------------------------------------
class Reasoner:
    """Wraps the Claude call, the token accounting, and refusal handling."""

    def __init__(self, ledger: CostLedger, verbose: bool = False) -> None:
        try:
            self.client = anthropic.Anthropic()
        except Exception as exc:
            raise ReasoningUnavailable(
                f"could not construct the Anthropic client: {exc}"
            ) from exc

        self.ledger = ledger
        self.verbose = verbose
        self.system_prompt = build_system_prompt()
        # Turned off permanently for the run if the account/SDK rejects the beta.
        self.fallbacks_enabled = config.ENABLE_REFUSAL_FALLBACK
        self.notes: list[str] = []

    # ------------------------------------------------------------------ decide
    def decide(
        self,
        evidence: Evidence,
        history: list[Decision],
        iteration: int,
        rejections: tuple[str, ...] = (),
    ) -> Decision:
        """Make one decision. Records its own token cost in the ledger."""
        user_message = build_user_message(
            evidence, self.ledger.snapshot(), history, iteration, rejections
        )

        started = time.perf_counter()
        response = self._call(user_message)
        latency_s = round(time.perf_counter() - started, 3)

        usage = _usage_from(response)
        cost = self.ledger.record_llm(usage)

        # Check the stop reason before touching content: on a refusal the content
        # is empty or partial, and indexing it would raise instead of reporting
        # the refusal.
        if getattr(response, "stop_reason", None) == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            raise ReasoningUnavailable(
                f"Claude declined the request (category={category!r}). "
                "The run cannot continue without a decision."
            )

        parsed = _validate_decision(response)

        return Decision(
            iteration=iteration,
            action=Action(parsed.action),
            target=parsed.target,
            rationale=parsed.rationale.strip(),
            confidence=parsed.confidence,
            trusted_source=parsed.trusted_source,
            trusted_price=parsed.trusted_price,
            caveats=list(parsed.caveats or []),
            usage=usage,
            cost_gbp=cost,
            model=getattr(response, "model", config.MODEL),
            latency_s=latency_s,
            evidence_digest=evidence.to_digest(),
            budget_after=self.ledger.snapshot(),
            stop_reason=getattr(response, "stop_reason", None),
            fallback_model_used=_fallback_model(response),
        )

    # -------------------------------------------------------------------- call
    def _request_timeout_s(self) -> float:
        """Cap this call at the remaining wall-clock budget.

        Bounds how far one in-flight request can overshoot the wall-clock ceiling.
        Floored so a nearly-exhausted budget does not set a sub-second timeout
        that fails every call.
        """
        remaining = self.ledger.budget.max_wall_clock_s - self.ledger.elapsed_s
        return min(
            config.LLM_REQUEST_TIMEOUT_S,
            max(config.LLM_REQUEST_TIMEOUT_FLOOR_S, remaining),
        )

    def _call(self, user_message: str) -> Any:
        kwargs: dict[str, Any] = dict(
            model=config.MODEL,
            max_tokens=config.LLM_MAX_TOKENS,
            timeout=self._request_timeout_s(),
            # Cache the rubric + source catalog; only the state below varies.
            system=[
                {
                    "type": "text",
                    "text": self.system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": user_message}],
            output_config={
                # Constrains the response to DECISION_SCHEMA, so a malformed
                # decision is impossible rather than merely unlikely.
                "format": {"type": "json_schema", "schema": DECISION_SCHEMA},
                # Small, frequent decisions: low effort keeps latency and tokens
                # down without hurting choice quality on evidence this compact.
                "effort": config.LLM_EFFORT,
            },
        )

        if self.fallbacks_enabled:
            kwargs["betas"] = ["server-side-fallback-2026-07-01"]
            kwargs["fallbacks"] = "default"

        try:
            return self.client.beta.messages.create(**kwargs)
        except anthropic.BadRequestError as exc:
            message = str(exc).lower()
            # The account may not have the fallback beta enabled. Drop it once,
            # for the rest of the run, rather than failing outright — the
            # fallback is a nicety, the decision is not.
            if self.fallbacks_enabled and (
                "fallback" in message or "beta" in message
            ):
                self.fallbacks_enabled = False
                note = (
                    "server-side refusal fallback rejected by the API "
                    f"({exc.__class__.__name__}); disabled for this run"
                )
                self.notes.append(note)
                if self.verbose:
                    print(f"  note: {note}")
                kwargs.pop("betas", None)
                kwargs.pop("fallbacks", None)
                return self.client.beta.messages.create(**kwargs)
            raise ReasoningUnavailable(f"Claude rejected the request: {exc}") from exc
        except anthropic.AuthenticationError as exc:
            raise ReasoningUnavailable(
                "ANTHROPIC_API_KEY was rejected. The agent's decisions run on "
                "Claude, so it cannot proceed."
            ) from exc
        except anthropic.APIError as exc:
            raise ReasoningUnavailable(f"Claude API error: {exc}") from exc


def _validate_decision(response: Any) -> DecisionModel:
    """Pull the JSON decision out of the response and validate it.

    `output_config.format` guarantees the first text block is JSON matching
    DECISION_SCHEMA, but this still validates rather than trusting it — a schema
    the API honours is not the same as a payload this code can rely on.
    """
    text = next(
        (
            block.text
            for block in getattr(response, "content", []) or []
            if getattr(block, "type", None) == "text"
        ),
        None,
    )
    if not text:
        raise ReasoningUnavailable(
            "response contained no text block to decode "
            f"(stop_reason={getattr(response, 'stop_reason', None)!r})"
        )

    try:
        return DecisionModel.model_validate_json(text)
    except ValidationError as exc:
        raise ReasoningUnavailable(
            f"decision did not match the expected schema: {exc}"
        ) from exc
    except Exception as exc:
        raise ReasoningUnavailable(
            f"could not decode the decision as JSON: {exc}"
        ) from exc


def _usage_from(response: Any) -> LlmUsage:
    """Read all four billing tiers, defaulting absent fields to 0."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return LlmUsage()
    return LlmUsage(
        input_tokens=getattr(usage, "input_tokens", 0) or 0,
        output_tokens=getattr(usage, "output_tokens", 0) or 0,
        cache_creation_input_tokens=getattr(usage, "cache_creation_input_tokens", 0)
        or 0,
        cache_read_input_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
    )


def _fallback_model(response: Any) -> str | None:
    """Name the model that served the turn if a refusal fallback fired.

    Detected via `usage.iterations`, which also covers sticky routing — a turn
    routed to the fallback model carries no `fallback` content block.
    """
    usage = getattr(response, "usage", None)
    iterations = getattr(usage, "iterations", None) or []
    for entry in iterations:
        if getattr(entry, "type", None) == "fallback_message":
            return getattr(response, "model", None)
    return None
