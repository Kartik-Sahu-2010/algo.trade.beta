VENV     = .venv
PYTHON   = $(VENV)/bin/python
PIP      = $(VENV)/bin/pip
ST       = $(VENV)/bin/streamlit
PYTEST   = $(VENV)/bin/pytest

.DEFAULT_GOAL := help

# ── Setup ─────────────────────────────────────────────────────────────────────

venv:
	python3 -m venv $(VENV)

install: venv
	$(PIP) install -r requirements.txt

# ── App ───────────────────────────────────────────────────────────────────────

app:
	$(ST) run src/ui/app.py

# ── Backtest CLI ──────────────────────────────────────────────────────────────

backtest:
	$(PYTHON) scripts/run_backtest.py $(ARGS)

# ── Data ──────────────────────────────────────────────────────────────────────

download:
	$(PYTHON) scripts/download_kite_data.py $(ARGS)

# ── Tests ─────────────────────────────────────────────────────────────────────

test:
	$(PYTEST) tests/ -v

test-cov:
	$(PYTEST) tests/ -v --cov=src --cov-report=term-missing

# ── Logs ──────────────────────────────────────────────────────────────────────

logs:
	tail -f logs/algo_trade.log

# ── Cleanup ───────────────────────────────────────────────────────────────────

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null; true
	find . -name "*.pyc" -delete 2>/dev/null; true
	rm -rf .pytest_cache htmlcov .coverage

# ── Help ──────────────────────────────────────────────────────────────────────

help:
	@echo ""
	@echo "  make install     — create venv and install dependencies"
	@echo "  make app         — start Streamlit dashboard"
	@echo "  make backtest    — run CLI backtest  (ARGS='--csv data/file.csv')"
	@echo "  make download    — download Kite data (ARGS='--symbol NIFTY')"
	@echo "  make test        — run pytest"
	@echo "  make test-cov    — run pytest with coverage"
	@echo "  make logs        — tail live log file"
	@echo "  make clean       — remove cache files"
	@echo ""

.PHONY: venv install app backtest download test test-cov logs clean help
