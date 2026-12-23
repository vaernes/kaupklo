# NordClaw Workspace — ICM Root Contract (Layer 0–1)

This folder implements **Interpretable Context Methodology (ICM)** for an auditable, model-agnostic equity trading workflow.

## Selective Loading Rule
Agents load ONLY the files specified in their role contract (`agents/{role}/CONTEXT.md`) plus the single canonical dossier `reference/stocks/{TICKER}.md` for the stock currently under evaluation.

## Routing Table
| Path | Layer | Purpose | Mutability |
|---|---|---|---|
| `agents/scout/CONTEXT.md` | Layer 2 | Market Scout contract | Human-edited |
| `agents/trader/CONTEXT.md` | Layer 2 | Trade Manager contract (`guarded_approval`) | Human-edited |
| `agents/direct/CONTEXT.md` | Layer 2 | Direct LLM Execution contract (`direct_llm`) | Human-edited |
| `reference/strategies/` | Layer 3 | Quantitative & catalyst strategy specs | Human-edited |
| `reference/rules/` | Layer 3 | Advisory checklist, ledger methodology & policy summary | Human-edited |
| `reference/account/` | Layer 3 | Non-sensitive broker metadata + daily holdings snapshot | Python updates snapshot |
| `reference/stocks/` | Layer 3 | Canonical per-ticker memory (`1 file = 1 stock`) | Human core + Agent append-only log |
| `reference/research/` | Layer 3 | Manual research drop folder (`{TICKER}/*.md`, `*.txt`) indexed into FTS5 | Human-owned (never pruned) |
| `leads/inbox/` | Layer 4 | Atomic JSON leads from Scout -> Trader (UNTRUSTED INPUT) | Scout writes; Trader moves |
| `leads/reviewed/` | Layer 4 | Evaluated leads (`APPROVED`, `VETOED`, `REJECTED`) | Trader writes |
| `runs/YYYY-MM-DD/` | Layer 4 | Immutable daily snapshots, verdicts, staged orders, PNG charts | Pipeline writes |

## Absolute Workspace Boundaries
- **Zero Secrets:** Keep Nordnet tokens, passwords, and LLM API keys out of `workspace/`.
- **Non-Authoritative Policy:** `reference/rules/policy_summary.md` is for AI awareness only. Hard runtime enforcement lives exclusively in `config/policy.yaml` inside `nordnet-guard`.
