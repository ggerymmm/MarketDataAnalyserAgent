"""Self-contained HTML report.

One file, no external assets, so it can be attached to an email or opened from a
USB stick. Renders in light or dark according to the reader's system theme.

The layout answers three questions in order, because that is the order a reader
asks them: what is the answer, how was it decided, what did it cost.
"""

from __future__ import annotations

import html
import json
from pathlib import Path

from ..models import RunReport
from .json_report import to_jsonable

_CSS = """
:root {
  color-scheme: light dark;
  --bg: #f7f7f8;
  --surface: #ffffff;
  --border: #e2e2e5;
  --text: #1a1a1c;
  --muted: #6a6a72;
  --accent: #2563eb;
  --good: #15803d;
  --warn: #b45309;
  --bad: #b91c1c;
  --info: #0e7490;
  --mono: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #17171a;
    --surface: #1f1f23;
    --border: #33333a;
    --text: #ececf0;
    --muted: #9a9aa4;
    --accent: #7aa2ff;
    --good: #4ade80;
    --warn: #fbbf24;
    --bad: #f87171;
    --info: #38bdf8;
  }
}
:root[data-theme="dark"] {
  --bg: #17171a;
  --surface: #1f1f23;
  --border: #33333a;
  --text: #ececf0;
  --muted: #9a9aa4;
  --accent: #7aa2ff;
  --good: #4ade80;
  --warn: #fbbf24;
  --bad: #f87171;
  --info: #38bdf8;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 2rem 1.25rem 4rem;
  background: var(--bg);
  color: var(--text);
  font: 15px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
}
.wrap { max-width: 1080px; margin: 0 auto; }
h1 { font-size: 1.4rem; margin: 0 0 .25rem; letter-spacing: -.01em; }
h2 { font-size: 1rem; text-transform: uppercase; letter-spacing: .07em;
     color: var(--muted); margin: 2.25rem 0 .75rem; font-weight: 600; }
.sub { color: var(--muted); font-size: .875rem; margin: 0 0 1.75rem; }
.card { background: var(--surface); border: 1px solid var(--border);
        border-radius: 10px; padding: 1.1rem 1.25rem; }
.hero { display: flex; flex-wrap: wrap; gap: 1.5rem 2.5rem; align-items: flex-end; }
.price { font: 600 2.5rem/1 var(--mono); letter-spacing: -.02em; }
.price small { font-size: 1rem; color: var(--muted); font-weight: 400; }
.kv { display: flex; flex-direction: column; gap: .15rem; }
.kv .k { font-size: .7rem; text-transform: uppercase; letter-spacing: .06em;
         color: var(--muted); }
.kv .v { font: 500 1rem/1.2 var(--mono); }
.pill { display: inline-block; padding: .18rem .55rem; border-radius: 999px;
        font-size: .72rem; font-weight: 600; text-transform: uppercase;
        letter-spacing: .04em; border: 1px solid currentColor; }
.good { color: var(--good); } .warn { color: var(--warn); }
.bad { color: var(--bad); }  .info { color: var(--info); }
.caveats { margin: 1rem 0 0; padding: 0; list-style: none; }
.caveats li { padding: .4rem .6rem; border-left: 3px solid var(--warn);
              background: color-mix(in srgb, var(--warn) 8%, transparent);
              margin-bottom: .35rem; font-size: .875rem; border-radius: 0 4px 4px 0; }
.scroll { overflow-x: auto; -webkit-overflow-scrolling: touch; }
table { border-collapse: collapse; width: 100%; font-size: .875rem;
        min-width: 640px; }
th, td { text-align: left; padding: .5rem .65rem;
         border-bottom: 1px solid var(--border); vertical-align: top; }
th { font-size: .7rem; text-transform: uppercase; letter-spacing: .06em;
     color: var(--muted); font-weight: 600; white-space: nowrap; }
td.num, th.num { text-align: right; font-family: var(--mono);
                 font-variant-numeric: tabular-nums; white-space: nowrap; }
tr:last-child td { border-bottom: none; }
tfoot td { font-weight: 600; border-top: 2px solid var(--border); }
.mono { font-family: var(--mono); }
.rationale { color: var(--text); }
.step { display: grid; grid-template-columns: 2.2rem 1fr; gap: .75rem;
        padding: .85rem 0; border-bottom: 1px solid var(--border); }
.step:last-child { border-bottom: none; }
.step .n { font: 600 .8rem/1.6 var(--mono); color: var(--muted);
           text-align: right; }
.step .act { font-weight: 600; margin-bottom: .2rem; }
.step .meta { color: var(--muted); font-size: .78rem; font-family: var(--mono);
              margin-top: .3rem; }
.bar { height: 6px; border-radius: 3px; background: var(--border);
       overflow: hidden; margin-top: .3rem; min-width: 90px; }
.bar > span { display: block; height: 100%; background: var(--accent); }
.bar.hot > span { background: var(--warn); }
.bar.bound > span { background: var(--info); }
.notes { font-size: .85rem; color: var(--muted); }
.notes li { margin-bottom: .3rem; }
details { margin-top: 1rem; }
summary { cursor: pointer; color: var(--muted); font-size: .85rem; }
pre { background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
      padding: .9rem; overflow-x: auto; font-size: .78rem; line-height: 1.45; }
footer { margin-top: 3rem; color: var(--muted); font-size: .78rem; }
"""

