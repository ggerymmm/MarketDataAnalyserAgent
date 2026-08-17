"""Fixture-backed source: replays recorded payloads instead of calling the network.

Two jobs:

- **Tests.** The suite must not depend on live markets, network availability, or
  an Alpha Vantage day-quota. Replay makes every source deterministic.
- **`--offline`.** Lets the demo be rehearsed and recorded without burning the
  25/day Alpha Vantage quota, and without a network at all.

It impersonates a real source by name and reuses that source's *actual* parser,
so what is exercised here is the same parsing code a live call goes through — not
a stand-in that could drift from it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from .. import config
from ..models import Quote
from .base import Source


class ReplaySource(Source):
    """Replays a recorded payload as if it came from `impersonate`."""

    def __init__(
        self,
        run_config,
        impersonate: str,
        payload: Any,
        parser: Callable[[Any, str], Quote],
        http_status: int | None = 200,
    ) -> None:
        # Set before super().__init__, which resolves the spec from self.name.
        self.name = impersonate
        super().__init__(run_config)
        self._payload = payload
        self._parser = parser
        self._http_status = http_status

    def _request(self, ticker: str) -> tuple[Any, int | None]:
        return self._payload, self._http_status

    def _parse(self, payload: Any, ticker: str) -> Quote:
        return self._parser(payload, ticker)


# ---------------------------------------------------------------------------
# Fixture wiring
# ---------------------------------------------------------------------------
def load_fixture(name: str) -> Any:
    path = config.FIXTURES_DIR / name
    if not path.exists():
        raise FileNotFoundError(
            f"fixture '{name}' not found in {config.FIXTURES_DIR} — "
            "run `make fixtures` to re-record from live sources"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def _parsers() -> dict[str, Callable[[Any, str], Quote]]:
    from .alpha_vantage import AlphaVantageSource
    from .finnhub import FinnhubSource
    from .yahoo import YahooSource

    return {
        "yahoo": YahooSource._parse,
        "finnhub": FinnhubSource._parse,
        "alpha_vantage": AlphaVantageSource._parse,
    }


#: Default offline fixture per source: a healthy recorded response.
OFFLINE_FIXTURES: dict[str, str] = {
    "yahoo": "yahoo_aapl_ok.json",
    "finnhub": "finnhub_aapl_ok.json",
    "alpha_vantage": "alpha_vantage_aapl_ok.json",
}


def build_offline_source(run_config, source_name: str) -> ReplaySource:
    """Construct a replay source standing in for `source_name`."""
    parsers = _parsers()
    if source_name not in parsers:
        raise ValueError(f"no offline fixture wiring for source '{source_name}'")

    return ReplaySource(
        run_config=run_config,
        impersonate=source_name,
        payload=load_fixture(OFFLINE_FIXTURES[source_name]),
        parser=parsers[source_name],
    )


def build_replay_source(
    run_config,
    source_name: str,
    fixture_name: str,
    http_status: int | None = 200,
) -> ReplaySource:
    """Construct a replay source from an explicitly named fixture."""
    return ReplaySource(
        run_config=run_config,
        impersonate=source_name,
        payload=load_fixture(fixture_name),
        parser=_parsers()[source_name],
        http_status=http_status,
    )
