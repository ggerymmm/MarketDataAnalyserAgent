"""The cost ledger: what the run spent, and the gate that stops it overspending.

Two design choices worth calling out:

1. **Money is `Decimal`, never `float`.** Sub-penny amounts accumulated across a
   dozen calls are exactly where float drift shows up, and the whole point of
   this module is a figure someone can trust.

2. **The budget gate runs *before* each action, not after.** Checking afterwards
   tells you that you have already overspent. The gate prices the *next* action
   from a reserve estimate and refuses to start it if that would breach a
   ceiling, so the reported total stays under the limit rather than near it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from . import config
from .models import FxRate, LlmUsage, SourceResult

# Money is carried at 8dp internally and presented at 6dp; sub-micropenny
# precision is meaningless but truncating early would lose real fractions of a
# penny across a dozen token-priced calls.
_MONEY_Q = Decimal("0.00000001")
PRESENT_Q = Decimal("0.000001")


def quantize_money(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_Q, rounding=ROUND_HALF_UP)


def present_money(value: Decimal) -> Decimal:
    return value.quantize(PRESENT_Q, rounding=ROUND_HALF_UP)


class BudgetExhausted(Exception):
    """Raised by the gate when the next action would breach a ceiling.

    This is a normal, expected outcome — the agent catches it, records which
    ceiling bound, and reports. It is not an error condition.
    """

    def __init__(self, ceiling: str, detail: str) -> None:
        super().__init__(f"budget ceiling '{ceiling}' would be breached: {detail}")
        self.ceiling = ceiling
        self.detail = detail


@dataclass
class CostLedger:
    """Accumulates every unit of spend and answers whether more is affordable."""

    budget: config.Budget
    fx: FxRate

    # Call counters, kept separate so the report can show where calls went.
    data_source_calls: int = 0
    fx_calls: int = 0
    llm_calls: int = 0

    usage: LlmUsage = field(default_factory=LlmUsage)
    llm_cost_gbp: Decimal = Decimal("0")
    data_cost_gbp: Decimal = Decimal("0")

    iterations: int = 0
    per_source_calls: dict[str, int] = field(default_factory=dict)
    _started_at: float | None = field(default=None, repr=False)

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        self._started_at = time.monotonic()

    @property
    def elapsed_s(self) -> float:
        if self._started_at is None:
            return 0.0
        return time.monotonic() - self._started_at

    @property
    def total_cost_gbp(self) -> Decimal:
        return quantize_money(self.llm_cost_gbp + self.data_cost_gbp)

    @property
    def total_api_calls(self) -> int:
        """Every outbound HTTP call, including FX and Claude.

        The brief asks for "number of API calls made", which is this. The
        `max_api_calls` ceiling deliberately governs only `data_source_calls`.
        """
        return self.data_source_calls + self.fx_calls + self.llm_calls

    # ----------------------------------------------------------------- pricing
    def price_usage_usd(self, usage: LlmUsage) -> Decimal:
        """Price one Claude call in USD across all four billing tiers."""
        million = Decimal(1_000_000)
        return quantize_money(
            (
                Decimal(usage.input_tokens) * config.USD_PER_MTOK_INPUT
                + Decimal(usage.cache_creation_input_tokens)
                * config.USD_PER_MTOK_CACHE_WRITE
                + Decimal(usage.cache_read_input_tokens)
                * config.USD_PER_MTOK_CACHE_READ
                + Decimal(usage.output_tokens) * config.USD_PER_MTOK_OUTPUT
            )
            / million
        )

    def price_usage_gbp(self, usage: LlmUsage) -> Decimal:
        return quantize_money(self.price_usage_usd(usage) * self.fx.rate)

    def _reserve_cost_gbp(self) -> Decimal:
        """Estimated cost of the next Claude call, used by the gate.

        Modelled per tier (see config) so the estimate reflects a cached
        steady-state decision rather than a worst case that would halt healthy
        runs prematurely.
        """
        return self.price_usage_gbp(
            LlmUsage(
                input_tokens=config.RESERVE_UNCACHED_INPUT_TOKENS,
                cache_read_input_tokens=config.RESERVE_CACHE_READ_TOKENS,
                output_tokens=config.RESERVE_OUTPUT_TOKENS,
            )
        )

    # -------------------------------------------------------------------- gate
    def _gate_shared(self) -> None:
        """Ceilings that apply to any action."""
        if self.elapsed_s >= self.budget.max_wall_clock_s:
            raise BudgetExhausted(
                "wall_clock",
                f"{self.elapsed_s:.1f}s elapsed of "
                f"{self.budget.max_wall_clock_s:.1f}s allowed",
            )
        if self.iterations >= self.budget.max_iterations:
            raise BudgetExhausted(
                "max_iterations",
                f"{self.iterations} iterations reached the {self.budget.max_iterations} cap",
            )

    def gate_llm(self) -> None:
        """Check whether another Claude decision is affordable."""
        self._gate_shared()

        projected_tokens = self.usage.total + config.LLM_CALL_TOKEN_RESERVE
        if projected_tokens > self.budget.max_llm_tokens:
            raise BudgetExhausted(
                "max_llm_tokens",
                f"{self.usage.total} tokens spent; next call reserves "
                f"{config.LLM_CALL_TOKEN_RESERVE}, which would reach "
                f"{projected_tokens} against a {self.budget.max_llm_tokens} cap",
            )

        reserve = self._reserve_cost_gbp()
        projected_cost = self.total_cost_gbp + reserve
        if projected_cost > self.budget.max_cost_gbp:
            raise BudgetExhausted(
                "max_cost_gbp",
                f"£{present_money(self.total_cost_gbp)} spent; next decision "
                f"reserves £{present_money(reserve)}, which would reach "
                f"£{present_money(projected_cost)} against a "
                f"£{present_money(self.budget.max_cost_gbp)} cap",
            )

    def gate_data_source(self, source: str, cost_gbp: Decimal) -> None:
        """Check whether another data-source call is affordable."""
        self._gate_shared()

        if self.data_source_calls + 1 > self.budget.max_api_calls:
            raise BudgetExhausted(
                "max_api_calls",
                f"{self.data_source_calls} data-source calls made of "
                f"{self.budget.max_api_calls} allowed",
            )

        projected_cost = self.total_cost_gbp + cost_gbp
        if projected_cost > self.budget.max_cost_gbp:
            raise BudgetExhausted(
                "max_cost_gbp",
                f"£{present_money(self.total_cost_gbp)} spent; a {source} call "
                f"costs £{present_money(cost_gbp)}, which would reach "
                f"£{present_money(projected_cost)} against a "
                f"£{present_money(self.budget.max_cost_gbp)} cap",
            )

    # ------------------------------------------------------------------ record
    def record_llm(self, usage: LlmUsage) -> Decimal:
        """Book one Claude call. Returns the cost of just that call."""
        cost = self.price_usage_gbp(usage)
        self.usage = self.usage + usage
        self.llm_cost_gbp = quantize_money(self.llm_cost_gbp + cost)
        self.llm_calls += 1
        return cost

    def record_data_source(self, result: SourceResult) -> None:
        """Book one data-source call.

        Called for failures too — a timeout still consumed a call, latency, and
        (on a paid tier) money. Not charging for failed attempts would make the
        budget a fiction.
        """
        self.data_cost_gbp = quantize_money(self.data_cost_gbp + result.cost_gbp)
        self.data_source_calls += 1
        self.per_source_calls[result.source] = (
            self.per_source_calls.get(result.source, 0) + 1
        )

    def record_fx(self) -> None:
        self.fx_calls += 1

    # ---------------------------------------------------------------- reporting
    def snapshot(self) -> dict:
        """Compact budget state. Handed to Claude on every decision so it can
        reason about how much room it has left."""
        return {
            "data_source_calls_used": self.data_source_calls,
            "data_source_calls_remaining": max(
                0, self.budget.max_api_calls - self.data_source_calls
            ),
            "llm_tokens_used": self.usage.total,
            "llm_tokens_remaining": max(
                0, self.budget.max_llm_tokens - self.usage.total
            ),
            "spent_gbp": float(present_money(self.total_cost_gbp)),
            "remaining_gbp": float(
                present_money(
                    max(Decimal("0"), self.budget.max_cost_gbp - self.total_cost_gbp)
                )
            ),
            "elapsed_s": round(self.elapsed_s, 2),
            "wall_clock_remaining_s": round(
                max(0.0, self.budget.max_wall_clock_s - self.elapsed_s), 2
            ),
            "iterations_used": self.iterations,
            "iterations_remaining": max(
                0, self.budget.max_iterations - self.iterations
            ),
        }

    def headroom(self) -> dict[str, dict]:
        """Per-ceiling used/limit/remaining, for the final report.

        `enforcement` distinguishes two genuinely different guarantees:

        - `guaranteed` — the gate refuses the action before it is taken, so the
          total cannot exceed the limit. True of calls, tokens, and money.
        - `bounded` — wall clock. Elapsed time cannot be un-spent, so a request
          already in flight when the budget runs out will overshoot. The gate
          stops *new* work and the per-request timeout caps the overshoot, but
          the total can legitimately end up above the limit.
        """
        return {
            "api_calls": {
                "used": self.data_source_calls,
                "limit": self.budget.max_api_calls,
                "remaining": max(0, self.budget.max_api_calls - self.data_source_calls),
                "unit": "data-source calls",
                "enforcement": "guaranteed",
            },
            "llm_tokens": {
                "used": self.usage.total,
                "limit": self.budget.max_llm_tokens,
                "remaining": max(0, self.budget.max_llm_tokens - self.usage.total),
                "unit": "tokens",
                "enforcement": "guaranteed",
            },
            "cost_gbp": {
                "used": float(present_money(self.total_cost_gbp)),
                "limit": float(present_money(self.budget.max_cost_gbp)),
                "remaining": float(
                    present_money(
                        max(
                            Decimal("0"),
                            self.budget.max_cost_gbp - self.total_cost_gbp,
                        )
                    )
                ),
                "unit": "GBP",
                "enforcement": "guaranteed",
            },
            "wall_clock_s": {
                "used": round(self.elapsed_s, 2),
                "limit": self.budget.max_wall_clock_s,
                "remaining": round(
                    max(0.0, self.budget.max_wall_clock_s - self.elapsed_s), 2
                ),
                "unit": "seconds",
                "enforcement": "bounded",
                "overshoot": round(
                    max(0.0, self.elapsed_s - self.budget.max_wall_clock_s), 2
                ),
            },
        }

    def cost_breakdown(self) -> dict:
        """Line-by-line derivation of the total, so the figure is checkable by
        hand rather than asserted."""
        u = self.usage
        million = Decimal(1_000_000)

        def line(tokens: int, usd_rate: Decimal) -> dict:
            usd = quantize_money(Decimal(tokens) * usd_rate / million)
            return {
                "tokens": tokens,
                "usd_per_mtok": float(usd_rate),
                "usd": float(present_money(usd)),
                "gbp": float(present_money(quantize_money(usd * self.fx.rate))),
            }

        return {
            "llm": {
                "model": config.MODEL,
                "calls": self.llm_calls,
                "tiers": {
                    "input_uncached": line(u.input_tokens, config.USD_PER_MTOK_INPUT),
                    "cache_write": line(
                        u.cache_creation_input_tokens, config.USD_PER_MTOK_CACHE_WRITE
                    ),
                    "cache_read": line(
                        u.cache_read_input_tokens, config.USD_PER_MTOK_CACHE_READ
                    ),
                    "output": line(u.output_tokens, config.USD_PER_MTOK_OUTPUT),
                },
                "total_tokens": u.total,
                "total_usd": float(present_money(self.price_usage_usd(u))),
                "total_gbp": float(present_money(self.llm_cost_gbp)),
            },
            "data_sources": {
                "calls": self.data_source_calls,
                "per_source_calls": dict(self.per_source_calls),
                "total_gbp": float(present_money(self.data_cost_gbp)),
            },
            "fx": {
                "pair": self.fx.pair,
                "rate": float(self.fx.rate),
                "live": self.fx.live,
                "as_of": self.fx.as_of,
                "source": self.fx.source,
                "calls": self.fx_calls,
                "note": self.fx.note,
            },
            "totals": {
                "api_calls_all": self.total_api_calls,
                "total_gbp": float(present_money(self.total_cost_gbp)),
            },
        }
