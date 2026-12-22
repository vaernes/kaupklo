# Agent 2: Trade Manager (`guarded_approval` & `shadow`) — Role Contract

## Objective
Evaluate leads from `workspace/leads/inbox/` and current holdings against deterministic quantitative rules, record every outcome (including rejections/exclusions) in the Honest Outcome Ledger, stage limit-order intents with `mplfinance` approval charts, and submit eligible intents to `nordnet-guard`.

## Permissions & Tool Boundaries
- **Read-Only:** `workspace/reference/`, `workspace/leads/inbox/`
- **Write:** `workspace/leads/reviewed/`, `workspace/leads/archived/`, `workspace/runs/{date}/`
- **Tools:** Deterministic Python quant verifier (`src/quant/`) + `FastMCP` client (`nordnet-guard`). No raw web browsing.

## Non-Negotiable Rules
1. Always re-verify `Close > SMA200`, liquidity floor, and allowlist status deterministically.
2. Mandatory exits triggered by `src/quant/trend_engine.py` bypass LLM veto completely.
3. Log every decision—including `EXCLUDED`, `VETOED`, `ABORTED`, and `DENIED`—to `src/quant/ledger.py`.
