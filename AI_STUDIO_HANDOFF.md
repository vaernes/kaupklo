# Google AI Studio Handoff Specification — Kaupklo (v2)

Paste this document into Google AI Studio System Instructions or link the repository via GitHub.

## Project Summary
**Kaupklo** is a self-hosted, OpenClaw-style stock market monitoring and trading workbench for Oslo Børs (`.OL`) via Nordnet MCP. Built around:
- **ICM plain-text memory & handoffs** (`workspace/`)
- **Pure OpenAI-API model agnosticism** (`Pydantic AI` `OpenAICompatibleProvider` + `config/providers.yaml`)
- **Three selectable execution modes** (`shadow`, `guarded_approval` default, and opt-in `direct_llm`)
- **Honest Outcome Ledger** (SQLite, modeled Nordnet fees/slippage, R-multiples, no cherry-picking, mode-by-mode comparison)
- **Deferred notification hook** (`NoOpNotifier` stub ready for future SIGNL4 / `ntfy` / Telegram)

## Key Architectural Decisions
1. **Execution Modes (`config/policy.yaml`):**
   - `shadow`: Proxy blocks order tools (`SHADOW_BLOCK`); full analysis + ledger tracking continues.
   - `guarded_approval` *(default)*: Dual-agent split, deterministic quant trend/exit rules (`Close > SMA200`, 10M NOK turnover, `2.5x ATR14` trailing stop), LLM catalyst veto only, allowlist, `LIMIT`-only, `max_order_nok`, daily cap, live price-band check, and Nordnet manual approval (`Med din godkjenning`).
   - `direct_llm`: Explicit opt-in (`confirm_opt_in: true`) matching Nordnet MCP `Full autonomi`. Lets the LLM trade directly without quant screen, allowlist, `LIMIT`-only restriction, or standard per-order caps (optional `direct_llm` outer ceilings supported), while keeping `KILL_SWITCH`, `audit.jsonl`, broker credential isolation in `nordnet-guard`, and full ledger tagging.
2. **Honest Outcome Ledger (`src/quant/ledger.py`):**
   - Inspired by `naimkatiman/tradeclaw`. Persists every row—`OPEN`, `CLOSED`, `VETOED`, `EXCLUDED`, `SHADOW`, `ABORTED`, `DENIED`—with SHA-256 input provenance hash.
   - Default fee model mirrors Nordnet Norway Mini (`max(29 NOK, 0.15%)` per side as of Dec 2026) and Normal (`max(79 NOK, 0.049%)` per side), plus configurable slippage bps.
   - Computes `gross_r`, `cost_r`, `net_r`, win rate, net expectancy, max drawdown, and comparative summaries grouped by `execution_mode`.
3. **Future Notifications (`src/gateway/notifications.py`):**
   - Stubbed behind a `Notifier` Protocol returning no-op today. Designed so SIGNL4 inbound webhook/REST v2 (`X-S4-Api-Key`), `ntfy`, or Telegram can be added in Phase 6 without modifying agent logic.
4. **Pure OpenAI-API Router (`src/gateway/llm_router.py`):**
   - Zero vendor-specific SDKs; works with Mistral Cloud, Gemini OpenAI-compat, OpenAI, local Ollama/vLLM, or LiteLLM.

## Next Step
Continue from **Phase 1** in `IMPLEMENTATION_PLAN.md`: wire live quote price-band checks and idempotency deduplication into `src/proxy/nordnet_guard.py`, then integrate `src/quant/ledger.py` into Phase 2 ingestion/scoring.
