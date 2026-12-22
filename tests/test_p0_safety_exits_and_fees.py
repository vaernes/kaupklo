"""Tests for P0 safety fixes, SELL exit exemptions, selectable lead approval, and Nordnet fee models."""

from __future__ import annotations

import os
import shutil
from decimal import Decimal
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.server.providers.proxy import ProxyClient
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from src.gateway.agents.trader import run_trade_manager_cycle
from src.gateway.app import _build_default_state, create_app
from src.gateway.icm import (
    list_approved_leads,
    list_inbox_leads,
    promote_inbox_lead,
    write_inbox_lead,
)
from src.gateway.pipeline import run_eod_scan_job, run_open_pricing_job
from src.gateway.schemas import CatalystVerdict, LeadItem
from src.proxy.mock_broker_mcp import build_mock_broker_mcp
from src.proxy.nordnet_guard import create_guarded_proxy
from src.proxy.policy_eval import PolicyEvaluator
from src.quant.ledger import (
    NORDNET_FEE_SCHEDULE,
    HonestOutcomeLedger,
    compare_fee_models,
    compute_nordnet_fee_nok,
    estimate_fee_impact,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_WORKSPACE = REPO_ROOT / "workspace"


def _policy_dict(
    mode: str,
    kill_switch_file: Path,
    *,
    max_order_nok: int = 5000,
    max_orders_per_day: int = 2,
    allowed_tickers: list[str] | None = None,
    lead_approval_mode: str = "auto_unless_dismissed",
    fee_class: str = "mini",
) -> dict:
    return {
        "execution_mode": mode,
        "kill_switch_file": str(kill_switch_file),
        "max_order_nok": max_order_nok,
        "max_orders_per_day": max_orders_per_day,
        "max_price_deviation_pct": 2.0,
        "allowed_order_types": ["LIMIT"],
        "allowed_tickers": allowed_tickers or ["EQNR", "KOG"],
        "lead_approval_mode": lead_approval_mode,
        "direct_llm": {"confirm_opt_in": False},
        "cost_model": {"fee_class": fee_class, "slippage_bps_per_side": 5.0},
        "read_only_tools": ["get_positions", "get_account_balance", "get_quote"],
        "order_tools": ["place_order"],
    }


def _bump_mtime(path: Path) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))


def _make_ohlcv(
    bars: int = 260,
    start_price: float = 150.0,
    daily_step: float = 0.4,
    crash_last_days: int = 0,
) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-22", periods=bars)
    closes = np.array([max(1.0, start_price + i * daily_step) for i in range(bars)], dtype=float)
    if crash_last_days > 0:
        for idx in range(1, crash_last_days + 1):
            closes[-idx] = closes[-crash_last_days - 1] * 0.80
    return pd.DataFrame(
        {
            "Open": closes - 0.1,
            "High": closes + 1.0,
            "Low": np.maximum(0.5, closes - 1.0),
            "Close": closes,
            "Volume": np.full(bars, 100_000.0, dtype=float),
        },
        index=pd.DatetimeIndex(dates, name="Date"),
    )


