"""Alpha Vantage via GLOBAL_QUOTE.

Two properties drive how this source is treated:

1. **It reports the last settled trading day, not live price.** Mid-session it is
   legitimately behind Yahoo and Finnhub. That is why its trust prior is 0.70 —
   a disagreement here is usually staleness, not error, and the agent should read
   it that way rather than concluding one source is broken.

2. **It signals errors at HTTP 200.** Quota exhaustion arrives as `{"Note": ...}`
   and key problems as `{"Information": ...}`. Classifying on status code alone
   would parse an error envelope as data — hence the explicit envelope checks.
"""

from __future__ import annotations

from datetime import datetime, time, timezone
from typing import Any

from ..models import FailureKind, Quote
from .base import ProviderError, Source

QUERY_URL = "https://www.alphavantage.co/query"

# GLOBAL_QUOTE gives a date with no time. US equities settle at 16:00 ET, which
# is 20:00 UTC during EDT. Recorded as that instant so staleness is measured
# against the actual close rather than midnight, which would overstate the age
# of a same-day quote by 20 hours.
_ASSUMED_CLOSE_UTC = time(20, 0)


class AlphaVantageSource(Source):
    name = "alpha_vantage"

    def __init__(self, run_config) -> None:
        super().__init__(run_config)
        import os

        # "demo" is Alpha Vantage's published sample key. It works only for IBM,
        # so it is a usable default for a zero-setup run but not for real use.
        self.api_key = os.environ.get("ALPHAVANTAGE_API_KEY") or "demo"

    def _request(self, ticker: str) -> tuple[Any, int | None]:
        response = self.session.get(
            QUERY_URL,
            params={
                "function": "GLOBAL_QUOTE",
                "symbol": ticker,
                "apikey": self.api_key,
            },
            timeout=self.timeout_s,
        )
        response.raise_for_status()
        return response.json(), response.status_code

    # staticmethod so the replay source can reuse the real parser on recorded
    # payloads instead of duplicating it.
    @staticmethod
    def _parse(payload: Any, ticker: str) -> Quote:
        payload = payload or {}

        # --- error envelopes returned at HTTP 200
        if "Note" in payload:
            raise ProviderError(
                f"alpha_vantage quota: {payload['Note']}", FailureKind.RATE_LIMITED
            )
        if "Information" in payload:
            # Covers both the rate-limit notice and the "demo key" restriction.
            info = str(payload["Information"])
            kind = (
                FailureKind.AUTH_ERROR
                if "demo" in info.lower() or "api key" in info.lower()
                else FailureKind.RATE_LIMITED
            )
            raise ProviderError(f"alpha_vantage: {info}", kind)
        if "Error Message" in payload:
            raise ProviderError(
                f"alpha_vantage rejected '{ticker}': {payload['Error Message']}",
                FailureKind.PARSE_ERROR,
            )

        quote_block = payload.get("Global Quote")
        if quote_block is None:
            raise ProviderError(
                f"alpha_vantage response had no 'Global Quote' block "
                f"(keys: {sorted(payload)})",
                FailureKind.PARSE_ERROR,
            )
        if not quote_block:
            # A real key with an unknown symbol returns an empty block.
            raise ProviderError(
                f"alpha_vantage returned an empty quote for '{ticker}' "
                "(unknown symbol)",
                FailureKind.MISSING_FIELD,
            )

        as_of = None
        day = quote_block.get("07. latest trading day")
        if day:
            try:
                as_of = datetime.combine(
                    datetime.strptime(day, "%Y-%m-%d").date(),
                    _ASSUMED_CLOSE_UTC,
                    tzinfo=timezone.utc,
                )
            except ValueError:
                as_of = None

        return Quote(
            ticker=quote_block.get("01. symbol") or ticker,
            price=_as_float(quote_block.get("05. price")),
            previous_close=_as_float(quote_block.get("08. previous close")),
            open=_as_float(quote_block.get("02. open")),
            day_high=_as_float(quote_block.get("03. high")),
            day_low=_as_float(quote_block.get("04. low")),
            volume=_as_int(quote_block.get("06. volume")),
            # GLOBAL_QUOTE carries no currency. Left as None rather than
            # inferred, so coverage reflects reality.
            currency=None,
            as_of=as_of,
        )


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None
