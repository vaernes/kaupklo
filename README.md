# NordClaw

[![CI](https://github.com/vaernes/nordclaw/actions/workflows/ci.yml/badge.svg)](https://github.com/vaernes/nordclaw/actions/workflows/ci.yml)
[![Desktop Builds](https://github.com/vaernes/nordclaw/actions/workflows/build-desktop.yml/badge.svg)](https://github.com/vaernes/nordclaw/actions/workflows/build-desktop.yml)
[![Version](https://img.shields.io/badge/version-1.0.0--beta.5-orange)](https://github.com/vaernes/nordclaw/releases)
[![Python](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20Windows%20%7C%20macOS-lightgrey)](#option-1--desktop-app-no-docker--no-python)
[![Safety Mode](https://img.shields.io/badge/default%20mode-shadow%20%2F%20guarded__approval-2ea44f)](config/policy.yaml)
[![LLM](https://img.shields.io/badge/LLM-OpenAI--Compatible-6f42c1)](config/providers.yaml)
[![License: GPL v3](https://img.shields.io/badge/License-GPL--3.0--only-blue.svg)](LICENSE)
[![Code Style: Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

**NordClaw** (`1.0.0-beta.5`) — combining **Nord** (rooted in Nordic markets and Nordnet MCP, designed to expand across global broker MCPs) + **Claw** (English for Norwegian *klo*, a direct nod to OpenClaw & TradeClaw) — is a self-hosted, model-agnostic stock market monitoring and trading workbench for **Nordic, US, and European exchanges**. It pairs deterministic quantitative rules and fail-closed broker policy enforcement with plain-text **ICM (Interpretable Context Methodology)** memory, an **SQLite FTS5 Market Knowledge Archive**, and an **Honest Outcome Ledger**.

> **Beta Software — Trading Risk:** NordClaw is experimental software and has not been extensively validated for live trading. It is provided as-is, without warranty, and is not financial or investment advice. Trading can result in partial or total loss of capital. Signals, data, models, and safeguards may be incomplete or incorrect; no outcome or risk-free operation is guaranteed. You are responsible for independently verifying information, configuring the system, and every trading decision and order.

> **Official Nordnet MCP Beta Ready:** NordClaw integrates exclusively with the **Official Nordnet MCP** standard (zero unofficial cookie scraping) and enforces Nordnet's published beta guardrails client-side—read-only `shadow` default, *Manuell godkjenning* (`guarded_approval`), `<= 5 orders/min` client rate limiter (under Nordnet's 6/min ceiling), `12h` session TTL tracking, Phase-1 stock-only filtering, isolated agent-account ID pinning, and a live MCP Schema Inspector. See **[docs/NORDNET_MCP_BETA.md](docs/NORDNET_MCP_BETA.md)** for the full security & compliance brief.

![NordClaw Control UI — Honest Outcome Ledger & Nordnet Fee Models](docs/screenshots/honest-outcome-ledger.png)

### Screenshot Gallery

<table>
  <tr>
    <td align="center" width="320">
      <a href="docs/screenshots/honest-outcome-ledger.png"><img src="docs/screenshots/honest-outcome-ledger.png" alt="Honest Outcome Ledger" width="300" /></a><br />
      <sub><strong>Honest Outcome Ledger</strong><br />Nordnet fee tiers &amp; mode comparison</sub>
    </td>
    <td align="center" width="320">
      <a href="docs/screenshots/setup-wizard.png"><img src="docs/screenshots/setup-wizard.png" alt="First-Run Setup Wizard" width="300" /></a><br />
      <sub><strong>Setup Wizard</strong><br />3-step onboarding &amp; fee preview</sub>
    </td>
    <td align="center" width="320">
      <a href="docs/screenshots/agent-console.png"><img src="docs/screenshots/agent-console.png" alt="Agent Console" width="300" /></a><br />
      <sub><strong>Agent Console</strong><br />Streaming OpenAI-compatible chat</sub>
    </td>
    <td align="center" width="320">
      <a href="docs/screenshots/lead-inbox.png"><img src="docs/screenshots/lead-inbox.png" alt="Lead Inbox" width="300" /></a><br />
      <sub><strong>Lead Inbox</strong><br />Promote/Dismiss &amp; NewsWeb links</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="320">
      <a href="docs/screenshots/chart-dossier.png"><img src="docs/screenshots/chart-dossier.png" alt="Chart and Dossier" width="300" /></a><br />
      <sub><strong>Chart &amp; Dossier</strong><br />Stock memory &amp; approval charts</sub>
    </td>
    <td align="center" width="320">
      <a href="docs/screenshots/order-gate.png"><img src="docs/screenshots/order-gate.png" alt="Order Gate" width="300" /></a><br />
      <sub><strong>Order Gate</strong><br />Staged orders &amp; proxy audit log</sub>
    </td>
    <td align="center" width="320">
      <a href="docs/screenshots/kill-switch-dialog.png"><img src="docs/screenshots/kill-switch-dialog.png" alt="Kill Switch Confirmation" width="300" /></a><br />
      <sub><strong>Kill Switch</strong><br />1-click stop, confirmed release</sub>
    </td>
    <td align="center" width="320">
      <a href="docs/screenshots/heartbeats-providers.png"><img src="docs/screenshots/heartbeats-providers.png" alt="Heartbeats, Exchanges, and News Sources" width="300" /></a><br />
      <sub><strong>Exchanges &amp; Sources</strong><br />Scans, markets &amp; news connectors</sub>
    </td>
  </tr>
</table>

## Key Capabilities

- **Fail-Closed `FastMCP` Broker Proxy (`src/proxy/`):** Sole process holding `NORDNET_MCP_TOKEN`. Enforces default-deny tool filtering, allowlist, `LIMIT`-only orders, per-order/daily caps, ±2% live quote price band, `audit.jsonl` idempotency-key deduplication, configurable `broker_schema` aliases for Nordnet MCP, and an instant `KILL_SWITCH`.
- **Deterministic Quant Engine & Multi-Exchange Data (`src/quant/`):** Supports **8 Nordnet exchanges** (`XOSL` `.OL`, `XSTO` `.ST`, `XCSE` `.CO`, `XHEL` `.HE`, `XNAS`, `XNYS`, `XETR` `.DE`, `XLON` `.L`) configured in `config/exchanges.yaml` with split/dividend-adjusted daily OHLCV, timezone/market-hour metadata, and Nordnet cross-currency FX spread modeling (`auto_fx` / `manual_fx`). Scores `SMA50`/`SMA200`/`ATR14` trends, enforces ratcheting trailing-stop exits (bypassing LLMs), and renders headless `mplfinance` approval charts.
- **Pluggable Filings & Authenticated News Sources (`src/quant/news_sources.py`):** Configured in `config/news_sources.yaml`. Combines free official exchange filings (**Oslo Børs NewsWeb**, **SEC EDGAR** `8-K`/`10-Q`/`10-K`, and **Nordic Cision/MFN RSS**) with optional user-authenticated financial news APIs (**Finnhub**, **Alpha Vantage**, **Marketaux**) whose API keys stay strictly in your OS Keyring / gateway env.
- **OpenAI-Compatible Hot-Swap Router & Dual Agents (`src/gateway/`):** Uses `Pydantic AI`'s `OpenAICompatibleProvider` + `config/providers.yaml` (zero vendor SDKs) to switch between Mistral, Gemini, OpenAI, Ollama, vLLM, or LiteLLM on the fly. Runs a tool-less **Market Scout** (asymmetric catalyst veto) and **Trade Manager** (plus opt-in **Direct Trader**), updating append-only per-ticker dossiers capped at 15 entries.
- **Honest Outcome Ledger & 20-Day Shadow Gate (`src/quant/ledger.py`, `src/quant/readiness.py`):** Logs every signal, exclusion, veto, shadow trade, `PENDING_APPROVAL`, and live fill in SQLite with modeled Nordnet fees (`mini`, `normal`, `bonus`, `vip`, `student`, `zero`), slippage, R-multiples, and provenance hashes. Tracks distinct shadow trading days and expectancy warnings via `/api/readiness` before live Nordnet cutover.
- **Localhost Control UI & Desktop Mode (`src/gateway/ui.py`, `src/desktop/`):** 6-workspace NiceGUI Control UI (`Agent Console`, `Lead Inbox`, `Chart & Dossier`, `Order Gate`, `Honest Outcome Ledger`, `Heartbeats & Providers`), `APScheduler` weekday heartbeats (`17:00` and `09:05 Europe/Oslo`), WebSocket streaming (`/ws/console`), OS Keyring secret isolation, and a 3-step first-run **Setup Wizard** (`/ui/setup`).
- **Read/Ack-Only Notification Adapters (`src/gateway/notifications.py`):** Defaults to `NoOpNotifier`, with pluggable **SIGNL4** (webhook, REST v2 `X-S4-Api-Key`, outbound ack logger at `/api/notifications/ack/signl4`), **`ntfy`**, and **Telegram** adapters. Mobile acks never trigger broker orders.

## Quickstart

### Option 1 — Desktop App (No Docker / No Python)
Download the prebuilt archive for your platform directly from **[GitHub Releases](https://github.com/vaernes/nordclaw/releases)** (no GitHub login required; built automatically via `packaging/build_desktop.py`):

| Platform | Release Asset (`<ver>` + 7-char Git hash `<sha>`) | Run after extracting |
|---|---|---|
| **Linux (x64)** | `nordclaw-<ver>-<sha>-linux-x64.tar.gz` | `tar -xzf nordclaw-*-linux-x64.tar.gz && ./nordclaw/nordclaw` |
| **Windows (x64)** | `nordclaw-<ver>-<sha>-windows-x64.zip` | Unzip and run `nordclaw\nordclaw.exe` |
| **macOS (Apple Silicon)** | `nordclaw-<ver>-<sha>-macos-arm64.tar.gz` | `tar -xzf nordclaw-*-macos-arm64.tar.gz && ./nordclaw/nordclaw` |
| **Checksums** | `SHA256SUMS.txt` | Verify with `sha256sum -c SHA256SUMS.txt` (or `shasum -a 256 -c`) |

> **Release Versioning Rule:** `pyproject.toml` is the single version source (e.g. `1.0.0b1` → `1.0.0-beta.1`). Every release build stamps the 7-character Git commit hash as its build ID (`<ver>+<sha>` in `BUILD_INFO.json` and `/api/health`, and `nordclaw-<ver>-<sha>-<platform>` in download filenames). Release tags must match `pyproject.toml` (`vMAJOR.MINOR.PATCH`, `vMAJOR.MINOR.PATCH-(alpha|beta|rc).N`, or commit-pinned `v<ver>-<sha>`).

On launch, NordClaw starts three isolated local sidecar processes (`paper-mcp`, `nordclaw-guard`, and `nordclaw-gateway`) bound strictly to `127.0.0.1`, stores API keys and broker tokens in your OS Keyring, and opens the 3-step **Setup Wizard** at `http://127.0.0.1:8000/ui/setup` defaulting safely to `shadow` mode.

### Option 2 — Local Development from Source
```bash
git clone https://github.com/vaernes/nordclaw.git
cd nordclaw
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Launch isolated local desktop stack (paper-mcp + guard + gateway)
nordclaw

# Verify linting and offline test suite
ruff check src tests packaging
pytest -q
```

### Option 3 — Docker Compose (24/7 Headless Server)
```bash
cp .env.example .env
# Edit .env with your OpenAI-compatible API key (e.g. MISTRAL_API_KEY)
docker compose up --build
```
Starts `paper-mcp`, `nordnet-guard` (read-only `config/policy.yaml`), and `nordclaw-gateway` serving `http://127.0.0.1:8000/ui/`.

## Execution Modes & Safety Invariants

Configured in `config/policy.yaml` (mounted read-only in `nordnet-guard`):

| Mode | Behavior | Safeguards Active |
|---|---|---|
| `shadow` | Read-only analysis + ledger tracking; blocks all order tools (`SHADOW_BLOCK`). Desktop first-run default. | `KILL_SWITCH`, `audit.jsonl`, credential isolation, Honest Outcome Ledger |
| `guarded_approval` | Server default. Allowlist, `LIMIT`-only, `max_order_nok`, daily order cap, ±2% live price band, quant/exit rules, manual Nordnet approval (`Med din godkjenning`). | All of the above + deterministic quant/policy enforcement |
| `direct_llm` | Opt-in autonomous mode requiring **both** `execution_mode: direct_llm` **and** `direct_llm.confirm_opt_in: true`. Bypasses quant screen, allowlist, and `LIMIT`-only rule (optional outer ceilings supported). | `KILL_SWITCH`, `audit.jsonl`, credential isolation, idempotency dedup, Honest Outcome Ledger |

Before connecting live Nordnet credentials, run at least **20 real trading days in `shadow` mode** and verify post-cost expectancy via `/api/readiness` and the **Honest Outcome Ledger** tab.

## Documentation

- [docs/NORDNET_MCP_BETA.md](docs/NORDNET_MCP_BETA.md) — Official Nordnet MCP Beta security alignment, 1-to-1 guardrail matrix, Day-1 onboarding, and beta application brief.
- [ARCHITECTURE.md](ARCHITECTURE.md) — System topology, daily pipeline, deployment modes, and UI workspaces.
- [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) — Completed phases (1–6, 4B) and operator live-cutover checklist.
- [workspace/CONTEXT.md](workspace/CONTEXT.md) — ICM memory layout, selective loading rules, and dossier conventions.
- [SECURITY.md](SECURITY.md) & [CONTRIBUTING.md](CONTRIBUTING.md) — Vulnerability reporting policy, safety invariants, and contributor guidelines.
- [GEMINI.md](GEMINI.md) & [AGENTS.md](AGENTS.md) — Engineering standards, directory ownership, and safety invariants.

> **Security Note:** Keep the Web Control UI and Gateway bound to `127.0.0.1`. Use Tailscale or an SSH tunnel for remote access rather than exposing port `8000` directly to the internet.

## License

Licensed under the **[GNU General Public License v3.0 only (`GPL-3.0-only`)](LICENSE)**.
