# Kaupklo (OpenClaw-Style Stock Market & Trading Agent)

Kaupklo is a self-hosted, model-agnostic stock analysis and trading workbench built around:

- **ICM (Interpretable Context Methodology)** for plain-text strategies, per-ticker memory dossiers, and auditable agent handoffs.
- **OpenAI-Compatible LLM Router** (`Pydantic AI` + `providers.yaml`) so every agent can switch between Mistral, Gemini, OpenAI, Ollama, vLLM, or LiteLLM without vendor-specific SDK code.
- **Configurable Execution Modes** (`config/policy.yaml`):
  - `shadow` — Paper / read-only evaluation logged to the Honest Outcome Ledger (zero broker orders sent).
  - `guarded_approval` *(default)* — Dual-agent isolation, deterministic quant checks, hard `policy.yaml` caps, `LIMIT`-only, and Nordnet manual approval (`Med din godkjenning`).
  - `direct_llm` — Opt-in autonomous LLM execution (pairs with Nordnet MCP `Full autonomi`). Requires explicit `confirm_opt_in: true` and keeps `KILL_SWITCH`, `audit.jsonl`, credential isolation, and ledger logging active.
- **Honest Outcome Ledger (`src/quant/ledger.py`)**: SQLite ledger inspired by `naimkatiman/tradeclaw` that records every signal, exclusion, veto, shadow fill, and live trade with modeled Nordnet fees, slippage, R-multiples, and side-by-side comparison by `execution_mode`.
- **Future Notification Hook (`src/gateway/notifications.py`)**: Disabled-by-default `Notifier` interface (`NoOpNotifier`) ready for future mobile push or on-call pull/ack integrations such as **SIGNL4**, `ntfy`, or Telegram.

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
