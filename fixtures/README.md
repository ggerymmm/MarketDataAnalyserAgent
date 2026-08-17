# Fixtures

Recorded provider payloads. They back the test suite (which must never touch the
network) and `--offline` runs (which let the demo be rehearsed without burning
Alpha Vantage's 25-requests-per-day free quota).

## Provenance — recorded vs. constructed

Being precise about this matters: a fixture that looks recorded but was written by
hand is a trap for whoever maintains it next.

| File | Provenance |
|---|---|
| `yahoo_aapl_ok.json` | **Recorded live**, 2026-08-17 16:09 UTC, mid-session |
| `yahoo_unknown_ticker.json` | **Recorded live** — real 404 body for a bogus symbol |
| `alpha_vantage_ibm_ok.json` | **Recorded live** using the public `demo` key |
| `alpha_vantage_unknown_ticker.json` | **Recorded live** — the `Information` envelope the `demo` key returns for any non-IBM symbol |
| `alpha_vantage_aapl_ok.json` | **Constructed** to the recorded IBM schema, with AAPL values. No Alpha Vantage key was available when fixtures were first cut. Re-record with `make fixtures`. |
| `alpha_vantage_rate_limited.json` | **Constructed** from Alpha Vantage's documented `Note` envelope |
| `finnhub_aapl_ok.json` | **Constructed** to the documented `/quote` schema. Re-record with `make fixtures`. |
| `finnhub_unknown_ticker.json` | **Constructed** — Finnhub's documented all-zero unknown-symbol response |

Run `make fixtures` with `ALPHAVANTAGE_API_KEY` and `FINNHUB_API_KEY` set to
replace every constructed fixture with a live recording.

## Values are internally consistent

The three AAPL fixtures are deliberately coherent, and they encode the scenario
the agent exists to handle:

| Source | Price | `as_of` |
|---|---|---|
| Yahoo | 303.13 | 2026-08-17 16:09:25 UTC (live, mid-session) |
| Finnhub | 303.16 | 2026-08-17 16:09:25 UTC (live, mid-session) |
| Alpha Vantage | 305.93 | 2026-08-14 close (last settled trading day) |

Yahoo and Finnhub agree to within 1 bp. Alpha Vantage sits ~92 bps away — not
because it is wrong, but because its free tier reports the last *settled* trading
day, and 305.93 is exactly Yahoo's previous close. That lands in the "minor
conflict" band and is the case worth reasoning about: a naive
highest-divergence-wins rule would call Alpha Vantage broken, when the correct
reading is that it is stale.

## Staleness and fixture age

`as_of` values are frozen at recording time, so as fixtures age an `--offline` run
will legitimately report all three sources as stale. That is the staleness check
working, not a bug. Tests that assert on staleness pass an explicit `now` rather
than reading the clock, so they stay deterministic.
