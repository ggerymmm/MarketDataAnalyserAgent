# Example output

Committed output from one real run, so the agent's reporting can be inspected
without API keys or a network.

| File | What it is |
|---|---|
| `run-msft-live.json` | The full machine-readable record |
| `report-msft-live.html` | The self-contained HTML report — open it in a browser |

## Why this particular run

`python -m market_data_agent --ticker MSFT`, 2026-08-17. It is kept because it is
a *messy* run rather than a clean one, and it exercises three behaviours at once:

**A real provider failure.** Yahoo returned HTTP 429. Nothing was injected — it
genuinely throttled. The agent classified it as non-retryable (retrying an
exhausted rate limit just burns a call), and failed over.

**A material conflict resolved correctly.** Alpha Vantage diverged from Finnhub by
**324.9 bps**, well past the 100 bps material threshold. The naive reading is that
one source is broken. The agent's actual rationale, verbatim from the file:

> "Alpha Vantage's 495.40 matches Finnhub's previous_close exactly, so the 324.9
> bps gap is its 68.98h-stale last-settled-day print, not a data error. Finnhub's
> 479.56 is 0.01h old and the only real-time quote; Yahoo failed permanently (429,
> not retryable) and no sources remain to query, so further calls cannot improve
> this."

It reported Finnhub's live price, kept Alpha Vantage's disagreement as a recorded
caveat, and set confidence to 0.88 to reflect having only one live source.

**And it declined to guess.** `answer.currency` is `null`. Yahoo is the only
source that reports a currency and it had failed, so rather than inferring "USD"
from a US-looking ticker, the agent left the field empty. That is the class of
silent assumption this agent exists to avoid.

**Honest cost accounting.** 4 Claude calls, 13,551 tokens across all four billing
tiers, converted at the live USD→GBP rate recorded in the file:

```json
"totals": { "api_calls_all": 8, "total_gbp": 0.031397 }
```

8 API calls = 3 data-source + 1 FX + 4 Claude. £0.031397 total, of which the data
sources contributed £0.00 — every penny is the agent's own reasoning.

Note `cache_write` is 0 while `cache_read` is 8,992: a previous run had already
warmed the prompt cache inside its 5-minute TTL, so this run read the rubric at
$0.50/MTok instead of writing it at $6.25.
