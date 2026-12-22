# Repository Agent Instructions

Follow all rules defined in `GEMINI.md` and `ARCHITECTURE.md`.

## Directory Ownership
- `src/proxy/` — Fail-closed `FastMCP` policy proxy supporting `shadow`, `guarded_approval`, and opt-in `direct_llm` execution modes. Security-critical; changes require `pytest` coverage.
- `src/quant/` — Deterministic data ingestion (`OpenBB` + NewsWeb RSS), trend/exit math (`pandas`/`NumPy`), `mplfinance` approval charts, and the SQLite Honest Outcome Ledger (`ledger.py`).
- `src/gateway/` — FastAPI WebSocket control plane, `APScheduler` heartbeats, Pydantic AI OpenAI-compatible router, schemas, and future `Notifier` interface (`notifications.py`).
- `workspace/` — ICM plain-text memory and handoff tree. Keep secrets, `.env` files, and broker tokens out of `workspace/`.
- `config/` — `providers.yaml` (OpenAI-compatible endpoints) and `policy.yaml` (execution mode, hard caps, and fee modeling assumptions).

## Development Workflow
1. Default to `shadow` or `guarded_approval` against a local mock / paper-trading MCP before connecting Nordnet MCP.
2. When testing `direct_llm` mode, test against paper-trading first and confirm `KILL_SWITCH` still blocks orders immediately.
3. Work through `IMPLEMENTATION_PLAN.md` phase by phase and run `pytest -q` after each change.
