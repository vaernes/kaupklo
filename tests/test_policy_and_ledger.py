"""Unit tests for execution modes (shadow, guarded_approval, direct_llm) and Honest Outcome Ledger."""

from pathlib import Path

import pytest

from src.proxy.policy_eval import PolicyEvaluator
from src.quant.ledger import (
    HonestOutcomeLedger,
    compute_nordnet_fee_nok,
    compute_round_trip_cost_nok,
)


def _base_policy(mode: str, confirm_direct: bool = False) -> dict:
    return {
        "execution_mode": mode,
        "kill_switch_file": "/nonexistent/KILL_SWITCH",
        "max_order_nok": 5000,
        "max_orders_per_day": 3,
        "allowed_order_types": ["LIMIT"],
        "allowed_tickers": ["EQNR", "KOG"],
        "direct_llm": {
            "confirm_opt_in": confirm_direct,
            "bypass_allowlist": True,
            "bypass_order_type": True,
            "max_order_nok": None,
            "max_orders_per_day": 20,
        },
        "read_only_tools": ["get_positions", "get_quote"],
        "order_tools": ["place_order"],
    }


def test_shadow_mode_blocks_orders_but_allows_reads() -> None:
    ev = PolicyEvaluator(_base_policy("shadow"))
    assert ev.evaluate("get_quote", {"ticker": "EQNR"}).allowed is True
    res = ev.evaluate(
        "place_order",
        {"ticker": "EQNR", "order_type": "LIMIT", "quantity": 10, "price": 250},
        kill_switch_active=False,
    )
    assert res.allowed is False
    assert res.code == "SHADOW_BLOCK"


def test_guarded_approval_enforces_rules() -> None:
    ev = PolicyEvaluator(_base_policy("guarded_approval"))
    assert ev.evaluate("delete_account", {}, kill_switch_active=False).allowed is False
    assert (
        ev.evaluate(
            "place_order",
            {"ticker": "EQNR", "order_type": "MARKET", "quantity": 1, "price": 250},
            kill_switch_active=False,
        ).reason
        == "order_type_not_allowed:MARKET"
    )
    assert (
        ev.evaluate(
            "place_order",
            {"ticker": "UNLISTED", "order_type": "LIMIT", "quantity": 1, "price": 100},
            kill_switch_active=False,
        ).reason
        == "ticker_not_allowed:UNLISTED"
    )
    assert (
        ev.evaluate(
            "place_order",
            {"ticker": "EQNR", "order_type": "LIMIT", "quantity": 30, "price": 250},
            kill_switch_active=False,
        ).reason.startswith("exceeds_max_order_nok")
    )
    ok = ev.evaluate(
        "place_order",
        {"ticker": "KOG", "order_type": "LIMIT", "quantity": 3, "price": 1200},
        kill_switch_active=False,
    )
    assert ok.allowed is True
    assert ok.code == "FORWARD_ORDER"


def test_direct_llm_requires_explicit_opt_in_and_honors_kill_switch() -> None:
    unconfirmed = PolicyEvaluator(_base_policy("direct_llm", confirm_direct=False))
    blocked = unconfirmed.evaluate(
        "place_order",
        {"ticker": "TSLA", "order_type": "MARKET", "quantity": 5},
        kill_switch_active=False,
    )
    assert blocked.allowed is False
    assert blocked.reason == "direct_llm_not_confirmed"

    confirmed = PolicyEvaluator(_base_policy("direct_llm", confirm_direct=True))
    ks_blocked = confirmed.evaluate(
        "place_order",
        {"ticker": "TSLA", "order_type": "MARKET", "quantity": 5},
        kill_switch_active=True,
    )
    assert ks_blocked.allowed is False
    assert ks_blocked.reason == "kill_switch_active"

    ok = confirmed.evaluate(
        "place_order",
        {"ticker": "TSLA", "order_type": "MARKET", "quantity": 5},
        kill_switch_active=False,
    )
    assert ok.allowed is True
    assert ok.code == "FORWARD_DIRECT_ORDER"


def test_nordnet_fee_schedule_and_ledger_metrics(tmp_path: Path) -> None:
    assert compute_nordnet_fee_nok(5000, "mini") == 29.0
    assert compute_nordnet_fee_nok(25000, "mini") == 37.5
    assert compute_nordnet_fee_nok(5000, "normal") == 79.0

    # Round-trip on 5,000 NOK buy + 5,500 NOK sell at Mini + 5 bps/side
    expected_cost = round(29.0 + 29.0 + (5000 + 5500) * 0.0005, 2)
    assert compute_round_trip_cost_nok(5000, 5500, fee_class="mini", slippage_bps_per_side=5.0) == expected_cost

    ledger = HonestOutcomeLedger(tmp_path / "ledger.sqlite", fee_class="mini", slippage_bps_per_side=5.0)
    ledger.record_event(
        entry_id="g-1",
        run_id="2026-12-22",
        execution_mode="guarded_approval",
        strategy_id="trend_momentum_v1",
        ticker="KOG",
        side="BUY",
        status="OPEN",
        quantity=5,
        entry_price=1000.0,
        planned_stop=900.0,
    )
    ledger.close_position(entry_id="g-1", exit_price=1100.0)
    ledger.record_event(
        entry_id="g-veto",
        run_id="2026-12-22",
        execution_mode="guarded_approval",
        strategy_id="trend_momentum_v1",
        ticker="EQNR",
        side="BUY",
        status="VETOED",
        reason="guidance_cut",
    )
    ledger.record_event(
        entry_id="d-1",
        run_id="2026-12-22",
        execution_mode="direct_llm",
        strategy_id="direct_llm_prompt",
        ticker="TSLA",
        side="BUY",
        status="OPEN",
        quantity=2,
        entry_price=2500.0,
        planned_stop=2250.0,
    )
    ledger.close_position(entry_id="d-1", exit_price=2300.0)

    g_sum = ledger.summarize("guarded_approval")
    assert g_sum.closed_trades == 1
    assert g_sum.vetoed_count == 1
    assert g_sum.total_gross_pnl_nok == 500.0
    assert g_sum.total_modeled_costs_nok == expected_cost
    assert g_sum.total_net_pnl_nok == round(500.0 - expected_cost, 2)
    assert g_sum.avg_net_r == pytest.approx((500.0 - expected_cost) / 500.0, abs=1e-4)

    d_sum = ledger.summarize("direct_llm")
    assert d_sum.closed_trades == 1
    assert d_sum.total_gross_pnl_nok == -400.0
    assert d_sum.max_drawdown_nok > 400.0
