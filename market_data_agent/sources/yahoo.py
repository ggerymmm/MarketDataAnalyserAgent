"""Yahoo Finance via the v8 chart endpoint.

Keyless and the widest field coverage of the three sources, which is why it
carries the highest trust prior.

Why the raw endpoint rather than `yfinance`: `yfinance` is an unofficial scraper
that breaks whenever Yahoo shifts its HTML or auth, and taking a hard dependency
on it for the default path means the agent breaks with it. This calls the same
JSON endpoint `yfinance` itself wraps, with no extra dependency. A `yfinance`
adapter ships alongside as `--source yfinance` for anyone who wants it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..models import FailureKind, Quote
from .base import ProviderError, Source

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"


class YahooSource(Source):
    name = "yahoo"

    def _request(self, ticker: str) -> tuple[Any, int | None]:
        response = self.session.get(
            CHART_URL.format(ticker=ticker),
            params={"range": "1d", "interval": "1d"},
            timeout=self.timeout_s,
        )
        # 404 for an unknown ticker still carries a useful JSON error body, so
        # read the payload before deciding the call failed.
        if response.status_code >= 400 and response.status_code != 404:
            response.raise_for_status()
        return response.json(), response.status_code

    # staticmethod so the replay source can reuse the real parser on recorded
    # payloads instead of duplicating it.
    @staticmethod
    def _parse(payload: Any, ticker: str) -> Quote:
        chart = (payload or {}).get("chart") or {}

        error = chart.get("error")
        if error:
            raise ProviderError(
                f"yahoo rejected '{ticker}': "
                f"{error.get('description') or error.get('code')}",
                FailureKind.PARSE_ERROR,
            )

        results = chart.get("result")
        if not results:
            raise ProviderError(
                f"yahoo returned no result rows for '{ticker}'",
                FailureKind.MISSING_FIELD,
            )

        result = results[0]
        meta = result.get("meta") or {}

        as_of = None
        market_time = meta.get("regularMarketTime")
        if market_time:
            as_of = datetime.fromtimestamp(int(market_time), tz=timezone.utc)

        # `previousClose` is present on some ranges and `chartPreviousClose` on
        # others; both mean the same thing here.
        previous_close = meta.get("previousClose")
        if previous_close is None:
            previous_close = meta.get("chartPreviousClose")

        return Quote(
            ticker=meta.get("symbol") or ticker,
            price=_as_float(meta.get("regularMarketPrice")),
            previous_close=_as_float(previous_close),
            open=_first_open(result),
            day_high=_as_float(meta.get("regularMarketDayHigh")),
            day_low=_as_float(meta.get("regularMarketDayLow")),
            volume=_as_int(meta.get("regularMarketVolume")),
            currency=meta.get("currency"),
            as_of=as_of,
        )


def _first_open(result: dict) -> float | None:
    """Session open, which lives in the indicator series rather than `meta`."""
    try:
        opens = result["indicators"]["quote"][0]["open"]
    except (KeyError, IndexError, TypeError):
        return None
    for value in opens or []:
        if value is not None:
            return _as_float(value)
    return None


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
