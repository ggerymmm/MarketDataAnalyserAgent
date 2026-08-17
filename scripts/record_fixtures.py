#!/usr/bin/env python3
"""Re-record test fixtures from live providers.

Run with `make fixtures`. Requires ALPHAVANTAGE_API_KEY and FINNHUB_API_KEY for
the fixtures that need them; anything it cannot record is reported and left
alone rather than overwritten with a broken payload.

Note this rewrites the values the test suite asserts on, so expect to update the
expected numbers in tests/test_sources.py afterwards — the tests pin exact prices
deliberately, to catch a parser that silently starts reading the wrong field.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from market_data_agent import config  # noqa: E402

config.load_dotenv()

FIXTURES = ROOT / "fixtures"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
TICKER = os.environ.get("FIXTURE_TICKER", "AAPL")


def save(name: str, payload) -> None:
    path = FIXTURES / name
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"  wrote {path.relative_to(ROOT)}")


def record(name: str, url: str, params: dict | None = None) -> None:
    try:
        response = requests.get(
            url, params=params, headers={"User-Agent": UA}, timeout=15
        )
        payload = response.json()
    except Exception as exc:
        print(f"  SKIP {name}: {type(exc).__name__}: {exc}")
        return
    save(name, payload)


def main() -> int:
    print(f"Recording fixtures for {TICKER}...")

    record(
        f"yahoo_{TICKER.lower()}_ok.json",
        f"https://query1.finance.yahoo.com/v8/finance/chart/{TICKER}",
        {"range": "1d", "interval": "1d"},
    )
    record(
        "yahoo_unknown_ticker.json",
        "https://query1.finance.yahoo.com/v8/finance/chart/NOTAREALTICKERXYZ",
        {"range": "1d", "interval": "1d"},
    )

    av_key = os.environ.get("ALPHAVANTAGE_API_KEY")
    if av_key:
        record(
            f"alpha_vantage_{TICKER.lower()}_ok.json",
            "https://www.alphavantage.co/query",
            {"function": "GLOBAL_QUOTE", "symbol": TICKER, "apikey": av_key},
        )
    else:
        print("  SKIP alpha_vantage: ALPHAVANTAGE_API_KEY not set")

    finnhub_key = os.environ.get("FINNHUB_API_KEY")
    if finnhub_key:
        record(
            f"finnhub_{TICKER.lower()}_ok.json",
            "https://finnhub.io/api/v1/quote",
            {"symbol": TICKER, "token": finnhub_key},
        )
        record(
            "finnhub_unknown_ticker.json",
            "https://finnhub.io/api/v1/quote",
            {"symbol": "NOTAREALTICKERXYZ", "token": finnhub_key},
        )
    else:
        print("  SKIP finnhub: FINNHUB_API_KEY not set")

    print(
        "\nDone. Update fixtures/README.md provenance and the expected values in\n"
        "tests/test_sources.py to match the new recordings."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
