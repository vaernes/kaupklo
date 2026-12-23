# NordClaw — Official Nordnet MCP Beta Architecture & Safety Brief

**Repository:** <https://github.com/vaernes/nordclaw>  
**Target Integration:** **Official Nordnet MCP Server (Beta)** *(no unofficial cookie scraping or undocumented Nordnet API wrappers)*

---

## 1. Purpose & Design Philosophy

Most retail MCP setups connect a general-purpose chat client (Claude Desktop, ChatGPT, or Cursor) **directly** to a broker MCP endpoint—meaning the LLM process shares context with untrusted web/news text and talks straight to order tools without deterministic client-side risk limits, local audit logs, or an emergency stop.

**NordClaw** was engineered specifically to test and validate **Nordnet's Official MCP Beta** safely in a real retail workflow:
1. **Official MCP Only:** NordClaw never scrapes Nordnet web sessions or private REST endpoints. Offline development runs against an isolated local `paper-mcp` mock server until official Nordnet MCP Beta credentials are connected.
2. **Fail-Closed Policy Firewall (`nordnet-guard`):** Every MCP call passes through an isolated local `FastMCP` proxy process (`src/proxy/nordnet_guard.py`) mounting `config/policy.yaml` **read-only**. The LLM and Web UI processes hold **zero** Nordnet credentials.
3. **1-to-1 Alignment with Nordnet's Published MCP Beta Guardrails:** Client-side enforcement mirrors Nordnet's three permission tiers (*Leserettigheter*, *Manuell godkjenning*, *Full autonomi*), the **6 orders/minute** rate ceiling, the **12-hour** session lifetime, **Phase-1 stock-only** scope, and **isolated agent-account** routing.

---

## 2. Security Boundary & Process Isolation

```mermaid
flowchart LR
    subgraph Localhost["User Machine / Localhost (127.0.0.1 Only)"]
        UI["Web Control UI & Setup Wizard<br/>(No Secrets)"]
        GW["nordclaw-gateway<br/>LLM Router + Quant Engine + SQLite Ledger<br/>(Holds LLM API Keys ONLY)"]
        GUARD["nordnet-guard (FastMCP Proxy)<br/>Read-Only config/policy.yaml<br/>Append-Only audit.jsonl + KILL_SWITCH<br/>(Sole Holder of NORDNET_MCP_TOKEN)"]
    end

    NORDNET["Official Nordnet MCP Beta<br/>(Isolated Agent Account)"]

    UI <-->|"HTTP / WebSocket (127.0.0.1)"| GW
    GW -->|"Filtered MCP Tool Calls"| GUARD
    GUARD -->|"Streamable HTTP + Auth<br/>(<= 5 orders/min, 12h TTL)"| NORDNET
```

- **Broker Credential Isolation:** `NORDNET_MCP_TOKEN` and `NORDNET_MCP_URL` are stripped from `nordclaw-gateway` (`src/desktop/secrets.py`) and never appear in `workspace/`, logs, or LLM prompts. Runtime compliance is continuously verified by `GET /api/mcp/inspect`.
- **Prompt-Injection Firewall:** External exchange filings and news articles are ingested into a read-only SQLite FTS5 archive wrapped in `<UNTRUSTED_NEWS_DATA>` / `<UNTRUSTED_MARKET_KNOWLEDGE>` tags and evaluated by a **tool-less** Market Scout agent that has **veto power only** and zero MCP access.

---

## 3. 1-to-1 Alignment With Official Nordnet MCP Beta Guardrails

| Official Nordnet MCP Beta Requirement | NordClaw Client-Side Enforcement | Implementation & Verification |
|---|---|---|
| **Default Read-Only Access** (*Leserettigheter*: holdings, transactions, sector/regional exposure) | Desktop installs default to `execution_mode: shadow`. All order tools are blocked (`SHADOW_BLOCK`) while `get_positions`, `get_account_balance`, `get_quote`, `get_transactions`, and `get_portfolio_exposure` remain active. | `src/desktop/paths.py`, `src/proxy/policy_eval.py`, 20-trading-day shadow readiness gate (`GET /api/readiness`) |
| **Default Human Approval** (*Manuell godkjenning* / `Med din godkjenning`) | `guarded_approval` enforces ticker allowlist, `LIMIT`-only orders, `max_order_nok`, daily order cap, and ±2.0% live quote price band (`Decimal`), then stages `PENDING_APPROVAL` rows reconciled against `get_positions` once approved in Nordnet. | `src/proxy/nordnet_guard.py`, `src/gateway/pipeline.py` |
| **Isolated Dedicated Agent Account** (*Isolert agentkonto*) | Supports `nordnet_mcp.designated_account_id` pinning in `config/policy.yaml`: any order targeting a non-designated account ID is immediately rejected (`account_not_designated_agent_account`). | `src/proxy/policy_eval.py` |
| **Max 6 Orders / Minute Ceiling** (*Maksimalt 6 ordrer i minuttet*) | Sliding 60-second rate limiter in `nordnet-guard` (`nordnet_mcp.max_orders_per_minute: 5`, hard-validated `<= 6`) blocks burst loops across **all** modes (including `direct_llm`) before traffic reaches Nordnet. | `src/proxy/policy_eval.py`, `src/proxy/nordnet_guard.py` (`per_minute_order_limit_reached`) |
| **12-Hour Session Expiry** (*Økter stenges automatisk etter 12 timer*) | Tracks `session_max_hours: 12.0` TTL (`nordnet_session_expired`), catches upstream `401`/`403` expiry into `audit.jsonl`, and exposes live remaining session time + timer reset via `GET /api/mcp/inspect` and the **Order Gate** UI. | `src/gateway/mcp_inspector.py`, `src/proxy/nordnet_guard.py` |
| **Phase-1 Equities Only** (*Aksjer i første omgang — ETF/fond senere*) | `nordnet_mcp.allowed_instrument_types: [STOCK, EQUITY, SHARE, AKSJE]` blocks non-equity asset types (`ETF`, `FUND`, `WARRANT`, `OPTION`, `CERTIFICATE`) at the proxy layer. | `src/proxy/policy_eval.py` (`instrument_type_not_allowed`) |
| **Opt-In Full Autonomy** (*Full autonomi*) | Locked behind dual opt-in (`execution_mode: direct_llm` **and** `direct_llm.confirm_opt_in: true`; disabled in Setup Wizard). Still enforces `KILL_SWITCH`, `max_orders_per_minute <= 6`, 12h session guard, equity-only guard, idempotency dedup, outer NOK/day ceilings, and `audit.jsonl`. | `src/proxy/policy_eval.py`, `src/gateway/agents/trader.py` |
| **Emergency Stop & Auditability** | 1-click local `KILL_SWITCH` (instant activation, confirmation-gated release), SHA-256 `idempotency_key` replay protection, append-only `audit.jsonl`, and SQLite **Honest Outcome Ledger** modeling all 6 Nordnet commission tiers (`Mini`, `Normal`, `Bonus`, `VIP`, `Student`, `Zero`) + FX spreads. | `src/proxy/nordnet_guard.py`, `src/quant/ledger.py` |

