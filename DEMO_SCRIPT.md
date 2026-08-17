# Three-minute demo — shot list

A timed walkthrough covering what the brief asks to see: **retrieving data,
validating it, hitting a budget limit, and reporting what it actually spent.**

Total runtime ≈ 2:55. Five commands. Designed to be recordable in one take.

---

## Before you record

**Terminal setup**

| Setting | Value | Why |
|---|---|---|
| Width | **120 columns** | Below 100 the report drops columns to avoid truncating figures |
| Font size | 14–16pt | Readable when scaled to video |
| Theme | Dark | The report's colour coding (green/yellow/red) reads better |

```bash
cd MarketDataAnalyserAgent
source .venv/bin/activate     # or use .venv/bin/python throughout
clear
```

**Decide live or offline.** Both work; pick before you start.

| | Command | Trade-off |
|---|---|---|
| **Live** (recommended) | as written below | Real providers, real prices. Yahoo sometimes returns 429 — which is *good footage* (the agent handles it) but you cannot script around it. |
| **Offline** | append `--offline` | Deterministic every take. Replays recorded fixtures; Claude is still called for real. Fixtures are dated 2026-08-17, so all sources will read as stale — mention it or use live. |

**Rehearse offline, record live.** Alpha Vantage's free quota is 25 requests/day
and rehearsals will eat it.

**Sanity check** (~30s, do not record):

```bash
make test                                    # expect: 152 passed, 7 skipped
python -m market_data_agent --offline --no-html --out-dir /tmp/rehearse
```

---

## 0:00–0:20 — What it is and what it costs

**Show:** the README's cost-model table, or just say it over a clear terminal.

> "This agent fetches a stock price from three free providers, cross-references
> them to check the data is trustworthy, and uses Claude to decide what to query
> next and which figure to believe. It runs under a budget it enforces on itself,
> and it reports exactly what each run cost in pounds — including the tokens its
> own reasoning consumed."

Then type, but **do not run yet**:

```bash
python -m market_data_agent --scenario clean --ticker AAPL
```

> "Four budget ceilings: API calls, tokens, spend in pounds, and wall-clock time.
> Whichever binds first ends the run."

---

## 0:20–0:50 — Scenario 1: the clean run

```bash
make demo-clean
```

*(runs ~15–25s — talk over it)*

> "It's querying sources one at a time, and deciding after each one whether it has
> enough."

**When the report lands, point at three things in this order:**

1. **The decision log.** "Every row is a decision Claude made, with the reason it
   gave and what that decision cost. Notice it stopped after two sources —
   Yahoo and Finnhub agreed to within about one basis point, so a third call
   would have been waste. It says so in the rationale."

2. **The cross-reference table.** "Divergence measured in basis points. Under 25
   is agreement."

3. **The cost breakdown.** "Four token tiers priced separately. Note the cache
   read line at fifty cents per million instead of five dollars — the decision
   rubric is cached, so it's a tenth of the price after the first call. That's
   about a third off the bill."

> "Total: about three pence. Data sources are free, so every penny is the model's
> own reasoning."

---

## 0:50–1:30 — Scenario 2: sources contradict each other

```bash
make demo-conflict
```

> "Now I'm skewing one source by 400 basis points — a material conflict. The agent
> has to decide who to believe."

**When it lands:**

1. **Cross-reference** — "393 basis points. That's flagged `material`, above the
   100 bps threshold."

2. **The decision log** — "It spent a third API call specifically to break the
   tie. That's the judgement call: two agreeing sources it would have accepted,
   but a genuine contradiction is worth one more call."

3. **The answer panel** — "It picked the source the other two corroborate, not the
   outlier — and dropped its confidence to 0.72 with the disagreement recorded as
   a caveat. It didn't average them, and it didn't hide the conflict."

> "The measurement is deterministic Python — divergence, staleness, coverage.
> Claude only does the judging. So every rationale can be checked against numbers
> the model didn't produce."

---

## 1:30–2:15 — Scenario 3: a source goes bad

```bash
make demo-degraded
```

> "Finnhub is going to hang past its timeout, and Alpha Vantage will return a
> 200 response with no price in it."

