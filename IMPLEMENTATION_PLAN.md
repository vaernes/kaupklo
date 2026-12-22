# Phased Implementation Plan

Execute one phase at a time. Confirm tests pass (`pytest -q`) before moving forward.

## Phase 1 — Fail-Closed FastMCP Proxy & Execution Modes
- [x] Complete `src/proxy/nordnet_guard.py` with live quote price-band check (±2% vs upstream `get_quote` in `guarded_approval`) and idempotency-key deduplication in `audit.jsonl`.
- [x] Expand `tests/test_policy_engine.py` / `tests/test_proxy_integration.py` to test full FastMCP middleware integration across all three modes:
  - `shadow`: order tools return `SHADOW_BLOCK`; read-only tools work.
  - `guarded_approval`: enforces allowlist, `LIMIT`-only, `max_order_nok`, daily order cap, and `KILL_SWITCH`.
  - `direct_llm`: fails closed without `confirm_opt_in: true`; when opted in, bypasses allowlist/`LIMIT`-only/standard caps while honoring `KILL_SWITCH`, `audit.jsonl`, and any optional `direct_llm` outer ceilings.
- [x] Wire `docker-compose.yml` to a local mock or `open-paper-trading-mcp` server for paper testing.

## Phase 2 — Deterministic Quant Engine, Charts & Honest Outcome Ledger
- [x] Add standalone `yfinance` + Oslo Børs NewsWeb JSON API (with optional RSS fallback) ingestion (`src/quant/ingest.py`) saving immutable daily snapshots under `workspace/runs/YYYY-MM-DD/`.
- [x] Wire `src/quant/ledger.py` into every pipeline stage so `EXCLUDED`, `VETOED`, `SHADOW`, `OPEN`, `CLOSED`, and `DENIED` rows are all captured with modeled Nordnet fees, slippage, and SHA-256 input provenance hashes.
- [x] Add CSV/JSON ledger export tests verifying `gross_r`, `cost_r`, `net_r`, and `mode` breakdowns match hand calculations.
- [x] Verify `src/quant/render_approval_chart.py` on synthetic OHLCV series.

## Phase 3 — OpenAI-Compatible Dual Agents & ICM Workspace
- [x] Implement Market Scout (`src/gateway/agents/scout.py`) returning `CatalystVerdict` and atomically writing `LeadItem` JSONs to `workspace/leads/inbox/`.
- [x] Implement append-only dossier updater (`src/gateway/icm.py`) preserving human-owned sections and capping the event log at 15 entries.
- [x] Implement Trade Manager (`src/gateway/agents/trader.py`) supporting both `guarded_approval` (re-verifies quant rules, no web browsing) and opt-in `direct_llm` (autonomous proposals tagged `direct_llm` in ledger & audit log).
- [x] Verify hot-swapping between two OpenAI-compatible providers via `config/providers.yaml`.

## Phase 4 — Trading Gateway Daemon & Web Control UI
- [x] Expand `src/gateway/app.py` with `APScheduler` heartbeats (17:00 CET scan, 09:05 CET pricing) and WebSocket streaming.
- [x] Build the localhost Web Control UI (NiceGUI or React + Vite + TradingView Lightweight Charts), including the **Honest Outcome Ledger** tab with `execution_mode` filter and explicit `DIRECT LLM` warning badge when active.

## Phase 4B — Cross-Platform Desktop App & First-Run Setup Wizard (No Docker / No Python Required)
- [x] Bundle an embedded Python runtime + native desktop wrapper (PyInstaller `packaging/kaupklo.spec` + `packaging/build_desktop.py` + `.github/workflows/build-desktop.yml` matrix for Linux/Windows/macOS) requiring zero Docker or Python knowledge.
- [x] Run `kaupklo-guard` and `kaupklo-gateway` as two isolated local OS sidecar processes communicating over `127.0.0.1` (`src/desktop/launcher.py`), storing LLM API keys and broker tokens in the OS Keyring (`src/desktop/secrets.py`) instead of plaintext `.env` files.
- [x] Add a first-run GUI Setup Wizard (`/ui/setup`, `/api/setup/status`, `/api/setup/complete`) for provider selection, API keys, paper/shadow onboarding, and `policy.yaml` limits while keeping Docker Compose as an optional 24/7 headless server deployment path.

## Phase 5 — Shadow Mode & Nordnet MCP Beta Cutover
- [ ] Run at least 20 trading days in `shadow` mode (or paper-trading MCP) and inspect the Honest Outcome Ledger after modeled Nordnet Mini/Normal fees and slippage before enabling live orders.
- [ ] Map exact Nordnet MCP beta tool names and argument schemas into `config/policy.yaml` and `src/proxy/nordnet_guard.py`.
- [ ] Connect an isolated Nordnet agent account (no margin/credit). Choose `Med din godkjenning` for `guarded_approval`, or explicitly enable `Full autonomi` only on capital reserved for `direct_llm` experimentation.

## Phase 6 (Future / Deferred) — Mobile Push & Alert Escalation
- [ ] Implement concrete adapters behind `src/gateway/notifications.py` (`Notifier` protocol):
  - **SIGNL4** inbound webhook (`POST https://connect.signl4.com/webhook/{teamSecret}`) or REST API v2 with `X-S4-Api-Key` header, optional `X-S4-AlertingScenario`, and outbound ack webhook handling.
  - **`ntfy`** or **Telegram** lightweight push alternatives.
- [ ] Keep notifications strictly read/ack-oriented initially (no order execution via unverified mobile replies).
