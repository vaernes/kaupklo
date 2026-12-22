# Strategy: Oslo Børs Trend & Momentum (`guarded_approval`)

## Universe
Restricted to tickers listed in `config/policy.yaml` (`allowed_tickers`).

## Quantitative Entry Filter (All Must Pass)
1. **Primary Uptrend:** `Close > SMA200`
2. **Liquidity Floor:** 20-day average daily turnover >= `10,000,000 NOK`
3. **Earnings Blackout:** No scheduled quarterly earnings report within the next 2 trading days.

## Ranking Formula
```text
composite_score = (2.0 * mom_6m) + (3.0 * (SMA50 / SMA200 - 1)) - (4.0 * (ATR14 / Close))
```
Log filtered-out tickers as `EXCLUDED` in the Honest Outcome Ledger; pass the top 3–5 tickers to Market Scout.

## Mandatory Exit Rules (Bypasses LLM)
Trigger a full-position `SELL` intent if at daily close:
- `Close < SMA50`, OR
- `Close < ratcheted_trailing_stop` (`highest_close_since_entry - 2.5 * ATR14`, ratcheted upward only).
