"""Command-line entry point.

Also home to the demo scenario presets. They exist so the four behaviours the
brief asks to see — a clean run, a conflict, a degraded source, a budget stop —
are reproducible on demand instead of dependent on a provider misbehaving while
the camera is rolling. The presets only *trigger* those conditions; the handling
they exercise is the same code a real failure hits.
"""

from __future__ import annotations

import argparse
import os
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import config
from .agent import Agent
from .config import Budget, RunConfig
from .reporting import render_terminal, write_html, write_json

EXIT_ACCEPTED = 0
EXIT_ERROR = 1
EXIT_STOPPED = 2
EXIT_BUDGET = 3

_EXIT_CODES = {
    "accepted": EXIT_ACCEPTED,
    "stopped": EXIT_STOPPED,
    "budget_exhausted": EXIT_BUDGET,
    "error": EXIT_ERROR,
}


#: Demo presets. Each is a partial set of CLI defaults; explicit flags still win.
SCENARIOS: dict[str, dict] = {
    "clean": {
        "description": "All sources healthy. Two agree, Alpha Vantage lags by "
        "~92bps because its free tier reports the last settled close.",
        "overrides": {},
    },
    "conflict": {
        "description": "A source is skewed 400bps into material-conflict "
        "territory. The agent must decide which to trust, or spend a call "
        "breaking the tie.",
        "overrides": {"inject_price_skew": {"finnhub": 400.0}},
    },
    "degraded": {
        "description": "Finnhub times out and Alpha Vantage returns a quote "
        "with no price. Exercises retry-vs-failover and partial-data handling.",
        "overrides": {
            "inject_latency": {"finnhub": 5.0},
            "inject_missing_field": {"alpha_vantage": "price"},
        },
    },
    # Two budget scenarios, because a budget can end a run two different ways
    # and both are worth showing.
    "budget-adapt": {
        "description": "Only one data-source call is allowed. The agent adapts "
        "— it answers from a single uncorroborated source and says so in the "
        "caveats, rather than overspending or giving up.",
        "overrides": {"budget": {"max_api_calls": 1}},
    },
    "budget-halt": {
        "description": "The token ceiling is set below what the run needs. The "
        "pre-action gate refuses the next decision mid-run, so the agent halts "
        "with no answer and the report names the ceiling that bound it.",
        "overrides": {"budget": {"max_llm_tokens": 8000}},
    },
}


def _parse_pairs(values: list[str] | None, cast, flag: str) -> dict:
    """Parse repeatable `SOURCE:VALUE` flags."""
    out: dict = {}
    for raw in values or []:
        if ":" not in raw:
            raise SystemExit(
                f"{flag} expects SOURCE:VALUE (e.g. {flag} finnhub:5), got '{raw}'"
            )
        source, _, value = raw.partition(":")
        source = source.strip()
        try:
            out[source] = cast(value.strip())
        except (ValueError, InvalidOperation) as exc:
            raise SystemExit(f"{flag}: could not parse '{value}' — {exc}") from exc
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m market_data_agent",
        description=(
            "Source and validate market data for an equity ticker under a "
            "self-imposed budget, then report what the run actually cost."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Demo scenarios:\n"
        + "\n".join(
            f"  {name:<10} {spec['description']}" for name, spec in SCENARIOS.items()
        ),
    )

    parser.add_argument("--ticker", "-t", default="AAPL", help="equity ticker (default: AAPL)")
    parser.add_argument(
        "--sources",
        default=",".join(config.DEFAULT_SOURCE_ORDER),
        help="comma-separated source list, in preference order "
        f"(available: yahoo, finnhub, alpha_vantage, yfinance; "
        f"default: {','.join(config.DEFAULT_SOURCE_ORDER)})",
    )
    parser.add_argument(
        "--scenario",
        choices=sorted(SCENARIOS),
        help="apply a demo preset (explicit flags override it)",
    )

    budget = parser.add_argument_group("budget ceilings (whichever binds first wins)")
    budget.add_argument("--max-api-calls", type=int, help="data-source calls (default: 8)")
    budget.add_argument("--max-llm-tokens", type=int, help="total LLM tokens (default: 20000)")
    budget.add_argument("--max-cost-gbp", type=Decimal, help="total spend in GBP (default: 0.15)")
    budget.add_argument("--max-wall-clock", type=float, dest="max_wall_clock_s", help="seconds (default: 60)")
    budget.add_argument("--max-iterations", type=int, help="reasoning-loop backstop (default: 12)")

    faults = parser.add_argument_group(
        "fault injection (triggers the same handling path a real failure takes)"
    )
    faults.add_argument("--inject-latency", action="append", metavar="SOURCE:SECONDS")
    faults.add_argument("--inject-missing-field", action="append", metavar="SOURCE:FIELD")
    faults.add_argument("--inject-price-skew", action="append", metavar="SOURCE:BPS")
    faults.add_argument("--inject-rate-limit", action="append", metavar="SOURCE")

    output = parser.add_argument_group("output")
    output.add_argument(
        "--pricing-profile",
        choices=("free", "premium"),
        default="free",
        help="'free' = real cost of the free tiers (£0.00). 'premium' applies "
        "illustrative per-call rates to show the accounting is live.",
    )
    output.add_argument("--out-dir", type=Path, default=config.DEFAULT_OUT_DIR)
    output.add_argument("--no-html", action="store_true", help="skip report.html")
    output.add_argument(
        "--offline",
        action="store_true",
        help="replay recorded fixtures instead of calling providers "
        "(Claude is still called for real)",
    )
    output.add_argument("--verbose", "-v", action="store_true", help="stream decisions as they happen")

    return parser


