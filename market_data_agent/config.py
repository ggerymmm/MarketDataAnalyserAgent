"""Configuration: budgets, pricing, trust priors, thresholds.

Every number the agent's behaviour depends on lives here so the README can
point at one file, and so a reviewer can change a threshold without reading the
logic.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = PROJECT_ROOT / "fixtures"
DEFAULT_OUT_DIR = PROJECT_ROOT / "out"


# --------------------------------------------------------------------------
# .env loading
# --------------------------------------------------------------------------
def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader.

    Hand-rolled rather than depending on python-dotenv: it is ~15 lines and one
    fewer install step for whoever runs this. Existing environment variables
    always win, so `MAX_COST_GBP=0.01 python -m market_data_agent` overrides the
    file.
    """
    env_path = path or (PROJECT_ROOT / ".env")
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env_decimal(name: str, default: Decimal) -> Decimal:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return Decimal(raw)
    except Exception:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# --------------------------------------------------------------------------
# LLM pricing — Claude Opus 5, USD per million tokens
# --------------------------------------------------------------------------
MODEL = "claude-opus-5"

USD_PER_MTOK_INPUT = Decimal("5.00")
USD_PER_MTOK_OUTPUT = Decimal("25.00")

# Prompt-cache multipliers applied to the *input* rate.
CACHE_WRITE_MULTIPLIER = Decimal("1.25")  # 5-minute TTL  -> $6.25/MTok
CACHE_READ_MULTIPLIER = Decimal("0.10")  # cache hit     -> $0.50/MTok

USD_PER_MTOK_CACHE_WRITE = USD_PER_MTOK_INPUT * CACHE_WRITE_MULTIPLIER
USD_PER_MTOK_CACHE_READ = USD_PER_MTOK_INPUT * CACHE_READ_MULTIPLIER

# Token reserve used by the pre-action budget gate. Before each Claude call the
# ledger asks "if the next call costs about this much, do I still fit under every
# ceiling?" and stops short if not.
#
# Split across billing tiers rather than expressed as one number, because the
# tiers differ by 50x ($0.50/Mtok cached input vs $25/Mtok output). A flat
# reserve priced at the output rate would be so pessimistic it would halt a
# normal run after two decisions.
#
# Calibrated against measured usage on this prompt: a steady-state decision runs
# ~480 uncached input + ~2,410 cached input + ~105 output. The cached figure is
# the system rubric, which is stable after the first call. Output is given ~5x
# headroom because thinking is on by default on Opus 5 and counts toward it.
#
# The first call of a run is more expensive than this (it writes the cache at
# 1.25x instead of reading it at 0.1x), but that call happens when nothing has
# been spent yet, so it always fits — the reserve only needs to model the
# steady state it actually gates.
RESERVE_UNCACHED_INPUT_TOKENS = 600
RESERVE_CACHE_READ_TOKENS = 2600
RESERVE_OUTPUT_TOKENS = 500
LLM_CALL_TOKEN_RESERVE = (
    RESERVE_UNCACHED_INPUT_TOKENS
    + RESERVE_CACHE_READ_TOKENS
    + RESERVE_OUTPUT_TOKENS
)

# max_tokens per decision call. Thinking is on by default on Opus 5 and counts
# against this, so it needs slack beyond the JSON payload itself.
LLM_MAX_TOKENS = 4096

# Per-request timeout for a decision call.
#
# This exists to bound wall-clock overshoot. Unlike calls, tokens, and money —
# which the gate can refuse before they are spent — elapsed time cannot be
# un-spent: a decision that takes 5s against a 1s remaining budget has already
# overshot by the time it returns. Deriving the request timeout from the
# remaining wall clock caps how far a single in-flight call can push past the
# ceiling. The floor stops a nearly-exhausted budget from setting an absurd
# sub-second timeout that would fail every call.
LLM_REQUEST_TIMEOUT_S = 60.0
LLM_REQUEST_TIMEOUT_FLOOR_S = 15.0

# Reasoning effort. Many small decisions, latency-sensitive -> low.
LLM_EFFORT = "low"

# Opt into server-side refusal fallback. Market data is not a refusal-prone
# domain, but the guard costs nothing when it never fires.
ENABLE_REFUSAL_FALLBACK = os.environ.get("ENABLE_REFUSAL_FALLBACK", "1") != "0"


# --------------------------------------------------------------------------
# Data sources
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class SourceSpec:
    name: str
    trust_prior: float
    timeout_s: float
    free_cost_gbp: Decimal
    # Illustrative per-call rate, NOT a vendor quote. Exists so
    # `--pricing-profile premium` produces a non-zero data cost and proves the
    # accounting path is live rather than hardcoded to zero.
    premium_cost_gbp: Decimal
    quota: str
    api_key_env: str | None
    rationale: str


