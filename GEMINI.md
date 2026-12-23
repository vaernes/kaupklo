---
description: Core architecture, execution modes, security invariants, and engineering standards for NordClaw.
---

# NordClaw — Antigravity Workspace Rules

You are working on NordClaw, a self-hosted, OpenClaw-style stock market monitoring and trading workbench. Real capital may be connected via Nordnet MCP (or future broker MCP connectors). Follow these architectural boundaries closely.

## Core Architecture & Safety Boundaries
1. **Strict OpenAI-API Model Agnosticism:** Route LLM calls through `src/gateway/llm_router.py` using `pydantic_ai.providers.openai_compatible.OpenAICompatibleProvider` and `config/providers.yaml`. Avoid importing vendor-specific SDKs inside agent or gateway code.
2. **Broker Credential Isolation:** Only `src/proxy/nordnet_guard.py` (running in its own container) holds `NORDNET_MCP_TOKEN` and connects to `NORDNET_MCP_URL`. Keep brokerage secrets out of `workspace/` and LLM prompts.
3. **Read-Only Policy & Explicit Execution Modes:** Runtime mode and hard limits live in `config/policy.yaml` (mounted read-only in `nordnet-guard`). Supported modes:
   - `shadow`: Blocks order tools and logs `SHADOW_BLOCK` to `audit.jsonl`.
   - `guarded_approval` *(default)*: Enforces allowlist, `LIMIT`-only orders, `max_order_nok`, daily order cap, live quote price band, and deterministic quant/exit rules.
   - `direct_llm`: Opt-in autonomous mode requiring BOTH `execution_mode: direct_llm` AND `direct_llm.confirm_opt_in: true`. Allows the LLM to bypass the quant screen, allowlist, `LIMIT`-only rule, and standard per-order caps (subject to any optional `direct_llm` outer ceilings). **Even in `direct_llm` mode, keep `KILL_SWITCH`, `audit.jsonl`, credential isolation, and Honest Outcome Ledger logging enabled.**
4. **Honest Outcome Ledger (No Cherry-Picking):** Log every signal, vetoed/rejected candidate, shadow order, and live execution row via `src/quant/ledger.py`, tagged with `execution_mode`, modeled Nordnet fees/slippage, and input SHA-256 hash. Do not drop losing or excluded rows when computing metrics.
5. **No General OS/Shell Tools:** Do not grant trading agents shell execution, browser automation, or arbitrary filesystem write access outside scoped ICM directories.
6. **Notification Stubs Only (Deferred):** Keep mobile push/alerting (`SIGNL4`, `ntfy`, Telegram) behind the `Notifier` protocol in `src/gateway/notifications.py` defaulting to `NoOpNotifier` until Phase 6.
7. **Localhost-Only UI:** Bind the Web Control UI and Gateway to `127.0.0.1` by default.

## Key Reference Documents
- Architecture & modes: `ARCHITECTURE.md`
- Phased implementation roadmap: `IMPLEMENTATION_PLAN.md`
- Ledger methodology: `workspace/reference/rules/ledger_methodology.md`
- ICM workspace rules: `workspace/CONTEXT.md`

## Coding Conventions
- Python 3.12+, strict type hints, Pydantic v2 schemas for IPC/file handoffs.
- Use `Decimal` for currency, share quantity, and order-value checks in `src/proxy/`.
- Atomic file writes (`tmp` + `os.replace`) for JSON and PNG artifacts written to `workspace/`.
- Write `pytest` tests for every policy mode transition, ledger fee/R-multiple formula, and quant indicator calculation before advancing phases.
