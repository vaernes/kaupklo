# Honest Outcome Ledger Methodology

Inspired by `naimkatiman/tradeclaw`: every generated row stays in SQLite so strategy evaluation reflects costs and misses honestly.

## What Gets Logged
- `OPEN` / `CLOSED` — Live executed trades (actual broker fills overwrite modeled fees if supplied).
- `SHADOW` — Simulated signals run during shadow mode.
- `VETOED` — Quant-qualified candidates blocked by Market Scout.
- `EXCLUDED` — Allowlist tickers failing trend, liquidity, or earnings filters.
- `ABORTED` / `DENIED` — Proposals stopped by spread/gap checks, `policy.yaml`, or `KILL_SWITCH`.

## Modeled Costs (Nordnet Norway, Dec 2026)
- **Mini (`fee_class: "mini"`):** `0.15%` per side, minimum **29 NOK** (break-even at 19,333 NOK). On a 5,000 NOK round-trip, fees alone are 58 NOK (**1.16% drag**) before slippage.
- **Normal (`fee_class: "normal"`):** `0.049%` per side, minimum **79 NOK**.
- **Slippage:** Default `5.0 bps` per side (configurable in `config/policy.yaml`).

## Metrics
- **Net R-multiple:** `(Gross PnL - Round-Trip Costs) / (|Entry - Planned Stop| * Quantity)`
- **Mode Comparison:** Filter `/api/ledger/summary?execution_mode=...` to compare `shadow`, `guarded_approval`, and `direct_llm` net expectancy and max drawdown side-by-side.
