"""The `Source` contract, plus the shared machinery every source inherits.

Two things live here rather than in each source:

1. **Failures never propagate as exceptions.** `fetch()` always returns a
   `SourceResult`. A timeout is a fact the agent must reason about, not an error
   that unwinds the run.

2. **Fault injection.** Applied uniformly in `fetch()` so `--inject-latency
   yahoo:6` behaves identically whichever source it names, and — importantly —
   so injection triggers *the same handling code path a real failure takes*. The
   trigger is synthetic; the handling is not.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from decimal import Decimal
from typing import Any

import requests

from ..config import SOURCE_SPECS, RunConfig, SourceSpec
from ..models import FailureKind, Quote, SourceResult


class SourceNotConfigured(Exception):
    """Raised at construction when a required API key is absent."""


class Source(ABC):
    """One market data provider."""

    #: key into config.SOURCE_SPECS
    name: str = ""

    def __init__(self, run_config: RunConfig) -> None:
        self.run_config = run_config
        self.spec: SourceSpec = SOURCE_SPECS[self.name]
        self.session = requests.Session()
        self.session.headers.update(
            {
                # Yahoo's endpoint 403s a bare python-requests UA.
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json",
            }
        )

    # ------------------------------------------------------------ subclass API
    @abstractmethod
    def _request(self, ticker: str) -> tuple[Any, int | None]:
        """Perform the HTTP call. Return `(payload, http_status)`.

        Should raise `requests` exceptions freely — `fetch()` classifies them.
        """

    @abstractmethod
    def _parse(self, payload: Any, ticker: str) -> Quote:
        """Turn a successful payload into a `Quote`.

        Raise `ProviderError` for an error envelope returned at HTTP 200.
        """

    # ---------------------------------------------------------------- metadata
    @property
    def cost_gbp(self) -> Decimal:
        return self.run_config.cost_for(self.name)

    @property
    def timeout_s(self) -> float:
        return self.spec.timeout_s

    @property
    def trust_prior(self) -> float:
        return self.spec.trust_prior

    # ------------------------------------------------------------------- fetch
    def fetch(self, ticker: str, attempt: int = 1) -> SourceResult:
        """Fetch a quote. Always returns a result; never raises."""
        injected: list[str] = []
        started = time.perf_counter()

        def result(
            ok: bool,
            quote: Quote | None = None,
            failure: FailureKind = FailureKind.NONE,
            detail: str | None = None,
            status: int | None = None,
        ) -> SourceResult:
            return SourceResult(
                source=self.name,
                ok=ok,
                quote=quote,
                failure=failure,
                failure_detail=detail,
                http_status=status,
                latency_s=round(time.perf_counter() - started, 3),
                attempt=attempt,
                cost_gbp=self.cost_gbp,
                trust_prior=self.trust_prior,
                injected_faults=injected,
            )

        # --- injected rate limit: short-circuit before spending a real call
        if self.name in self.run_config.inject_rate_limit:
            injected.append("rate_limit")
            return result(
                ok=False,
                failure=FailureKind.RATE_LIMITED,
                detail="injected quota exhaustion",
                status=200,
            )

        # --- injected latency
        delay = self.run_config.inject_latency.get(self.name)
        if delay is not None:
            injected.append(f"latency={delay}s")
            # Sleep only as long as we would really have waited. If the injected
            # delay meets or exceeds the timeout, this *is* a timeout: report it
            # as one and skip the HTTP call, exactly as a real socket timeout
            # would leave us with no payload but a spent call.
            time.sleep(min(delay, self.timeout_s))
            if delay >= self.timeout_s:
                return result(
                    ok=False,
                    failure=FailureKind.TIMEOUT,
                    detail=(
                        f"injected latency {delay}s exceeded the "
                        f"{self.timeout_s}s timeout"
                    ),
                )

        # --- real call
        try:
            payload, status = self._request(ticker)
        except requests.exceptions.Timeout:
            return result(
                ok=False,
                failure=FailureKind.TIMEOUT,
                detail=f"no response within {self.timeout_s}s",
            )
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            failure = FailureKind.HTTP_ERROR
            if status == 429:
                failure = FailureKind.RATE_LIMITED
            elif status in (401, 403):
                failure = FailureKind.AUTH_ERROR
            return result(ok=False, failure=failure, detail=str(exc), status=status)
        except requests.exceptions.RequestException as exc:
            return result(
                ok=False,
                failure=FailureKind.NETWORK_ERROR,
                detail=f"{type(exc).__name__}: {exc}",
            )

        # --- parse
        try:
            quote = self._parse(payload, ticker)
        except ProviderError as exc:
            return result(
                ok=False, failure=exc.kind, detail=str(exc), status=status
            )
        except Exception as exc:
            return result(
                ok=False,
                failure=FailureKind.PARSE_ERROR,
                detail=f"{type(exc).__name__}: {exc}",
                status=status,
            )

        quote = self._apply_data_injections(quote, injected)

        # A 200 with no usable price is a failure, not a partial success — the
        # agent cannot value a quote without a price.
        if not quote.has_core():
            return result(
                ok=False,
                quote=quote,
                failure=FailureKind.MISSING_FIELD,
                detail=(
                    "response lacked required field(s): "
                    + ", ".join(f for f in ("price", "as_of") if getattr(quote, f) is None)
                ),
                status=status,
            )

        return result(ok=True, quote=quote, status=status)

    # -------------------------------------------------------------- injections
    def _apply_data_injections(self, quote: Quote, injected: list[str]) -> Quote:
        """Apply skew / field-removal injections to a parsed quote."""
        skew_bps = self.run_config.inject_price_skew.get(self.name)
        if skew_bps is not None and quote.price is not None:
            injected.append(f"price_skew={skew_bps}bps")
            quote.price = round(quote.price * (1 + skew_bps / 10_000.0), 4)

        drop = self.run_config.inject_missing_field.get(self.name)
        if drop:
            injected.append(f"missing_field={drop}")
            setattr(quote, drop, None)

        return quote


class ProviderError(Exception):
    """An error the provider reported inside an otherwise-200 response.

    Alpha Vantage in particular returns quota and key errors as HTTP 200 with a
    `Note` / `Information` body, so status code alone cannot classify a result.
    """

    def __init__(self, message: str, kind: FailureKind = FailureKind.PARSE_ERROR):
        super().__init__(message)
        self.kind = kind
