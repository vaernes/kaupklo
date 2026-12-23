## Summary
<!-- Briefly describe what this PR changes and why. -->

## Safety & Architecture Checklist
- [ ] `ruff check src tests packaging` and `pytest -q` pass locally (100% offline).
- [ ] Zero vendor-specific LLM SDK imports added under `src/gateway/`.
- [ ] Broker credential isolation preserved (`NORDNET_MCP_TOKEN` stays strictly in `nordnet-guard` / OS Keyring).
- [ ] `src/proxy/` changes (if any) use `Decimal`, fail closed on errors, respect `KILL_SWITCH` & Nordnet MCP Beta guardrails (`<= 6 orders/min`, `12h` session TTL, equity-only filter), and include `pytest` coverage.
- [ ] No secrets, `.env` files, or personal brokerage data committed.
