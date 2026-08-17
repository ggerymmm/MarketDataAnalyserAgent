# Market Data Analyser Agent

An agent that sources a price for an equity ticker from several free providers,
cross-references them to judge data quality, uses Claude to decide what to query
next and which figure to trust, stops when a self-imposed budget is reached — and
reports exactly what the run cost in pounds.

The interesting part is not fetching quotes. It is that **every decision is made
by a model, recorded with its reasoning, and paid for out of a budget the agent
enforces on itself.**

```text
$ python -m market_data_agent --ticker MSFT

╭─ Accepted an answer ─────────────────────────────────────────────────────────╮
│ MSFT  479.56                                                                 │
│ trusted: finnhub   confidence: 0.88   corroborating sources: 2               │
│ max divergence: 324.9 bps                                                    │
│   ! Single uncorroborated real-time source: Yahoo failed with a 429 rate      │
│     limit and was not retryable.                                             │
│   ! Alpha Vantage diverged 324.9 bps but its price equals Finnhub's           │
│     previous_close, consistent with its free tier reporting the last          │
│     settled session (2026-08-14).                                            │
│   ! Finnhub omitted volume and currency (coverage 0.75).                      │
╰──────────────────────────────────────────────────────────────────────────────╯
```

That run is real, and Yahoo really did return a 429. The agent classified it as
non-retryable, failed over, then worked out that Alpha Vantage's 325 bps
disagreement was *staleness rather than error* — because its price equalled
Finnhub's previous close. Total cost: **£0.031397**, 8 API calls, 21.4 seconds.

---

## Contents

