"""Offline tests for Official Nordnet MCP Beta guardrails, 12h session TTL, and Schema Inspector."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.server.providers.proxy import ProxyClient

from src.desktop.secrets import InMemorySecretStore
from src.gateway.app import _build_default_state, create_app
from src.gateway.mcp_inspector import inspect_mcp_connection
from src.proxy.mock_broker_mcp import build_mock_broker_mcp
from src.proxy.nordnet_guard import create_guarded_proxy
from src.proxy.policy_eval import PolicyEvaluator

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_WORKSPACE = REPO_ROOT / "workspace"


def _beta_policy(
    kill_switch_file: Path,
    *,
    mode: str = "guarded_approval",
    confirm_direct: bool = False,
    max_orders_per_minute: int = 5,
    designated_account_id: str | None = "AGENT-ACC-42",
) -> dict:
    return {
        "execution_mode": mode,
        "kill_switch_file": str(kill_switch_file),
        "max_order_nok": 5000,
        "max_orders_per_day": 10,
        "max_price_deviation_pct": 2.0,
        "allowed_order_types": ["LIMIT"],
        "allowed_tickers": ["EQNR", "KOG"],
        "direct_llm": {
            "confirm_opt_in": confirm_direct,
            "bypass_allowlist": True,
            "bypass_order_type": True,
            "max_order_nok": 25000,
            "max_orders_per_day": 20,
        },
        "nordnet_mcp": {
            "max_orders_per_minute": max_orders_per_minute,
            "session_max_hours": 12.0,
            "allowed_instrument_types": ["STOCK", "EQUITY", "SHARE", "AKSJE"],
            "designated_account_id": designated_account_id,
        },
        "read_only_tools": [
            "get_positions",
            "get_account_balance",
            "get_quote",
            "get_transactions",
            "get_portfolio_exposure",
        ],
        "order_tools": ["place_order"],
    }


def test_nordnet_per_minute_cap_cannot_exceed_six(tmp_path: Path) -> None:
    ks = tmp_path / "KILL_SWITCH"
    with pytest.raises(ValueError, match="max_orders_per_minute must be in 1..6"):
        PolicyEvaluator(_beta_policy(ks, max_orders_per_minute=7))
    with pytest.raises(ValueError, match="max_orders_per_minute must be in 1..6"):
        PolicyEvaluator(_beta_policy(ks, max_orders_per_minute=0))


async def test_per_minute_rate_cap_account_pin_and_equity_guard_across_modes(tmp_path: Path) -> None:
    ks = tmp_path / "KILL_SWITCH"
    audit_path = tmp_path / "audit.jsonl"
    mock_mcp, broker_state = build_mock_broker_mcp(quotes={"EQNR": 250.0, "TSLA": 3800.0})

    # Even in confirmed direct_llm mode, Nordnet platform guardrails stay enforced!
    pol = _beta_policy(
        ks,
        mode="direct_llm",
        confirm_direct=True,
        max_orders_per_minute=2,
        designated_account_id="AGENT-ACC-42",
    )
    ev = PolicyEvaluator(pol)

    # 1. Wrong account_id blocked immediately
    wrong_acc = ev.evaluate(
        "place_order",
        {
            "ticker": "EQNR",
            "order_type": "LIMIT",
            "quantity": 1,
            "price": 250.0,
            "account_id": "MAIN-SAVINGS-01",
        },
    )
    assert wrong_acc.allowed is False
    assert wrong_acc.reason == "account_not_designated_agent_account:MAIN-SAVINGS-01"

    # 2. Non-equity instrument_type (ETF / WARRANT / FUND) blocked in Phase-1 stock beta
    for blocked_type in ("ETF", "FUND", "WARRANT"):
        non_eq = ev.evaluate(
            "place_order",
            {
                "ticker": "EQNR",
                "order_type": "LIMIT",
                "quantity": 1,
                "price": 250.0,
                "account_id": "AGENT-ACC-42",
                "instrument_type": blocked_type,
            },
        )
        assert non_eq.allowed is False
        assert non_eq.reason == f"instrument_type_not_allowed:{blocked_type}"

    # Equity instrument_type + designated account passes
    eq_ok = ev.evaluate(
        "place_order",
        {
            "ticker": "EQNR",
            "order_type": "LIMIT",
            "quantity": 1,
            "price": 250.0,
            "account_id": "AGENT-ACC-42",
            "instrument_type": "AKSJE",
        },
    )
    assert eq_ok.allowed is True

    # 3. Sliding 60-second rate limiter enforced end-to-end through FastMCP proxy
    proxy = create_guarded_proxy(
        pol,
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=audit_path,
    )
    async with Client(proxy) as client:
        r1 = await client.call_tool(
            "place_order",
            {
                "ticker": "EQNR",
                "order_type": "LIMIT",
                "quantity": 1,
                "price": 250.0,
                "idempotency_key": "m-1",
            },
        )
        r2 = await client.call_tool(
            "place_order",
            {
                "ticker": "EQNR",
                "order_type": "LIMIT",
                "quantity": 1,
                "price": 250.0,
                "idempotency_key": "m-2",
            },
        )
        assert r1.data["status"] == "PAPER_FILLED"
        assert r2.data["status"] == "PAPER_FILLED"

        # 3rd order within the same 60-second window hits max_orders_per_minute=2
        with pytest.raises(ToolError, match="per_minute_order_limit_reached:2/2"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "EQNR",
                    "order_type": "LIMIT",
                    "quantity": 1,
                    "price": 250.0,
                    "idempotency_key": "m-3",
                },
            )
        assert len(broker_state.orders) == 2

        # Read-only portfolio exposure & transaction tools still work freely
        txs = await client.call_tool("get_transactions", {})
        assert len(txs.data) == 2
        exp = await client.call_tool("get_portfolio_exposure", {})
        assert "Energy" in exp.data["sector_pct"]
        assert "NO" in exp.data["region_pct"]


async def test_12h_session_ttl_expiry_refresh_and_live_schema_inspector(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "config" / "providers.yaml", cfg_dir / "providers.yaml")

    ks = tmp_path / "KILL_SWITCH"
    audit_path = tmp_path / "audit.jsonl"
    pol_path = cfg_dir / "policy.yaml"
    pol_dict = _beta_policy(ks, mode="guarded_approval", max_orders_per_minute=5)
    pol_path.write_text(yaml.safe_dump(pol_dict, sort_keys=False), encoding="utf-8")

    # Write a setup_complete.json whose Nordnet MCP session started 12.5 hours ago (expired!)
    marker_path = cfg_dir / "setup_complete.json"
    expired_ts = (datetime.now(UTC) - timedelta(hours=12, minutes=30)).isoformat()
    marker_path.write_text(
        json.dumps(
            {
                "broker_mode": "nordnet_mcp",
                "nordnet_mcp_url": "https://mcp.nordnet.example/mcp",
                "session_started_at": expired_ts,
            }
        ),
        encoding="utf-8",
    )

    mock_mcp, broker_state = build_mock_broker_mcp(quotes={"EQNR": 250.0})
    proxy = create_guarded_proxy(
        pol_dict,
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=audit_path,
        policy_path=pol_path,
    )

    # Expired 12h session blocks order placement while allowing read-only tools
    async with Client(proxy) as client:
        q = await client.call_tool("get_quote", {"ticker": "EQNR"})
        assert q.data["price"] == 250.0
        with pytest.raises(ToolError, match="nordnet_session_expired"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "EQNR",
                    "order_type": "LIMIT",
                    "quantity": 1,
                    "price": 250.0,
                    "idempotency_key": "sess-1",
                },
            )
    assert broker_state.orders == []

    # Refresh 12h session via Gateway API; verify token stays ONLY in SecretStore
    store = InMemorySecretStore()
    app = create_app(
        enable_scheduler=False,
        mount_ui=False,
        providers_path=cfg_dir / "providers.yaml",
        policy_path=pol_path,
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=ks,
        audit_path=audit_path,
        setup_marker_path=marker_path,
        secret_store=store,
    )
    with TestClient(app) as http:
        offline_inspect = http.get("/api/mcp/inspect").json()
        assert offline_inspect["session"]["expired"] is True

        ref = http.post(
            "/api/mcp/session/refresh",
            json={
                "nordnet_mcp_token": "ROTATED_NORDNET_SECRET_12H",
                "designated_account_id": "AGENT-ACC-99",
            },
        )
        assert ref.status_code == 200
        ref_data = ref.json()
        assert ref_data["expired"] is False
        assert ref_data["remaining_hours"] > 11.9

    assert store.get_secret("NORDNET_MCP_TOKEN") == "ROTATED_NORDNET_SECRET_12H"
    assert "ROTATED_NORDNET_SECRET_12H" not in marker_path.read_text(encoding="utf-8")
    assert "ROTATED_NORDNET_SECRET_12H" not in pol_path.read_text(encoding="utf-8")

    # Immediately after session refresh, nordnet-guard allows valid guarded orders again
    async with Client(proxy) as client:
        ok = await client.call_tool(
            "place_order",
            {
                "ticker": "EQNR",
                "order_type": "LIMIT",
                "quantity": 1,
                "price": 250.0,
                "idempotency_key": "sess-1",
            },
        )
        assert ok.data["status"] == "PAPER_FILLED"
    assert len(broker_state.orders) == 1

    # Live MCP Schema Inspector through nordnet-guard discovers allowlisted tools & verifies compliance
    gw_state = _build_default_state(
        providers_path=cfg_dir / "providers.yaml",
        policy_path=pol_path,
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=ks,
        audit_path=audit_path,
        setup_marker_path=marker_path,
        secret_store=store,
    )
    live_report = await inspect_mcp_connection(gw_state, mcp_target=proxy)
    assert live_report["proxy_reachable"] is True
    assert live_report["designated_account_id"] == "AGENT-ACC-99"
    assert live_report["nordnet_beta_compliance"]["all_core_guards_passed"] is True
    tool_names = [t["name"] for t in live_report["discovered_tools"]]
    assert "delete_account" not in tool_names
    assert tool_names == [
        "get_account_balance",
        "get_portfolio_exposure",
        "get_positions",
        "get_quote",
        "get_transactions",
        "place_order",
    ]
    assert live_report["schema_compatibility"]["quote_compatible"] is True
    assert live_report["schema_compatibility"]["positions_compatible"] is True
    assert (
        live_report["schema_compatibility"]["order_field_matches"]["place_order"]["ticker"]
        == "ticker"
    )