def build_run_config(args: argparse.Namespace) -> RunConfig:
    scenario = SCENARIOS.get(args.scenario or "", {}).get("overrides", {})

    budget = Budget.from_env()
    for key, value in (scenario.get("budget") or {}).items():
        setattr(budget, key, value)
    # Explicit flags override both env and scenario.
    for attr in (
        "max_api_calls",
        "max_llm_tokens",
        "max_cost_gbp",
        "max_wall_clock_s",
        "max_iterations",
    ):
        value = getattr(args, attr, None)
        if value is not None:
            setattr(budget, attr, value)

    def merged(name: str, parsed: dict) -> dict:
        base = dict(scenario.get(name) or {})
        base.update(parsed)
        return base

    return RunConfig(
        ticker=args.ticker.strip().upper(),
        budget=budget,
        sources=tuple(s.strip() for s in args.sources.split(",") if s.strip()),
        pricing_profile=args.pricing_profile,
        out_dir=args.out_dir,
        inject_latency=merged(
            "inject_latency", _parse_pairs(args.inject_latency, float, "--inject-latency")
        ),
        inject_missing_field=merged(
            "inject_missing_field",
            _parse_pairs(args.inject_missing_field, str, "--inject-missing-field"),
        ),
        inject_price_skew=merged(
            "inject_price_skew",
            _parse_pairs(args.inject_price_skew, float, "--inject-price-skew"),
        ),
        inject_rate_limit=tuple(
            list(scenario.get("inject_rate_limit") or ())
            + [s.strip() for s in (args.inject_rate_limit or [])]
        ),
        scenario=args.scenario,
        no_html=args.no_html,
        verbose=args.verbose,
        offline=args.offline,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config.load_dotenv()

    # Fail fast and actionably. Every decision this agent makes runs on Claude,
    # so there is no degraded mode worth starting.
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print(
            "ANTHROPIC_API_KEY is not set.\n\n"
            "This agent's decisions are made by Claude — which source to query "
            "next, whether to trust a conflicting value, when to stop — so it "
            "cannot run without a key.\n\n"
            "  cp .env.example .env    # then add your key\n"
            "  # or: export ANTHROPIC_API_KEY=sk-ant-...\n",
            file=sys.stderr,
        )
        return EXIT_ERROR

    run_config = build_run_config(args)

    if run_config.scenario:
        print(f"scenario '{run_config.scenario}': {SCENARIOS[run_config.scenario]['description']}")
    if run_config.verbose:
        print(f"resolving {run_config.ticker} across {', '.join(run_config.sources)}...")

    report = Agent(run_config).run()

    render_terminal(report)

    json_path = write_json(report, run_config.out_dir)
    written = [json_path]
    if not run_config.no_html:
        written.append(write_html(report, run_config.out_dir))
    print("  " + "\n  ".join(f"wrote {p}" for p in written))
    print()

    return _EXIT_CODES.get(report.terminated_because, EXIT_ERROR)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
