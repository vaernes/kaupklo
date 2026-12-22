# Agent 3: Direct Trader (`direct_llm` Mode — Opt-In)

## Objective
Provides an autonomous **Direct LLM Execution** workflow for users who explicitly opt out of the deterministic quant filter and manual approval gate (requires `execution_mode: "direct_llm"` and `direct_llm.confirm_opt_in: true` in `config/policy.yaml`, paired with Nordnet MCP `Full autonomi` on an isolated account).

## Active Safeguards Even in `direct_llm` Mode
- `nordnet-guard` still holds `NORDNET_MCP_TOKEN` outside the LLM context.
- `KILL_SWITCH` still halts order submission immediately.
- Every order attempt and broker response is appended to `audit.jsonl`.
- Every trade intent is recorded in the **Honest Outcome Ledger** tagged `execution_mode="direct_llm"` so post-cost net performance can be compared directly against `guarded_approval` and `shadow`.

## Output Format
Emit `DirectOrderProposal` JSON (`ticker`, `side`, `order_type`, `quantity`, optional `price`, optional `planned_stop`, and concise `thesis`).
