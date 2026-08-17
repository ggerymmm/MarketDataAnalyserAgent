"""Terminal report.

Laid out for the demo video: the reader should be able to answer "what did it
decide, why, and what did it cost" from one screen, without scrolling back.
"""

from __future__ import annotations

from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..models import RunReport

_BAND_STYLE = {"agree": "green", "minor": "yellow", "material": "red"}
_STATUS_STYLE = {"usable": "green", "partial": "yellow"}

_TERMINATION = {
    "accepted": ("green", "Accepted an answer"),
    "stopped": ("yellow", "Stopped without an answer"),
    "budget_exhausted": ("cyan", "Halted by budget ceiling"),
    "error": ("red", "Ended in error"),
}

#: BudgetExhausted.ceiling -> the key it corresponds to in report.headroom.
#: `max_iterations` has no headroom row of its own (it is a loop backstop rather
#: than a spend ceiling), so it maps to nothing and simply highlights no row.
CEILING_TO_HEADROOM_KEY = {
    "max_api_calls": "api_calls",
    "max_llm_tokens": "llm_tokens",
    "max_cost_gbp": "cost_gbp",
    "wall_clock": "wall_clock_s",
}


#: Below this width the full tables cannot render without truncating figures, so
#: the lower-value columns are dropped instead of mangling the numbers.
COMPACT_WIDTH = 100


def render_terminal(report: RunReport, console: Console | None = None) -> None:
    console = console or Console()
    compact = console.width < COMPACT_WIDTH

    console.print()
    console.print(_answer_panel(report))
    console.print()
    console.print(_sources_table(report, compact))

    if report.evidence.get("discrepancies"):
        console.print()
        console.print(_discrepancies_table(report, compact))

    console.print()
    console.print(_decisions_table(report))
    console.print()
    console.print(_cost_table(report))
    console.print()
    console.print(_budget_panel(report))

    if report.notes:
        console.print()
        console.print(_notes_panel(report))

    if compact:
        console.print(
            f"[dim]Terminal is {console.width} columns; some columns were "
            f"hidden. Widen to {COMPACT_WIDTH}+ for the full table, or open "
            f"report.html.[/dim]"
        )
    console.print()


# ---------------------------------------------------------------------- answer
def _answer_panel(report: RunReport) -> Panel:
    style, headline = _TERMINATION.get(
        report.terminated_because, ("white", report.terminated_because)
    )
    body = Text()

    if report.answer and report.answer.get("price") is not None:
        answer = report.answer
        currency = answer.get("currency") or ""
        body.append(f"{answer['ticker']}  ", style="bold")
        body.append(f"{answer['price']:,.4f}".rstrip("0").rstrip("."), style="bold cyan")
        if currency:
            body.append(f" {currency}", style="cyan")
        body.append("\n")
        body.append(
            f"trusted: {answer.get('trusted_source') or 'n/a'}"
            f"   confidence: {answer.get('confidence', 0):.2f}"
            f"   corroborating sources: {answer.get('corroborating_sources', 0)}"
            f"   max divergence: {answer.get('max_divergence_bps', 0)} bps\n",
            style="dim",
        )
        if currency and answer.get("currency_from_source") != answer.get(
            "trusted_source"
        ):
            # Only Yahoo reports a currency, so an answer trusting another source
            # borrows it. Say so rather than implying the trusted source gave it.
            body.append(
                f"currency taken from {answer.get('currency_from_source')} "
                "(the trusted source does not report one)\n",
                style="dim italic",
            )
        for caveat in answer.get("caveats") or []:
            body.append(f"  ! {caveat}\n", style="yellow")
    else:
        body.append("No answer produced.\n", style="yellow")
        if report.termination_detail:
            body.append(f"{report.termination_detail}\n", style="dim")

    return Panel(
        body,
        title=f"[{style}]{headline}[/{style}]",
        border_style=style,
        title_align="left",
    )


