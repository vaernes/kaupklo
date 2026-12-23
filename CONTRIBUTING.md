# Contributing to NordClaw

Thank you for contributing to **NordClaw**! Because NordClaw can sit in front of real brokerage accounts via the **Official Nordnet MCP** (and future official broker MCP connectors), contributions are held to strict safety, determinism, and testability standards.

By submitting a contribution, you agree that your work is licensed under the project's **[GNU General Public License v3.0 only (`GPL-3.0-only`)](LICENSE)**.

---

## 1. Non-Negotiable Architectural Rules

Before opening a pull request, make sure your change respects these boundaries (documented in [ARCHITECTURE.md](ARCHITECTURE.md) and [docs/NORDNET_MCP_BETA.md](docs/NORDNET_MCP_BETA.md)):

1. **Official Broker MCPs Only (No Cookie Scraping):**
   - Integrate only with official, sanctioned broker MCP interfaces and documented market/news APIs. Never add browser session/cookie extraction, anti-bot bypasses, or undocumented private broker scraping.
2. **Strict OpenAI-Compatible Model Agnosticism:**
   - Route all LLM calls through `src/gateway/llm_router.py` (`OpenAICompatibleProvider` + `config/providers.yaml`).
   - Do **not** import vendor-specific LLM SDKs (`openai`, `anthropic`, `mistralai`, `google-genai`) inside `src/gateway/`.
3. **Broker Credential Isolation:**
   - `NORDNET_MCP_TOKEN` and `NORDNET_MCP_URL` live exclusively in `src/proxy/nordnet_guard.py` (and OS Keyring via `src/desktop/secrets.py`). Never pass broker secrets into `nordclaw-gateway`, `workspace/`, logs, or tests.
4. **Fail-Closed Proxy & `Decimal` Precision:**
   - Use `decimal.Decimal` (never `float`) for currency, share quantity, price-band, and order-value checks in `src/proxy/`.
   - Any error in policy loading, quote lookup, position verification, or session TTL check must **fail closed** (`DENY`) and append to `audit.jsonl`.
   - Keep `KILL_SWITCH`, `max_orders_per_minute <= 6`, `12h` session TTL, equity-only Phase-1 filtering, `audit.jsonl`, and Honest Outcome Ledger logging active even in opt-in `direct_llm` mode.
5. **Honest Outcome Ledger (No Cherry-Picking):**
   - Every signal, exclusion (`EXCLUDED`), catalyst veto (`VETOED`), shadow trade (`SHADOW`), `PENDING_APPROVAL`, and live execution must be recorded via `src/quant/ledger.py` with modeled Nordnet fees, FX spreads, slippage, and SHA-256 input provenance hashes. Never filter out losing or excluded rows when computing expectancy metrics.
6. **Atomic File Writes & Zero General OS Tools:**
   - Use atomic `tmp` + `os.replace` writes for all JSON, YAML, and PNG artifacts.
   - Never grant trading agents shell execution, browser automation, or arbitrary filesystem write tools.

---

## 2. Local Development Setup

Requires **Python 3.12+**:

```bash
git clone https://github.com/vaernes/nordclaw.git
cd nordclaw
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Run the local stack safely against the built-in `paper-mcp` mock broker (zero real credentials, defaults to `shadow` mode):

```bash
nordclaw
```

---

## 3. Linting & Offline Test Requirements

All tests must run **100% offline** using `paper-mcp`, `httpx.MockTransport`, synthetic OHLCV fixtures, and `FunctionModel` (no live network or real API keys required in CI):

```bash
ruff check src tests packaging
pytest -q
```

Every PR touching:
- `src/proxy/` → **must** include `pytest` coverage for all three modes (`shadow`, `guarded_approval`, `direct_llm`), `KILL_SWITCH`, and `audit.jsonl` entries.
- `src/quant/ledger.py` → **must** verify `gross_r`, `cost_r`, `net_r`, and Nordnet fee-tier math against deterministic expected values.
- `src/quant/trend_engine.py` → **must** include deterministic indicator/exit unit tests.

---

## 4. Versioning & Pull Request Checklist

- Keep [pyproject.toml](pyproject.toml) as the single version source (`src/version.py` derives SemVer + 7-char Git SHA build IDs automatically). Do not bump `pyproject.toml` in feature PRs unless cutting a release.
- Verify `ruff check src tests packaging` reports `All checks passed!`.
- Verify `pytest -q` passes with zero warnings or live network calls.
- Confirm no secrets, `.env` files, personal account IDs, or runtime SQLite databases are staged.
