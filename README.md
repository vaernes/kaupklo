# Kaupklo (OpenClaw-Style Stock Market & Trading Agent)

[![CI](https://github.com/vaernes/kaupklo/actions/workflows/ci.yml/badge.svg)](https://github.com/vaernes/kaupklo/actions/workflows/ci.yml)
[![Desktop Builds](https://github.com/vaernes/kaupklo/actions/workflows/build-desktop.yml/badge.svg)](https://github.com/vaernes/kaupklo/actions/workflows/build-desktop.yml)
[![Version](https://img.shields.io/badge/version-0.3.0--beta.1-orange)](https://github.com/vaernes/kaupklo/releases)
[![Python](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20Windows%20%7C%20macOS-lightgrey)](#desktop-app-no-docker--no-python)
[![Safety Mode](https://img.shields.io/badge/default%20mode-shadow%20%2F%20guarded__approval-2ea44f)](config/policy.yaml)
[![LLM](https://img.shields.io/badge/LLM-OpenAI--Compatible-6f42c1)](config/providers.yaml)
[![Code Style: Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

Kaupklo is a self-hosted, model-agnostic stock analysis and trading workbench (**Beta `0.3.0-beta.1`**, Phases 1–6 implemented) built around:

- **ICM (Interpretable Context Methodology)** for plain-text strategies, per-ticker memory dossiers, and auditable agent handoffs.
- **OpenAI-Compatible LLM Router** (`Pydantic AI` + `providers.yaml`) so every agent can switch between Mistral, Gemini, OpenAI, Ollama, vLLM, or LiteLLM without vendor-specific SDK code.
- **Configurable Execution Modes** (`config/policy.yaml`):
  - `shadow` — Paper / read-only evaluation logged to the Honest Outcome Ledger (zero broker orders sent). Default for first-run Desktop Setup Wizard with a 20-trading-day readiness gate (`/api/readiness`).
  - `guarded_approval` *(server default)* — Dual-agent isolation, deterministic quant checks, hard `policy.yaml` caps, `LIMIT`-only, ±2% live price band, and Nordnet manual approval (`Med din godkjenning`).
  - `direct_llm` — Opt-in autonomous LLM execution (pairs with Nordnet MCP `Full autonomi`). Requires explicit `confirm_opt_in: true` and keeps `KILL_SWITCH`, `audit.jsonl`, credential isolation, and ledger logging active.
- **Honest Outcome Ledger (`src/quant/ledger.py`)**: SQLite ledger inspired by `naimkatiman/tradeclaw` that records every signal, exclusion, veto, shadow fill, and live trade with modeled Nordnet fees, slippage, R-multiples, and side-by-side comparison by `execution_mode`.
- **Notification Adapters (`src/gateway/notifications.py`)**: Disabled-by-default (`NoOpNotifier`) with read/ack-oriented adapters for **SIGNL4** (webhook + REST v2 + outbound ack webhook), **`ntfy`**, and **Telegram**.

## Quickstart

### Option A: Open in Google Antigravity
1. Unzip this archive and initialize Git:
   ```bash
   cd kaupklo
   git init && git add . && git commit -m "Initial scaffold (v2: ledger + direct_llm mode)"
   ```
2. Open the folder in **Google Antigravity**. It discovers `GEMINI.md` and `AGENTS.md` automatically.
3. Ask Antigravity to follow `IMPLEMENTATION_PLAN.md` starting at **Phase 1**.

### Option B: Continue in Google AI Studio
1. Push this unzipped folder to a private GitHub repository and link it in **Google AI Studio (Build)**, **or**
2. Paste `AI_STUDIO_HANDOFF.md` directly into System Instructions / your opening prompt.

### Desktop App (No Docker / No Python)
Prebuilt standalone bundles (built via `packaging/build_desktop.py` and `.github/workflows/build-desktop.yml`) run `paper-mcp`, `kaupklo-guard`, and `kaupklo-gateway` as isolated local sidecar processes on `127.0.0.1`, store secrets in your OS Keyring, and launch a 3-step **Setup Wizard** at `/ui/setup` starting safely in `shadow` mode.

To run the desktop launcher directly from source:
```bash
kaupklo
```

### Local Docker Setup (24/7 Headless Server / Shadow First)
```bash
cp .env.example .env
# Edit .env with your OpenAI-compatible API key (e.g. MISTRAL_API_KEY)
docker compose up --build
```

> **Security Note:** Bind the Web Control UI to `127.0.0.1` and access remotely via Tailscale or an SSH tunnel rather than exposing it directly to the internet.
