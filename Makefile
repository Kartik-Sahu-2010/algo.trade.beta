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

live-mock:
	$(PYTHON) scripts/run_live_mock.py $(ARGS)

live-session:
	$(PYTHON) scripts/run_live_session.py $(ARGS)

live-stop:
	$(PYTHON) scripts/stop_live_session.py $(ARGS)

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
	@echo "  make live-mock   — run fake live flow (ARGS='--scenario target')"
	@echo "  make live-session — run Kite WebSocket worker (ARGS='--config data/live_sessions/.../config.json --session-id ... --status-path ... --tick-log-path ...')"
	@echo "  make live-stop   — stop tracked live worker/caffeinate process (ARGS='--force' optional)"
	@echo "  make download    — download Kite data (ARGS='--symbol NIFTY')"
	@echo "  make test        — run pytest"
	@echo "  make test-cov    — run pytest with coverage"
	@echo "  make logs        — tail live log file"
	@echo "  make clean       — remove cache files"
	@echo ""

.PHONY: venv install app backtest live-mock live-session live-stop download test test-cov logs clean help
