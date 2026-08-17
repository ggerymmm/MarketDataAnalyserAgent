"""The orchestrator: run the decide -> gate -> act loop until something ends it.

Four things can end a run, and all four are recorded rather than raised:

- Claude chooses `accept` (an answer) or `stop` (no answer available)
- a budget ceiling refuses the next action
- the iteration backstop trips
- Claude becomes unreachable

Only the last is a failure. A budget-exhausted run is a *successful*
demonstration of the budget working, and the report says so explicitly rather
than looking like a crash.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

from . import config, fx, validation
from .ledger import BudgetExhausted, CostLedger, present_money
from .models import Action, Decision, RunReport, SourceResult
from .reasoning import Reasoner, ReasoningUnavailable
from .sources import build_sources
from .validation import Evidence


class Agent:
    def __init__(
        self,
        run_config: config.RunConfig,
        now_fn: Callable[[], datetime] | None = None,
        reasoner_factory: Callable[[CostLedger, bool], Reasoner] | None = None,
    ) -> None:
        self.cfg = run_config
        # Injectable so tests are deterministic instead of clock-dependent.
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._reasoner_factory = reasoner_factory or (
            lambda ledger, verbose: Reasoner(ledger, verbose=verbose)
        )

        self.results: list[SourceResult] = []
        self.decisions: list[Decision] = []
        self.notes: list[str] = []
        self.skipped: list[dict] = []
        #: Refused actions, fed back into the next prompt so the model can
        #: correct course instead of repeating an impossible request.
        self.rejections: list[str] = []
        #: Set from BudgetExhausted.ceiling when a ceiling ends the run.
        self.binding_ceiling: str | None = None

    # ------------------------------------------------------------------- run
    def run(self) -> RunReport:
        started_at = self._now()

        sources, self.skipped = build_sources(self.cfg)
        for entry in self.skipped:
            self.notes.append(
                f"source '{entry['source']}' unavailable: {entry['reason']}"
            )

        # FX first: every GBP figure downstream depends on it, and resolving it
        # up front means the rate is fixed for the whole run rather than drifting
        # between decisions.
        rate = fx.fetch_usd_gbp()
        if not rate.live:
            self.notes.append(rate.note or "FX rate is a fallback, not live")

        ledger = CostLedger(budget=self.cfg.budget, fx=rate)
        ledger.start()
        ledger.record_fx()

        if not sources:
            return self._report(
                started_at,
                ledger,
                self._assess(sources),
                "error",
                "no data sources could be configured — check API keys in .env",
            )

        try:
            reasoner = self._reasoner_factory(ledger, self.cfg.verbose)
        except ReasoningUnavailable as exc:
            return self._report(
                started_at, ledger, self._assess(sources), "error", str(exc)
            )

        terminated_because = "error"
        detail: str | None = None
        evidence = self._assess(sources)

        while True:
            evidence = self._assess(sources)

            # --- can we afford to think?
            # Gate before incrementing, so `max_iterations=N` permits N
            # decisions rather than N-1.
            try:
                ledger.gate_llm()
            except BudgetExhausted as exc:
                terminated_because = "budget_exhausted"
                detail = str(exc)
                self.binding_ceiling = exc.ceiling
                break

            ledger.iterations += 1

            # --- think
            try:
                decision = reasoner.decide(
                    evidence,
                    self.decisions,
                    ledger.iterations,
                    rejections=tuple(self.rejections),
                )
            except ReasoningUnavailable as exc:
                terminated_because = "error"
                detail = str(exc)
                break

            self.decisions.append(decision)
            self._log(decision)

            if decision.action is Action.ACCEPT:
                terminated_because = "accepted"
                detail = decision.rationale
                break
            if decision.action is Action.STOP:
                terminated_because = "stopped"
                detail = decision.rationale
                break

            # --- validate the target before spending on it
            target = (decision.target or "").strip()
            problem = self._target_problem(target, sources, evidence, decision.action)
            if problem:
                # Decline it, and tell Claude why on the next turn. Logging the
                # objection without feeding it back would let the model repeat
                # the same impossible request until the iteration backstop
                # tripped, burning a decision's tokens each time.
                message = (
                    f"Your iteration-{decision.iteration} request to "
                    f"{decision.action.value} '{target}' was refused: {problem}"
                )
                self.rejections.append(message)
                self.notes.append(
                    f"iteration {decision.iteration}: declined "
                    f"{decision.action.value} '{target}' — {problem}"
                )
                continue

            # --- can we afford to act?
            source = sources[target]
            try:
                ledger.gate_data_source(target, source.cost_gbp)
            except BudgetExhausted as exc:
                terminated_because = "budget_exhausted"
                detail = str(exc)
                self.binding_ceiling = exc.ceiling
                break

            # --- act
            attempt = sum(1 for r in self.results if r.source == target) + 1
            result = source.fetch(self.cfg.ticker, attempt=attempt)
            ledger.record_data_source(result)
            self.results.append(result)
            self._log_result(result)

        self.notes.extend(getattr(reasoner, "notes", []))
        evidence = self._assess(sources)
        return self._report(started_at, ledger, evidence, terminated_because, detail)

    # -------------------------------------------------------------- internals
    def _source_names(self, sources: dict) -> tuple[str, ...]:
        return tuple(sources.keys())

    def _assess(self, sources: dict) -> Evidence:
        return validation.assess(
            self.results,
            ticker=self.cfg.ticker,
            all_sources=self._source_names(sources),
            now=self._now(),
        )

    def _target_problem(
        self,
        target: str,
        sources: dict,
        evidence: Evidence,
        action: Action,
    ) -> str | None:
        """Why this target cannot be actioned, or None if it can."""
        if not target:
            return f"{action.value} requires a target source"
        if target not in sources:
            return (
                f"unknown or unconfigured source; available: "
                f"{', '.join(sorted(sources))}"
            )
        if action is Action.QUERY_SOURCE and target not in evidence.unqueried_sources:
            return "already queried — use retry_source to re-attempt it"
        if action is Action.RETRY_SOURCE and target not in evidence.retryable_sources:
            return (
                "not retryable: it either succeeded, failed permanently, or has "
                "already used its retry budget"
            )
        return None

    def _log(self, decision: Decision) -> None:
        if not self.cfg.verbose:
            return
        target = f" -> {decision.target}" if decision.target else ""
        print(
            f"  [{decision.iteration}] {decision.action.value}{target} "
            f"(confidence {decision.confidence:.2f}, "
            f"£{present_money(decision.cost_gbp)}, {decision.usage.total} tok)"
        )
        print(f"      {decision.rationale}")

    def _log_result(self, result: SourceResult) -> None:
        if not self.cfg.verbose:
            return
        if result.ok:
            price = result.quote.price if result.quote else None
            print(f"      {result.source}: {price} in {result.latency_s}s")
        else:
            print(
                f"      {result.source}: FAILED {result.failure.value} "
                f"in {result.latency_s}s — {result.failure_detail}"
            )

    # ----------------------------------------------------------------- report
    def _answer(self, evidence: Evidence) -> dict | None:
        """Assemble the answer from the accepting decision."""
        accepting = next(
            (d for d in self.decisions if d.action is Action.ACCEPT), None
        )
        if accepting is None:
            return None

        price = accepting.trusted_price
        if price is None:
            price = evidence.consensus_price

        # Currency has to be sourced explicitly: only Yahoo returns one, so an
        # answer trusting Finnhub or Alpha Vantage has to borrow it — and say so,
        # rather than silently assuming USD.
        currency = None
        currency_from = None
        for view_source in [accepting.trusted_source] + [
            v.source for v in evidence.views
        ]:
            match = next(
                (
                    r
                    for r in self.results
                    if r.source == view_source and r.quote and r.quote.currency
                ),
                None,
            )
            if match and match.quote:
                currency = match.quote.currency
                currency_from = match.source
                break

        return {
            "ticker": self.cfg.ticker,
            "price": price,
            "currency": currency,
            "currency_from_source": currency_from,
            "trusted_source": accepting.trusted_source,
            "confidence": accepting.confidence,
            "caveats": accepting.caveats,
            "consensus_price": evidence.consensus_price,
            "consensus_basis": evidence.consensus_basis,
            "corroborating_sources": evidence.usable_count,
            "max_divergence_bps": round(evidence.max_divergence_bps, 1),
            "worst_band": evidence.worst_band.value,
        }

    def _report(
        self,
        started_at: datetime,
        ledger: CostLedger,
        evidence: Evidence,
        terminated_because: str,
        detail: str | None,
    ) -> RunReport:
        finished_at = self._now()
        headroom = ledger.headroom()

        # Did any total actually exceed its limit? Reported rather than assumed,
        # including for wall clock — where an overshoot is possible by nature (see
        # CostLedger.headroom) and hiding it would be dishonest. When wall clock
        # is the only breach, the note says so, since that is a different
        # situation from overspending money.
        breached = [
            name for name, entry in headroom.items() if entry["used"] > entry["limit"]
        ]
        within_budget = not breached
        if breached == ["wall_clock_s"]:
            self.notes.append(
                f"wall-clock ceiling overshot by "
                f"{headroom['wall_clock_s']['overshoot']}s: a request already in "
                "flight cannot be un-spent, so this ceiling bounds overshoot "
                "rather than preventing it. Spend ceilings were all respected."
            )

        return RunReport(
            ticker=self.cfg.ticker,
            started_at=started_at.isoformat(),
            finished_at=finished_at.isoformat(),
            duration_s=round((finished_at - started_at).total_seconds(), 3),
            terminated_because=terminated_because,
            termination_detail=detail,
            answer=self._answer(evidence),
            within_budget=within_budget,
            budget_bound_run=terminated_because == "budget_exhausted",
            binding_ceiling=self.binding_ceiling,
            headroom=headroom,
            cost=ledger.cost_breakdown(),
            decisions=self.decisions,
            results=self.results,
            evidence=evidence.to_digest(),
            skipped_sources=self.skipped,
            notes=self.notes,
            config_summary={
                "model": config.MODEL,
                "effort": config.LLM_EFFORT,
                "sources_requested": list(self.cfg.sources),
                "pricing_profile": self.cfg.pricing_profile,
                "offline": self.cfg.offline,
                "scenario": self.cfg.scenario,
                "budget": {
                    "max_api_calls": self.cfg.budget.max_api_calls,
                    "max_llm_tokens": self.cfg.budget.max_llm_tokens,
                    "max_cost_gbp": float(present_money(self.cfg.budget.max_cost_gbp)),
                    "max_wall_clock_s": self.cfg.budget.max_wall_clock_s,
                    "max_iterations": self.cfg.budget.max_iterations,
                },
                "thresholds": {
                    "agree_bps": config.AGREE_BPS,
                    "material_bps": config.MATERIAL_BPS,
                    "staleness_hours": config.STALENESS_HOURS,
                    "max_retries_per_source": config.MAX_RETRIES_PER_SOURCE,
                },
                "injected_faults": {
                    "latency": self.cfg.inject_latency,
                    "missing_field": self.cfg.inject_missing_field,
                    "price_skew": self.cfg.inject_price_skew,
                    "rate_limit": list(self.cfg.inject_rate_limit),
                },
            },
        )
