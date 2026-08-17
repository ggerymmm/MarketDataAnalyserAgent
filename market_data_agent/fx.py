"""USD -> GBP conversion for the cost model.

Claude is priced in USD and the brief wants pounds, so every run resolves one FX
rate up front and records it alongside the cost. Two things this does not do:

- It does not cache across runs. A stale rate would make yesterday's cost figure
  silently wrong today.
- It does not raise on failure. An FX outage should not destroy a run that
  otherwise worked; it falls back to a configured rate and marks the result
  `live=False` so nobody mistakes an estimate for a measurement.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import requests

from . import config
from .models import FxRate


def fetch_usd_gbp(timeout_s: float | None = None) -> FxRate:
    """Resolve USD->GBP, falling back to the configured rate on any failure."""
    timeout = timeout_s if timeout_s is not None else config.FX_TIMEOUT_S
    try:
        response = requests.get(
            config.FX_URL,
            timeout=timeout,
            headers={"Accept": "application/json"},
        )
        response.raise_for_status()
        payload = response.json()
        rate = payload["rates"]["GBP"]
        # str() first: float -> Decimal directly would inherit the float's
        # binary representation error into a money calculation.
        return FxRate(
            pair="USD/GBP",
            rate=Decimal(str(rate)),
            live=True,
            as_of=str(payload.get("date", "")),
            source="frankfurter.dev (ECB reference rates)",
        )
    except Exception as exc:  # network, HTTP, JSON shape, missing key
        return FxRate(
            pair="USD/GBP",
            rate=config.FALLBACK_USD_GBP,
            live=False,
            as_of=datetime.now(timezone.utc).date().isoformat(),
            source="configured fallback (FALLBACK_USD_GBP)",
            note=(
                f"live FX lookup failed ({type(exc).__name__}: {exc}); "
                "GBP figures below are estimates, not measurements"
            ),
        )
