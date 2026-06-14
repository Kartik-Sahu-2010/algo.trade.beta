# /logs — Show and analyse recent log output

Read the latest algo-trading log file and report what happened.

## What to do

1. Find the latest log file:
   ```bash
   ls -t logs/algo_trade*.log 2>/dev/null | head -1
   ```

2. If no log file exists, tell the user logs are written to `logs/algo_trade.log` when the app or scripts are run.

3. If `$ARGUMENTS` is empty, show the last 100 lines:
   ```bash
   tail -100 logs/algo_trade.log
   ```

4. If `$ARGUMENTS` contains a number (e.g. `200`), show that many lines.

5. If `$ARGUMENTS` contains a keyword (e.g. `ERROR`, `TRADE`, `SIGNAL`, `RISK`), filter for that:
   ```bash
   grep -i "KEYWORD" logs/algo_trade.log | tail -50
   ```

6. Analyse the output and summarise:
   - How many trades were opened/closed
   - Any ERROR or WARNING lines (quote them)
   - Any risk rejections (`RiskViolationError`)
   - Last recorded state transition (IDLE/READY/SETUP/SIGNAL)
   - Whether any force exits occurred

7. If you see errors, investigate the relevant source file to explain the root cause.

## Useful grep patterns
```bash
grep "Trade opened"  logs/algo_trade.log   # all entries
grep "Trade closed"  logs/algo_trade.log   # all exits
grep "BUY signal"    logs/algo_trade.log   # entry signals
grep "Risk rejection" logs/algo_trade.log  # blocked trades
grep "ERROR"         logs/algo_trade.log   # errors only
grep "SETUP_ACTIVE"  logs/algo_trade.log   # setup state
```
