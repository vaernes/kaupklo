# Security Policy

NordClaw is designed around **fail-closed brokerage isolation** because real capital may be connected through the **Official Nordnet MCP** (or future official broker MCP servers). Security boundaries take priority over convenience or feature velocity.

---

## Supported Versions

| Version | Supported | Notes |
|---|---|---|
| `1.0.x-beta` (`master`) | Yes | Active release branch targeting Official Nordnet MCP Beta |
| `< 1.0.0-beta.2` | No | Upgrade to the latest `1.0.x` release |

---

## Reporting a Vulnerability

**Please do NOT report security vulnerabilities in public GitHub Issues or Discussions.**

Instead, report suspected vulnerabilities privately via **[GitHub Private Vulnerability Reporting](https://github.com/vaernes/nordclaw/security/advisories/new)** on `vaernes/nordclaw`.

When reporting, please include:
1. Affected component (`src/proxy/`, `src/desktop/secrets.py`, `src/gateway/`, packaging, or Docker config).
2. Minimal reproduction steps or proof-of-concept test case (using `paper-mcp` / synthetic data — never include real brokerage tokens or personal account data).
3. Impact assessment (credential exposure, policy-proxy bypass, prompt injection, or localhost exposure).

**Response targets:**
- Initial acknowledgment within **48 hours**.
- Triage and remediation plan within **5 business days**.
- Coordinated fix + regression test in `tests/` before public advisory disclosure.

---

## Core Security Invariants (In-Scope for Security Reports)

Any bypass or weakening of the following invariants is treated as a **High / Critical** security defect:

1. **Broker Credential Isolation (`src/proxy/nordnet_guard.py`, `src/desktop/secrets.py`)**
   - Only `nordnet-guard` holds `NORDNET_MCP_TOKEN` and connects to `NORDNET_MCP_URL`.
   - `nordclaw-gateway`, LLM prompts, logs, `workspace/` files, and REST/WebSocket responses must **never** receive or emit `NORDNET_MCP_TOKEN`.
   - Desktop installs store secrets in the native OS Keyring (macOS Keychain, Windows Credential Manager, Linux Secret Service).

2. **Fail-Closed Policy Enforcement (`src/proxy/policy_eval.py`, `config/policy.yaml`)**
   - `config/policy.yaml` is mounted read-only (`:ro`) in `nordnet-guard`; corrupted or missing policy files fail closed and block all tools.
   - Default-deny MCP tool filtering: unlisted tools are hidden from `list_tools` and rejected by `call_tool`.
   - `KILL_SWITCH` file blocks all order submissions immediately across **every** mode (`shadow`, `guarded_approval`, and `direct_llm`).
   - Official Nordnet MCP Beta platform guardrails are enforced client-side across all active modes:
     - Sliding-window rate cap `max_orders_per_minute <= 6` (default `5/min`)
     - `12-hour` session TTL expiry (`session_max_hours: 12.0`)
     - Phase-1 equities-only filter (`allowed_instrument_types`)
     - Optional `designated_account_id` pinning for isolated agent accounts
     - SHA-256 `idempotency_key` replay rejection backed by append-only `audit.jsonl`

3. **Prompt-Injection & Filesystem Boundaries (`src/gateway/icm.py`, `src/gateway/agents/`)**
   - External filings, RSS feeds, and news articles are untrusted data wrapped in `<UNTRUSTED_NEWS_DATA>` / `<UNTRUSTED_MARKET_KNOWLEDGE>` delimiters.
   - **Market Scout** is tool-less (`tools=()`) with veto-only authority and zero MCP access.
   - Trading agents have **no** shell execution, browser automation, or arbitrary filesystem write tools; ICM workspace paths enforce strict path-traversal rejection.

4. **Localhost-Only Control Plane (`127.0.0.1`)**
   - `nordclaw-gateway` and desktop sidecars bind strictly to `127.0.0.1` by default. Remote access should use Tailscale or an authenticated SSH tunnel rather than exposing port `8000` directly to the public internet.

5. **Official Broker Interfaces Only**
   - NordClaw integrates exclusively with official broker MCP endpoints (starting with the Official Nordnet MCP Beta) and public regulatory/market feeds. Contributions that scrape browser cookies, bypass authentication, or probe undocumented private endpoints are rejected.

---

## Operator Safety Recommendations & Disclaimer

- Always run at least **20 real trading days in `shadow` mode** (`GET /api/readiness`) before enabling order staging.
- Use a **dedicated, isolated Nordnet agent account** with **no margin/credit** separated from core savings, and prefer `guarded_approval` (*Manuell godkjenning*) over `direct_llm`.
- NordClaw is open-source software distributed under **`GPL-3.0-only`** **without warranty of any kind** and does **not** constitute financial or investment advice.
