"""Source parser tests, driven entirely by recorded fixtures.

No network. The point of these tests is that the parsers handle the payloads
providers *actually* send — including the ones that report failure at HTTP 200,
which is where a naive status-code check goes wrong.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from market_data_agent.config import Budget, RunConfig
from market_data_agent.models import FailureKind
from market_data_agent.sources.replay import build_replay_source, load_fixture


def run_config(**kwargs) -> RunConfig:
    defaults = dict(ticker="AAPL", budget=Budget())
    defaults.update(kwargs)
    return RunConfig(**defaults)


def fetch(source_name: str, fixture: str, ticker: str = "AAPL", **cfg_kwargs):
    source = build_replay_source(run_config(**cfg_kwargs), source_name, fixture)
    return source.fetch(ticker)


# ------------------------------------------------------------------ happy path
def test_yahoo_parses_a_live_recorded_payload():
    result = fetch("yahoo", "yahoo_aapl_ok.json")

    assert result.ok and result.usable
    quote = result.quote
    assert quote.ticker == "AAPL"
    assert quote.price == 303.13
    assert quote.previous_close == 305.93  # from chartPreviousClose
    assert quote.day_high == 307.66
    assert quote.day_low == 303.055
    assert quote.volume == 14207224
    assert quote.currency == "USD"
    assert quote.as_of == datetime(2026, 8, 17, 16, 9, 25, tzinfo=timezone.utc)


def test_yahoo_reads_open_from_the_indicator_series():
    """`open` is not in `meta` — it lives in indicators.quote[0].open."""
    result = fetch("yahoo", "yahoo_aapl_ok.json")
    assert result.quote.open is not None


def test_yahoo_has_the_widest_coverage_of_the_three():
    """This is the evidence behind its 0.90 trust prior."""
    yahoo = fetch("yahoo", "yahoo_aapl_ok.json").quote
    finnhub = fetch("finnhub", "finnhub_aapl_ok.json").quote
    alpha = fetch("alpha_vantage", "alpha_vantage_aapl_ok.json").quote

    assert yahoo.coverage() == 1.0
    assert yahoo.coverage() > finnhub.coverage()
    assert yahoo.coverage() > alpha.coverage()


def test_finnhub_parses_and_reports_its_missing_fields_honestly():
    result = fetch("finnhub", "finnhub_aapl_ok.json")

    assert result.ok and result.usable
    quote = result.quote
    assert quote.price == 303.16
    assert quote.previous_close == 305.93
    assert quote.open == 306.21
    assert quote.as_of == datetime(2026, 8, 17, 16, 9, 25, tzinfo=timezone.utc)
    # /quote carries neither — not guessed.
    assert quote.volume is None
    assert quote.currency is None
    assert set(quote.missing_fields()) == {"volume", "currency"}


def test_alpha_vantage_parses_and_dates_to_the_settled_close():
    result = fetch("alpha_vantage", "alpha_vantage_aapl_ok.json")

    assert result.ok and result.usable
    quote = result.quote
    assert quote.price == 305.93
    assert quote.volume == 38104522
    assert quote.currency is None  # GLOBAL_QUOTE has no currency field
    # Date-only field, anchored to the 16:00 ET / 20:00 UTC close rather than
    # midnight, which would overstate the quote's age by 20 hours.
    assert quote.as_of == datetime(2026, 8, 14, 20, 0, tzinfo=timezone.utc)


def test_alpha_vantage_parses_the_real_ibm_demo_payload():
    result = fetch("alpha_vantage", "alpha_vantage_ibm_ok.json", ticker="IBM")
    assert result.ok
    assert result.quote.ticker == "IBM"
    assert result.quote.price == 234.32


# --------------------------------------------------- failures reported at 200
def test_alpha_vantage_quota_note_is_a_failure_not_a_quote():
    """The `Note` envelope arrives with HTTP 200. Classifying on status alone
    would parse it as data."""
    result = fetch("alpha_vantage", "alpha_vantage_rate_limited.json")

    assert result.ok is False
    assert result.failure is FailureKind.RATE_LIMITED
    assert result.http_status == 200
    assert "rate limit" in result.failure_detail.lower()


def test_alpha_vantage_demo_key_restriction_is_an_auth_failure():
    result = fetch("alpha_vantage", "alpha_vantage_unknown_ticker.json")
    assert result.ok is False
    assert result.failure is FailureKind.AUTH_ERROR


def test_finnhub_all_zero_response_is_not_a_zero_price():
    """Finnhub signals unknown symbols with zeros, not a 404."""
    result = fetch("finnhub", "finnhub_unknown_ticker.json", ticker="NOPE")

    assert result.ok is False
    assert result.failure is FailureKind.MISSING_FIELD
    assert result.quote is None


def test_yahoo_unknown_ticker_error_body_is_surfaced():
    result = fetch("yahoo", "yahoo_unknown_ticker.json", ticker="NOPE")
    assert result.ok is False
    assert "delisted" in result.failure_detail


# ------------------------------------------------------- accounting per result
def test_every_result_carries_cost_latency_and_trust_prior():
    result = fetch("yahoo", "yahoo_aapl_ok.json")
    assert result.cost_gbp == Decimal("0")  # free tier
    assert result.trust_prior == 0.90
    assert result.latency_s >= 0


def test_premium_profile_makes_calls_cost_money():
    """Proves the cost path is live rather than hardcoded to zero."""
    result = fetch("yahoo", "yahoo_aapl_ok.json", pricing_profile="premium")
    assert result.cost_gbp == Decimal("0.0002")


def test_failed_calls_still_carry_a_cost():
    result = fetch(
        "alpha_vantage",
        "alpha_vantage_rate_limited.json",
        pricing_profile="premium",
    )
    assert result.ok is False
    assert result.cost_gbp == Decimal("0.0015")


# ----------------------------------------------------------- fault injection
def test_injected_price_skew_creates_a_real_divergence():
    clean = fetch("yahoo", "yahoo_aapl_ok.json").quote.price
    skewed = fetch(
        "yahoo", "yahoo_aapl_ok.json", inject_price_skew={"yahoo": 300.0}
    )

    assert skewed.ok
    assert skewed.quote.price == pytest.approx(clean * 1.03, rel=1e-6)
    assert "price_skew=300.0bps" in skewed.injected_faults


def test_injected_missing_core_field_becomes_a_missing_field_failure():
    result = fetch(
        "yahoo", "yahoo_aapl_ok.json", inject_missing_field={"yahoo": "price"}
    )
    assert result.ok is False
    assert result.failure is FailureKind.MISSING_FIELD
    assert "price" in result.failure_detail


def test_injected_missing_optional_field_degrades_coverage_but_stays_usable():
    result = fetch(
        "yahoo", "yahoo_aapl_ok.json", inject_missing_field={"yahoo": "volume"}
    )
    assert result.ok and result.usable
    assert result.quote.volume is None
    assert result.quote.coverage() < 1.0


def test_injected_rate_limit_short_circuits_without_a_call():
    result = fetch(
        "finnhub", "finnhub_aapl_ok.json", inject_rate_limit=("finnhub",)
    )
    assert result.ok is False
    assert result.failure is FailureKind.RATE_LIMITED
    assert result.injected_faults == ["rate_limit"]


def test_injected_latency_beyond_the_timeout_is_reported_as_a_timeout():
    """And it must not report a quote it never received."""
    result = fetch(
        "yahoo", "yahoo_aapl_ok.json", inject_latency={"yahoo": 4.0}
    )
    assert result.ok is False
    assert result.failure is FailureKind.TIMEOUT
    assert result.quote is None
    # It really waited — the latency is not faked in the accounting.
    assert result.latency_s >= 3.9


def test_injected_latency_within_the_timeout_still_succeeds():
    result = fetch("yahoo", "yahoo_aapl_ok.json", inject_latency={"yahoo": 0.2})
    assert result.ok
    assert result.latency_s >= 0.2


def test_injection_only_targets_the_named_source():
    result = fetch(
        "finnhub", "finnhub_aapl_ok.json", inject_price_skew={"yahoo": 500.0}
    )
    assert result.ok
    assert result.quote.price == 303.16
    assert result.injected_faults == []


# ------------------------------------------------------------------- fixtures
def test_fixture_prices_encode_the_stale_source_scenario():
    """Yahoo and Finnhub agree; Alpha Vantage sits ~93bps away *because* it
    reports the previous close. Guards the demo's premise."""
    yahoo = fetch("yahoo", "yahoo_aapl_ok.json").quote
    finnhub = fetch("finnhub", "finnhub_aapl_ok.json").quote
    alpha = fetch("alpha_vantage", "alpha_vantage_aapl_ok.json").quote

    assert abs(yahoo.price - finnhub.price) < 0.05
    assert alpha.price == yahoo.previous_close
    divergence_bps = abs(alpha.price - yahoo.price) / yahoo.price * 10_000
    assert 25 < divergence_bps < 100


def test_missing_fixture_gives_an_actionable_error():
    with pytest.raises(FileNotFoundError, match="make fixtures"):
        load_fixture("does_not_exist.json")
