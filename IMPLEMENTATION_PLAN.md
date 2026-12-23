# NordClaw — Implementation Plan & Cutover Checklist

**Current release:** `1.0.0-beta.2` — All engineering phases (1–6, 4B), Official Nordnet MCP Beta guardrails & schema inspector, multi-exchange & FTS5 knowledge archive, and P0/P1/P1-2 safety fixes are complete and verified offline (`ruff check src tests packaging` + `pytest -q`).

## Completed Engineering Phases

### Phase 1 — Fail-Closed FastMCP Proxy & Execution Modes
- [x] Implemented live quote price-band check (±2% vs. upstream `get_quote` in `guarded_approval`) and `audit.jsonl`-backed idempotency-key deduplication in `src/proxy/nordnet_guard.py` and `src/proxy/policy_eval.py`.
- [x] Added full `FastMCP` middleware integration tests in `tests/test_proxy_integration.py` covering `shadow`, `guarded_approval`, `direct_llm` (unconfirmed vs. confirmed + outer ceilings), default-deny tool filtering, and `KILL_SWITCH`.
- [x] Added local paper-trading mock broker (`src/proxy/mock_broker_mcp.py`) wired as `paper-mcp` in `docker-compose.yml` (zero real Nordnet credentials).

### Phase 2 — Deterministic Quant Engine, Charts & Honest Outcome Ledger
- [x] Implemented standalone `yfinance` (`.OL`) and Oslo Børs NewsWeb JSON API (`api3.oslo.oslobors.no/v1/newsreader/list`, with optional `feedparser` RSS fallback) ingestion in `src/quant/ingest.py`, saving immutable SHA-256-hashed snapshots under `workspace/runs/YYYY-MM-DD/`.
- [x] Wired `src/quant/ledger.py` into `src/quant/trend_engine.py` (`run_quant_pipeline`) so `EXCLUDED`, `VETOED`, `SHADOW`, `OPEN`, `CLOSED`, `ABORTED`, and `DENIED` rows are recorded with modeled Nordnet fees, slippage, and SHA-256 provenance hashes.
- [x] Added atomic CSV/JSON ledger export methods and verified `gross_r`, `cost_r`, `net_r`, drawdown, and per-`execution_mode` breakdowns against hand calculations in `tests/test_quant_and_ledger_phase2.py`.
- [x] Verified headless `mplfinance` `BUY` and `SELL` approval chart rendering via `src/quant/render_approval_chart.py`.

### Phase 3 — OpenAI-Compatible Dual Agents & ICM Workspace
- [x] Implemented live hot-swap `OpenAIRouter` (`src/gateway/llm_router.py`) using `OpenAICompatibleProvider` only (zero vendor SDKs).
- [x] Implemented scoped ICM helpers and append-only dossier updater (`src/gateway/icm.py`) preserving human-owned sections byte-for-byte, capping the event log at 15 entries, and enforcing workspace path-traversal checks.
- [x] Implemented tool-less Market Scout (`src/gateway/agents/scout.py`) emitting `CatalystVerdict`, failing closed to `VETO` on errors/timeouts, and atomically writing confirmed `LeadItem` JSONs to `workspace/leads/inbox/`.
- [x] Implemented Trade Manager and opt-in Direct Trader (`src/gateway/agents/trader.py`) with deterministic lead re-verification, LLM-bypassing mandatory exits, post-open spread/gap checks, and `direct_llm` opt-in guard.
- [x] Verified all agent, ICM, and two-provider hot-swap flows offline in `tests/test_agents_and_icm_phase3.py`.

### Phase 4 — Gateway Daemon & Localhost Web Control UI
- [x] Expanded `src/gateway/app.py` with `APScheduler` weekday heartbeats (`src/gateway/scheduler.py`: `17:00` and `09:05 Europe/Oslo`), REST control/ledger/lead/dossier/readiness APIs, and WebSocket streaming (`/ws/console`) bound to `127.0.0.1` by default.
- [x] Built the 6-workspace NiceGUI Control UI (`src/gateway/ui.py`) mounted at `/ui`, including the **Honest Outcome Ledger** tab with `execution_mode` filter, 20-day shadow gate badge, and explicit `DIRECT LLM` warning banner/badge.
- [x] Verified API, scheduler, WebSocket, and UI mount in `tests/test_gateway_and_ui_phase4.py`.

### Phase 4B — Cross-Platform Desktop App & First-Run Setup Wizard
- [x] Added PyInstaller spec (`packaging/nordclaw.spec`), build script (`packaging/build_desktop.py`), and multi-OS workflow (`.github/workflows/build-desktop.yml` for Linux, Windows, macOS).
- [x] Built local OS sidecar supervisor (`src/desktop/launcher.py`, `src/desktop/main.py`) and OS Keyring secret isolation (`src/desktop/secrets.py`, `src/desktop/paths.py`), defaulting first-run desktop installs safely to `shadow` mode while keeping Docker Compose for 24/7 headless deployments.
- [x] Added the 3-step first-run Setup Wizard (`/ui/setup`, `/api/setup/status`, `/api/setup/complete`) and verified end-to-end in `tests/test_desktop_and_setup_phase4b.py`.

### Phase 5 — Shadow Readiness Gate, Schema Mapping & Pipeline Wiring
- [x] Implemented the 20-trading-day shadow cutover readiness evaluator (`src/quant/readiness.py`, `GET /api/readiness`, Control UI badge).
- [x] Added configurable `broker_schema` tool/argument aliases in `config/policy.yaml`, `src/proxy/policy_eval.py`, and `src/proxy/nordnet_guard.py`.
- [x] Wired the end-to-end daily EOD scan and open-pricing pipeline (`src/gateway/pipeline.py`) into `HeartbeatManager` defaults and verified in `tests/test_beta_readiness_and_notifications.py`.

### Phase 6 — Read/Ack-Only Notification Adapters
- [x] Implemented `Signl4Notifier` (inbound webhook + REST API v2 `X-S4-Api-Key` / `X-S4-AlertingScenario` + outbound ack parser at `POST /api/notifications/ack/signl4`), `NtfyNotifier`, and `TelegramNotifier` behind `Notifier` in `src/gateway/notifications.py`, keeping `NoOpNotifier` as default.
- [x] Kept notifications strictly read/ack-oriented (acks append to `workspace/runs/notification_acks.jsonl` and never trigger broker orders).

---

## Operator Cutover Checklist (Before Live Capital)
- [ ] Run at least **20 real trading days in `shadow` mode** and verify `GET /api/readiness` reports `ready_for_live: true`.
- [ ] Review post-cost expectancy, drawdown, win rate, and R-multiples in the **Honest Outcome Ledger** (Nordnet Mini/Normal fees + slippage included).
- [ ] Verify exact Nordnet MCP beta tool names and argument schemas against `broker_schema` in `config/policy.yaml`.
- [ ] Connect an isolated Nordnet agent account with **no margin/credit**: use `Med din godkjenning` for `guarded_approval`, or enable `Full autonomi` / `direct_llm` only with explicitly reserved capital.

## Post-Beta Ideas (Optional)
- [ ] Package native signed installers (`.msi`/`.exe`, `.dmg`, `.AppImage`) around the PyInstaller desktop bundles.
- [ ] Add an interactive TradingView Lightweight Charts view alongside the static `mplfinance` approval PNGs.
- [ ] Layer an optional hybrid/vector RAG semantic reranker (OpenAI-compatible `/v1/embeddings`) on top of the SQLite FTS5 `market_knowledge.sqlite` archive.