_TERMINATION = {
    "accepted": ("good", "Accepted an answer"),
    "stopped": ("warn", "Stopped without an answer"),
    "budget_exhausted": ("info", "Halted by budget ceiling"),
    "error": ("bad", "Ended in error"),
}
_BAND_CLASS = {"agree": "good", "minor": "warn", "material": "bad"}
_STATUS_CLASS = {"usable": "good", "partial": "warn"}


def _e(value) -> str:
    return html.escape("" if value is None else str(value))


def _num(value, places: int = 4, dash: str = "—") -> str:
    if value is None:
        return dash
    text = f"{value:,.{places}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def build_html(report: RunReport) -> str:
    answer = report.answer or {}
    cost = report.cost
    term_class, term_label = _TERMINATION.get(
        report.terminated_because, ("info", report.terminated_because)
    )

    parts: list[str] = []
    parts.append(
        f"<h1>{_e(report.ticker)} — market data validation run</h1>"
        f"<p class='sub'>{_e(report.started_at)} · "
        f"{report.duration_s:g}s · {_e(cost['llm']['model'])} · "
        f"effort {_e(report.config_summary.get('effort'))}"
        f"{' · offline (replayed fixtures)' if report.config_summary.get('offline') else ''}"
        "</p>"
    )

    # ---- hero
    price_html = (
        f"<div class='price'>{_num(answer.get('price'))}"
        f"<small> {_e(answer.get('currency') or '')}</small></div>"
        if answer.get("price") is not None
        else "<div class='price'>—</div>"
    )
    hero_fields = [
        ("Verdict", f"<span class='pill {term_class}'>{_e(term_label)}</span>"),
        ("Trusted source", _e(answer.get("trusted_source") or "n/a")),
        (
            "Confidence",
            f"{answer['confidence']:.2f}" if answer.get("confidence") is not None else "—",
        ),
        ("Corroborating sources", _e(answer.get("corroborating_sources", 0))),
        (
            "Max divergence",
            f"{answer.get('max_divergence_bps', 0)} bps "
            f"<span class='pill {_BAND_CLASS.get(answer.get('worst_band', ''), 'good')}'>"
            f"{_e(answer.get('worst_band', 'n/a'))}</span>",
        ),
        ("Total cost", f"£{cost['totals']['total_gbp']:.6f}"),
        ("API calls", _e(cost["totals"]["api_calls_all"])),
    ]
    kvs = "".join(
        f"<div class='kv'><span class='k'>{k}</span><span class='v'>{v}</span></div>"
        for k, v in hero_fields
    )
    caveats = ""
    if answer.get("caveats"):
        caveats = "<ul class='caveats'>" + "".join(
            f"<li>{_e(c)}</li>" for c in answer["caveats"]
        ) + "</ul>"
    no_answer = ""
    if answer.get("price") is None:
        no_answer = f"<p class='sub' style='margin:1rem 0 0'>{_e(report.termination_detail)}</p>"

    parts.append(
        f"<div class='card'><div class='hero'>{price_html}{kvs}</div>"
        f"{caveats}{no_answer}</div>"
    )

    # ---- sources
    parts.append("<h2>Sources consulted</h2><div class='card scroll'><table><thead><tr>"
                 "<th>source</th><th>status</th><th class='num'>price</th>"
                 "<th>as of (UTC)</th><th class='num'>age (h)</th>"
                 "<th class='num'>coverage</th><th class='num'>trust</th>"
                 "<th class='num'>latency</th><th class='num'>tries</th>"
                 "<th>detail</th></tr></thead><tbody>")
    for entry in report.evidence.get("sources", []):
        status = entry["status"]
        cls = _STATUS_CLASS.get(status, "bad")
        missing = entry.get("missing_fields") or []
        detail = entry.get("failure_detail") or (
            f"missing: {', '.join(missing)}" if missing else ""
        )
        stale_flag = " <span class='pill warn'>stale</span>" if entry.get("stale") else ""
        parts.append(
            f"<tr><td class='mono'>{_e(entry['source'])}</td>"
            f"<td><span class='{cls}'>{_e(status)}</span>{stale_flag}</td>"
            f"<td class='num'>{_num(entry.get('price'))}</td>"
            f"<td class='mono'>{_e((entry.get('as_of') or '—').replace('T', ' ').replace('+00:00', ''))}</td>"
            f"<td class='num'>{_num(entry.get('age_hours'), 2)}</td>"
            f"<td class='num'>{entry.get('coverage', 0):.0%}</td>"
            f"<td class='num'>{entry.get('trust_prior', 0):.2f}</td>"
            f"<td class='num'>{entry.get('latency_s', 0):.2f}s</td>"
            f"<td class='num'>{_e(entry.get('attempts', 1))}</td>"
            f"<td>{_e(detail)}</td></tr>"
        )
    for entry in report.skipped_sources:
        parts.append(
            f"<tr><td class='mono'>{_e(entry['source'])}</td>"
            f"<td><span class='muted'>skipped</span></td>"
            "<td class='num'>—</td><td>—</td><td class='num'>—</td>"
            "<td class='num'>—</td><td class='num'>—</td><td class='num'>—</td>"
            f"<td class='num'>—</td><td>{_e(entry['reason'])}</td></tr>"
        )
    parts.append("</tbody></table></div>")

    # ---- cross-reference
    discrepancies = report.evidence.get("discrepancies") or []
    if discrepancies:
        parts.append("<h2>Cross-reference</h2><div class='card scroll'><table><thead><tr>"
                     "<th>field</th><th>between</th><th class='num'>values</th>"
                     "<th class='num'>divergence</th><th>band</th>"
                     "</tr></thead><tbody>")
        for d in discrepancies:
            cls = _BAND_CLASS.get(d["band"], "good")
            parts.append(
                f"<tr><td class='mono'>{_e(d['field'])}</td>"
                f"<td class='mono'>{_e(' vs '.join(d['between']))}</td>"
                f"<td class='num'>{' / '.join(_num(v) for v in d['values'])}</td>"
                f"<td class='num'>{d['divergence_bps']:.1f} bps</td>"
                f"<td><span class='pill {cls}'>{_e(d['band'])}</span></td></tr>"
            )
        parts.append("</tbody></table></div>")

    # ---- decisions
    parts.append("<h2>Decision log</h2><div class='card'>")
    if not report.decisions:
        parts.append("<p class='sub' style='margin:0'>No decisions were made.</p>")
    for d in report.decisions:
        target = f" → <span class='mono'>{_e(d.target)}</span>" if d.target else ""
        parts.append(
            f"<div class='step'><div class='n'>{d.iteration}</div><div>"
            f"<div class='act'>{_e(d.action.value)}{target}</div>"
            f"<div class='rationale'>{_e(d.rationale)}</div>"
            f"<div class='meta'>confidence {d.confidence:.2f} · "
            f"{d.usage.total:,} tokens "
            f"({d.usage.input_tokens:,} in / {d.usage.output_tokens:,} out / "
            f"{d.usage.cache_read_input_tokens:,} cached) · "
            f"£{float(d.cost_gbp):.6f} · {d.latency_s:g}s"
            + (f" · served by {_e(d.fallback_model_used)}" if d.fallback_model_used else "")
            + "</div></div></div>"
        )
    parts.append("</div>")

    # ---- cost
    llm = cost["llm"]
    parts.append(
        f"<h2>Cost breakdown</h2><div class='card scroll'>"
        f"<table><thead><tr><th>component</th><th class='num'>units</th>"
        f"<th class='num'>rate</th><th class='num'>USD</th><th class='num'>GBP</th>"
        f"</tr></thead><tbody>"
    )
    for key, label in (
        ("input_uncached", "LLM input (uncached)"),
        ("cache_write", "LLM cache write (1.25×)"),
        ("cache_read", "LLM cache read (0.10×)"),
        ("output", "LLM output"),
    ):
        tier = llm["tiers"][key]
        parts.append(
            f"<tr><td>{label}</td>"
            f"<td class='num'>{tier['tokens']:,} tok</td>"
            f"<td class='num'>${tier['usd_per_mtok']:.2f}/Mtok</td>"
            f"<td class='num'>${tier['usd']:.6f}</td>"
            f"<td class='num'>£{tier['gbp']:.6f}</td></tr>"
        )
    per_source = ", ".join(
        f"{k}×{v}" for k, v in sorted(cost["data_sources"]["per_source_calls"].items())
    )
    parts.append(
        f"<tr><td>Data sources ({_e(report.config_summary.get('pricing_profile'))} tier)</td>"
        f"<td class='num'>{cost['data_sources']['calls']} calls</td>"
        f"<td class='num'>{_e(per_source or '—')}</td><td class='num'>—</td>"
        f"<td class='num'>£{cost['data_sources']['total_gbp']:.6f}</td></tr>"
        f"<tr><td>FX lookup</td><td class='num'>{cost['fx']['calls']} call</td>"
        f"<td class='num'>{_e(cost['fx']['source'])}</td>"
        f"<td class='num'>$0.000000</td><td class='num'>£0.000000</td></tr>"
        f"</tbody><tfoot><tr><td>Total</td>"
        f"<td class='num'>{cost['totals']['api_calls_all']} API calls</td>"
        f"<td class='num'>USD→GBP @ {cost['fx']['rate']}"
        f"{'' if cost['fx']['live'] else ' (fallback)'}</td>"
        f"<td class='num'>${llm['total_usd']:.6f}</td>"
        f"<td class='num'>£{cost['totals']['total_gbp']:.6f}</td></tr></tfoot>"
        f"</table></div>"
    )

    # ---- budget
    parts.append("<h2>Budget</h2><div class='card scroll'><table><thead><tr>"
                 "<th>ceiling</th><th class='num'>used</th><th class='num'>limit</th>"
                 "<th class='num'>remaining</th><th>utilisation</th>"
                 "</tr></thead><tbody>")
    bound_key = {
        "max_api_calls": "api_calls",
        "max_llm_tokens": "llm_tokens",
        "max_cost_gbp": "cost_gbp",
        "wall_clock": "wall_clock_s",
    }.get(report.binding_ceiling or "")
    for key, entry in report.headroom.items():
        limit = entry["limit"] or 1
        pct = min(100.0, entry["used"] / limit * 100)
        bound = key == bound_key
        bar_class = "bar bound" if bound else ("bar hot" if pct >= 80 else "bar")
        note = " <span class='pill info'>bound the run</span>" if bound else ""
        parts.append(
            f"<tr><td>{_e(key)} <span class='muted'>({_e(entry['unit'])})</span>{note}</td>"
            f"<td class='num'>{_num(entry['used'], 6)}</td>"
            f"<td class='num'>{_num(entry['limit'], 6)}</td>"
            f"<td class='num'>{_num(entry['remaining'], 6)}</td>"
            f"<td><div class='{bar_class}'><span style='width:{pct:.1f}%'></span></div></td>"
            f"</tr>"
        )
    breached = [
        name for name, entry in report.headroom.items() if entry["used"] > entry["limit"]
    ]
    if report.within_budget:
        verdict_cls, verdict = "good", "yes"
    elif breached == ["wall_clock_s"]:
        verdict_cls = "warn"
        verdict = (
            f"spend yes, wall clock overshot by "
            f"{report.headroom['wall_clock_s']['overshoot']}s "
            "(a request in flight cannot be recalled)"
        )
    else:
        verdict_cls, verdict = "bad", "NO"
    parts.append(
        f"</tbody></table><p class='sub' style='margin:1rem 0 0'>"
        f"Stayed within every ceiling: <span class='{verdict_cls}'><strong>{verdict}</strong></span>"
        + (
            f" · a ceiling ended the run: <span class='info'>{_e(report.binding_ceiling)}</span>"
            if report.budget_bound_run
            else ""
        )
        + (
            f"<br><span class='mono'>{_e(report.termination_detail)}</span>"
            if report.budget_bound_run and report.termination_detail
            else ""
        )
        + "</p></div>"
    )

    # ---- notes
    if report.notes:
        parts.append(
            "<h2>Notes</h2><div class='card'><ul class='notes'>"
            + "".join(f"<li>{_e(n)}</li>" for n in report.notes)
            + "</ul></div>"
        )

    # ---- raw
    raw = json.dumps(to_jsonable(report), indent=2)
    parts.append(
        "<details><summary>Full machine-readable record (run.json)</summary>"
        f"<pre>{_e(raw)}</pre></details>"
    )

    parts.append(
        "<footer>Costs are computed from the token counts the API reported, "
        "priced per billing tier and converted at the recorded FX rate. "
        "Data-source calls are free on all three providers' free tiers; the "
        "<span class='mono'>premium</span> pricing profile applies illustrative "
        "per-call rates to demonstrate the accounting path.</footer>"
    )

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{_e(report.ticker)} data validation run</title>"
        f"<style>{_CSS}</style></head><body><div class='wrap'>"
        + "".join(parts)
        + "</div></body></html>"
    )


def write_html(report: RunReport, out_dir: Path, filename: str = "report.html") -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / filename
    path.write_text(build_html(report), encoding="utf-8")
    return path