- [Quick start](#quick-start)
- [The cost model](#the-cost-model) — how the £ figure is derived
- [The budget](#the-budget) — four ceilings and a pre-action gate
- [Decision logic](#decision-logic) — what Claude decides and on what evidence
- [Failure modes](#failure-modes) — four, and how each is handled
- [Data sources](#data-sources) — and why each has the trust prior it does
- [Output](#output)
- [Demo scenarios](#demo-scenarios)
- [Testing](#testing)
- [Design decisions worth arguing with](#design-decisions-worth-arguing-with)
- [Limitations](#limitations)

---

## Quick start

```bash
make setup                  # creates .venv, installs dependencies
cp .env.example .env        # then add your keys
make run TICKER=AAPL
```

**`ANTHROPIC_API_KEY` is required.** Every decision the agent makes runs on
Claude, so there is no rule-based fallback to degrade into — without a key it
exits immediately with instructions rather than pretending to work.

Two optional free keys widen the source pool:

| Key | Where | Without it |
|---|---|---|
| `ALPHAVANTAGE_API_KEY` | [alphavantage.co](https://www.alphavantage.co/support/#api-key) — instant, 25 req/day | Falls back to the public `demo` key, which only works for `IBM` |
| `FINNHUB_API_KEY` | [finnhub.io/register](https://finnhub.io/register) — instant, 60 req/min | Source is skipped, with the reason recorded in the report |

A skipped source never fails the run silently — it appears in the report with the
reason, so "only two sources were consulted" is always explained.

Terminal output is best at **100+ columns**. Narrower than that it drops the
lower-value columns rather than truncating figures, and says so.

---

## The cost model

Two cost classes, tracked separately, summed in pounds. The claim this section
has to earn is that the total is *derived* rather than asserted — so the report
shows the arithmetic and you can check it by hand.

### 1. LLM cost — real money

Claude Opus 5, priced per billing tier. The subtlety that makes most naive token
accounting wrong: **`usage.input_tokens` is only the uncached remainder.** The
cache fields are *additional* input, not a subset of it, so a run that reports
"3,795 input tokens" actually processed 12,787.

| Tier | `usage` field | Rate |
|---|---|---|
| Input (uncached) | `input_tokens` | $5.00 / MTok |
| Cache write | `cache_creation_input_tokens` | $6.25 / MTok (1.25×) |
| Cache read | `cache_read_input_tokens` | $0.50 / MTok (0.10×) |
| Output | `output_tokens` | $25.00 / MTok |

Here is the actual breakdown from the MSFT run above:

| Component | Units | Rate | USD | GBP |
|---|---:|---:|---:|---:|
| LLM input (uncached) | 3,795 tok | $5.00/MTok | $0.018975 | £0.013994 |
| LLM cache write | 0 tok | $6.25/MTok | $0.000000 | £0.000000 |
| LLM cache read | 8,992 tok | $0.50/MTok | $0.004496 | £0.003316 |
| LLM output | 764 tok | $25.00/MTok | $0.019100 | £0.014086 |
| **LLM subtotal** (4 calls) | **13,551 tok** | | **$0.042571** | **£0.031397** |
| Data sources | 3 calls | free tier | — | £0.000000 |
| FX lookup | 1 call | frankfurter.dev | $0.000000 | £0.000000 |
| **TOTAL** | **8 API calls** | | | **£0.031397** |

**Prompt caching is used deliberately, and it is a third of the bill.** The
decision rubric and source catalog are static, so they go in a cached system
block; only the run state varies per call. Opus 5's minimum cacheable prefix is
512 tokens, which the ~1,200-token rubric clears comfortably. Measured effect on
consecutive decisions:

| | Tokens | Cost |
|---|---|---|
| First decision (writes cache) | 474 uncached + 2,408 written | £0.0147 |
| Second decision (reads cache) | 477 uncached + 2,408 **read** | £0.0046 |

A **3.2× reduction** per decision. `test_prompt_cache_is_actually_hit_after_the_first_decision`
asserts cache reads are non-zero on any multi-decision run, because the failure
mode here is silent: make the system prompt non-deterministic and the cache stops
hitting with no error, just a tripled bill.

### 2. Data-source cost — £0.00, with the mechanism proven

All three providers are free, so the honest figure is zero. But a cost model that
only ever reports zero is untestable, so each source declares two rates and
`--pricing-profile premium` uses the second:

```bash
python -m market_data_agent --pricing-profile premium   # data cost becomes non-zero
```

Those premium rates are **illustrative, not vendor quotes** — real paid tiers here
are monthly subscriptions rather than per-call charges. Their only purpose is to
prove the accounting path is live rather than hardcoded to zero.

Quota consumption is tracked separately from money, because on a free tier the
scarce resource is requests, not pounds.

### USD → GBP

Resolved once per run from [frankfurter.dev](https://frankfurter.dev) (ECB
reference rates) and recorded in the report **with its rate and date**, so a
GBP figure can be re-derived later. A rate without provenance is not auditable.

If the FX lookup fails the run does not die — it falls back to a configured rate
and marks `fx.live: false`, so an estimate is never mistaken for a measurement.

### What counts as an "API call"

The report distinguishes three, because conflating them would let an FX lookup
quietly consume the market-data budget:

```json
"totals": { "api_calls_all": 8 }        // 3 data-source + 1 FX + 4 Claude
```

`max_api_calls` governs **data-source calls only**. That is a deliberate choice
and it is stated in the report.

---

## The budget

Four ceilings. Whichever binds first ends the run.

| Ceiling | Default | Governs |
|---|---|---|
| `--max-api-calls` | 8 | data-source calls |
| `--max-llm-tokens` | 20,000 | all four token tiers summed |
| `--max-cost-gbp` | 0.15 | LLM + data cost |
| `--max-wall-clock` | 60s | elapsed time |
| `--max-iterations` | 12 | reasoning-loop backstop |

### The gate runs *before* each action, not after

This is the part that matters. Checking spend afterwards tells you that you have
*already* overspent. Instead, before every Claude call and every HTTP call the
ledger prices the next action and refuses to start it if that would breach a
ceiling:

```text
budget ceiling 'max_llm_tokens' would be breached: 6264 tokens spent;
next call reserves 3700, which would reach 9964 against a 8000 cap
```

So the reported total stays *under* the limit rather than near it. The report
tracks two separate questions:

- `within_budget` — did the totals stay under every ceiling? (the gate's job)
- `budget_bound_run` — did a ceiling end the run early? (an outcome, not a failure)

A budget-halted run exits with code **3**, not 1. It is a successful
demonstration of the budget working, and the report says so.

### Wall clock is the one ceiling that can be exceeded

Worth being precise about, because it is a real asymmetry rather than a bug.
Calls, tokens and money are all *guaranteed* by the gate: they are refused before
they are spent. **Elapsed time cannot be un-spent.** A decision that takes 5
seconds against 1 second of remaining budget has already overshot by the time it
returns.

So `headroom` labels each ceiling with how it is enforced:

| Ceiling | `enforcement` | Meaning |
|---|---|---|
| `api_calls`, `llm_tokens`, `cost_gbp` | `guaranteed` | Cannot be exceeded |
| `wall_clock_s` | `bounded` | Stops *new* work; an in-flight request can overshoot |

Overshoot is bounded, not unbounded: the per-request timeout is derived from the
remaining wall clock, so one in-flight call cannot run away. And when wall clock
is the only breach, the report says so explicitly rather than reporting a bare
`within_budget: false` that reads like overspending:

```text
Stayed within budget: spend yes, wall clock overshot
(+4.3s — a request already in flight cannot be recalled)
```

`test_wall_clock_overshoot_is_disclosed_not_hidden` pins this behaviour.

### Calibrating the forward reserve

The gate needs to estimate the next call's cost. Pricing a flat reserve at the
output rate would be so pessimistic it would halt healthy runs after two
decisions, so the reserve is split across tiers and **calibrated against measured
usage** (600 uncached + 2,600 cached + 500 output ≈ 1.24× a real decision). The
first call of a run is more expensive — it writes the cache instead of reading it
— but that call happens when nothing has been spent, so it always fits; the
reserve only models the steady state it actually gates.

---

## Decision logic

### Measurement and judgement are separate

`validation.py` only *measures*. It never judges:

- **Coverage** — fraction of tracked fields a source populated
- **Staleness** — age of `as_of`, against a 26-hour threshold
- **Divergence** — pairwise, in basis points, denominated on the **midpoint** so
  it is order-independent (there is no privileged "correct" side)
- **Consensus** — median of usable prices

`reasoning.py` does the judging, on those numbers. The point of the split: every
rationale can be checked against figures the model did not generate.

### Bands

| Band | Divergence | Meaning |
|---|---|---|
| `agree` | ≤ 25 bps | Normal quote skew. Not a conflict. |
| `minor` | 25–100 bps | Usable, but it belongs in the caveats. |
| `material` | > 100 bps | Something is wrong. Resolve it or report it explicitly. |

25 bps is wide enough that bid/ask spread and a few seconds of timestamp skew read
as agreement. 100 bps is where a real data error stops being explicable as
market movement.

Staleness is **26 hours, deliberately above 24**: over a weekend or holiday every
honest source returns the last close, and flagging that as a failure would be
wrong. (Which is why `test_weekend_close_is_not_flagged_stale` exists.)

### What Claude decides

Four actions, returned as a schema-constrained JSON object so a malformed
decision is impossible rather than merely unlikely:

| Action | When |
|---|---|
| `query_source` | Call a source not yet tried |
| `retry_source` | Re-attempt a *transient* failure (timeout, network, 5xx) |
| `accept` | Report an answer, naming the trusted source and any caveats |
| `stop` | No usable data is obtainable within the remaining budget |

Alongside the action it returns a **rationale citing the figures that drove it**,
a confidence, and caveats. That rationale is the audit trail.

The rubric it works from (see `build_system_prompt`) encodes a few specifics
worth stating:

- One usable source is enough **only** when the budget cannot afford
  corroboration. A single uncorroborated quote is what this agent exists to avoid.
- Two agreeing sources are normally sufficient — spending a third call to confirm
  what is already agreed is waste.
- A third call *is* worth it to break a genuine tie.
- Alpha Vantage disagreeing mid-session is usually staleness. Check whether its
  price matches the others' `previous_close` before calling it broken.
- Never retry a permanent failure — an exhausted quota or rejected key will fail
  again and the call is gone.

The prompt is written **plainly, without shouted emphasis**. Opus 5 follows
instructions closely, and `CRITICAL:` / `YOU MUST` phrasing written for older
models makes it over-trigger — which here would mean burning API calls it was
just told were scarce. There is a test asserting the prompt stays free of it.

### Refused actions are fed back

If Claude asks for something impossible — an unknown source, a source already
queried, a retry of a permanent failure — the agent declines, **and tells it why
on the next turn**:

```text
Your iteration-1 request to query_source 'bloomberg' was refused:
unknown or unconfigured source; available: alpha_vantage, finnhub, yahoo
```

Logging the objection without feeding it back would let the model repeat the same
impossible request until the iteration backstop tripped, paying for a decision
each time. (This was found by a test, not by reasoning — see
`test_a_refused_action_is_fed_back_so_it_is_not_repeated`.)

---

## Failure modes

The brief asks for one. There are four, each with a real handling path.

| # | Failure | Detection | Handling |
|---|---|---|---|
| 1 | **Slow source** | Per-source timeout (4–6s) | Claude chooses bounded retry vs. failover. Retries capped at 1 per source, so a flapping endpoint cannot drain the budget. |
| 2 | **Missing field** | HTTP 200 with no price | Classified `missing_field`, not parsed as data. Missing *optional* fields degrade coverage instead. |
| 3 | **Contradiction** | Divergence past threshold | Claude either spends a call on a third source to break the tie, or accepts the higher-trust value with a recorded caveat and reduced confidence. |
| 4 | **Quota / rate limit** | Provider-specific envelopes | Treated as a permanent source failure, never retried. |

**Failure #4 is the one worth dwelling on**, because it is where status codes lie:

- **Alpha Vantage** signals quota exhaustion as `{"Note": ...}` and key problems
  as `{"Information": ...}` — both at **HTTP 200**. Classifying on status alone
  parses an error envelope as a price.
- **Finnhub** signals an unknown symbol with **every numeric field set to 0**, not
  a 404. Parsing that naively records a $0.00 quote as real data.
- **Yahoo** returns a useful JSON error body on a 404, so the payload is read
  before the call is declared failed.

All three shapes are captured as fixtures and asserted against.

### Reproducing failures on demand

A demo cannot wait for a provider to misbehave, so faults can be injected:

```bash
--inject-latency finnhub:5          # exceeds the 4s timeout -> real timeout path
--inject-missing-field yahoo:price  # 200 with no price
--inject-price-skew finnhub:400     # manufactures a material conflict
--inject-rate-limit alpha_vantage   # quota exhaustion
```

**Injection only triggers the same handling code a real failure takes.** The
trigger is synthetic; the handling is not. Injected latency genuinely sleeps and
genuinely produces a timeout result with no quote, and the failed attempt is
still charged — because a real timeout consumes a call too.

---

## Data sources

Chosen after **probing what actually works**. Stooq is behind a JavaScript
proof-of-work challenge and the Nasdaq API returns empty bodies, so neither is
usable however often they are recommended.

| Source | Prior | Key | Why that prior |
|---|---|---|---|
| **Yahoo** (v8 chart) | 0.90 | none | Near-real-time price with the widest field coverage of the three — the only one returning currency *and* volume. Held below 1.0 because it is an undocumented endpoint with no availability guarantee (and it does throttle — see the MSFT run). |
| **Finnhub** (`/quote`) | 0.85 | free | Documented commercial API, real-time on the free tier. Below Yahoo only because it returns fewer fields. |
| **Alpha Vantage** (`GLOBAL_QUOTE`) | 0.70 | free | Lowest prior: the free tier reports the last *settled* trading day, so mid-session it is legitimately behind. The prior encodes that a disagreement here is expected, not an error. |

Yahoo is called via the v8 JSON endpoint directly rather than through
`yfinance`. `yfinance` is an unofficial scraper that breaks when Yahoo changes,
and it drags in pandas and numpy; this calls the same endpoint it wraps with no
extra dependency. A `yfinance` adapter still ships for anyone who wants it:

```bash
pip install -r requirements-optional.txt
python -m market_data_agent --sources yfinance,finnhub
```

Neither Finnhub nor Alpha Vantage returns a **currency**. It is left `None` rather
than inferred, because guessing "USD" from a US-looking ticker is exactly the kind
of silent assumption this agent exists to catch. When an answer trusts a source
with no currency, the report says which source the currency was borrowed from.

---

## Output

Three renderings of one `RunReport`, so the terminal, the JSON, and the HTML
cannot disagree.

| Output | Purpose |
|---|---|
| Terminal | Reading the run at a glance |
| `out/run.json` | Lossless machine-readable record — every decision, every attempt including failures, the full cost derivation, and the config that produced it |
| `out/report.html` | Self-contained, theme-aware page; no external assets, no scripts |

[`examples/`](examples/) holds the committed output of one real run — the MSFT run
quoted at the top of this file — so the reporting can be inspected without API
keys or a network.

Exit codes let a script tell outcomes apart:

| Code | Meaning |
|---|---|
| 0 | Accepted an answer |
| 1 | Error (no key, no sources, Claude unreachable) |
| 2 | Stopped without an answer |
| 3 | Halted by a budget ceiling |

---

## Demo scenarios

Deterministic presets, so each behaviour is reproducible on demand:

```bash
make demo-clean          # healthy sources; two agree, AV lags ~92bps
make demo-conflict       # 400bps material conflict; agent breaks the tie
make demo-degraded       # timeout -> retry -> failover -> missing field
make demo-budget-adapt   # one call allowed; agent adapts and answers
make demo-budget-halt    # ceiling refuses mid-run; agent halts, no answer
```

Add `FLAGS=--offline` to replay recorded fixtures instead of calling providers —
useful for rehearsal, and necessary if you run these repeatedly, since Alpha
Vantage's free quota is 25/day. Claude is still called for real in offline mode;
only the market data is replayed.

There are **two** budget scenarios because a budget ends a run two different ways,
and both are worth seeing: `budget-adapt` shows the agent answering from a single
source with appropriate caveats, and `budget-halt` shows the gate refusing an
action mid-run.

See [DEMO_SCRIPT.md](DEMO_SCRIPT.md) for a timed three-minute walkthrough.

---

## Testing

```bash
make test        # 149 tests, no network, deterministic
make test-live   # additionally hits real providers (costs money)
```

The default suite never touches the network: providers are replayed from recorded
fixtures and the Claude client is stubbed. Two things this buys beyond speed —
the suite works on a plane, and it does not consume Alpha Vantage's day-quota.

Notable tests, because they encode decisions rather than just checking code:

- `test_cost_breakdown_tiers_sum_to_the_reported_total` — the headline figure
  reconciles against its line items
- `test_gate_blocks_on_token_ceiling_using_a_forward_reserve` — the gate refuses
  a call it cannot afford *and nothing is spent*
- `test_alpha_vantage_quota_note_is_a_failure_not_a_quote` — the HTTP-200-lies case
- `test_finnhub_all_zero_response_is_not_a_zero_price`
- `test_weekend_close_is_not_flagged_stale`
- `test_terminal_report_never_truncates_a_figure` — parameterised across widths;
  a truncated price is worse than a missing column
- `test_decision_schema_matches_the_model` — the hand-written schema and the
  validating model cannot drift apart
- `test_system_prompt_avoids_shouted_emphasis`

Live tests are opt-in via `--run-live` and tolerant about *values* (markets move)
while strict about *shapes* — a renamed provider field is the regression worth
catching. A provider throttling is treated as the provider's choice and skipped,
not failed.

---

## Design decisions worth arguing with

Places where a reasonable person would choose differently.

**`Decimal` for money, not `float`.** Sub-penny amounts accumulated across a dozen
token-priced calls is exactly where float drift shows up, and the reported figure
is the deliverable. Converted to `float` only at the JSON boundary.

**Volume is not compared across sources.** Providers count differently
(consolidated vs. primary-exchange tape), so a large volume gap is a definitional
difference, not a data error. Comparing it would generate noise that trains a
reader to ignore the conflict table.

**Median, not mean, for consensus** — one outlier should not drag the figure. But
note the consensus price is a *reference point for measuring spread*, not the
agent's answer; Claude may well pick a single trusted source over the median, and
in the MSFT run above it did.

**Failed calls are still charged.** A timeout consumed a call, real latency, and
on a paid tier real money. Not charging for failed attempts would make the budget
a fiction.

**No rule-based fallback for reasoning.** Tempting for robustness, but a
"decision log" produced by hardcoded `if` statements would misrepresent what the
agent did. If Claude is unreachable the run stops and says so.

**The reasoning prompt is capped at `effort: low`.** Many small decisions on
compact evidence; higher effort measurably raises cost without changing the
choices. Worth revisiting if the evidence set grows.

---

## Limitations

- **Yahoo throttles.** It returned 429 during development more than once. That is
  handled correctly — and it is why `--offline` exists for demos.
- **Alpha Vantage's 25/day free quota** will not survive many live runs. Use
  `--offline` when iterating.
- **Fixture `as_of` values are frozen**, so an `--offline` run eventually reports
  all sources as stale. That is the staleness check working, but it does mean
  offline output drifts from live output over time. Re-record with `make fixtures`.
- **Two AAPL fixtures are constructed, not recorded** (no Alpha Vantage or Finnhub
  key was available when fixtures were first cut). Provenance for every fixture is
  documented in [fixtures/README.md](fixtures/README.md) — a fixture that looks
  recorded but was hand-written is a trap for whoever maintains it next.
- **US equities only.** The 20:00 UTC close assumption for Alpha Vantage's
  date-only timestamps is US-market-specific.
- **Single ticker per run.** Batching would amortise the cached prompt across
  tickers and materially cut per-ticker cost; the structure supports it, the CLI
  does not expose it.
- **`--pricing-profile premium` rates are illustrative**, not vendor quotes.