# --------------------------------------------------------------------- sources
def _sources_table(report: RunReport, compact: bool = False) -> Table:
    # No expand=True: these are all short numeric columns, and stretching them to
    # terminal width squeezes the figures into ellipses.
    table = Table(title="Sources consulted", title_justify="left", header_style="bold")
    entries = report.evidence.get("sources", [])
    # Only show the retry column when something was actually retried, so the
    # common case stays narrow enough to read at 100 columns.
    show_attempts = any(e.get("attempts", 1) > 1 for e in entries)

    # In compact mode drop `as of` and `trust`: the timestamp's staleness signal
    # is already carried by `age (h)`, and the priors are fixed and documented in
    # the README. Everything dropped is still in run.json and report.html.
    columns = [("source", "left"), ("status", "left"), ("price", "right")]
    if not compact:
        columns.append(("as of (UTC)", "left"))
    columns += [("age (h)", "right"), ("cover", "right")]
    if not compact:
        columns.append(("trust", "right"))
    columns.append(("lat (s)", "right"))
    if show_attempts:
        columns.append(("tries", "right"))

    for name, justify in columns:
        table.add_column(name, justify=justify, no_wrap=True)

    for entry in entries:
        status = entry["status"]
        # "failed:rate_limited" -> "rate_limited", coloured red. The prefix is
        # redundant once the colour carries it.
        label = status.split(":", 1)[1] if status.startswith("failed:") else status
        style = _STATUS_STYLE.get(status, "red")
        price = entry.get("price")

        row = [
            entry["source"],
            Text(label, style=style),
            f"{price:,.2f}" if price is not None else "-",
        ]
        if not compact:
            # Minute precision: seconds add width without informing the decision.
            row.append((entry.get("as_of") or "")[:16].replace("T", " ") or "-")
        row += [
            f"{entry['age_hours']:.2f}" if entry.get("age_hours") is not None else "-",
            f"{entry.get('coverage', 0):.0%}",
        ]
        if not compact:
            row.append(f"{entry.get('trust_prior', 0):.2f}")
        row.append(f"{entry.get('latency_s', 0):.2f}")
        if show_attempts:
            row.append(str(entry.get("attempts", 1)))
        table.add_row(*row)

    for entry in report.skipped_sources:
        table.add_row(
            entry["source"],
            Text("skipped", style="dim"),
            *["-"] * (len(columns) - 2),
        )

    return table


# ---------------------------------------------------------------- discrepancies
#: Short source labels for the narrow cross-reference table.
_ABBREV = {"alpha_vantage": "alpha_v", "finnhub": "finnhub", "yahoo": "yahoo"}


def _discrepancies_table(report: RunReport, compact: bool = False) -> Table:
    table = Table(title="Cross-reference", title_justify="left", header_style="bold")
    for name in ("field", "between", "values", "div (bps)", "band"):
        table.add_column(name, justify="left", no_wrap=True)

    def label(source: str) -> str:
        return _ABBREV.get(source, source) if compact else source

    for d in report.evidence["discrepancies"]:
        band = d["band"]
        field_name = d["field"]
        if compact and field_name == "previous_close":
            field_name = "prev_close"
        table.add_row(
            field_name,
            " vs ".join(label(s) for s in d["between"]),
            " / ".join(f"{v:,.2f}" for v in d["values"]),
            f"{d['divergence_bps']:.1f}",
            Text(band, style=_BAND_STYLE.get(band, "white")),
        )
    return table


# ------------------------------------------------------------------- decisions
def _decisions_table(report: RunReport) -> Table:
    table = Table(
        title="Decision log (every choice, and why)",
        title_justify="left",
        header_style="bold",
        expand=True,
    )
    table.add_column("#", justify="right", no_wrap=True)
    table.add_column("action", no_wrap=True)
    table.add_column("target", no_wrap=True)
    table.add_column("conf", justify="right", no_wrap=True)
    table.add_column("tokens", justify="right", no_wrap=True)
    table.add_column("cost", justify="right", no_wrap=True)
    table.add_column("rationale", ratio=1)

    for d in report.decisions:
        action_style = {
            "accept": "green",
            "stop": "yellow",
            "retry_source": "magenta",
        }.get(d.action.value, "cyan")
        table.add_row(
            str(d.iteration),
            Text(d.action.value, style=action_style),
            d.target or "-",
            f"{d.confidence:.2f}",
            f"{d.usage.total:,}",
            f"£{float(d.cost_gbp):.6f}",
            d.rationale,
        )
    return table


