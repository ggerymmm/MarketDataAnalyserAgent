"""End-to-end orchestration tests.

Runs the real agent loop, the real sources (against recorded fixtures via
`--offline`), the real ledger and gate, and the real reporters. Only the Claude
call is stubbed — and the stub still books its token usage into the ledger, so
budget behaviour is exercised for real rather than approximated.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from market_data_agent.agent import Agent
from market_data_agent.config import Budget, RunConfig
from market_data_agent.ledger import CostLedger
from market_data_agent.models import Action, Decision, LlmUsage
from market_data_agent.reasoning import ReasoningUnavailable
from market_data_agent.reporting import to_jsonable, write_json
from market_data_agent.reporting.html_report import build_html

# Fixtures are dated 2026-08-17 16:09:25 UTC; anchor "now" just after them.
NOW = datetime(2026, 8, 17, 16, 30, tzinfo=timezone.utc)

# Roughly what a real decision costs, so token ceilings behave realistically.
STUB_USAGE = LlmUsage(input_tokens=1200, output_tokens=400)


class StubReasoner:
    """Replays a scripted sequence of decisions.

    Books usage into the ledger exactly as `Reasoner` does — without that, the
    budget gate would never see any LLM spend and the budget tests would prove
    nothing.
    """

    def __init__(self, ledger: CostLedger, script, usage: LlmUsage = STUB_USAGE):
        self.ledger = ledger
        self.script = list(script)
        self.usage = usage
        self.notes: list[str] = []
        self.seen_evidence: list[dict] = []
        self.seen_rejections: list[tuple[str, ...]] = []
        self.raise_on_call: Exception | None = None

    def decide(self, evidence, history, iteration, rejections=()) -> Decision:
        if self.raise_on_call:
            raise self.raise_on_call

        cost = self.ledger.record_llm(self.usage)
        self.seen_evidence.append(evidence.to_digest())
        self.seen_rejections.append(tuple(rejections))

        if self.script:
            action, target = self.script.pop(0)
        else:
            action, target = "accept", None

        # On `accept`, the script's second element names the source to trust
        # (so tests can pin which source the answer is attributed to). Falling
        # back to the highest-trust usable source when unspecified.
        usable = [v for v in evidence.views if v.usable]
        trusted = None
        price = None
        if action == "accept" and usable:
            chosen = next((v for v in usable if v.source == target), usable[0])
            trusted, price = chosen.source, chosen.price

        return Decision(
            iteration=iteration,
            action=Action(action),
            target=None if action in ("accept", "stop") else target,
            rationale=f"stub: chose {action}"
            + (f" targeting {target}" if target else ""),
            confidence=0.9,
            trusted_source=trusted,
            trusted_price=price,
            caveats=["stub caveat"] if action == "accept" else [],
            usage=self.usage,
            cost_gbp=cost,
            model="stub-model",
            latency_s=0.01,
            evidence_digest=evidence.to_digest(),
            budget_after=self.ledger.snapshot(),
        )


def make_agent(script, *, budget: Budget | None = None, **cfg_kwargs) -> tuple[Agent, list]:
    """Build an offline agent driven by `script`. Returns (agent, stub_holder)."""
    cfg = RunConfig(
        ticker=cfg_kwargs.pop("ticker", "AAPL"),
        budget=budget or Budget(),
        offline=True,
        **cfg_kwargs,
    )
    holder: list[StubReasoner] = []

    def factory(ledger, verbose):
        stub = StubReasoner(ledger, script)
        holder.append(stub)
        return stub

    return Agent(cfg, now_fn=lambda: NOW, reasoner_factory=factory), holder


# ---------------------------------------------------------------- happy path
def test_clean_run_queries_sources_and_accepts():
    agent, _ = make_agent(
        [
            ("query_source", "yahoo"),
            ("query_source", "finnhub"),
            ("accept", None),
        ]
    )
    report = agent.run()

    assert report.terminated_because == "accepted"
    assert report.answer is not None
    assert report.answer["price"] == 303.13
    assert report.answer["corroborating_sources"] == 2
    assert report.within_budget is True
    assert report.budget_bound_run is False
    assert report.binding_ceiling is None
    assert len(report.results) == 2
    assert len(report.decisions) == 3


def test_answer_records_where_the_currency_came_from():
    """Only Yahoo reports a currency, so an answer trusting another source has to
    borrow it — and the report has to say so rather than implying USD."""
    agent, _ = make_agent(
        [
            ("query_source", "finnhub"),
            ("query_source", "yahoo"),
            ("accept", "finnhub"),  # trust finnhub, which reports no currency
        ]
    )
    report = agent.run()

    assert report.answer["trusted_source"] == "finnhub"
    assert report.answer["price"] == 303.16
    assert report.answer["currency"] == "USD"
    assert report.answer["currency_from_source"] == "yahoo"


def test_single_source_answer_is_marked_uncorroborated():
    agent, _ = make_agent([("query_source", "yahoo"), ("accept", None)])
    report = agent.run()

    assert report.answer["corroborating_sources"] == 1
    assert "no cross-reference" in report.answer["consensus_basis"]


def test_evidence_grows_as_sources_are_queried():
    """Each decision must see the results of the previous one."""
    agent, holder = make_agent(
        [("query_source", "yahoo"), ("query_source", "finnhub"), ("accept", None)]
    )
    agent.run()

    seen = holder[0].seen_evidence
    assert seen[0]["usable_source_count"] == 0
    assert seen[1]["usable_source_count"] == 1
    assert seen[2]["usable_source_count"] == 2


def test_stop_produces_no_answer_but_is_not_an_error():
    agent, _ = make_agent([("stop", None)])
    report = agent.run()

    assert report.terminated_because == "stopped"
    assert report.answer is None
    assert report.within_budget is True


# -------------------------------------------------------------------- budget
def test_api_call_ceiling_halts_the_run_and_names_itself():
    agent, _ = make_agent(
        [
            ("query_source", "yahoo"),
            ("query_source", "finnhub"),  # gate refuses this
            ("accept", None),
        ],
        budget=Budget(max_api_calls=1),
    )
    report = agent.run()

    assert report.terminated_because == "budget_exhausted"
    assert report.binding_ceiling == "max_api_calls"
    assert report.budget_bound_run is True
    # The point of a pre-action gate: the limit is respected, not merely detected.
    assert report.within_budget is True
    assert len(report.results) == 1
    assert report.headroom["api_calls"]["used"] == 1


def test_token_ceiling_halts_the_run():
    # Room for a few stub decisions (1,600 tokens each) plus the forward reserve.
    agent, _ = make_agent(
        [("query_source", "yahoo"), ("query_source", "finnhub")] * 5,
        budget=Budget(max_llm_tokens=8000),
    )
    report = agent.run()

    assert report.terminated_because == "budget_exhausted"
    assert report.binding_ceiling == "max_llm_tokens"
    assert len(report.decisions) >= 1
    # Stopped short of the ceiling rather than crossing it.
    assert report.headroom["llm_tokens"]["used"] <= 8000


def test_cost_ceiling_halts_the_run():
    agent, _ = make_agent(
        [("query_source", "yahoo")] * 10,
        budget=Budget(max_cost_gbp=Decimal("0.03")),
    )
    report = agent.run()

    assert report.terminated_because == "budget_exhausted"
    assert report.binding_ceiling == "max_cost_gbp"
    assert report.cost["totals"]["total_gbp"] <= 0.03


def test_iteration_backstop_halts_a_loop_that_never_decides():
    """Guards against a reasoning loop that keeps requesting invalid actions."""
    agent, _ = make_agent(
        [("query_source", "nonexistent")] * 50,
        budget=Budget(max_iterations=4),
    )
    report = agent.run()

    assert report.terminated_because == "budget_exhausted"
    assert report.binding_ceiling == "max_iterations"
    # max_iterations=N permits N decisions, then refuses the next.
    assert len(report.decisions) == 4


def test_wall_clock_overshoot_is_disclosed_not_hidden():
    """The one ceiling that can genuinely be exceeded. The report must say so and
    must distinguish it from overspending money."""
    import time

    cfg = RunConfig(ticker="AAPL", budget=Budget(max_wall_clock_s=0.01), offline=True)

    class SlowReasoner(StubReasoner):
        def decide(self, evidence, history, iteration, rejections=()):
            time.sleep(0.05)
            return super().decide(evidence, history, iteration, rejections)

    # Real clock here: the whole point is measuring elapsed time.
    agent = Agent(
        cfg,
        reasoner_factory=lambda ledger, verbose: SlowReasoner(
            ledger, [("query_source", "yahoo")]
        ),
    )
    report = agent.run()

    assert report.terminated_because == "budget_exhausted"
    assert report.binding_ceiling == "wall_clock"
    # Honest: it really did exceed.
    assert report.within_budget is False
    assert report.headroom["wall_clock_s"]["overshoot"] > 0
    # ...and the reason is explained rather than left looking like overspending.
    assert any("cannot be un-spent" in n for n in report.notes)
    # Spend ceilings were still respected.
    for name in ("api_calls", "llm_tokens", "cost_gbp"):
        entry = report.headroom[name]
        assert entry["used"] <= entry["limit"]


def test_every_ceiling_appears_in_headroom_with_utilisation():
    agent, _ = make_agent([("query_source", "yahoo"), ("accept", None)])
    report = agent.run()

    assert set(report.headroom) == {
        "api_calls",
        "llm_tokens",
        "cost_gbp",
        "wall_clock_s",
    }
    for entry in report.headroom.values():
        assert entry["used"] <= entry["limit"]


# ------------------------------------------------------------ invalid targets
def test_unknown_target_is_declined_and_recorded_not_obeyed():
    agent, _ = make_agent(
        [("query_source", "bloomberg"), ("query_source", "yahoo"), ("accept", None)]
    )
    report = agent.run()

    assert report.terminated_because == "accepted"
    assert len(report.results) == 1  # the bogus target cost no call
    assert any("bloomberg" in n and "unknown" in n for n in report.notes)


def test_requerying_a_source_is_declined():
    agent, _ = make_agent(
        [
            ("query_source", "yahoo"),
            ("query_source", "yahoo"),  # declined: already queried
            ("accept", None),
        ]
    )
    report = agent.run()

    assert len(report.results) == 1
    assert any("already queried" in n for n in report.notes)


def test_retrying_a_healthy_source_is_declined():
    agent, _ = make_agent(
        [("query_source", "yahoo"), ("retry_source", "yahoo"), ("accept", None)]
    )
    report = agent.run()

    assert len(report.results) == 1
    assert any("not retryable" in n for n in report.notes)


def test_missing_target_is_declined():
    agent, _ = make_agent(
        [("query_source", None), ("query_source", "yahoo"), ("accept", None)]
    )
    report = agent.run()
    assert len(report.results) == 1
    assert any("requires a target" in n for n in report.notes)


def test_a_refused_action_is_fed_back_so_it_is_not_repeated():
    """Logging a refusal without telling the model would let it loop until the
    iteration backstop tripped, paying for a decision each time."""
    agent, holder = make_agent(
        [("query_source", "bloomberg"), ("query_source", "yahoo"), ("accept", None)]
    )
    agent.run()

    rejections_by_turn = holder[0].seen_rejections
    assert rejections_by_turn[0] == ()  # nothing refused yet
    assert len(rejections_by_turn[1]) == 1
    refusal = rejections_by_turn[1][0]
    assert "bloomberg" in refusal
    assert "unknown or unconfigured" in refusal
    # And it stays visible on later turns.
    assert len(rejections_by_turn[2]) == 1


# ---------------------------------------------------------------- retry path
def test_timed_out_source_can_be_retried_and_succeed():
    """Real failure handling: a transient timeout, then a successful retry.

    The injected latency is cleared after the first attempt, which is what a
    transient outage clearing actually looks like to the agent.
    """
    cfg = RunConfig(
        ticker="AAPL",
        budget=Budget(),
        offline=True,
        inject_latency={"finnhub": 4.0},
    )

    class ClearsFaultAfterFirstAttempt(StubReasoner):
        def decide(self, evidence, history, iteration, rejections=()):
            if iteration > 1:
                cfg.inject_latency = {}
            return super().decide(evidence, history, iteration, rejections)

    agent = Agent(
        cfg,
        now_fn=lambda: NOW,
        reasoner_factory=lambda ledger, verbose: ClearsFaultAfterFirstAttempt(
            ledger,
            [
                ("query_source", "finnhub"),  # times out
                ("retry_source", "finnhub"),  # retry succeeds
                ("accept", None),
            ],
        ),
    )
    report = agent.run()

    assert len(report.results) == 2
    assert report.results[0].ok is False
    assert report.results[0].failure.value == "timeout"
    assert report.results[1].ok is True
    assert report.terminated_because == "accepted"
    # The failed attempt is still counted — it consumed a call and real latency.
    assert report.headroom["api_calls"]["used"] == 2


def test_failed_attempts_are_kept_in_the_record():
    agent, _ = make_agent(
        [("query_source", "finnhub"), ("query_source", "yahoo"), ("accept", None)],
        inject_latency={"finnhub": 4.0},
    )
    report = agent.run()

    failed = [r for r in report.results if not r.ok]
    assert len(failed) == 1
    assert failed[0].failure.value == "timeout"
    assert report.answer is not None  # failed over to yahoo successfully


# ------------------------------------------------------------------- failures
def test_reasoning_unavailable_ends_the_run_as_an_error():
    cfg = RunConfig(ticker="AAPL", budget=Budget(), offline=True)

    def factory(ledger, verbose):
        raise ReasoningUnavailable("ANTHROPIC_API_KEY was rejected")

    report = Agent(cfg, now_fn=lambda: NOW, reasoner_factory=factory).run()

    assert report.terminated_because == "error"
    assert "rejected" in report.termination_detail
    assert report.answer is None


def test_reasoning_failure_midrun_is_recorded_not_raised():
    """Claude going away mid-run must produce a report of what was done, not a
    traceback that discards it."""

    class FailsOnSecondDecision(StubReasoner):
        def decide(self, evidence, history, iteration, rejections=()):
            if iteration == 2:
                raise ReasoningUnavailable("Claude API error: 529 overloaded")
            return super().decide(evidence, history, iteration, rejections)

    cfg = RunConfig(ticker="AAPL", budget=Budget(), offline=True)
    agent = Agent(
        cfg,
        now_fn=lambda: NOW,
        reasoner_factory=lambda ledger, verbose: FailsOnSecondDecision(
            ledger, [("query_source", "yahoo")] * 5
        ),
    )
    report = agent.run()

    assert report.terminated_because == "error"
    assert "overloaded" in report.termination_detail
    # The work done before the failure is still reported and still costed.
    assert len(report.results) == 1
    assert report.cost["llm"]["calls"] == 1
    assert report.cost["llm"]["total_gbp"] > 0


def test_no_configured_sources_is_reported_clearly():
    cfg = RunConfig(ticker="AAPL", budget=Budget(), sources=(), offline=True)
    report = Agent(cfg, now_fn=lambda: NOW).run()

    assert report.terminated_because == "error"
    assert "no data sources" in report.termination_detail


# ------------------------------------------------------- cost reconciliation
def test_reported_llm_cost_equals_the_sum_of_decision_costs():
    """The headline figure must reconcile against the line items."""
    agent, _ = make_agent(
        [("query_source", "yahoo"), ("query_source", "finnhub"), ("accept", None)]
    )
    report = agent.run()

    per_decision = sum(float(d.cost_gbp) for d in report.decisions)
    assert report.cost["llm"]["total_gbp"] == pytest.approx(per_decision, abs=1e-6)


def test_total_equals_llm_plus_data_costs():
    agent, _ = make_agent(
        [("query_source", "yahoo"), ("accept", None)], pricing_profile="premium"
    )
    report = agent.run()

    assert report.cost["totals"]["total_gbp"] == pytest.approx(
        report.cost["llm"]["total_gbp"] + report.cost["data_sources"]["total_gbp"],
        abs=1e-6,
    )
    assert report.cost["data_sources"]["total_gbp"] > 0  # premium tier


def test_free_tier_data_cost_is_zero_but_llm_cost_is_not():
    agent, _ = make_agent([("query_source", "yahoo"), ("accept", None)])
    report = agent.run()

    assert report.cost["data_sources"]["total_gbp"] == 0.0
    assert report.cost["llm"]["total_gbp"] > 0.0


def test_api_call_total_counts_llm_fx_and_data_calls():
    agent, _ = make_agent(
        [("query_source", "yahoo"), ("query_source", "finnhub"), ("accept", None)]
    )
    report = agent.run()

    # 2 data + 1 fx + 3 llm
    assert report.cost["totals"]["api_calls_all"] == 6
    assert report.cost["data_sources"]["calls"] == 2
    assert report.cost["fx"]["calls"] == 1
    assert report.cost["llm"]["calls"] == 3


def test_fx_rate_is_recorded_so_the_gbp_figure_is_auditable():
    agent, _ = make_agent([("query_source", "yahoo"), ("accept", None)])
    report = agent.run()

    fx = report.cost["fx"]
    assert fx["pair"] == "USD/GBP"
    assert fx["rate"] > 0
    assert "as_of" in fx


# ------------------------------------------------------------------- reports
def test_report_serialises_to_json_losslessly(tmp_path):
    agent, _ = make_agent(
        [("query_source", "yahoo"), ("query_source", "finnhub"), ("accept", None)]
    )
    report = agent.run()

    path = write_json(report, tmp_path)
    loaded = json.loads(path.read_text())

    assert loaded["ticker"] == "AAPL"
    assert len(loaded["decisions"]) == 3
    assert len(loaded["results"]) == 2
    # Every decision carries its rationale — this is the audit trail.
    assert all(d["rationale"] for d in loaded["decisions"])
    # Enums and Decimals survived as JSON primitives.
    assert loaded["decisions"][0]["action"] in {
        "query_source",
        "retry_source",
        "accept",
        "stop",
    }
    assert isinstance(loaded["cost"]["totals"]["total_gbp"], float)


def test_json_includes_config_and_thresholds_for_reproducibility():
    agent, _ = make_agent([("query_source", "yahoo"), ("accept", None)])
    report = agent.run()
    summary = to_jsonable(report)["config_summary"]

    assert summary["budget"]["max_api_calls"] == 8
    assert summary["thresholds"]["agree_bps"] == 25.0
    assert summary["offline"] is True


def test_html_report_builds_and_is_self_contained():
    agent, _ = make_agent(
        [("query_source", "yahoo"), ("query_source", "finnhub"), ("accept", None)]
    )
    html = build_html(agent.run())

    assert html.startswith("<!doctype html>")
    assert "303.13" in html
    # No external assets — must render offline.
    assert "http://" not in html.replace("http://www.w3.org", "")
    assert "<script" not in html
    # Theme handling present in both directions.
    assert "prefers-color-scheme: dark" in html
    assert '[data-theme="dark"]' in html


def test_html_renders_a_budget_halted_run():
    agent, _ = make_agent(
        [("query_source", "yahoo"), ("query_source", "finnhub")],
        budget=Budget(max_api_calls=1),
    )
    report = agent.run()
    assert report.binding_ceiling == "max_api_calls"
    assert "bound the run" in build_html(report)


def test_terminal_report_renders_without_error():
    from rich.console import Console

    from market_data_agent.reporting import render_terminal

    agent, _ = make_agent(
        [("query_source", "yahoo"), ("query_source", "finnhub"), ("accept", None)]
    )
    console = Console(file=open("/dev/null", "w"), width=160)
    render_terminal(agent.run(), console=console)  # must not raise


def test_terminal_report_renders_a_run_with_no_answer():
    from rich.console import Console

    from market_data_agent.reporting import render_terminal

    agent, _ = make_agent([("stop", None)])
    console = Console(file=open("/dev/null", "w"), width=160)
    render_terminal(agent.run(), console=console)


@pytest.mark.parametrize("width", [80, 100, 120, 200])
def test_terminal_report_never_truncates_a_figure(width):
    """A truncated price or cost is worse than a missing column, so narrow
    terminals drop columns instead. The ellipsis character must never appear."""
    import io

    from rich.console import Console

    from market_data_agent.reporting import render_terminal

    agent, _ = make_agent(
        [
            ("query_source", "yahoo"),
            ("query_source", "finnhub"),
            ("query_source", "alpha_vantage"),
            ("accept", "finnhub"),
        ],
        pricing_profile="premium",
    )
    buffer = io.StringIO()
    render_terminal(agent.run(), console=Console(file=buffer, width=width))
    output = buffer.getvalue()

    # The rationale column is allowed to wrap; tables must not ellipsise.
    table_lines = [line for line in output.splitlines() if "│" in line]
    offenders = [line for line in table_lines if "…" in line]
    assert not offenders, f"truncated at width {width}: {offenders[:3]}"

    # And the headline figures survived.
    assert "303.16" in output
    assert "Stayed within budget" in output
