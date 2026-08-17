"""Optional `yfinance` adapter, selectable with `--sources yfinance,...`.

Included because the brief names yfinance explicitly. It is not the default:
yfinance is an unofficial wrapper that breaks when Yahoo changes, and pinning the
default path to it means the agent inherits that fragility. It also drags in
pandas and numpy — see requirements-optional.txt.

Registered under the same `yahoo` spec (trust prior, timeout, costs), because it
is the same upstream data reached a different way.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..models import FailureKind, Quote
from .base import ProviderError, Source, SourceNotConfigured


class YFinanceSource(Source):
    # Shares the yahoo spec deliberately: same provider, same trust properties.
    name = "yahoo"

    def __init__(self, run_config) -> None:
        super().__init__(run_config)
        try:
            import yfinance  # noqa: F401
        except ImportError as exc:
            raise SourceNotConfigured(
                "yfinance is not installed — `pip install -r "
                "requirements-optional.txt`, or use the default `yahoo` source "
                "which needs no extra dependency"
            ) from exc

    def _request(self, ticker: str) -> tuple[Any, int | None]:
        import yfinance

        # fast_info avoids yfinance's slower full-info scrape.
        return yfinance.Ticker(ticker).fast_info, None

    def _parse(self, payload: Any, ticker: str) -> Quote:
        def get(key: str) -> Any:
            try:
                return payload[key]
            except Exception:
                return None

        price = _as_float(get("lastPrice"))
        if price is None:
            raise ProviderError(
                f"yfinance returned no lastPrice for '{ticker}'",
                FailureKind.MISSING_FIELD,
            )

        return Quote(
            ticker=ticker,
            price=price,
            previous_close=_as_float(get("previousClose")),
            open=_as_float(get("open")),
            day_high=_as_float(get("dayHigh")),
            day_low=_as_float(get("dayLow")),
            volume=_as_int(get("lastVolume")),
            currency=get("currency"),
            # fast_info exposes no quote timestamp; the call is live, so "now"
            # is the honest reading of when this figure was observed.
            as_of=datetime.now(timezone.utc),
        )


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
