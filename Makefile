VENV     = .venv
PYTHON   = $(VENV)/bin/python
PIP      = $(VENV)/bin/pip
ST       = $(VENV)/bin/streamlit
PYTEST   = $(VENV)/bin/pytest

.DEFAULT_GOAL := help

# ── Setup ─────────────────────────────────────────────────────────────────────

venv:
	python3 -m venv $(VENV)

# Ensures the venv exists, then prints the command to activate it in your shell.
# (make runs each recipe in a subshell, so it cannot activate the venv for you.)
start:
	@test -d $(VENV) || python3 -m venv $(VENV)
	@echo "venv ready. Activate it with:"
	@echo "    source $(VENV)/bin/activate"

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

# ── Kill workers ──────────────────────────────────────────────────────────────
# Stops ALL trading workers (live + paper, same run_live_session.py worker), the
# mock/sim runners, and every caffeinate sleep-guard. Streamlit is NOT touched.

kill-workers:
	@echo "Stopping trading workers (live + paper) + caffeinate; Streamlit left running..."
	@pkill -f "scripts/run_live_session.py" || true
	@pkill -f "scripts/run_live_mock.py" || true
	@pkill -f "scripts/simulate_live_breakout.py" || true
	@pkill -x caffeinate || true
	@sleep 2
	@pkill -9 -f "scripts/run_live_session.py" || true
	@pkill -9 -f "scripts/run_live_mock.py" || true
	@pkill -9 -f "scripts/simulate_live_breakout.py" || true
	@pkill -9 -x caffeinate || true
	@echo "Done — trading/paper workers and caffeinate stopped. Streamlit untouched."

# ── Kill Streamlit ─────────────────────────────────────────────────────────────
# Force shuts down ALL Streamlit sessions (the dashboard). Trading workers are NOT
# touched — use `make kill-workers` for those.

kill-streamlit:
	@echo "Force-killing all Streamlit sessions..."
	@pkill -9 -f "streamlit run" || true
	@pkill -9 -f "streamlit.runtime" || true
	@echo "Done — all Streamlit sessions killed."

# ── Cleanup ───────────────────────────────────────────────────────────────────

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null; true
	find . -name "*.pyc" -delete 2>/dev/null; true
	rm -rf .pytest_cache htmlcov .coverage

# ── Help ──────────────────────────────────────────────────────────────────────

help:
	@echo ""
	@echo "  make start       — create venv if missing & print the activate command"
	@echo "  make install     — create venv and install dependencies"
	@echo "  make app         — start Streamlit dashboard"
	@echo "  make backtest    — run CLI backtest  (ARGS='--csv data/file.csv')"
	@echo "  make live-mock   — run fake live flow (ARGS='--scenario target')"
	@echo "  make live-session — run Kite WebSocket worker (ARGS='--config data/live_sessions/.../config.json --session-id ... --status-path ... --tick-log-path ...')"
	@echo "  make live-stop   — stop tracked live worker/caffeinate process (ARGS='--force' optional)"
	@echo "  make kill-workers — kill ALL live+paper workers, mock/sim runners & caffeinate (keeps Streamlit)"
	@echo "  make kill-streamlit — force shut down ALL Streamlit sessions (keeps trading workers)"
	@echo "  make download    — download Kite data (ARGS='--symbol NIFTY')"
	@echo "  make test        — run pytest"
	@echo "  make test-cov    — run pytest with coverage"
	@echo "  make logs        — tail live log file"
	@echo "  make clean       — remove cache files"
	@echo ""

.PHONY: venv start install app backtest live-mock live-session live-stop kill-workers kill-streamlit download test test-cov logs clean help
