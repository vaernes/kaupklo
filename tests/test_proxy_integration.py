"""Phase 1 integration tests for FastMCP nordnet-guard proxy and mock paper broker MCP."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.server.providers.proxy import ProxyClient

from src.proxy.mock_broker_mcp import build_mock_broker_mcp
from src.proxy.nordnet_guard import create_guarded_proxy, extract_quote_price
from src.proxy.policy_eval import PolicyEvaluator


def _policy(
    mode: str,
    kill_switch_file: Path,
    *,
    confirm_direct: bool = False,
    max_order_nok: int = 5000,
    max_orders_per_day: int = 3,
    max_price_deviation_pct: float = 2.0,
    direct_max_order_nok: int | None = None,
    direct_max_orders_per_day: int | None = 20,
) -> dict:
    return {
        "execution_mode": mode,
        "kill_switch_file": str(kill_switch_file),
        "max_order_nok": max_order_nok,
        "max_orders_per_day": max_orders_per_day,
        "max_price_deviation_pct": max_price_deviation_pct,
        "allowed_order_types": ["LIMIT"],
        "allowed_tickers": ["EQNR", "KOG"],
        "direct_llm": {
            "confirm_opt_in": confirm_direct,
            "bypass_allowlist": True,
            "bypass_order_type": True,
            "max_order_nok": direct_max_order_nok,
            "max_orders_per_day": direct_max_orders_per_day,
        },
        "read_only_tools": ["get_positions", "get_account_balance", "get_quote"],
        "order_tools": ["place_order"],
    }


def _read_audit(audit_path: Path) -> list[dict]:
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_price_band_decimal_boundaries_and_extract_quote_price(tmp_path: Path) -> None:
    ev = PolicyEvaluator(_policy("guarded_approval", tmp_path / "KILL_SWITCH", max_price_deviation_pct=2.0))

    assert ev.check_price_band(Decimal("255.00"), Decimal("250.00")) == (True, "within_price_band")
    assert ev.check_price_band(Decimal("245.00"), Decimal("250.00")) == (True, "within_price_band")

    ok_hi, reason_hi = ev.check_price_band(Decimal("255.05"), Decimal("250.00"))
    assert ok_hi is False
    assert reason_hi.startswith("price_band_exceeded:")

    ok_lo, reason_lo = ev.check_price_band(Decimal("244.95"), Decimal("250.00"))
    assert ok_lo is False
    assert reason_lo.startswith("price_band_exceeded:")

    for bad_ref in (None, Decimal(0), Decimal(-10), Decimal("NaN"), Decimal("Infinity")):
        assert ev.check_price_band(Decimal("250.00"), bad_ref) == (False, "quote_unavailable")

    assert extract_quote_price(SimpleNamespace(data={"price": 250.5})) == Decimal("250.5")
    assert extract_quote_price(SimpleNamespace(data={"bid": 100.0, "ask": 102.0})) == Decimal("101.0")
    assert extract_quote_price(
        SimpleNamespace(data=None, structured_content=None, content=[SimpleNamespace(text='{"last": 99.25}')])
    ) == Decimal("99.25")
    assert extract_quote_price(SimpleNamespace(data={"price": -5})) is None
    assert extract_quote_price(SimpleNamespace(data={"price": True})) is None
    assert extract_quote_price(SimpleNamespace(data=None, structured_content=None, content=[])) is None


async def test_default_deny_tool_filtering_and_shadow_mode(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    ks_path = tmp_path / "KILL_SWITCH"
    mock_mcp, state = build_mock_broker_mcp(quotes={"EQNR": 250.0})
    backend = ProxyClient(mock_mcp, forward_incoming_headers=False)
    proxy = create_guarded_proxy(_policy("shadow", ks_path), backend, audit_path=audit_path)

    async with Client(proxy) as client:
        tool_names = sorted(t.name for t in await client.list_tools())
        assert tool_names == ["get_account_balance", "get_positions", "get_quote", "place_order"]
        assert "delete_account" not in tool_names

        with pytest.raises(ToolError, match="tool_not_allowlisted"):
            await client.call_tool("delete_account", {})

        quote = await client.call_tool("get_quote", {"ticker": "EQNR"})
        assert quote.data["price"] == 250.0

        with pytest.raises(ToolError, match="shadow_mode_blocks_orders"):
            await client.call_tool(
                "place_order",
                {"ticker": "EQNR", "order_type": "LIMIT", "quantity": 5, "price": 250.0},
            )

    assert state.orders == []
    decisions = [(r["tool"], r["decision"], r["reason"]) for r in _read_audit(audit_path)]
    assert ("delete_account", "DENY", "tool_not_allowlisted") in decisions
    assert ("get_quote", "ALLOW_READ", "read_only_tool") in decisions
    assert ("place_order", "SHADOW_BLOCK", "shadow_mode_blocks_orders") in decisions


async def test_guarded_approval_caps_price_band_idempotency_and_kill_switch(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    ks_path = tmp_path / "KILL_SWITCH"
    mock_mcp, state = build_mock_broker_mcp(quotes={"EQNR": 250.0, "KOG": 1200.0})
    backend = ProxyClient(mock_mcp, forward_incoming_headers=False)
    policy = _policy("guarded_approval", ks_path, max_order_nok=5000, max_orders_per_day=2)
    proxy = create_guarded_proxy(policy, backend, audit_path=audit_path)

    async with Client(proxy) as client:
        # Allowlist, order type, notional cap
        with pytest.raises(ToolError, match="ticker_not_allowed:TSLA"):
            await client.call_tool(
                "place_order",
                {"ticker": "TSLA", "order_type": "LIMIT", "quantity": 1, "price": 3800.0},
            )
        with pytest.raises(ToolError, match="order_type_not_allowed:MARKET"):
            await client.call_tool(
                "place_order",
                {"ticker": "EQNR", "order_type": "MARKET", "quantity": 1, "price": 250.0},
            )
        with pytest.raises(ToolError, match="exceeds_max_order_nok"):
            await client.call_tool(
                "place_order",
                {"ticker": "EQNR", "order_type": "LIMIT", "quantity": 25, "price": 250.0},
            )

        # Price band rejection (+2.01% and -2.01%)
        with pytest.raises(ToolError, match="price_band_exceeded"):
            await client.call_tool(
                "place_order",
                {"ticker": "EQNR", "order_type": "LIMIT", "quantity": 2, "price": 255.05},
            )
        with pytest.raises(ToolError, match="price_band_exceeded"):
            await client.call_tool(
                "place_order",
                {"ticker": "EQNR", "order_type": "LIMIT", "quantity": 2, "price": 244.95},
            )

        # Quote outage fails closed
        state.fail_quote_tickers.add("EQNR")
        with pytest.raises(ToolError, match="quote_unavailable"):
            await client.call_tool(
                "place_order",
                {"ticker": "EQNR", "order_type": "LIMIT", "quantity": 2, "price": 250.0},
            )
        state.fail_quote_tickers.remove("EQNR")

        # Valid order at exact +2.0% band passes and records idempotency_key
        res1 = await client.call_tool(
            "place_order",
            {
                "ticker": "EQNR",
                "order_type": "LIMIT",
                "quantity": 2,
                "price": 255.0,
                "idempotency_key": "idem-1",
            },
        )
        assert res1.data["status"] == "PAPER_FILLED"
        assert len(state.orders) == 1

        # Replay of same idempotency_key is blocked
        with pytest.raises(ToolError, match="duplicate_idempotency_key:idem-1"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "EQNR",
                    "order_type": "LIMIT",
                    "quantity": 2,
                    "price": 255.0,
                    "idempotency_key": "idem-1",
                },
            )
        assert len(state.orders) == 1

        # KILL_SWITCH blocks orders while reads keep working
        ks_path.write_text("ACTIVE\n", encoding="utf-8")
        assert (await client.call_tool("get_quote", {"ticker": "EQNR"})).data["price"] == 250.0
        with pytest.raises(ToolError, match="kill_switch_active"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "KOG",
                    "order_type": "LIMIT",
                    "quantity": 1,
                    "price": 1200.0,
                    "idempotency_key": "idem-2",
                },
            )
        ks_path.unlink()

        # Second order passes after KILL_SWITCH removed
        res2 = await client.call_tool(
            "place_order",
            {
                "ticker": "KOG",
                "order_type": "LIMIT",
                "quantity": 1,
                "price": 1200.0,
                "idempotency_key": "idem-2",
            },
        )
        assert res2.data["status"] == "PAPER_FILLED"
        assert len(state.orders) == 2

        # Third order hits daily cap (max_orders_per_day=2)
        with pytest.raises(ToolError, match="daily_order_limit_reached"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "EQNR",
                    "order_type": "LIMIT",
                    "quantity": 1,
                    "price": 250.0,
                    "idempotency_key": "idem-3",
                },
            )

    # New proxy instance backed by the same audit.jsonl still blocks replayed idem-1
    fresh_proxy = create_guarded_proxy(
        _policy("guarded_approval", ks_path, max_order_nok=5000, max_orders_per_day=10),
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=audit_path,
    )
    async with Client(fresh_proxy) as client:
        with pytest.raises(ToolError, match="duplicate_idempotency_key:idem-1"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "EQNR",
                    "order_type": "LIMIT",
                    "quantity": 1,
                    "price": 250.0,
                    "idempotency_key": "idem-1",
                },
            )

    rows = _read_audit(audit_path)
    assert any(
        r["decision"] == "FORWARD_ORDER"
        and r.get("reference_price") is not None
        and Decimal(str(r["reference_price"])) == Decimal(250)
        for r in rows
    )
    assert any(r["reason"] == "duplicate_idempotency_key:idem-1" for r in rows)


async def test_direct_llm_opt_in_outer_ceilings_and_kill_switch(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    ks_path = tmp_path / "KILL_SWITCH"
    mock_mcp, state = build_mock_broker_mcp(quotes={"TSLA": 3800.0})

    # Unconfirmed direct_llm fails closed
    unconfirmed_proxy = create_guarded_proxy(
        _policy("direct_llm", ks_path, confirm_direct=False),
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=audit_path,
    )
    async with Client(unconfirmed_proxy) as client:
        with pytest.raises(ToolError, match="direct_llm_not_confirmed"):
            await client.call_tool(
                "place_order",
                {"ticker": "TSLA", "order_type": "MARKET", "quantity": 1},
            )
    assert state.orders == []

    # Confirmed direct_llm bypasses allowlist/LIMIT-only/price-band, honors outer ceilings & KILL_SWITCH
    confirmed_proxy = create_guarded_proxy(
        _policy(
            "direct_llm",
            ks_path,
            confirm_direct=True,
            direct_max_order_nok=10000,
            direct_max_orders_per_day=2,
        ),
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=audit_path,
    )
    async with Client(confirmed_proxy) as client:
        # Outer cap estimates MARKET notional from live quote (5 * 3800 = 19000 > 10000)
        with pytest.raises(ToolError, match="exceeds_direct_max_order_nok:19000"):
            await client.call_tool(
                "place_order",
                {"ticker": "TSLA", "order_type": "MARKET", "quantity": 5},
            )
        # Outer cap fails closed if neither order price nor live quote is available
        state.fail_quote_tickers.add("TSLA")
        with pytest.raises(ToolError, match="price_required_for_direct_cap_check"):
            await client.call_tool(
                "place_order",
                {"ticker": "TSLA", "order_type": "MARKET", "quantity": 1},
            )
        state.fail_quote_tickers.remove("TSLA")
        with pytest.raises(ToolError, match="exceeds_direct_max_order_nok"):
            await client.call_tool(
                "place_order",
                {"ticker": "TSLA", "order_type": "LIMIT", "quantity": 5, "price": 3800.0},
            )

        # Price far outside ±2% band is allowed in confirmed direct_llm mode
        res1 = await client.call_tool(
            "place_order",
            {
                "ticker": "TSLA",
                "order_type": "MARKET",
                "quantity": 1,
                "price": 4500.0,
                "idempotency_key": "direct-1",
            },
        )
        assert res1.data["status"] == "PAPER_FILLED"
        assert len(state.orders) == 1

        # Idempotency deduplication still applies in direct_llm
        with pytest.raises(ToolError, match="duplicate_idempotency_key:direct-1"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "TSLA",
                    "order_type": "MARKET",
                    "quantity": 1,
                    "price": 4500.0,
                    "idempotency_key": "direct-1",
                },
            )

        # KILL_SWITCH immediately blocks confirmed direct_llm orders
        ks_path.write_text("ACTIVE\n", encoding="utf-8")
        with pytest.raises(ToolError, match="kill_switch_active"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "TSLA",
                    "order_type": "MARKET",
                    "quantity": 1,
                    "price": 3800.0,
                    "idempotency_key": "direct-2",
                },
            )
        ks_path.unlink()

        res2 = await client.call_tool(
            "place_order",
            {
                "ticker": "TSLA",
                "order_type": "MARKET",
                "quantity": 1,
                "price": 3800.0,
                "idempotency_key": "direct-2",
            },
        )
        assert res2.data["status"] == "PAPER_FILLED"

        # Outer daily ceiling enforced
        with pytest.raises(ToolError, match="direct_daily_order_limit_reached"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "TSLA",
                    "order_type": "MARKET",
                    "quantity": 1,
                    "price": 3800.0,
                    "idempotency_key": "direct-3",
                },
            )

    rows = _read_audit(audit_path)
    assert sum(1 for r in rows if r["decision"] == "FORWARD_DIRECT_ORDER") == 2
    assert any(r["reason"] == "direct_llm_not_confirmed" for r in rows)
    assert any(r["reason"] == "kill_switch_active" and r["execution_mode"] == "direct_llm" for r in rows)