SOURCE_SPECS: dict[str, SourceSpec] = {
    "yahoo": SourceSpec(
        name="yahoo",
        trust_prior=0.90,
        timeout_s=4.0,
        free_cost_gbp=Decimal("0"),
        premium_cost_gbp=Decimal("0.0002"),
        quota="unmetered but unofficial; throttles aggressively under load",
        api_key_env=None,
        rationale=(
            "Highest prior: near-real-time regular-market price with the widest "
            "field coverage of the three. Discounted from 1.0 because it is an "
            "undocumented endpoint with no availability guarantee."
        ),
    ),
    "finnhub": SourceSpec(
        name="finnhub",
        trust_prior=0.85,
        timeout_s=4.0,
        free_cost_gbp=Decimal("0"),
        premium_cost_gbp=Decimal("0.0010"),
        quota="60 requests/minute (free tier)",
        api_key_env="FINNHUB_API_KEY",
        rationale=(
            "Documented commercial API with real-time US equity quotes on the "
            "free tier. Slightly below Yahoo only because it returns fewer "
            "fields (no volume)."
        ),
    ),
    "alpha_vantage": SourceSpec(
        name="alpha_vantage",
        trust_prior=0.70,
        timeout_s=6.0,
        free_cost_gbp=Decimal("0"),
        premium_cost_gbp=Decimal("0.0015"),
        quota="25 requests/day (free tier)",
        api_key_env="ALPHAVANTAGE_API_KEY",
        rationale=(
            "Lowest prior: GLOBAL_QUOTE on the free tier reports the last "
            "*settled* trading day, so intraday it is legitimately stale rather "
            "than wrong. The prior encodes that, so a disagreement with Yahoo "
            "mid-session is expected and should not be read as a data error."
        ),
    ),
    "replay": SourceSpec(
        name="replay",
        trust_prior=0.80,
        timeout_s=4.0,
        free_cost_gbp=Decimal("0"),
        premium_cost_gbp=Decimal("0.0005"),
        quota="n/a (local fixture)",
        api_key_env=None,
        rationale="Deterministic fixture source used for demo scenarios and tests.",
    ),
}

# Order the agent is told to prefer when it has no other signal.
DEFAULT_SOURCE_ORDER = ("yahoo", "finnhub", "alpha_vantage")


# --------------------------------------------------------------------------
# Validation thresholds
# --------------------------------------------------------------------------
# Divergence between two sources on the same field, in basis points
# (1 bp = 0.01%). Chosen so normal bid/ask and timestamp skew reads as
# agreement, while a genuine data error stands out.
AGREE_BPS = 25.0  # <= this: agreement
MATERIAL_BPS = 100.0  # >  this: material conflict, needs resolving
# between the two: minor conflict, usable with a caveat

# A quote older than this is stale. Set above 24h deliberately: over a weekend
# or holiday every honest source returns the last close, and flagging that as a
# failure would be wrong.
STALENESS_HOURS = 26.0

# Cap on retries of a single source within one run, so a flapping endpoint
# cannot drain the call budget on its own.
MAX_RETRIES_PER_SOURCE = 1


# --------------------------------------------------------------------------
# Budget
# --------------------------------------------------------------------------
@dataclass
class Budget:
    """Self-imposed ceilings. Whichever binds first ends the run.

    `max_api_calls` counts *data-source* calls only. FX and LLM calls are
    reported separately (see README) because conflating them would let an FX
    lookup silently consume the data budget.
    """

    max_api_calls: int = 8
    max_llm_tokens: int = 20_000
    max_cost_gbp: Decimal = Decimal("0.15")
    max_wall_clock_s: float = 60.0
    # Backstop against a reasoning loop that never chooses to stop.
    max_iterations: int = 12

    @classmethod
    def from_env(cls) -> "Budget":
        return cls(
            max_api_calls=_env_int("MAX_API_CALLS", 8),
            max_llm_tokens=_env_int("MAX_LLM_TOKENS", 20_000),
            max_cost_gbp=_env_decimal("MAX_COST_GBP", Decimal("0.15")),
            max_wall_clock_s=_env_float("MAX_WALL_CLOCK_S", 60.0),
            max_iterations=_env_int("MAX_ITERATIONS", 12),
        )


# --------------------------------------------------------------------------
# FX
# --------------------------------------------------------------------------
FX_URL = "https://api.frankfurter.dev/v1/latest?base=USD&symbols=GBP"
FX_TIMEOUT_S = 5.0
# Only used when the live lookup fails; the report marks the rate as non-live so
# an estimated cost is never mistaken for a measured one.
FALLBACK_USD_GBP = _env_decimal("FALLBACK_USD_GBP", Decimal("0.7875"))


@dataclass
class RunConfig:
    """Everything one invocation needs, assembled by the CLI."""

    ticker: str
    budget: Budget
    sources: tuple[str, ...] = DEFAULT_SOURCE_ORDER
    pricing_profile: str = "free"  # "free" | "premium"
    out_dir: Path = DEFAULT_OUT_DIR
    inject_latency: dict[str, float] = field(default_factory=dict)
    inject_missing_field: dict[str, str] = field(default_factory=dict)
    inject_price_skew: dict[str, float] = field(default_factory=dict)
    inject_rate_limit: tuple[str, ...] = ()
    scenario: str | None = None
    no_html: bool = False
    verbose: bool = False
    # Replay recorded fixtures instead of calling providers. Keeps demo
    # rehearsals off the Alpha Vantage day-quota. Claude is still called for
    # real — only the market data is replayed.
    offline: bool = False

    def cost_for(self, source: str) -> Decimal:
        spec = SOURCE_SPECS[source]
        return (
            spec.premium_cost_gbp
            if self.pricing_profile == "premium"
            else spec.free_cost_gbp
        )
