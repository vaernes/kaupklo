# NordClaw — System Architecture Specification (v2)

## 1. Objective
Build **NordClaw**, a self-hosted, 24/7 stock monitoring and trading workbench inspired by OpenClaw's persistent gateway + chat control plane, specialized for equity trading across Nordic, US, and European exchanges (via Nordnet MCP and future broker MCP connectors). It supports both disciplined rule-guarded trading and an explicit opt-in autonomous **Direct LLM Execution** mode, with every decision audited in an **Honest Outcome Ledger**.

## 2. Core Design Principles
- **Model-Agnostic by Construction:** Every LLM call speaks the standard OpenAI `/v1/chat/completions` contract (`base_url`, `api_key`, `model`) via `Pydantic AI`'s `OpenAICompatibleProvider`. Models hot-swap via `config/providers.yaml`.
- **Glass-Box Memory (ICM):** Strategies, advisory rules, per-ticker dossiers, and inter-agent leads live as human-readable Markdown/JSON under `workspace/`.
- **Honest Outcome Ledger:** Inspired by `naimkatiman/tradeclaw`, every generated signal, veto, exclusion, shadow trade, and live fill is persisted append-first in SQLite with modeled Nordnet brokerage fees, slippage, R-multiples, and input provenance hashes—allowing side-by-side comparison of `shadow`, `guarded_approval`, and `direct_llm` net expectancy after costs.
- **Explicit Execution Modes (Selectable in `config/policy.yaml`):**
  1. `shadow` — Read-only analysis and full ledger tracking; proxy blocks all broker writes (`SHADOW_BLOCK`).
  2. `guarded_approval` *(default)* — Dual-agent isolation, deterministic quant screening/exits, allowlist, `LIMIT`-only, per-order caps, price-band check, and Nordnet manual approval (`Med din godkjenning`).
  3. `direct_llm` — Opt-in autonomous LLM execution (pairs with Nordnet MCP `Full autonomi`). Requires BOTH `execution_mode: direct_llm` AND `direct_llm.confirm_opt_in: true`. Allows an LLM agent to select tickers, sizing, and order types directly, bypassing the quant screen, allowlist, and standard per-order caps—while keeping `KILL_SWITCH`, `audit.jsonl`, credential isolation, and optional outer ceiling caps (`direct_llm.max_order_nok`, `direct_llm.max_orders_per_day`) in `nordnet-guard`.
- **Deferred Notification Hook:** Mobile push and interactive alert escalation (e.g., **SIGNL4**, `ntfy`, or Telegram) are intentionally out of scope for v1, abstracted behind `src/gateway/notifications.py` (`NoOpNotifier` by default).

## 3. Component Topology

| Component | Stack | Network / Secret Boundary |
|---|---|---|
| **Web Control UI** | NiceGUI (starter) or React + Vite + TradingView Lightweight Charts | Served on `127.0.0.1:8000` (Tailscale/SSH for remote access). Holds no secrets. |
| **Trading Gateway Daemon** | Python FastAPI + WebSockets + `APScheduler` | Runs in `nordclaw-gateway` container. Owns chat sessions, schedules, LLM router, ledger API, and ICM I/O. No Nordnet token. |
| **OpenAI-Compatible Router** | `Pydantic AI` (`OpenAIChatModel` + `OpenAICompatibleProvider`) | Resolves provider + model dynamically from `config/providers.yaml`. |
| **Market Scout Agent** | Pydantic AI Agent + yfinance (or OpenBB v5 openbb-yfinance) + NewsWeb JSON/RSS | RO on `strategies`/`rules`; RW on `leads/inbox/` and append-only `stocks/`. No broker tools. |
| **Trade Manager Agent** | Pydantic AI Agent + `src/quant/` + MCP Client | In `guarded_approval`, verifies leads deterministically with no raw web browsing. In `direct_llm`, receives explicit autonomous execution prompt & mode badge (still isolated from broker token). |
| **FastMCP Broker Proxy** | `FastMCP` (`create_proxy` + `TradingPolicyMiddleware`) | Runs in isolated `nordnet-guard` container. Sole holder of `NORDNET_MCP_TOKEN`. Mounts `config/policy.yaml` read-only. Writes append-only `audit.jsonl`. |
| **Honest Outcome Ledger** | SQLite (`src/quant/ledger.py`) | Records all signals/trades/exclusions tagged by `execution_mode` with modeled Nordnet fees & slippage. |
| **Notification Adapter (Future)** | `src/gateway/notifications.py` (`NoOpNotifier`) | Placeholder interface for future SIGNL4 webhook / REST v2, `ntfy`, or Telegram alerts. |