# ------------------------------------------------------------------------ cost
def _cost_table(report: RunReport) -> Table:
    cost = report.cost
    llm = cost["llm"]

    fx_note = "" if cost["fx"]["live"] else " (fallback rate)"
    table = Table(
        title=(
            f"Cost breakdown  ({llm['model']}, effort "
            f"{report.config_summary.get('effort')}, USD->GBP @ "
            f"{cost['fx']['rate']}{fx_note})"
        ),
        title_justify="left",
        header_style="bold",
    )
    table.add_column("component", no_wrap=True)
    table.add_column("units", justify="right", no_wrap=True)
    # The only column allowed to reflow — the money columns must stay intact.
    # overflow="fold" wraps mid-token rather than ellipsising, so a long
    # unbreakable value like a hostname is never silently cut.
    table.add_column("rate", justify="right", max_width=30, overflow="fold")
    table.add_column("USD", justify="right", no_wrap=True)
    table.add_column("GBP", justify="right", no_wrap=True)

    labels = {
        "input_uncached": "LLM input (uncached)",
        "cache_write": "LLM cache write",
        "cache_read": "LLM cache read",
        "output": "LLM output",
    }
    for key, label in labels.items():
        tier = llm["tiers"][key]
        table.add_row(
            label,
            f"{tier['tokens']:,} tok",
            f"${tier['usd_per_mtok']:.2f}/Mtok",
            f"${tier['usd']:.6f}",
            f"£{tier['gbp']:.6f}",
        )

    table.add_section()
    table.add_row(
        Text(f"LLM subtotal ({llm['calls']} calls)", style="bold"),
        f"{llm['total_tokens']:,} tok",
        "",
        f"${llm['total_usd']:.6f}",
        Text(f"£{llm['total_gbp']:.6f}", style="bold"),
    )

    data = cost["data_sources"]
    profile = report.config_summary.get("pricing_profile", "free")
    table.add_row(
        "Data sources",
        f"{data['calls']} calls",
        # Per-source counts live in the sources table above; repeating them here
        # only widens the column.
        f"{profile} tier",
        "",
        Text(f"£{data['total_gbp']:.6f}", style="bold"),
    )
    table.add_row(
        "FX lookup",
        f"{cost['fx']['calls']} call",
        # Just the host: the full attribution is in run.json, and a long string
        # here widens the column enough to squeeze the figures.
        cost["fx"]["source"].split(" (")[0],
        "$0.000000",
        "£0.000000",
    )

    table.add_section()
    table.add_row(
        Text("TOTAL", style="bold"),
        Text(f"{cost['totals']['api_calls_all']} API calls", style="bold"),
        "",
        "",
        Text(f"£{cost['totals']['total_gbp']:.6f}", style="bold green"),
    )
    return table


# ---------------------------------------------------------------------- budget
def _budget_panel(report: RunReport) -> Panel:
    table = Table(show_header=True, header_style="bold", box=None, expand=True)
    for name, justify in (
        ("ceiling", "left"),
        ("used", "right"),
        ("limit", "right"),
        ("remaining", "right"),
        ("", "left"),
    ):
        table.add_column(name, justify=justify, no_wrap=(name != ""))

    bound_key = CEILING_TO_HEADROOM_KEY.get(report.binding_ceiling or "")

    for key, entry in report.headroom.items():
        bound = key == bound_key
        used = entry["used"]
        limit = entry["limit"]
        pct = (used / limit) if limit else 0.0
        style = "cyan" if bound else ("yellow" if pct >= 0.8 else "white")
        table.add_row(
            Text(f"{key} ({entry['unit']})", style=style),
            Text(f"{used:,}" if isinstance(used, int) else f"{used:,.6f}".rstrip("0").rstrip("."), style=style),
            f"{limit:,}" if isinstance(limit, int) else f"{limit:,.6f}".rstrip("0").rstrip("."),
            f"{entry['remaining']:,}" if isinstance(entry["remaining"], int) else f"{entry['remaining']:,.6f}".rstrip("0").rstrip("."),
            Text("<- bound the run", style="bold cyan") if bound else "",
        )

    verdict = Text()
    breached = [
        name for name, entry in report.headroom.items() if entry["used"] > entry["limit"]
    ]
    if report.within_budget:
        verdict.append("Stayed within budget: yes", style="bold green")
    elif breached == ["wall_clock_s"]:
        # A different situation from overspending: elapsed time cannot be
        # un-spent, so this ceiling bounds overshoot rather than preventing it.
        verdict.append("Stayed within budget: spend yes, wall clock overshot", style="bold yellow")
        verdict.append(
            f" (+{report.headroom['wall_clock_s']['overshoot']}s — a request "
            "already in flight cannot be recalled)",
            style="dim",
        )
    else:
        verdict.append("Stayed within budget: NO", style="bold red")
    if report.budget_bound_run:
        verdict.append(
            f"   (a ceiling ended the run: {report.binding_ceiling})", style="cyan"
        )
        if report.termination_detail:
            verdict.append(f"\n{report.termination_detail}", style="dim")

    return Panel(
        Group(table, Text(), verdict),
        title="[bold]Budget[/bold]",
        border_style="blue",
        title_align="left",
    )


def _notes_panel(report: RunReport) -> Panel:
    body = Text()
    for note in report.notes:
        body.append(f"- {note}\n", style="dim")
    return Panel(body, title="Notes", border_style="dim", title_align="left")