async def test_proxy_live_reloads_policy_yaml_and_fails_closed_on_invalid_yaml(
    tmp_path: Path,
) -> None:
    policy_path = tmp_path / "policy.yaml"
    audit_path = tmp_path / "audit.jsonl"
    ks_path = tmp_path / "KILL_SWITCH"

    pol = _policy_dict("guarded_approval", ks_path)
    policy_path.write_text(yaml.safe_dump(pol, sort_keys=False), encoding="utf-8")

    mock_mcp, broker_state = build_mock_broker_mcp(quotes={"EQNR": 250.0})
    proxy = create_guarded_proxy(
        pol,
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=audit_path,
        policy_path=policy_path,
    )

    async with Client(proxy) as client:
        # 1. Starts in guarded_approval -> valid order passes
        res1 = await client.call_tool(
            "place_order",
            {
                "ticker": "EQNR",
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": 2,
                "price": 250.0,
                "idempotency_key": "reload-1",
            },
        )
        assert res1.data["status"] == "PAPER_FILLED"
        assert len(broker_state.orders) == 1

        # 2. Switch policy.yaml on disk to shadow (simulating Setup Wizard save) -> proxy blocks immediately!
        pol["execution_mode"] = "shadow"
        policy_path.write_text(yaml.safe_dump(pol, sort_keys=False), encoding="utf-8")
        _bump_mtime(policy_path)

        with pytest.raises(ToolError, match="shadow_mode_blocks_orders"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "EQNR",
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "quantity": 2,
                    "price": 250.0,
                    "idempotency_key": "reload-2",
                },
            )
        assert len(broker_state.orders) == 1

        # 3. Corrupted policy.yaml fails closed (hides tools & denies calls)
        policy_path.write_text("execution_mode: invalid_mode_xyz\n", encoding="utf-8")
        _bump_mtime(policy_path)

        assert await client.list_tools() == []
        with pytest.raises(ToolError, match="policy_reload_failed"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "EQNR",
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "quantity": 1,
                    "price": 250.0,
                    "idempotency_key": "reload-3",
                },
            )

        # 4. Restoring valid policy recovers cleanly
        pol["execution_mode"] = "guarded_approval"
        policy_path.write_text(yaml.safe_dump(pol, sort_keys=False), encoding="utf-8")
        _bump_mtime(policy_path)

        res4 = await client.call_tool(
            "place_order",
            {
                "ticker": "EQNR",
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": 1,
                "price": 250.0,
                "idempotency_key": "reload-4",
            },
        )
        assert res4.data["status"] == "PAPER_FILLED"
        assert len(broker_state.orders) == 2


async def test_guarded_sell_exits_bypass_entry_caps_but_block_overselling_and_bad_side(
    tmp_path: Path,
) -> None:
    ks_path = tmp_path / "KILL_SWITCH"
    audit_path = tmp_path / "audit.jsonl"
    pol = _policy_dict("guarded_approval", ks_path, max_order_nok=5000, max_orders_per_day=1)

    ev = PolicyEvaluator(pol)
    # Invalid side is rejected
    bad_side = ev.evaluate(
        "place_order",
        {"ticker": "KOG", "side": "SHORT_SELL", "order_type": "LIMIT", "quantity": 1, "price": 400},
    )
    assert bad_side.allowed is False
    assert bad_side.reason == "invalid_order_side:SHORT_SELL"

    # Overselling more shares than held is rejected
    oversell = ev.evaluate(
        "place_order",
        {"ticker": "KOG", "side": "SELL", "order_type": "LIMIT", "quantity": 20, "price": 476},
        held_quantity=Decimal(12),
    )
    assert oversell.allowed is False
    assert oversell.reason == "sell_exceeds_held_position:20>12"

    # Full proxy test: account holds 12 shares of KOG at 476 NOK (5,712 NOK > 5,000 cap)
    # AND daily BUY cap (max_orders_per_day=1) is already exhausted!
    mock_mcp, broker_state = build_mock_broker_mcp(
        quotes={"EQNR": 250.0, "KOG": 476.0, "DELISTED": 600.0}
    )
    broker_state.positions["KOG"] = 12
    broker_state.positions["DELISTED"] = 10

    proxy = create_guarded_proxy(
        pol,
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=audit_path,
    )
    async with Client(proxy) as client:
        # Exhaust daily BUY limit (1/1)
        await client.call_tool(
            "place_order",
            {
                "ticker": "EQNR",
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": 2,
                "price": 250.0,
                "idempotency_key": "buy-1",
            },
        )
        # Second BUY is blocked by daily cap
        with pytest.raises(ToolError, match="daily_order_limit_reached"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "EQNR",
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "quantity": 2,
                    "price": 250.0,
                    "idempotency_key": "buy-2",
                },
            )

        # Position-closing SELL of 12 KOG @ 476 (= 5,712 NOK > 5,000 cap) STILL SUCCEEDS!
        sell_kog = await client.call_tool(
            "place_order",
            {
                "ticker": "KOG",
                "side": "SELL",
                "order_type": "LIMIT",
                "quantity": 12,
                "price": 476.0,
                "idempotency_key": "sell-kog-exit",
            },
        )
        assert sell_kog.data["status"] == "PAPER_FILLED"
        assert broker_state.positions["KOG"] == 0

        # Position-closing SELL of held ticker removed from allowed_tickers ALSO SUCCEEDS!
        sell_delisted = await client.call_tool(
            "place_order",
            {
                "ticker": "DELISTED",
                "side": "SELL",
                "order_type": "LIMIT",
                "quantity": 10,
                "price": 600.0,
                "idempotency_key": "sell-delisted-exit",
            },
        )
        assert sell_delisted.data["status"] == "PAPER_FILLED"
        assert broker_state.positions["DELISTED"] == 0

        # Price band (±2%) still protects SELL exits against fat-finger prices
        broker_state.positions["EQNR"] = 5
        with pytest.raises(ToolError, match="price_band_exceeded"):
            await client.call_tool(
                "place_order",
                {
                    "ticker": "EQNR",
                    "side": "SELL",
                    "order_type": "LIMIT",
                    "quantity": 5,
                    "price": 200.0,
                    "idempotency_key": "sell-fat-finger",
                },
            )


