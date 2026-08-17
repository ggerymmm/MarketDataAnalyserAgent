"""Source registry and construction.

A source that cannot be configured (missing API key, missing optional dependency)
is *skipped with a recorded reason* rather than crashing the run or silently
vanishing. The reason ends up in the report, so "only two sources were consulted"
is always explained.
"""

from __future__ import annotations

from ..config import RunConfig
from .base import Source, SourceNotConfigured

__all__ = ["Source", "SourceNotConfigured", "build_sources", "available_source_names"]


def available_source_names() -> tuple[str, ...]:
    return ("yahoo", "finnhub", "alpha_vantage", "yfinance")


def _construct(run_config: RunConfig, name: str) -> Source:
    if run_config.offline:
        from .replay import build_offline_source

        # yfinance shares yahoo's fixture — same upstream data.
        return build_offline_source(
            run_config, "yahoo" if name == "yfinance" else name
        )

    if name == "yahoo":
        from .yahoo import YahooSource

        return YahooSource(run_config)
    if name == "yfinance":
        from .yfinance_adapter import YFinanceSource

        return YFinanceSource(run_config)
    if name == "finnhub":
        from .finnhub import FinnhubSource

        return FinnhubSource(run_config)
    if name == "alpha_vantage":
        from .alpha_vantage import AlphaVantageSource

        return AlphaVantageSource(run_config)

    raise ValueError(
        f"unknown source '{name}' — available: {', '.join(available_source_names())}"
    )


def build_sources(
    run_config: RunConfig,
) -> tuple[dict[str, Source], list[dict[str, str]]]:
    """Build the requested sources.

    Returns `(sources_by_name, skipped)` where each `skipped` entry records the
    source and why it was unavailable.
    """
    sources: dict[str, Source] = {}
    skipped: list[dict[str, str]] = []

    for name in run_config.sources:
        try:
            source = _construct(run_config, name)
        except SourceNotConfigured as exc:
            skipped.append({"source": name, "reason": str(exc)})
            continue
        except Exception as exc:
            skipped.append(
                {"source": name, "reason": f"{type(exc).__name__}: {exc}"}
            )
            continue
        # yfinance registers under the `yahoo` spec, so key by the spec name to
        # keep costs and trust priors consistent.
        sources[source.name] = source

    return sources, skipped
