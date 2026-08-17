"""Tests for the cost ledger and the pre-action budget gate.

The reported cost is the deliverable, so the arithmetic is pinned to exact
Decimal values rather than approximate comparisons.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from market_data_agent import config
from market_data_agent.ledger import BudgetExhausted, CostLedger, present_money
from market_data_agent.models import FailureKind, FxRate, LlmUsage, SourceResult


def make_fx(rate: str = "0.80") -> FxRate:
    return FxRate(
        pair="USD/GBP",
        rate=Decimal(rate),
        live=True,
        as_of="2026-08-17",
        source="test",
    )


def make_ledger(**budget_kwargs) -> CostLedger:
    budget = config.Budget(**budget_kwargs)
    ledger = CostLedger(budget=budget, fx=make_fx())
    ledger.start()
    return ledger


def ok_result(source: str = "yahoo", cost: str = "0") -> SourceResult:
    return SourceResult(
        source=source,
        ok=True,
        latency_s=0.1,
        cost_gbp=Decimal(cost),
        failure=FailureKind.NONE,
    )


# --------------------------------------------------------------------- pricing
def test_prices_all_four_token_tiers_separately():
    """Each tier has its own rate; cache reads are 0.1x input, writes 1.25x."""
    ledger = make_ledger()
    usage = LlmUsage(
        input_tokens=1000,
        output_tokens=1000,
        cache_creation_input_tokens=1000,
        cache_read_input_tokens=1000,
    )

    # (1000*$5 + 1000*$6.25 + 1000*$0.50 + 1000*$25) / 1e6
    assert ledger.price_usage_usd(usage) == Decimal("0.03675")
    # ...converted at 0.80
    assert ledger.price_usage_gbp(usage) == Decimal("0.0294")


def test_cache_read_is_a_tenth_of_uncached_input():
    ledger = make_ledger()
    uncached = ledger.price_usage_usd(LlmUsage(input_tokens=10_000))
    cached = ledger.price_usage_usd(LlmUsage(cache_read_input_tokens=10_000))
    assert cached == uncached / 10


def test_total_input_counts_cache_tiers_as_additional_input():
    """`input_tokens` is the uncached remainder, not the whole input."""
    usage = LlmUsage(
        input_tokens=100,
        cache_creation_input_tokens=200,
        cache_read_input_tokens=300,
        output_tokens=50,
    )
    assert usage.total_input == 600
    assert usage.total == 650


def test_usage_addition_accumulates_every_tier():
    a = LlmUsage(1, 2, 3, 4)
    b = LlmUsage(10, 20, 30, 40)
    assert a + b == LlmUsage(11, 22, 33, 44)


def test_money_uses_decimal_not_float():
    """Repeated sub-penny amounts must not drift."""
    ledger = make_ledger()
    for _ in range(10):
        ledger.record_llm(LlmUsage(input_tokens=1, output_tokens=1))
    # 10 * ((1*5 + 1*25)/1e6) * 0.8 = 10 * 0.000024 = 0.00024 exactly
    assert ledger.llm_cost_gbp == Decimal("0.00024000")


# ------------------------------------------------------------------ recording
def test_records_llm_call_and_returns_that_calls_cost():
    ledger = make_ledger()
    cost = ledger.record_llm(LlmUsage(input_tokens=1000, output_tokens=100))
    # (1000*5 + 100*25)/1e6 * 0.8 = 0.0075 * 0.8 = 0.006
    assert cost == Decimal("0.00600000")
    assert ledger.llm_calls == 1
    assert ledger.usage.total == 1100


def test_charges_for_failed_source_calls_too():
    """A timeout still consumed a call and (on a paid tier) money. Not charging
    for it would make the budget a fiction."""
    ledger = make_ledger()
    failed = SourceResult(
        source="alpha_vantage",
        ok=False,
        latency_s=6.0,
        cost_gbp=Decimal("0.0015"),
        failure=FailureKind.TIMEOUT,
    )
    ledger.record_data_source(failed)

    assert ledger.data_source_calls == 1
    assert ledger.data_cost_gbp == Decimal("0.00150000")


def test_call_counters_stay_separate():
    """max_api_calls governs data-source calls only; the reported total covers
    every outbound call."""
    ledger = make_ledger()
    ledger.record_data_source(ok_result())
    ledger.record_data_source(ok_result("finnhub"))
    ledger.record_fx()
    ledger.record_llm(LlmUsage(input_tokens=10))

    assert ledger.data_source_calls == 2
    assert ledger.fx_calls == 1
    assert ledger.llm_calls == 1
    assert ledger.total_api_calls == 4


def test_tracks_calls_per_source():
    ledger = make_ledger()
    ledger.record_data_source(ok_result("yahoo"))
    ledger.record_data_source(ok_result("yahoo"))
    ledger.record_data_source(ok_result("finnhub"))
    assert ledger.per_source_calls == {"yahoo": 2, "finnhub": 1}


# ----------------------------------------------------------------------- gates
def test_gate_blocks_on_api_call_ceiling():
    ledger = make_ledger(max_api_calls=1)
    ledger.gate_data_source("yahoo", Decimal("0"))  # first is fine
    ledger.record_data_source(ok_result())

    with pytest.raises(BudgetExhausted) as exc:
        ledger.gate_data_source("finnhub", Decimal("0"))
    assert exc.value.ceiling == "max_api_calls"


def test_gate_blocks_on_token_ceiling_using_a_forward_reserve():
    """The gate must refuse a call it cannot afford, not discover it after."""
    ledger = make_ledger(max_llm_tokens=1000)
    with pytest.raises(BudgetExhausted) as exc:
        ledger.gate_llm()
    assert exc.value.ceiling == "max_llm_tokens"
    # Nothing was spent — the run stops short of the ceiling, not past it.
    assert ledger.usage.total == 0


def test_gate_blocks_on_cost_ceiling():
    ledger = make_ledger(max_cost_gbp=Decimal("0.001"))
    with pytest.raises(BudgetExhausted) as exc:
        ledger.gate_llm()
    assert exc.value.ceiling == "max_cost_gbp"


def test_gate_blocks_a_data_call_that_would_breach_the_cost_ceiling():
    ledger = make_ledger(max_cost_gbp=Decimal("0.001"))
    with pytest.raises(BudgetExhausted) as exc:
        ledger.gate_data_source("alpha_vantage", Decimal("0.0015"))
    assert exc.value.ceiling == "max_cost_gbp"


def test_gate_blocks_on_wall_clock_ceiling():
    ledger = make_ledger(max_wall_clock_s=0.0)
    with pytest.raises(BudgetExhausted) as exc:
        ledger.gate_llm()
    assert exc.value.ceiling == "wall_clock"


def test_gate_blocks_on_iteration_ceiling():
    ledger = make_ledger(max_iterations=2)
    ledger.iterations = 2
    with pytest.raises(BudgetExhausted) as exc:
        ledger.gate_llm()
    assert exc.value.ceiling == "max_iterations"


def test_free_tier_calls_never_trip_the_cost_ceiling():
    """All three real sources are free, so only the LLM can spend money."""
    ledger = make_ledger(max_cost_gbp=Decimal("0.00000001"), max_api_calls=50)
    for _ in range(20):
        ledger.gate_data_source("yahoo", Decimal("0"))
        ledger.record_data_source(ok_result())
    assert ledger.data_cost_gbp == Decimal("0")


def test_budget_exhausted_message_names_the_numbers():
    """The report quotes this text, so it has to be legible on its own."""
    ledger = make_ledger(max_api_calls=0)
    with pytest.raises(BudgetExhausted) as exc:
        ledger.gate_data_source("yahoo", Decimal("0"))
    assert "0 data-source calls made of 0 allowed" in exc.value.detail


# ------------------------------------------------------------------- reporting
def test_snapshot_reports_remaining_on_every_ceiling():
    ledger = make_ledger(max_api_calls=8, max_llm_tokens=20_000)
    ledger.record_data_source(ok_result())
    ledger.record_llm(LlmUsage(input_tokens=500, output_tokens=100))

    snap = ledger.snapshot()
    assert snap["data_source_calls_used"] == 1
    assert snap["data_source_calls_remaining"] == 7
    assert snap["llm_tokens_used"] == 600
    assert snap["llm_tokens_remaining"] == 19_400
    assert snap["remaining_gbp"] > 0


def test_remaining_never_goes_negative():
    """Overshoot is possible in principle (a single call can exceed a tight
    ceiling), so `remaining` clamps at zero rather than reporting a negative."""
    ledger = make_ledger(max_llm_tokens=100, max_cost_gbp=Decimal("0.01"))
    # 5000*$5 + 5000*$25 = $0.15 -> £0.12, well past both ceilings.
    ledger.record_llm(LlmUsage(input_tokens=5000, output_tokens=5000))

    snap = ledger.snapshot()
    assert snap["llm_tokens_used"] == 10_000
    assert snap["llm_tokens_remaining"] == 0
    assert ledger.total_cost_gbp == Decimal("0.12000000")
    assert snap["remaining_gbp"] == 0.0


def test_cost_breakdown_tiers_sum_to_the_reported_total():
    """The whole point of the breakdown is that it reconciles by hand."""
    ledger = make_ledger()
    ledger.record_llm(
        LlmUsage(
            input_tokens=1500,
            output_tokens=400,
            cache_creation_input_tokens=800,
            cache_read_input_tokens=2400,
        )
    )
    ledger.record_data_source(ok_result(cost="0.0002"))

    breakdown = ledger.cost_breakdown()
    tier_sum = sum(t["gbp"] for t in breakdown["llm"]["tiers"].values())

    assert tier_sum == pytest.approx(breakdown["llm"]["total_gbp"], abs=1e-6)
    assert breakdown["totals"]["total_gbp"] == pytest.approx(
        breakdown["llm"]["total_gbp"] + breakdown["data_sources"]["total_gbp"],
        abs=1e-6,
    )
    assert breakdown["llm"]["total_tokens"] == 5100


def test_cost_breakdown_records_the_fx_rate_used():
    """A GBP figure without its rate is not auditable."""
    ledger = make_ledger(max_api_calls=1)
    ledger.record_fx()
    fx = ledger.cost_breakdown()["fx"]
    assert fx["rate"] == 0.80
    assert fx["live"] is True
    assert fx["calls"] == 1


def test_headroom_covers_all_four_ceilings():
    ledger = make_ledger()
    headroom = ledger.headroom()
    assert set(headroom) == {"api_calls", "llm_tokens", "cost_gbp", "wall_clock_s"}
    for entry in headroom.values():
        assert {"used", "limit", "remaining", "unit", "enforcement"} <= set(entry)


def test_spend_ceilings_are_guaranteed_but_wall_clock_is_only_bounded():
    """Calls, tokens and money are refused before they are spent, so they cannot
    be exceeded. Elapsed time cannot be un-spent, so wall clock is different and
    the report must not claim otherwise."""
    headroom = make_ledger().headroom()

    assert headroom["api_calls"]["enforcement"] == "guaranteed"
    assert headroom["llm_tokens"]["enforcement"] == "guaranteed"
    assert headroom["cost_gbp"]["enforcement"] == "guaranteed"
    assert headroom["wall_clock_s"]["enforcement"] == "bounded"
    assert "overshoot" in headroom["wall_clock_s"]


def test_wall_clock_overshoot_is_reported():
    import time

    ledger = make_ledger(max_wall_clock_s=0.01)
    time.sleep(0.05)
    entry = ledger.headroom()["wall_clock_s"]

    assert entry["used"] > entry["limit"]
    assert entry["overshoot"] > 0
    assert entry["remaining"] == 0


def test_present_money_rounds_to_six_places():
    assert present_money(Decimal("0.0000004999")) == Decimal("0.000000")
    assert present_money(Decimal("0.1234565")) == Decimal("0.123457")
