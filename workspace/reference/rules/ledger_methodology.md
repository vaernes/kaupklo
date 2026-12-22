# Honest Outcome Ledger Methodology

Inspired by `naimkatiman/tradeclaw`: every generated row stays in SQLite so strategy evaluation reflects costs and misses honestly.

## What Gets Logged
- `OPEN` / `CLOSED` — Live executed trades (actual broker fills overwrite modeled fees if supplied).
- `SHADOW` — Simulated signals run during shadow mode.
- `VETOED` — Quant-qualified candidates blocked by Market Scout.
- `EXCLUDED` — Allowlist tickers failing trend, liquidity, or earnings filters.
- `ABORTED` / `DENIED` — Proposals stopped by spread/gap checks, `policy.yaml`, or `KILL_SWITCH`.

## Modeled Costs (Nordnet Norway)
- **Mini (`fee_class: "mini"`):** `0.15%` per side, minimum **29 NOK** (break-even at 19,333 NOK; cheapest standard tier up to ~52,667 NOK).
- **Normal (`fee_class: "normal"`):** `0.049%` per side, minimum **79 NOK** (0–15 trades/mo; break-even at 161,224 NOK).
- **Bonus (`fee_class: "bonus"`):** `0.040%` per side, minimum **69 NOK** (16–30 trades/mo; cheaper than Mini above ~46,000 NOK).
- **VIP (`fee_class: "vip"`):** `0.035%` per side, minimum **39 NOK** (31+ trades/mo; cheaper than Mini above ~26,000 NOK).
- **Student (`fee_class: "student"`):** `0.15%` per side, minimum **1 NOK** (under-25 students).
- **Zero (`fee_class: "zero"`):** `0.0%` commission, **0 NOK** minimum (slippage-only baseline).
- **Slippage:** Default `5.0 bps` per side (configurable in `config/policy.yaml` and GUI).

## Metrics
- **Net R-multiple:** `(Gross PnL - Round-Trip Costs) / (|Entry - Planned Stop| * Quantity)`
- **Mode Comparison:** Filter `/api/ledger/summary?execution_mode=...` to compare `shadow`, `guarded_approval`, and `direct_llm` net expectancy and max drawdown side-by-side.