async def test_selectable_lead_approval_mode_manual_promote_vs_auto(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    ks_path = tmp_path / "KILL_SWITCH"
    ledger = HonestOutcomeLedger(tmp_path / "ledger.sqlite")

    eqnr_df = _make_ohlcv(bars=260, start_price=150.0, daily_step=0.4)
    kog_df = _make_ohlcv(bars=260, start_price=200.0, daily_step=0.6)
    eqnr_close = float(eqnr_df["Close"].iloc[-1])
    kog_close = float(kog_df["Close"].iloc[-1])

    for ticker in ("EQNR", "KOG"):
        write_inbox_lead(
            ws,
            LeadItem(
                lead_id=f"2026-12-22_{ticker}",
                ticker=ticker,
                direction="BUY",
                quant_score=1.2,
                verdict=CatalystVerdict(
                    run_id="2026-12-22",
                    ticker=ticker,
                    decision="CONFIRM",
                    catalyst_summary="Clean trend",
                    confidence=0.90,
                ),
            ),
        )

    # User clicks Promote ONLY on EQNR; KOG remains unpromoted in leads/inbox/
    eqnr_lead = next(x for x in list_inbox_leads(ws) if x.ticker == "EQNR")
    promote_inbox_lead(ws, eqnr_lead)
    assert [x.ticker for x in list_approved_leads(ws)] == ["EQNR"]
    assert [x.ticker for x in list_inbox_leads(ws)] == ["KOG"]

    mock_mcp, _broker_state = build_mock_broker_mcp(quotes={"EQNR": eqnr_close, "KOG": kog_close})
    manual_pol = _policy_dict(
        "guarded_approval",
        ks_path,
        max_orders_per_day=5,
        lead_approval_mode="manual_promote",
    )
    proxy = create_guarded_proxy(
        manual_pol,
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=tmp_path / "audit.jsonl",
    )

    async with Client(proxy) as client:
        # 1. In manual_promote mode, ONLY promoted EQNR executes; unpromoted KOG stays in inbox!
        res_manual = await run_trade_manager_cycle(
            run_id="2026-12-22",
            policy=manual_pol,
            ohlcv_by_ticker={"EQNR": eqnr_df, "KOG": kog_df},
            workspace_dir=ws,
            ledger=ledger,
            mcp_client=client,
            render_charts=False,
        )
        assert [i.ticker for i in res_manual.staged_intents] == ["EQNR"]
        assert list_approved_leads(ws) == []
        assert [x.ticker for x in list_inbox_leads(ws)] == ["KOG"]

        # 2. Switch to auto_unless_dismissed -> remaining inbox lead KOG executes automatically!
        auto_pol = dict(manual_pol, lead_approval_mode="auto_unless_dismissed")
        res_auto = await run_trade_manager_cycle(
            run_id="2026-12-23",
            policy=auto_pol,
            ohlcv_by_ticker={"EQNR": eqnr_df, "KOG": kog_df},
            workspace_dir=ws,
            ledger=ledger,
            mcp_client=client,
            render_charts=False,
        )
        assert [i.ticker for i in res_auto.staged_intents] == ["KOG"]
        assert list_inbox_leads(ws) == []


async def test_pipeline_reconciles_live_holdings_executes_gap_down_exit_and_closes_ledger(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    policy_path = tmp_path / "policy.yaml"
    ks_path = tmp_path / "KILL_SWITCH"
    pol = _policy_dict("guarded_approval", ks_path, max_order_nok=5000, max_orders_per_day=3)
    policy_path.write_text(yaml.safe_dump(pol, sort_keys=False), encoding="utf-8")

    state = _build_default_state(
        providers_path=REPO_ROOT / "config" / "providers.yaml",
        policy_path=policy_path,
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=ks_path,
        audit_path=tmp_path / "audit.jsonl",
    )

    # Seed an OPEN BUY position in KOG (20 shares bought on 2026-11-10 @ 380 NOK = 7,600 NOK)
    state.ledger.record_event(
        entry_id="2026-11-10:KOG:BUY_OPEN",
        run_id="2026-11-10",
        execution_mode="guarded_approval",
        strategy_id="trend_momentum_v1",
        ticker="KOG",
        side="BUY",
        status="OPEN",
        quantity=20,
        entry_price=380.0,
        planned_stop=355.0,
    )

    # KOG crashes in last 3 bars -> triggers mandatory trailing-stop exit at 17:00 EOD scan
    kog_crash_df = _make_ohlcv(bars=260, start_price=280.0, daily_step=0.5, crash_last_days=3)
    eqnr_flat_df = _make_ohlcv(bars=260, start_price=300.0, daily_step=-0.3)
    eod_close = float(kog_crash_df["Close"].iloc[-1])

    # Next morning at 09:05, KOG gaps down ANOTHER 4% (outside ±2% of yesterday's close!)
    # and position notional (20 * live_open_price = ~6,267 NOK) exceeds 5,000 NOK!
    live_open_price = round(eod_close * 0.96, 2)
    assert live_open_price * 20 > 5000.0

    mock_mcp, broker_state = build_mock_broker_mcp(quotes={"KOG": live_open_price, "EQNR": 220.0})
    broker_state.positions["KOG"] = 20
    broker_state.cash_nok = Decimal("150000.00")
    proxy = create_guarded_proxy(
        pol,
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=state.audit_path,
        policy_path=policy_path,
    )

    def _veto_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tool_name = info.output_tools[0].name if info.output_tools else "final_result"
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name=tool_name,
                    args={
                        "run_id": "2026-12-22",
                        "ticker": "EQNR",
                        "decision": "VETO",
                        "red_flags": ["none"],
                        "catalyst_summary": "Skip",
                        "confidence": 0.5,
                        "cited_timestamps": [],
                    },
                )
            ]
        )

    async with Client(proxy) as mcp_client:
        with httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"data": {"messages": []}})
            )
        ) as hc:
            eod_res = await run_eod_scan_job(
                state,
                run_id="2026-12-22",
                ohlcv_fetcher=lambda t, _d: kog_crash_df if t == "KOG" else eqnr_flat_df,
                http_client=hc,
                scout_model=FunctionModel(_veto_model),
                mcp_client=mcp_client,
                rate_limit_sec=0.0,
            )
        assert eod_res["mandatory_exits"] == 1

        open_res = await run_open_pricing_job(
            state,
            run_id="2026-12-22",
            mcp_client=mcp_client,
            render_charts=False,
        )

    assert open_res["intents"] == 1
    assert len(broker_state.orders) == 1
    assert broker_state.orders[0]["side"] == "SELL"
    assert broker_state.orders[0]["ticker"] == "KOG"
    assert broker_state.orders[0]["fill_price"] == live_open_price
    assert broker_state.positions["KOG"] == 0

    # Original OPEN BUY row in ledger is now CLOSED with net PnL, costs, and net_r!
    summary = state.ledger.summarize("guarded_approval")
    assert summary.open_positions == 0
    assert summary.closed_trades == 1
    assert summary.total_modeled_costs_nok > 0
    assert summary.avg_net_r is not None


