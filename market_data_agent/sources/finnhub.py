"""Finnhub via /quote.

Real-time US equity quotes on the free tier, which earns it a high trust prior
(0.85). Marked down only slightly from Yahoo because it returns fewer fields —
no volume and no currency.

Its unknown-symbol signal is unusual and worth guarding: rather than a 404, it
returns HTTP 200 with every numeric field set to 0. Parsing that naively would
record a price of $0.00 as real data.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from ..models import FailureKind, Quote
from .base import ProviderError, Source, SourceNotConfigured

QUOTE_URL = "https://finnhub.io/api/v1/quote"


class FinnhubSource(Source):
    name = "finnhub"

    def __init__(self, run_config) -> None:
        super().__init__(run_config)
        self.api_key = os.environ.get("FINNHUB_API_KEY", "").strip()
        if not self.api_key:
            raise SourceNotConfigured(
                "FINNHUB_API_KEY is not set — get a free key at "
                "https://finnhub.io/register or drop 'finnhub' from --sources"
            )

    def _request(self, ticker: str) -> tuple[Any, int | None]:
        response = self.session.get(
            QUOTE_URL,
            params={"symbol": ticker, "token": self.api_key},
            timeout=self.timeout_s,
        )
        response.raise_for_status()
        return response.json(), response.status_code

    # staticmethod so the replay source can reuse the real parser on recorded
    # payloads instead of duplicating it.
    @staticmethod
    def _parse(payload: Any, ticker: str) -> Quote:
        payload = payload or {}

        if "error" in payload:
            raise ProviderError(
                f"finnhub: {payload['error']}", FailureKind.PARSE_ERROR
            )

        price = _as_float(payload.get("c"))
        timestamp = payload.get("t")

        # All-zero response == unknown symbol. Treated as a rejection, not a
        # $0.00 quote.
        if not price and not timestamp:
            raise ProviderError(
                f"finnhub returned an all-zero quote for '{ticker}' "
                "(unknown or unsupported symbol)",
                FailureKind.MISSING_FIELD,
            )

        as_of = None
        if timestamp:
            as_of = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)

        return Quote(
            ticker=ticker,
            price=price,
            previous_close=_as_float(payload.get("pc")),
            open=_as_float(payload.get("o")),
            day_high=_as_float(payload.get("h")),
            day_low=_as_float(payload.get("l")),
            # /quote carries neither of these.
            volume=None,
            currency=None,
            as_of=as_of,
        )


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    # Finnhub uses 0 as "absent" across this endpoint; a real equity price is
    # never 0, so treating it as missing is safe and avoids fake data points.
    return result or None
