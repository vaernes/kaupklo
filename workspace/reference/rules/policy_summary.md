# Broker Policy Summary (Non-Authoritative Mirror)

> Runtime enforcement lives exclusively in `config/policy.yaml` inside `nordnet-guard`.

- **Default `execution_mode`:** `guarded_approval` (live-reloaded by `nordnet-guard` when `config/policy.yaml` changes)
- **Available modes:** `shadow` | `guarded_approval` | `direct_llm` (requires `direct_llm.confirm_opt_in: true`)
- **Lead approval options (`lead_approval_mode`):** `manual_promote` (09:05 trades only user-promoted leads in `leads/approved/`) | `auto_unless_dismissed` (09:05 trades promoted and pending inbox leads unless dismissed)
- **Guarded caps:** 5,000 NOK max `BUY` order, 3 `BUY` orders/Oslo day, `LIMIT`-only, ±2.0% live price band, allowlist (`EQNR`, `DNB`, `KOG`, `MOWI`, `ORK`, `TEL`). Verified position-closing `SELL` exits (`qty <= held_quantity`) are exempt from `max_order_nok`, `max_orders_per_day`, and `allowed_tickers` while still enforcing `LIMIT`-only and ±2.0% live price band.
- **Direct LLM caps (when opted in):** Bypass allowlist & `LIMIT`-only; optional `max_order_nok` (`25000`) & `max_orders_per_day` (`20`); `KILL_SWITCH` + `audit.jsonl` remain active.
- **Official Nordnet MCP Beta guardrails (`nordnet_mcp`):** Client-side `max_orders_per_minute: 5` (below Nordnet's 6/min cap), `12.0h` session TTL tracking, Phase-1 equity-only `allowed_instrument_types` (`STOCK`/`EQUITY`/`SHARE`/`AKSJE`), and optional `designated_account_id` pinning to enforce isolated agent-account routing across all modes.
- **Modeled fee classes (`cost_model.fee_class`):** `mini` (`0.15%`, min `29 NOK`), `normal` (`0.049%`, min `79 NOK`), `bonus` (`0.040%`, min `69 NOK`), `vip` (`0.035%`, min `39 NOK`), `student` (`0.15%`, min `1 NOK`), `zero` (`0%`, `0 NOK` baseline) + configurable slippage (`5 bps`/side default).
