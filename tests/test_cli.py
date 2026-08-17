"""CLI argument handling, scenario presets, and exit codes."""

from __future__ import annotations

from decimal import Decimal

import pytest

from market_data_agent.cli import (
    EXIT_ACCEPTED,
    EXIT_BUDGET,
    EXIT_ERROR,
    EXIT_STOPPED,
    SCENARIOS,
    _EXIT_CODES,
    build_parser,
    build_run_config,
    main,
)


def cfg(*argv: str):
    return build_run_config(build_parser().parse_args(list(argv)))


# ------------------------------------------------------------------- defaults
def test_defaults_are_sane():
    c = cfg()
    assert c.ticker == "AAPL"
    assert c.sources == ("yahoo", "finnhub", "alpha_vantage")
    assert c.pricing_profile == "free"
    assert c.budget.max_api_calls == 8
    assert c.budget.max_cost_gbp == Decimal("0.15")
    assert c.offline is False


def test_ticker_is_normalised():
    assert cfg("--ticker", "  msft ").ticker == "MSFT"


def test_sources_are_split_and_trimmed():
    assert cfg("--sources", "yahoo, finnhub ").sources == ("yahoo", "finnhub")


# ------------------------------------------------------------------ scenarios
def test_every_scenario_has_a_description():
    """The description is printed at run start and read aloud in the demo."""
    for name, spec in SCENARIOS.items():
        assert spec["description"].strip()
        assert "overrides" in spec


def test_scenario_applies_its_overrides():
    c = cfg("--scenario", "conflict")
    assert c.inject_price_skew == {"finnhub": 400.0}
    assert c.scenario == "conflict"


def test_degraded_scenario_injects_two_distinct_faults():
    c = cfg("--scenario", "degraded")
    assert c.inject_latency == {"finnhub": 5.0}
    assert c.inject_missing_field == {"alpha_vantage": "price"}


def test_budget_scenarios_target_different_ceilings():
    """One demonstrates adapting, the other demonstrates being refused."""
    assert cfg("--scenario", "budget-adapt").budget.max_api_calls == 1
    assert cfg("--scenario", "budget-halt").budget.max_llm_tokens == 8000


def test_explicit_flags_override_a_scenario():
    c = cfg("--scenario", "budget-adapt", "--max-api-calls", "5")
    assert c.budget.max_api_calls == 5


def test_explicit_injection_merges_with_scenario_injection():
    c = cfg("--scenario", "conflict", "--inject-price-skew", "yahoo:50")
    assert c.inject_price_skew == {"finnhub": 400.0, "yahoo": 50.0}


def test_explicit_injection_wins_on_the_same_source():
    c = cfg("--scenario", "conflict", "--inject-price-skew", "finnhub:10")
    assert c.inject_price_skew == {"finnhub": 10.0}


# ------------------------------------------------------------ fault injection
def test_injection_pairs_are_parsed():
    c = cfg(
        "--inject-latency", "finnhub:5.5",
        "--inject-missing-field", "yahoo:volume",
        "--inject-price-skew", "alpha_vantage:250",
        "--inject-rate-limit", "finnhub",
    )
    assert c.inject_latency == {"finnhub": 5.5}
    assert c.inject_missing_field == {"yahoo": "volume"}
    assert c.inject_price_skew == {"alpha_vantage": 250.0}
    assert c.inject_rate_limit == ("finnhub",)


def test_repeatable_injection_flags_accumulate():
    c = cfg("--inject-latency", "finnhub:1", "--inject-latency", "yahoo:2")
    assert c.inject_latency == {"finnhub": 1.0, "yahoo": 2.0}


def test_malformed_injection_pair_is_rejected_with_guidance():
    with pytest.raises(SystemExit, match="expects SOURCE:VALUE"):
        cfg("--inject-latency", "finnhub")


def test_non_numeric_injection_value_is_rejected():
    with pytest.raises(SystemExit, match="could not parse"):
        cfg("--inject-latency", "finnhub:soon")


# ----------------------------------------------------------------- exit codes
def test_exit_codes_are_distinct_per_outcome():
    """Distinct codes let a script tell "budget stopped me" from "it broke"."""
    assert _EXIT_CODES["accepted"] == EXIT_ACCEPTED == 0
    assert _EXIT_CODES["error"] == EXIT_ERROR == 1
    assert _EXIT_CODES["stopped"] == EXIT_STOPPED == 2
    assert _EXIT_CODES["budget_exhausted"] == EXIT_BUDGET == 3
    assert len(set(_EXIT_CODES.values())) == 4


def test_missing_api_key_fails_fast_with_actionable_guidance(monkeypatch, capsys):
    """No degraded mode: every decision runs on Claude, so a missing key must
    stop the run with instructions rather than a traceback."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # Stop load_dotenv from putting the key back from the developer's .env.
    monkeypatch.setattr("market_data_agent.config.load_dotenv", lambda *a, **k: None)

    code = main(["--offline"])
    captured = capsys.readouterr()

    assert code == EXIT_ERROR
    assert "ANTHROPIC_API_KEY is not set" in captured.err
    assert ".env" in captured.err


# ---------------------------------------------------------------------- help
def test_help_lists_every_scenario():
    help_text = build_parser().format_help()
    for name in SCENARIOS:
        assert name in help_text
