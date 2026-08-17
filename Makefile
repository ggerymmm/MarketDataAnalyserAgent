PY := .venv/bin/python
PIP := .venv/bin/pip
TICKER ?= AAPL
# Extra flags for demo targets. Append --offline to replay fixtures instead of
# calling providers (useful when rehearsing, or when Yahoo is throttling).
FLAGS ?=

.PHONY: help setup test test-live run demo demo-clean demo-conflict demo-degraded \
        demo-budget-adapt demo-budget-halt budget-sweep premium fixtures clean

help:
	@echo "Setup"
	@echo "  make setup                 create .venv and install dependencies"
	@echo "  cp .env.example .env       then add your API keys"
	@echo ""
	@echo "Verify"
	@echo "  make test                  full suite, no network"
	@echo "  make test-live             additionally hit the real providers"
	@echo "  make budget-sweep          prove each ceiling halts the run"
	@echo ""
	@echo "Run"
	@echo "  make run TICKER=MSFT       one real run"
	@echo "  make premium               show non-zero per-call data costs"
	@echo ""
	@echo "Demo (add FLAGS=--offline to replay fixtures)"
	@echo "  make demo                  all five scenarios in order"
	@echo "  make demo-clean            healthy sources, two agree"
	@echo "  make demo-conflict         material conflict, agent breaks the tie"
	@echo "  make demo-degraded         timeout + retry + missing field"
	@echo "  make demo-budget-adapt     one call allowed, agent adapts"
	@echo "  make demo-budget-halt      ceiling refuses mid-run, agent halts"
	@echo ""
	@echo "Maintenance"
	@echo "  make fixtures              re-record fixtures from live providers"
	@echo "  make clean                 remove out/ and caches"

setup:
	python3 -m venv .venv
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements.txt
	@echo ""
	@echo "Done. Now: cp .env.example .env and add your ANTHROPIC_API_KEY."

test:
	$(PY) -m pytest tests/ -q

test-live:
	$(PY) -m pytest tests/ -q -m "live" --run-live

run:
	$(PY) -m market_data_agent --ticker $(TICKER) --verbose

premium:
	$(PY) -m market_data_agent --ticker $(TICKER) --pricing-profile premium $(FLAGS)

# ---------------------------------------------------------------- demo scenarios
demo-clean:
	$(PY) -m market_data_agent --scenario clean --ticker $(TICKER) $(FLAGS)

demo-conflict:
	$(PY) -m market_data_agent --scenario conflict --ticker $(TICKER) $(FLAGS)

demo-degraded:
	$(PY) -m market_data_agent --scenario degraded --ticker $(TICKER) $(FLAGS)

demo-budget-adapt:
	$(PY) -m market_data_agent --scenario budget-adapt --ticker $(TICKER) $(FLAGS)

demo-budget-halt:
	$(PY) -m market_data_agent --scenario budget-halt --ticker $(TICKER) $(FLAGS)

demo: demo-clean demo-conflict demo-degraded demo-budget-adapt demo-budget-halt

# Each ceiling in turn must halt the run cleanly and name itself.
# `|| true` because a budget-halted run exits 3 by design, which is the expected
# outcome here rather than a failure.
budget-sweep:
	@echo "===== max-api-calls ====="
	@$(PY) -m market_data_agent --max-api-calls 1 --offline --no-html --out-dir out/sweep || true
	@echo "===== max-llm-tokens ====="
	@$(PY) -m market_data_agent --max-llm-tokens 8000 --offline --no-html --out-dir out/sweep || true
	@echo "===== max-cost-gbp ====="
	@$(PY) -m market_data_agent --max-cost-gbp 0.012 --offline --no-html --out-dir out/sweep || true
	@echo "===== max-wall-clock ====="
	@$(PY) -m market_data_agent --max-wall-clock 1 --offline --no-html --out-dir out/sweep || true

fixtures:
	$(PY) scripts/record_fixtures.py

clean:
	rm -rf out .pytest_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