def test_nordnet_fee_models_impact_comparison_and_gateway_endpoints(tmp_path: Path) -> None:
    assert set(NORDNET_FEE_SCHEDULE.keys()) == {
        "mini",
        "normal",
        "bonus",
        "vip",
        "student",
        "zero",
    }
    assert compute_nordnet_fee_nok(5000, "mini") == 29.0
    assert compute_nordnet_fee_nok(5000, "normal") == 79.0
    assert compute_nordnet_fee_nok(5000, "bonus") == 69.0
    assert compute_nordnet_fee_nok(5000, "vip") == 39.0
    assert compute_nordnet_fee_nok(5000, "student") == 7.5
    assert compute_nordnet_fee_nok(5000, "zero") == 0.0

    # At 5,000 NOK, Mini is cheapest standard tier, min-fee is binding, and high_drag_warning triggers
    mini_5k = estimate_fee_impact(5000, fee_class="mini", slippage_bps_per_side=5.0, planned_risk_nok=300)
    assert mini_5k.min_fee_binding is True
    assert mini_5k.high_drag_warning is True
    assert mini_5k.round_trip_total_cost_nok == 63.0

    comp_5k = compare_fee_models(5000, active_fee_class="mini")
    assert comp_5k["cheapest_standard_tier"] == "mini"

    # At 100,000 NOK, VIP (39 NOK min / 35 NOK %) beats Mini (150 NOK / side)
    comp_100k = compare_fee_models(100_000, active_fee_class="mini")
    assert comp_100k["cheapest_standard_tier"] == "vip"

    # Verify REST API endpoints (/api/cost-impact, /api/policy/preferences, /api/leads/{id}/action promote)
    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(_policy_dict("guarded_approval", tmp_path / "KILL_SWITCH"), sort_keys=False),
        encoding="utf-8",
    )
    write_inbox_lead(
        ws,
        LeadItem(
            lead_id="2026-12-22_EQNR",
            ticker="EQNR",
            direction="BUY",
            quant_score=0.95,
            verdict=CatalystVerdict(
                run_id="2026-12-22",
                ticker="EQNR",
                decision="CONFIRM",
                catalyst_summary="Buyback",
                confidence=0.88,
            ),
        ),
    )

    app = create_app(
        enable_scheduler=False,
        mount_ui=False,
        providers_path=REPO_ROOT / "config" / "providers.yaml",
        policy_path=policy_path,
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=tmp_path / "KILL_SWITCH",
        audit_path=tmp_path / "audit.jsonl",
    )

    with TestClient(app) as client:
        imp = client.get("/api/cost-impact?order_nok=20000&fee_class=vip").json()
        assert imp["active_fee_class"] == "vip"
        assert len(imp["models"]) == 6
        assert client.get("/api/cost-impact?fee_class=unknown").status_code == 400

        pref = client.post(
            "/api/policy/preferences",
            json={
                "lead_approval_mode": "manual_promote",
                "fee_class": "bonus",
                "slippage_bps_per_side": 4.0,
            },
        ).json()
        assert pref == {
            "lead_approval_mode": "manual_promote",
            "fee_class": "bonus",
            "slippage_bps_per_side": 4.0,
        }
        health = client.get("/api/health").json()
        assert health["lead_approval_mode"] == "manual_promote"
        assert health["fee_class"] == "bonus"

        # Promoting an inbox lead moves it to /api/leads/approved (NOT discarded in reviewed/)
        prom = client.post("/api/leads/2026-12-22_EQNR/action", json={"action": "promote"}).json()
        assert prom["status"] == "APPROVED"
        assert client.get("/api/leads/inbox").json() == []
        approved = client.get("/api/leads/approved").json()
        assert [x["ticker"] for x in approved] == ["EQNR"]