> **Deployment Modes:** `nordnet-guard` and `nordclaw-gateway` run either as isolated Docker containers (default 24/7 headless server mode) or as two bundled local OS sidecar processes backed by OS Keyring secret storage (Phase 4B desktop mode for Windows, macOS, and Linux — zero Docker or Python required).

## 4. Daily Two-Window Pipeline (CET — `guarded_approval` & `shadow`)
1. **17:00 CET — Ingest (`src/quant/`)**: Fetch daily OHLCV bars via standalone `yfinance` (`.OL`, >=400 trading days; compatible with OpenBB v5 `openbb-yfinance` / `obb.yfinance`) and Oslo Børs NewsWeb JSON API (`api3.oslo.oslobors.no/v1/newsreader/list`, with optional RSS fallback) into immutable snapshots under `workspace/runs/YYYY-MM-DD/`.
2. **17:02 CET — Deterministic Trend & Exit Engine**: Filter `Close > SMA200`, 20-day avg turnover >= 10M NOK, no earnings blackout; check hard exits (`Close < SMA50` or `Close < highest_close - 2.5 * ATR14`). Log rejected/excluded tickers to the Honest Outcome Ledger as `EXCLUDED`.
3. **17:03 CET — LLM Catalyst Veto (Market Scout)**: Emit `CatalystVerdict` JSON; log `VETO` / `MANUAL_REVIEW` outcomes to the ledger alongside `CONFIRM`. Append dated note to `workspace/reference/stocks/{TICKER}.md`.
4. **17:05 CET — Sizing, Ledger Staging & Approval Charts**: Inverse-volatility sizing capped by `max_position_pct` and `max_order_nok`, SHA-256 idempotency key, `mplfinance` PNGs in `workspace/runs/YYYY-MM-DD/charts/`.
5. **09:05 CET — Post-Open Pricing & Gate**: Check live bid/ask spread (<= 1.0%) and overnight gap (<= 3.0%), submit limit order to `nordnet-guard`, record result in ledger (`OPEN` / `ABORTED` / `DENIED`), and await Nordnet manual approval.

*(In `direct_llm` mode, the user can also run an autonomous direct agent session or schedule that calls allowed order tools through `nordnet-guard` without the deterministic trend gate, tagged `execution_mode="direct_llm"` in both `audit.jsonl` and the Honest Outcome Ledger.)*

## 5. Web Control UI Workspaces
1. **Agent Console**: Market Scout & Trade Manager chat tabs, live OpenAI-API model picker, active `execution_mode` badge (with clear visual distinction when `direct_llm` is active), and tool-call traces.
2. **Lead Inbox**: Table backed by `workspace/leads/inbox/` with Promote / Dismiss controls.
3. **Chart & Stock Dossier**: TradingView Lightweight Charts + Markdown editor for `workspace/reference/stocks/{TICKER}.md`.
4. **Order Gate & Safety Bar**: Live connection health, `KILL_SWITCH` toggle, staged orders, and `audit.jsonl` tail.
5. **Honest Outcome Ledger**: Cost-adjusted net expectancy, win rate, drawdown, R-multiple distribution, excluded/vetoed row counts, and mode-by-mode comparison (`shadow` vs. `guarded_approval` vs. `direct_llm`).
6. **Heartbeats & Providers**: Pause/trigger cron jobs, test OpenAI-compatible endpoints, and inspect future notification adapter status (`disabled / NoOp`).
