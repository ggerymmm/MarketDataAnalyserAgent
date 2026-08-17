"""Core data structures shared across the agent.

Everything here is a plain dataclass so it serialises cleanly into `run.json`
without a schema library in the loop.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum


class FailureKind(str, Enum):
    """Why a source call did not yield usable data.

    The distinction matters: `RATE_LIMITED` and `MISSING_FIELD` both arrive as
    HTTP 200, so classifying on status code alone would silently treat an error
    envelope as a price.
    """

    NONE = "none"
    TIMEOUT = "timeout"
    HTTP_ERROR = "http_error"
    RATE_LIMITED = "rate_limited"
    MISSING_FIELD = "missing_field"
    PARSE_ERROR = "parse_error"
    AUTH_ERROR = "auth_error"
    NETWORK_ERROR = "network_error"
    NOT_CONFIGURED = "not_configured"


class Action(str, Enum):
    """The moves available to the reasoning step."""

    QUERY_SOURCE = "query_source"
    RETRY_SOURCE = "retry_source"
    ACCEPT = "accept"
    STOP = "stop"


class Band(str, Enum):
    """How far apart two sources are on the same field."""

    AGREE = "agree"
    MINOR = "minor"
    MATERIAL = "material"


# Fields we try to collect from every source. Coverage is measured against this
# tuple, so adding one here immediately shows up as reduced coverage everywhere.
QUOTE_FIELDS: tuple[str, ...] = (
    "price",
    "previous_close",
    "open",
    "day_high",
    "day_low",
    "volume",
    "currency",
    "as_of",
)

# The subset without which a quote is not worth having.
#
# Deliberately excludes `currency`: neither Alpha Vantage's GLOBAL_QUOTE nor
# Finnhub's /quote returns one, so requiring it would mark two of three sources
# permanently unusable. Missing currency shows up as reduced coverage instead,
# which is the accurate signal — and we do not guess it, because inferring "USD"
# from a US-looking ticker is the kind of silent assumption this agent exists to
# avoid.
CORE_QUOTE_FIELDS: tuple[str, ...] = ("price", "as_of")


@dataclass
class Quote:
    """A normalised quote. Every field is optional because free tiers differ
    wildly in what they return, and 'partial' is a state the agent reasons about
    rather than an error."""

    ticker: str
    price: float | None = None
    previous_close: float | None = None
    open: float | None = None
    day_high: float | None = None
    day_low: float | None = None
    volume: int | None = None
    currency: str | None = None
    as_of: datetime | None = None

    def present_fields(self) -> tuple[str, ...]:
        return tuple(f for f in QUOTE_FIELDS if getattr(self, f) is not None)

    def missing_fields(self) -> tuple[str, ...]:
        return tuple(f for f in QUOTE_FIELDS if getattr(self, f) is None)

    def coverage(self) -> float:
        """Fraction of tracked fields populated, 0.0-1.0."""
        return len(self.present_fields()) / len(QUOTE_FIELDS)

    def has_core(self) -> bool:
        return all(getattr(self, f) is not None for f in CORE_QUOTE_FIELDS)


@dataclass
class SourceResult:
    """The outcome of one call to one source — success or failure.

    A failure is a first-class result, not an exception: the agent needs to
    reason about it, and the cost of the attempt was still incurred.
    """

    source: str
    ok: bool
    latency_s: float
    attempt: int = 1
    quote: Quote | None = None
    failure: FailureKind = FailureKind.NONE
    failure_detail: str | None = None
    http_status: int | None = None
    cost_gbp: Decimal = Decimal("0")
    trust_prior: float = 0.0
    injected_faults: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        """Succeeded *and* carries the fields we cannot do without."""
        return self.ok and self.quote is not None and self.quote.has_core()


@dataclass
class LlmUsage:
    """Token usage for one Claude call, split by billing tier.

    `input_tokens` is only the *uncached remainder* — the cache fields are
    additional input, not a subset. Summing them is what makes the token total
    honest.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    @property
    def total_input(self) -> int:
        return (
            self.input_tokens
            + self.cache_creation_input_tokens
            + self.cache_read_input_tokens
        )

    @property
    def total(self) -> int:
        return self.total_input + self.output_tokens

    def __add__(self, other: "LlmUsage") -> "LlmUsage":
        return LlmUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_creation_input_tokens=(
                self.cache_creation_input_tokens + other.cache_creation_input_tokens
            ),
            cache_read_input_tokens=(
                self.cache_read_input_tokens + other.cache_read_input_tokens
            ),
        )


@dataclass
class Discrepancy:
    """A measured disagreement between two sources on one field."""

    field_name: str
    source_a: str
    source_b: str
    value_a: float
    value_b: float
    divergence_bps: float
    band: Band


@dataclass
class Decision:
    """One decision by the reasoning step, with the evidence it saw and what it
    cost. This is the audit trail the brief asks for."""

    iteration: int
    action: Action
    target: str | None
    rationale: str
    confidence: float
    trusted_source: str | None
    trusted_price: float | None
    caveats: list[str]
    usage: LlmUsage
    cost_gbp: Decimal
    model: str
    latency_s: float
    evidence_digest: dict
    budget_after: dict
    stop_reason: str | None = None
    fallback_model_used: str | None = None


@dataclass
class RunReport:
    """Everything one run produced. Serialised to `run.json` verbatim."""

    ticker: str
    started_at: str
    finished_at: str
    duration_s: float

    # "accepted" | "stopped" | "budget_exhausted" | "error"
    terminated_because: str
    termination_detail: str | None

    #: The answer, when one was reached. None if the run stopped without one.
    answer: dict | None

    # Distinct questions, both worth reporting:
    #   within_budget      — did the totals stay under every ceiling?
    #   budget_bound_run   — did a ceiling end the run early?
    # The gate exists to keep the first True even when the second is True.
    within_budget: bool
    budget_bound_run: bool
    binding_ceiling: str | None

    headroom: dict
    cost: dict
    decisions: list[Decision] = field(default_factory=list)
    results: list[SourceResult] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    skipped_sources: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    config_summary: dict = field(default_factory=dict)


@dataclass
class FxRate:
    """USD->GBP rate used to convert LLM spend into pounds.

    `live` is False when the lookup failed and the configured fallback was
    used — recorded so a reader can tell a measured cost from an estimated one.
    """

    pair: str
    rate: Decimal
    live: bool
    as_of: str
    source: str
    note: str | None = None
