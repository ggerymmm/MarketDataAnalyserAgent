"""Live integration tests. Opt-in via `--run-live` (see `make test-live`).

These hit real providers and the real Claude API, so they cost money and depend
on market hours. They exist to catch the one class of failure fixtures cannot: a
provider changing its response shape underneath us.

They are deliberately tolerant about *values* (markets move) and strict about
*shapes* (a renamed field is the bug worth catching).
"""

from __future__ import annotations



import pytest

from market_data_agent import config
from market_data_agent.agent import Agent
from market_data_agent.config import Budget, RunConfig
from market_data_agent.fx import fetch_usd_gbp
from market_data_agent.sources import build_sources

pytestmark = pytest.mark.live

TICKER = "AAPL"


@pytest.fixture(autouse=True)
def _load_env():
    config.load_dotenv()


def _fetch(source_name: str):
    cfg = RunConfig(ticker=TICKER, budget=Budget(), sources=(source_name,))
    sources, skipped = build_sources(cfg)
    if source_name not in sources:
        reason = skipped[0]["reason"] if skipped else "not configured"
        pytest.skip(f"{source_name} unavailable: {reason}")
    return sources[source_name].fetch(TICKER)


@pytest.mark.parametrize("source_name", ["yahoo", "finnhub", "alpha_vantage"])
def test_source_still_returns_the_shape_we_parse(source_name):
    result = _fetch(source_name)

    if not result.ok:
        # A throttle or quota is the provider's choice, not a broken parser.
        # Anything else means the response shape moved.
        assert result.failure.value in {
            "rate_limited",
            "auth_error",
            "timeout",
            "network_error",
        }, f"{source_name} failed unexpectedly: {result.failure_detail}"
        pytest.skip(f"{source_name} was unavailable: {result.failure.value}")

    quote = result.quote
    assert quote is not None
    assert quote.price and quote.price > 0
    assert quote.as_of is not None
    assert quote.as_of.tzinfo is not None  # must be timezone-aware
    assert result.latency_s > 0


def test_yahoo_is_the_widest_coverage_source_in_practice():
    """The 0.90 trust prior rests on this; if it stops being true, revisit it."""
    result = _fetch("yahoo")
    if not result.ok:
        pytest.skip(f"yahoo unavailable: {result.failure.value}")
    assert result.quote.currency is not None
    assert result.quote.volume is not None
    assert result.quote.coverage() >= 0.85


def test_fx_lookup_is_live_and_plausible():
    rate = fetch_usd_gbp()
    assert rate.live is True, f"FX fell back: {rate.note}"
    # Not a forecast — just a sanity band that catches an inverted or unit-shifted
    # rate, which would silently scale every cost figure.
    assert 0.5 < float(rate.rate) < 1.0
    assert rate.pair == "USD/GBP"


def test_full_run_produces_an_answer_within_budget(require_anthropic_key):
    report = Agent(RunConfig(ticker=TICKER, budget=Budget())).run()

    assert report.terminated_because in {"accepted", "budget_exhausted", "stopped"}
    assert report.within_budget is True

    # Real tokens were spent and priced.
    assert report.cost["llm"]["total_tokens"] > 0
    assert report.cost["llm"]["total_gbp"] > 0
    # Free tiers cost nothing.
    assert report.cost["data_sources"]["total_gbp"] == 0.0
    # Every decision carries a rationale — the audit trail must never be empty.
    assert report.decisions
    assert all(d.rationale.strip() for d in report.decisions)

    if report.terminated_because == "accepted":
        assert report.answer["price"] > 0


def test_prompt_cache_is_actually_hit_after_the_first_decision(require_anthropic_key):
    """The cost model claims cache reads at 0.1x; this proves they happen.

    Only cache *reads* are asserted. Whether this run also *writes* the cache
    depends on whether a previous run warmed it inside the 5-minute TTL, so
    requiring a write here would fail whenever the tests are run twice in a row.
    A read of zero, by contrast, means the system prefix stopped being
    byte-stable — which is exactly the regression worth catching.
    """
    report = Agent(RunConfig(ticker=TICKER, budget=Budget())).run()

    if report.cost["llm"]["calls"] < 2:
        pytest.skip("run made a single decision; nothing to cache into")

    tiers = report.cost["llm"]["tiers"]
    assert tiers["cache_read"]["tokens"] > 0, (
        "no cached input on a multi-decision run — the system prompt is probably "
        "no longer deterministic, so the cache never hits"
    )
    # And the discount is real: cached input is priced at a tenth of uncached.
    assert tiers["cache_read"]["usd_per_mtok"] == 0.5
    assert tiers["input_uncached"]["usd_per_mtok"] == 5.0
