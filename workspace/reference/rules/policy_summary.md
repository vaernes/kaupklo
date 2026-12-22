# Broker Policy Summary (Non-Authoritative Mirror)

> Runtime enforcement lives exclusively in `config/policy.yaml` inside `nordnet-guard`.

- **Default `execution_mode`:** `guarded_approval`
- **Available modes:** `shadow` | `guarded_approval` | `direct_llm` (requires `direct_llm.confirm_opt_in: true`)
- **Guarded caps:** 5,000 NOK max order, 3 orders/UTC day, `LIMIT`-only, ±2.0% live price band, allowlist (`EQNR`, `DNB`, `KOG`, `MOWI`, `ORK`, `TEL`)
- **Direct LLM caps (when opted in):** Bypass allowlist & `LIMIT`-only; optional `max_order_nok` (`null`) & `max_orders_per_day` (`20`); `KILL_SWITCH` + `audit.jsonl` remain active.
- **Modeled fee class:** Nordnet Mini (`0.15%`, min `29 NOK`/side) + `5 bps` slippage/side.