---

## 4. Day-1 Official Nordnet MCP Beta Onboarding Plan

1. **Isolated Account Setup in Nordnet:** Create a dedicated zero-margin Nordnet agent account separated from main savings, starting with **Leserettigheter** (Read-Only).
2. **Live Schema Inspection (`shadow` mode):** Store the official Nordnet MCP Beta URL and token in the OS Keyring, keep `execution_mode: shadow`, and run **`Inspect MCP Schema`** (`GET /api/mcp/inspect` in **Order Gate**). Verify discovered tool names and map any parameter differences via `broker_schema` in `config/policy.yaml` (zero code edits required).
3. **Shadow Validation Gate:** Validate read-only portfolio/quote sync, 12-hour session renewal ergonomics, and post-fee expectancy in the **Honest Outcome Ledger**.
4. **Controlled `Manuell godkjenning` Testing:** Switch Nordnet MCP permission to *Manuell godkjenning* and NordClaw to `guarded_approval` (`LIMIT`-only, `max_order_nok: 5000`, `max_orders_per_minute: 5`, pinned `designated_account_id`), approving orders manually in Nordnet and providing structured beta feedback on tool schemas, error codes, and approval UX.

---

## 5. Ready-to-Use Beta Application Summary

### Norwegian (for Nordnet Norge MCP Beta Application)
> Jeg søker om tilgang til **Nordnet sin offisielle MCP-beta** for å teste og gi strukturert teknisk tilbakemelding gjennom **NordClaw** (`https://github.com/vaernes/nordclaw`) — en åpen, lokalt kjørende AI- og kvant-arbeidsbenk bygget spesifikt rundt Nordnets MCP-sikkerhetsrammer (ingen uoffisiell scraping).
>
> NordClaw plasserer en lokal fail-closed `FastMCP`-brannmur (`nordnet-guard`) foran Nordnet MCP der kun proxy-prosessen holder tilgangstokenet (aldri LLM-en). Løsningen speiler alle publiserte Nordnet MCP-sperrer på klientsiden: standard lesemodus (`shadow`), manuell godkjenning (`guarded_approval` med `LIMIT`-ordrer, ±2 % prisbånd og beløpsgrenser), klient-sperre på **maks 5 ordrer/minutt** (under Nordnets grense på 6/min), **12-timers sesjonssporing**, **kun aksjer** i fase 1, låsing mot en **egen isolert agentkonto** uten belåning, lokal nødstopp (`KILL_SWITCH`) og full revisjonslogg. Se teknisk sikkerhetsdokumentasjon her: `https://github.com/vaernes/nordclaw/blob/master/docs/NORDNET_MCP_BETA.md`.

### English (for Nordnet Engineering / Product Team)
> I am applying for access to **Nordnet's Official MCP Beta** to test and provide structured developer/trader feedback using **NordClaw** (`https://github.com/vaernes/nordclaw`) — a self-hosted, open-source trading workbench engineered specifically around Nordnet's official MCP safety model (zero unofficial scraping or cookie hacks).
>
> Instead of connecting an LLM directly to brokerage tools, NordClaw routes every MCP call through an isolated, fail-closed `FastMCP` policy firewall (`nordnet-guard`) that is the sole holder of the MCP token. It enforces Nordnet's exact beta guardrails client-side: read-only `shadow` mode by default, `guarded_approval` paired with Nordnet *Manuell godkjenning* (`LIMIT`-only, ±2% live quote band, NOK caps), a sliding **5 orders/minute** client rate cap (below Nordnet's 6/min limit), **12-hour session TTL** tracking, **Phase-1 stock-only** filtering, **isolated agent-account ID pinning**, a 1-click local `KILL_SWITCH`, and live MCP schema introspection. Full security & compliance architecture: `https://github.com/vaernes/nordclaw/blob/master/docs/NORDNET_MCP_BETA.md`.
