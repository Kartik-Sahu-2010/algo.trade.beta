# Claude Code Subagents

Project-specific Claude Code subagents live in `.claude/agents/`. They are intended for repeated future work where the task benefits from a focused playbook and a smaller context window.

## Available Agents

| Agent | Use for |
|---|---|
| `algo-trade-task-orchestrator` | Broad or unclear cross-module work; routes to the right specialist playbook |
| `strategy-architect` | Strategy logic analysis, Pine Script parity, EMA pullback state changes, entry/exit rule design |
| `strategy-onboarding-engineer` | Adding a new `BaseStrategy` implementation and registering it in the strategy registry |
| `engine-solid-architect` | Backtest/live engine changes, SOLID boundaries, broker/data/risk orchestration |
| `live-execution-architect` | Paper/live worker, closed-candle processing, live orders, reconciliation, audit writes |
| `live-monitor-ui-specialist` | Streamlit Live Monitor, chart refresh, IST display, persistence, audit UI |
| `critical-bug-hunter` | Severe regressions, money-risk defects, root-cause analysis, high-risk behavior review |
| `corner-case-test-designer` | Boundary matrices, regression tests, edge cases across strategy, engine, live I/O, charts |
| `log-forensics-analyst` | Reading logs, live session files, audit CSVs, order/trade timelines, incident reconstruction |
| `live-incident-root-cause-investigator` | Focused root-cause reports for paper/live incidents, missed trades, failed orders, worker stops, or chart/audit mismatches |
| `live-audit-requirements-architect` | Designing robust audit/log requirements and tests so future live/paper incidents are explainable |
| `docs-mermaid-maintainer` | README/CLAUDE/docs updates and Mermaid flowcharts that match the code |

## How To Invoke

Ask Claude Code naturally, for example:

```text
Use the algo-trade-task-orchestrator to plan this cross-module change.
Use the strategy-onboarding-engineer to add a new EMA strategy.
Use the log-forensics-analyst to explain what happened to today's failed order.
Use the live-incident-root-cause-investigator to investigate why the 10:52 LIVE signal did not execute.
Use the live-audit-requirements-architect to improve logs so future failed exits are explainable.
Use the docs-mermaid-maintainer to update the live execution flowchart.
Use the critical-bug-hunter to inspect this order duplication issue.
```

## Shared Safety Rules

- Read root `CLAUDE.md` before modifying code.
- Preserve strategy, broker, data, risk, and engine boundaries.
- Never introduce lookahead bias with future candle access.
- Keep live trading gates intact.
- Prefer focused tests around changed behavior.
- Never hardcode Kite credentials or secrets.
- Treat `logs/` and `data/live_sessions/` as operational evidence, not source code.
- Prefer `live-incident-root-cause-investigator` for incident reports and `live-audit-requirements-architect` for audit design changes.