*(This one genuinely waits ~4s on the timeout — let the pause land, it's the point.)*

**When it lands:**

1. **Sources table** — "Finnhub: timeout. Alpha Vantage came back HTTP 200 but with
   no price, so it's classified `missing_field` — not parsed as data. That
   distinction matters: Alpha Vantage reports quota errors as HTTP 200 too, so
   status code alone would have you parsing an error message as a price."

2. **The decision log** — "It retried Finnhub once, then gave up on it and failed
   over. Retries are capped at one per source, so a flapping endpoint can't drain
   the call budget."

3. **The failed attempt is still charged.** "A timeout consumed a call and real
   latency. Not charging for failures would make the budget a fiction."

> "Four failure modes are handled: slow, incomplete, contradictory, and rate-limited.
> The faults here are injected so this is reproducible — but injection only
> triggers the same handling code a real failure hits. That 429 in the README was
> real."

---

## 2:15–2:55 — Scenario 4: hitting the budget, and the final tally

```bash
make demo-budget-halt
```

> "Now I set the token ceiling below what the run needs."

**When it lands, this is the money shot:**

1. **The verdict panel** — "Halted by budget ceiling."

2. **The budget table** — "`llm_tokens` is marked as the ceiling that bound the
   run. And read the message:"

   ```text
   budget ceiling 'max_llm_tokens' would be breached: 6264 tokens spent;
   next call reserves 3700, which would reach 9964 against a 8000 cap
   ```

   > "It stopped *before* the call, not after. The gate prices the next action and
   > refuses to start it. So the reported total is 6,264 against a cap of 8,000 —
   > **under** the limit, not over it."

3. **`Stayed within budget: yes`** — "Two different questions, both reported: did
   the totals stay under every ceiling — yes, that's the gate's job — and did a
   ceiling end the run early — also yes. That's an outcome, not a failure. It
   exits with code 3 rather than 1."

**Optional, if you have 10 seconds spare** — the other half of budget behaviour:

```bash
make demo-budget-adapt
```

> "Same idea, one call allowed instead. Here it *adapts* rather than halting —
> answers from a single source and flags it as uncorroborated in the caveats."

**Close on the artifacts:**

```bash
open out/report.html
```

> "Every run also writes a machine-readable `run.json` — every decision, every
> attempt including the failures, and the full cost derivation — plus a
> self-contained HTML report. Same numbers in all three, because they render from
> one object."

---

## The four points to land

If time runs short, these are what matter:

1. **The cost is derived, not asserted** — four token tiers, live FX rate
   recorded, and the breakdown reconciles by hand.
2. **The budget gate runs before the action** — so spend totals stay under the
   ceiling rather than merely being measured against it afterwards. (Wall clock is
   the honest exception: elapsed time can't be un-spent, so that ceiling bounds
   overshoot rather than preventing it, and the report says so.)
3. **Measurement and judgement are separated** — deterministic Python measures,
   Claude judges, so rationales are checkable.
4. **Failures are classified, not just caught** — the HTTP-200-lies cases are the
   evidence of that.

---

## If something goes wrong on camera

| Symptom | Cause | Do this |
|---|---|---|
| Yahoo shows `rate_limited` | Yahoo throttling | **Keep going** — the agent handles it and the caveats explain it. It's better footage than a clean run. |
| Alpha Vantage `auth_error` mentioning "demo" | `ALPHAVANTAGE_API_KEY` unset | Only IBM works on the demo key. Add the key, or use `--ticker IBM`. |
| Alpha Vantage `rate_limited` | 25/day quota spent | Switch to `--offline` for the rest of the take. |
| Tables show `…` | Terminal under 100 columns | Widen and re-run; the report warns you when this happens. |
| Exits immediately, mentions `ANTHROPIC_API_KEY` | No key in `.env` | `cp .env.example .env` and add it. |
| A scenario reasons differently than scripted | Claude is deciding for real | Narrate what it actually did — that it reasons rather than replays is the point. Rehearse each scenario once so you know the usual shape. |

**The last row is the important one.** These decisions are made live by a model,
not scripted. If it surprises you, read its rationale aloud — that is the demo.
