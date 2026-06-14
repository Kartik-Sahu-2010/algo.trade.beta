# /app — Start the Streamlit dashboard

Run the Algo Trade Streamlit app.

## What to do

1. Check the venv exists:
   ```bash
   ls .venv/bin/python
   ```
   If missing, tell the user to run:
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```

2. Start the app:
   ```bash
   .venv/bin/streamlit run src/ui/app.py
   ```

3. Tell the user the app is running at http://localhost:8501 and to go to **🔑 Kite Auth** first if they haven't logged in yet.
