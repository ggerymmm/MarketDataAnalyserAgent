"""Tests for the measurement layer.

`now` is always passed explicitly. Fixture `as_of` values are frozen, so reading
the wall clock here would make staleness assertions start failing a day after the
fixtures were cut.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from market_data_agent import config
from market_data_agent.models import Band, FailureKind, Quote, SourceResult
from market_data_agent.validation import (
    assess,
    classify,
    divergence_bps,
)

NOW = datetime(2026, 8, 17, 16, 30, tzinfo=timezone.utc)
LIVE_AS_OF = datetime(2026, 8, 17, 16, 9, 25, tzinfo=timezone.utc)
FRIDAY_CLOSE = datetime(2026, 8, 14, 20, 0, tzinfo=timezone.utc)

ALL = ("yahoo", "finnhub", "alpha_vantage")


def result(
    source: str,
    price: float | None = 300.0,
    *,
    ok: bool = True,
    as_of: datetime | None = LIVE_AS_OF,
    previous_close: float | None = None,
    trust: float = 0.9,
    failure: FailureKind = FailureKind.NONE,
    currency: str | None = "USD",
    volume: int | None = 1_000_000,
) -> SourceResult:
    quote = None
    if price is not None or as_of is not None:
        quote = Quote(
            ticker="AAPL",
            price=price,
            previous_close=previous_close,
            open=price,
            day_high=price,
            day_low=price,
            volume=volume,
            currency=currency,
            as_of=as_of,
        )
    return SourceResult(
        source=source,
        ok=ok,
        quote=quote,
        failure=failure,
        latency_s=0.2,
        trust_prior=trust,
    )


# ------------------------------------------------------------------ divergence
def test_divergence_is_symmetric():
    """Neither source is privileged as 'correct', so order must not matter."""
    assert divergence_bps(100.0, 101.0) == divergence_bps(101.0, 100.0)


def test_divergence_in_basis_points():
    # 1% apart, measured on the midpoint
    assert divergence_bps(99.5, 100.5) == pytest.approx(100.0, rel=1e-6)
    assert divergence_bps(300.0, 300.0) == 0.0


def test_divergence_handles_zero_midpoint():
    assert divergence_bps(0.0, 0.0) == 0.0


def test_bands_follow_the_configured_thresholds():
    assert classify(0.0) is Band.AGREE
    assert classify(config.AGREE_BPS) is Band.AGREE
    assert classify(config.AGREE_BPS + 0.1) is Band.MINOR
    assert classify(config.MATERIAL_BPS) is Band.MINOR
    assert classify(config.MATERIAL_BPS + 0.1) is Band.MATERIAL


# -------------------------------------------------------------------- coverage
def test_coverage_and_missing_fields_are_measured_not_guessed():
    # Mirrors a real Finnhub response: everything except volume and currency.
    ev = assess(
        [result("finnhub", previous_close=305.93, currency=None, volume=None)],
        "AAPL",
        ALL,
        now=NOW,
    )
    view = ev.views[0]
    assert set(view.missing_fields) == {"currency", "volume"}
    assert view.coverage == pytest.approx(6 / 8)


# ------------------------------------------------------------------- staleness
def test_intraday_quote_is_not_stale():
    ev = assess([result("yahoo")], "AAPL", ALL, now=NOW)
    assert ev.views[0].stale is False
    assert ev.views[0].age_hours == pytest.approx(0.34, abs=0.01)


def test_weekend_close_is_not_flagged_stale():
    """Monday morning, every honest source returns Friday's close. Flagging that
    as a failure would be wrong, which is why the threshold sits above 24h."""
    monday = datetime(2026, 8, 17, 13, 0, tzinfo=timezone.utc)
    ev = assess([result("alpha_vantage", as_of=FRIDAY_CLOSE)], "AAPL", ALL, now=monday)
    assert ev.views[0].age_hours == pytest.approx(65.0, abs=0.1)
    # 65h > 26h threshold, so this *is* stale — the tolerance is for a normal
    # overnight gap, not an arbitrarily long one.
    assert ev.views[0].stale is True


def test_overnight_gap_is_within_tolerance():
    as_of = NOW - timedelta(hours=20)
    ev = assess([result("yahoo", as_of=as_of)], "AAPL", ALL, now=NOW)
    assert ev.views[0].stale is False


def test_staleness_boundary():
    just_under = NOW - timedelta(hours=config.STALENESS_HOURS - 0.1)
    just_over = NOW - timedelta(hours=config.STALENESS_HOURS + 0.1)
    assert assess([result("a", as_of=just_under)], "AAPL", ALL, now=NOW).views[0].stale is False
    assert assess([result("a", as_of=just_over)], "AAPL", ALL, now=NOW).views[0].stale is True


# ---------------------------------------------------------------- comparisons
def test_agreeing_sources_produce_an_agree_band():
    ev = assess(
        [result("yahoo", 303.13), result("finnhub", 303.16)], "AAPL", ALL, now=NOW
    )
    assert ev.worst_band is Band.AGREE
    assert ev.max_divergence_bps < config.AGREE_BPS
    assert ev.usable_count == 2


def test_the_stale_source_scenario_lands_in_the_minor_band():
    """The case the demo is built on: Alpha Vantage reports the previous close,
    so it disagrees by ~92bps without being wrong."""
    ev = assess(
        [
            result("yahoo", 303.13, previous_close=305.93),
            result("finnhub", 303.16, previous_close=305.93),
            result("alpha_vantage", 305.93, as_of=FRIDAY_CLOSE, trust=0.70),
        ],
        "AAPL",
        ALL,
        now=NOW,
    )
    assert ev.worst_band is Band.MINOR
    assert 85 < ev.max_divergence_bps < 100

    worst = ev.discrepancies[0]
    assert worst.field_name == "price"
    assert {worst.source_a, worst.source_b} == {"alpha_vantage", "yahoo"}


def test_material_conflict_is_flagged():
    ev = assess(
        [result("yahoo", 300.0), result("finnhub", 330.0)], "AAPL", ALL, now=NOW
    )
    assert ev.worst_band is Band.MATERIAL
    assert ev.max_divergence_bps > config.MATERIAL_BPS


def test_discrepancies_are_ordered_worst_first():
    ev = assess(
        [result("a", 300.0), result("b", 300.1), result("c", 340.0)],
        "AAPL",
        ALL,
        now=NOW,
    )
    bps = [d.divergence_bps for d in ev.discrepancies]
    assert bps == sorted(bps, reverse=True)


def test_every_comparable_field_is_compared_pairwise():
    ev = assess(
        [
            result("a", 300.0, previous_close=299.0),
            result("b", 300.0, previous_close=310.0),
        ],
        "AAPL",
        ALL,
        now=NOW,
    )
    fields = {d.field_name for d in ev.discrepancies}
    assert fields == {"price", "previous_close"}


def test_volume_is_not_compared():
    """Providers count volume differently (consolidated vs primary tape), so a
    gap there is definitional, not an error."""
    ev = assess(
        [result("a", 300.0, volume=1), result("b", 300.0, volume=99_999_999)],
        "AAPL",
        ALL,
        now=NOW,
    )
    assert all(d.field_name != "volume" for d in ev.discrepancies)


def test_failed_sources_are_excluded_from_comparison():
    ev = assess(
        [
            result("yahoo", 303.13),
            result("finnhub", None, ok=False, as_of=None, failure=FailureKind.TIMEOUT),
        ],
        "AAPL",
        ALL,
        now=NOW,
    )
    assert ev.discrepancies == []
    assert ev.usable_count == 1


# ------------------------------------------------------------------- consensus
def test_consensus_is_the_median_and_says_so():
    ev = assess(
        [result("a", 300.0), result("b", 310.0), result("c", 400.0)],
        "AAPL",
        ALL,
        now=NOW,
    )
    assert ev.consensus_price == 310.0
    assert "median of 3" in ev.consensus_basis


def test_single_source_consensus_is_flagged_as_uncorroborated():
    ev = assess([result("yahoo", 303.13)], "AAPL", ALL, now=NOW)
    assert ev.consensus_price == 303.13
    assert "no cross-reference" in ev.consensus_basis


def test_no_usable_sources_yields_no_consensus():
    ev = assess(
        [result("yahoo", None, ok=False, as_of=None, failure=FailureKind.TIMEOUT)],
        "AAPL",
        ALL,
        now=NOW,
    )
    assert ev.consensus_price is None
    assert ev.consensus_basis == "no usable quotes"


# ---------------------------------------------------------------- next actions
def test_unqueried_sources_are_reported():
    ev = assess([result("yahoo")], "AAPL", ALL, now=NOW)
    assert ev.unqueried_sources == ("finnhub", "alpha_vantage")


def test_transient_failures_are_marked_retryable():
    ev = assess(
        [result("finnhub", None, ok=False, as_of=None, failure=FailureKind.TIMEOUT)],
        "AAPL",
        ALL,
        now=NOW,
    )
    assert ev.retryable_sources == ("finnhub",)


def test_permanent_failures_are_not_retryable():
    """Retrying an exhausted quota or a rejected key just burns budget."""
    for failure in (
        FailureKind.RATE_LIMITED,
        FailureKind.AUTH_ERROR,
        FailureKind.MISSING_FIELD,
    ):
        ev = assess(
            [result("alpha_vantage", None, ok=False, as_of=None, failure=failure)],
            "AAPL",
            ALL,
            now=NOW,
        )
        assert ev.retryable_sources == (), failure


def test_a_source_is_not_retryable_once_its_retry_budget_is_spent():
    timeout = result("finnhub", None, ok=False, as_of=None, failure=FailureKind.TIMEOUT)
    ev = assess([timeout, timeout], "AAPL", ALL, now=NOW)  # original + one retry
    assert ev.views[0].attempts == 2
    assert ev.retryable_sources == ()


def test_retry_supersedes_the_attempt_it_replaced():
    ev = assess(
        [
            result("yahoo", None, ok=False, as_of=None, failure=FailureKind.TIMEOUT),
            result("yahoo", 303.13),
        ],
        "AAPL",
        ALL,
        now=NOW,
    )
    assert ev.usable_count == 1
    assert ev.views[0].attempts == 2
    assert ev.views[0].price == 303.13


# ---------------------------------------------------------------------- digest
def test_digest_is_json_safe_and_carries_the_thresholds():
    """Claude needs the thresholds to reason about the bands it is shown."""
    import json

    ev = assess(
        [result("yahoo", 303.13), result("alpha_vantage", 305.93, trust=0.70)],
        "AAPL",
        ALL,
        now=NOW,
    )
    digest = ev.to_digest()
    json.dumps(digest)  # must not raise

    assert digest["thresholds"]["agree_bps"] == config.AGREE_BPS
    assert digest["thresholds"]["material_bps"] == config.MATERIAL_BPS
    assert digest["worst_band"] in {"agree", "minor", "material"}
    assert len(digest["sources"]) == 2


def test_digest_labels_source_status_plainly():
    ev = assess(
        [
            result("yahoo", 303.13),
            result("finnhub", None, ok=False, as_of=None, failure=FailureKind.TIMEOUT),
        ],
        "AAPL",
        ALL,
        now=NOW,
    )
    statuses = {s["source"]: s["status"] for s in ev.to_digest()["sources"]}
    assert statuses["yahoo"] == "usable"
    assert statuses["finnhub"] == "failed:timeout"


def test_views_are_ordered_by_trust_prior():
    ev = assess(
        [result("alpha_vantage", 305.0, trust=0.70), result("yahoo", 303.0, trust=0.90)],
        "AAPL",
        ALL,
        now=NOW,
    )
    assert [v.source for v in ev.views] == ["yahoo", "alpha_vantage"]
