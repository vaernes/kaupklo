"""Offline Phase 3 tests: ICM dossiers, Market Scout, Trade Manager, Direct Trader, and hot-swap."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

import httpx2
import numpy as np
import pandas as pd
import pytest
import yaml
from fastmcp import Client
from fastmcp.server.providers.proxy import ProxyClient
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from src.gateway.agents.scout import build_scout_agent, evaluate_buy_candidate_catalyst
from src.gateway.agents.trader import (
    check_post_open_quote,
    run_direct_llm_trader,
    run_trade_manager_cycle,
)
from src.gateway.icm import (
    EVENT_LOG_HEADING,
    append_dossier_entry,
    list_inbox_leads,
    load_agent_context,
    move_lead_to_reviewed,
    resolve_workspace_path,
    sanitize_ticker,
    write_inbox_lead,
)
from src.gateway.llm_router import OpenAIRouter
from src.gateway.schemas import CatalystVerdict, LeadItem
from src.proxy.mock_broker_mcp import build_mock_broker_mcp
from src.proxy.nordnet_guard import create_guarded_proxy
from src.quant.ingest import NewsAnnouncement
from src.quant.ledger import HonestOutcomeLedger
from src.quant.trend_engine import MandatoryExitSignal

REPO_WORKSPACE = Path(__file__).resolve().parent.parent / "workspace"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _seed_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    return ws


def _write_providers(path: Path, *, active_provider: str, active_model: str) -> None:
    cfg = {
        "providers": {
            "provider_alpha": {
                "base_url": "https://alpha.example.local/v1",
                "api_key_env": "TEST_ALPHA_KEY",
            },
            "provider_beta": {
                "base_url": "https://beta.example.local/v1",
                "api_key_env": "TEST_BETA_KEY",
            },
        },
        "agent_models": {
            "market_scout": {"provider": active_provider, "model": active_model, "temperature": 0.1},
            "trade_manager": {"provider": active_provider, "model": active_model, "temperature": 0.0},
            "direct_trader": {"provider": active_provider, "model": active_model, "temperature": 0.2},
        },
    }
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")


def _make_policy(
    mode: str,
    kill_switch_file: Path,
    *,
    confirm_direct: bool = False,
    allowed_tickers: list[str] | None = None,
) -> dict:
    return {
        "execution_mode": mode,
        "kill_switch_file": str(kill_switch_file),
        "max_order_nok": 5000,
        "max_orders_per_day": 5,
        "max_price_deviation_pct": 2.0,
        "allowed_order_types": ["LIMIT"],
        "allowed_tickers": allowed_tickers or ["EQNR", "KOG"],
        "direct_llm": {
            "confirm_opt_in": confirm_direct,
            "bypass_allowlist": True,
            "bypass_order_type": True,
            "max_order_nok": None,
            "max_orders_per_day": 20,
        },
        "read_only_tools": ["get_positions", "get_account_balance", "get_quote"],
        "order_tools": ["place_order"],
    }


def _make_ohlcv(bars: int = 260, start_price: float = 150.0, daily_step: float = 0.4) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-22", periods=bars)
    closes = np.array([max(1.0, start_price + i * daily_step) for i in range(bars)], dtype=float)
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


def _fn_model(payload: dict) -> FunctionModel:
    def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tool_name = info.output_tools[0].name if info.output_tools else "final_result"
        return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=payload)])

    return FunctionModel(_respond)


def test_icm_dossier_preserves_human_sections_caps_15_and_blocks_traversal(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)

    with pytest.raises(ValueError, match="Invalid ticker"):
        sanitize_ticker("../EQNR")
    with pytest.raises(ValueError, match="escapes workspace"):
        resolve_workspace_path(ws, "..", "..", "etc", "passwd")

    # First append initializes from _template.md
    dossier = append_dossier_entry(
        ws,
        "KOG.OL",
        run_date="2026-12-01",
        execution_mode="guarded_approval",
        action="NOTE",
        summary="Initial entry",
        source_timestamp="2026-12-01T07:00:00Z",
    )
    assert dossier.name == "KOG.md"

    # Inject human-owned thesis text and verify byte-for-byte preservation across 18 appends
    original = dossier.read_text(encoding="utf-8").replace(
        "- **Sector:**", "- **Sector:** Defense & Maritime"
    ).replace("- **Why on allowlist:**", "- **Why on allowlist:** Order backlog + momentum")
    dossier.write_text(original, encoding="utf-8")
    human_prefix = original[: original.index(EVENT_LOG_HEADING)]

    for i in range(1, 19):
        append_dossier_entry(
            ws,
            "KOG",
            run_date=f"2026-12-{i:02d}",
            execution_mode="guarded_approval",
            action="CONFIRM",
            summary=f"Event #{i}",
        )

    final_text = dossier.read_text(encoding="utf-8")
    assert final_text[: final_text.index(EVENT_LOG_HEADING)] == human_prefix
    bullets = [line for line in final_text.splitlines() if line.startswith("- 2026-12-")]
    assert len(bullets) == 15
    assert "Event #18" in bullets[-1]
    assert "Event #4" in bullets[0]
    assert "Event #3" not in final_text
    assert list(dossier.parent.glob("*.tmp")) == []

    # Selective context loading
    ctx = load_agent_context(ws, "scout", "KOG")
    assert "agents/scout/CONTEXT.md" in ctx
    assert "reference/stocks/KOG.md" in ctx
    assert "agents/trader/CONTEXT.md" not in ctx


def test_icm_lead_inbox_and_review_lifecycle(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    verdict = CatalystVerdict(
        run_id="2026-12-22",
        ticker="EQNR",
        decision="CONFIRM",
        catalyst_summary="Clean quarterly filing",
        confidence=0.88,
        cited_timestamps=["2026-12-22T07:00:09Z"],
    )
    lead = LeadItem(
        lead_id="2026-12-22_EQNR",
        ticker="EQNR",
        direction="BUY",
        quant_score=1.25,
        verdict=verdict,
        source_urls=["https://newsweb.oslobors.no/message/689570"],
    )
    inbox_file = write_inbox_lead(ws, lead)
    assert inbox_file.exists()
    assert [x.lead_id for x in list_inbox_leads(ws)] == ["2026-12-22_EQNR"]

    reviewed_file = move_lead_to_reviewed(ws, lead, "APPROVED")
    assert reviewed_file.parent.name == "reviewed"
    assert reviewed_file.exists()
    assert not inbox_file.exists()
    assert json.loads(reviewed_file.read_text(encoding="utf-8"))["status"] == "APPROVED"


async def test_market_scout_confirm_veto_timeout_and_zero_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _seed_workspace(tmp_path)
    providers_path = tmp_path / "providers.yaml"
    _write_providers(providers_path, active_provider="provider_alpha", active_model="alpha-scout")
    monkeypatch.setenv("TEST_ALPHA_KEY", "sk-alpha")
    router = OpenAIRouter(providers_path)
    ledger = HonestOutcomeLedger(tmp_path / "ledger.sqlite")

    # Confirm zero tools attached to scout agent
    agent = build_scout_agent(_fn_model({"decision": "CONFIRM"}))
    assert list(agent._function_toolset.tools.keys()) == []

    ann = NewsAnnouncement(
        message_id="689570",
        ticker="EQNR",
        title="Equinor share buyback",
        published_at="2026-12-22T07:00:09Z",
        url="https://newsweb.oslobors.no/message/689570",
        body="Routine buyback tranche.",
    )

    # CONFIRM passes gate -> writes inbox lead + dossier entry
    confirm_model = _fn_model(
        {
            "run_id": "2026-12-22",
            "ticker": "EQNR",
            "decision": "CONFIRM",
            "red_flags": [],
            "catalyst_summary": "Routine buyback, no dilution.",
            "confidence": 0.91,
            "cited_timestamps": ["2026-12-22T07:00:09Z"],
        }
    )
    res_ok = await evaluate_buy_candidate_catalyst(
        run_id="2026-12-22",
        ticker="EQNR",
        quant_score=1.42,
        announcements=[ann],
        workspace_dir=ws,
        ledger=ledger,
        router=router,
        model_instance=confirm_model,
    )
    assert res_ok.passed_gate is True
    assert res_ok.lead_path is not None and res_ok.lead_path.exists()
    assert "Routine buyback" in res_ok.dossier_path.read_text(encoding="utf-8")

    # VETO logs VETOED in ledger with provider & model tags and writes no inbox lead
    veto_model = _fn_model(
        {
            "run_id": "2026-12-22",
            "ticker": "KOG",
            "decision": "VETO",
            "red_flags": ["equity_dilution"],
            "catalyst_summary": "Unexpected private placement.",
            "confidence": 0.95,
            "cited_timestamps": ["2026-12-22T07:10:00Z"],
        }
    )
    res_veto = await evaluate_buy_candidate_catalyst(
        run_id="2026-12-22",
        ticker="KOG",
        quant_score=1.10,
        announcements=[],
        workspace_dir=ws,
        ledger=ledger,
        router=router,
        model_instance=veto_model,
    )
    assert res_veto.passed_gate is False
    assert res_veto.lead_path is None

    # Timeout fails closed to VETO
    async def _slow_respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(0.5)
        return ModelResponse(parts=[ToolCallPart(tool_name="final_result", args={})])

    res_timeout = await evaluate_buy_candidate_catalyst(
        run_id="2026-12-22",
        ticker="DNB",
        quant_score=0.90,
        announcements=[],
        workspace_dir=ws,
        ledger=ledger,
        router=router,
        timeout_sec=0.05,
        model_instance=FunctionModel(_slow_respond),
    )
    assert res_timeout.passed_gate is False
    assert res_timeout.verdict.decision == "VETO"
    assert res_timeout.verdict.red_flags == ["llm_error_fail_closed"]

    summary = ledger.summarize("guarded_approval")
    assert summary.vetoed_count == 2
    rows = {r["ticker"]: r for r in ledger.list_rows(execution_mode="guarded_approval")}
    assert rows["KOG"]["model_provider"] == "provider_alpha"
    assert rows["KOG"]["model_name"] == "alpha-scout"
    assert rows["DNB"]["reason"] == "llm_error_fail_closed"


async def test_trade_manager_cycle_reverify_exit_abort_shadow_and_guarded(tmp_path: Path) -> None:
    ws = _seed_workspace(tmp_path)
    ks_path = tmp_path / "KILL_SWITCH"
    audit_path = tmp_path / "audit.jsonl"
    ledger = HonestOutcomeLedger(tmp_path / "ledger.sqlite")

    eqnr_df = _make_ohlcv(bars=260, start_price=150.0, daily_step=0.4)
    bear_df = _make_ohlcv(bars=260, start_price=300.0, daily_step=-0.5)
    eqnr_close = float(eqnr_df["Close"].iloc[-1])

    # Write Parquet snapshot so Trade Manager renders BUY approval chart
    parquet_path = ws / "runs" / "2026-12-22" / "ohlcv" / "EQNR.parquet"
    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    eqnr_df.to_parquet(parquet_path)

    # 1. Tampered inbox lead (DNB is in downtrend + not allowlisted)
    bad_lead = LeadItem(
        lead_id="2026-12-22_DNB",
        ticker="DNB",
        direction="BUY",
        quant_score=9.9,
        verdict=CatalystVerdict(
            run_id="2026-12-22",
            ticker="DNB",
            decision="CONFIRM",
            catalyst_summary="Tampered lead",
            confidence=0.99,
        ),
    )
    # 2. Valid EQNR lead
    good_lead = LeadItem(
        lead_id="2026-12-22_EQNR",
        ticker="EQNR",
        direction="BUY",
        quant_score=1.5,
        verdict=CatalystVerdict(
            run_id="2026-12-22",
            ticker="EQNR",
            decision="CONFIRM",
            catalyst_summary="Clean trend",
            confidence=0.90,
        ),
    )
    write_inbox_lead(ws, bad_lead)
    write_inbox_lead(ws, good_lead)

    # Mandatory exit signal (bypasses LLM completely)
    exit_sig = MandatoryExitSignal(
        ticker="KOG",
        quantity=2,
        entry_date="2026-11-01",
        latest_close=1200.0,
        active_trailing_stop=1210.0,
        should_exit=True,
        reason="trailing_stop_breach (1200.00 < 1210.00)",
        modeled_exit_fee_nok=29.0,
        idempotency_key="exit-kog-001",
        provenance_sha256="a" * 64,
    )

    # First verify quote abort logic directly
    ok_spread, spread_reason, _ = check_post_open_quote(
        250.0, {"price": 250.0, "bid": 245.0, "ask": 255.0}, max_spread_pct=1.0
    )
    assert ok_spread is False and spread_reason.startswith("spread_exceeded:")
    ok_gap, gap_reason, _ = check_post_open_quote(
        250.0, {"price": 265.0, "bid": 264.9, "ask": 265.1}, max_gap_pct=3.0
    )
    assert ok_gap is False and gap_reason.startswith("overnight_gap_exceeded:")

    mock_mcp, state = build_mock_broker_mcp(quotes={"EQNR": eqnr_close, "KOG": 1200.0})
    policy = _make_policy("guarded_approval", ks_path, allowed_tickers=["EQNR", "KOG"])
    proxy = create_guarded_proxy(
        policy,
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=audit_path,
    )

    async with Client(proxy) as mcp_client:
        cycle = await run_trade_manager_cycle(
            run_id="2026-12-22",
            policy=policy,
            ohlcv_by_ticker={"EQNR": eqnr_df, "DNB": bear_df},
            workspace_dir=ws,
            ledger=ledger,
            mcp_client=mcp_client,
            mandatory_exits=[exit_sig],
        )

    assert cycle.staged_orders_path.exists()
    assert len(state.orders) == 2  # SELL KOG + BUY EQNR
    by_ticker = {i.ticker: i for i in cycle.staged_intents}
    assert by_ticker["KOG"].side == "SELL" and by_ticker["KOG"].status == "SUBMITTED"
    assert by_ticker["EQNR"].side == "BUY" and by_ticker["EQNR"].status == "SUBMITTED"
    assert by_ticker["EQNR"].chart_path is not None
    chart_file = ws / by_ticker["EQNR"].chart_path
    assert chart_file.exists() and chart_file.read_bytes().startswith(PNG_MAGIC)
    assert list_inbox_leads(ws) == []

    summary = ledger.summarize("guarded_approval")
    assert summary.excluded_count == 1  # DNB tampered lead rejected
    assert summary.open_positions == 2

    # Shadow mode blocks broker execution and logs SHADOW
    shadow_ws = _seed_workspace(tmp_path / "shadow_run")
    write_inbox_lead(shadow_ws, good_lead)
    shadow_policy = _make_policy("shadow", ks_path, allowed_tickers=["EQNR", "KOG"])
    shadow_mock, shadow_state = build_mock_broker_mcp(quotes={"EQNR": eqnr_close})
    shadow_proxy = create_guarded_proxy(
        shadow_policy,
        ProxyClient(shadow_mock, forward_incoming_headers=False),
        audit_path=tmp_path / "shadow_audit.jsonl",
    )
    async with Client(shadow_proxy) as shadow_client:
        shadow_cycle = await run_trade_manager_cycle(
            run_id="2026-12-22-shadow",
            policy=shadow_policy,
            ohlcv_by_ticker={"EQNR": eqnr_df},
            workspace_dir=shadow_ws,
            ledger=ledger,
            mcp_client=shadow_client,
            render_charts=False,
        )
    assert shadow_state.orders == []
    assert shadow_cycle.staged_intents[0].status == "SHADOW"
    assert ledger.summarize("shadow").shadow_count == 1


async def test_direct_llm_opt_in_gate_kill_switch_and_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _seed_workspace(tmp_path)
    ks_path = tmp_path / "KILL_SWITCH"
    audit_path = tmp_path / "audit.jsonl"
    providers_path = tmp_path / "providers.yaml"
    _write_providers(providers_path, active_provider="provider_beta", active_model="beta-direct")
    monkeypatch.setenv("TEST_BETA_KEY", "sk-beta")
    router = OpenAIRouter(providers_path)
    ledger = HonestOutcomeLedger(tmp_path / "ledger.sqlite")

    mock_mcp, state = build_mock_broker_mcp(quotes={"TSLA": 3800.0})
    proposal_model = _fn_model(
        {
            "ticker": "TSLA",
            "side": "BUY",
            "order_type": "MARKET",
            "quantity": 1,
            "price": None,
            "planned_stop": 3500.0,
            "thesis": "Autonomous momentum entry",
        }
    )

    # Unconfirmed direct_llm refuses before touching LLM or broker
    unconfirmed_policy = _make_policy("direct_llm", ks_path, confirm_direct=False)
    unconfirmed_proxy = create_guarded_proxy(
        unconfirmed_policy,
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=audit_path,
    )
    async with Client(unconfirmed_proxy) as client:
        with pytest.raises(PermissionError, match="confirm_opt_in"):
            await run_direct_llm_trader(
                run_id="2026-12-22",
                prompt="Buy 1 TSLA at market",
                policy=unconfirmed_policy,
                workspace_dir=ws,
                ledger=ledger,
                router=router,
                mcp_client=client,
                model_instance=proposal_model,
            )
    assert state.orders == []

    # Confirmed direct_llm executes and logs execution_mode="direct_llm"
    confirmed_policy = _make_policy("direct_llm", ks_path, confirm_direct=True)
    confirmed_proxy = create_guarded_proxy(
        confirmed_policy,
        ProxyClient(mock_mcp, forward_incoming_headers=False),
        audit_path=audit_path,
    )
    async with Client(confirmed_proxy) as client:
        res_ok = await run_direct_llm_trader(
            run_id="2026-12-22",
            prompt="Buy 1 TSLA at market",
            policy=confirmed_policy,
            workspace_dir=ws,
            ledger=ledger,
            router=router,
            mcp_client=client,
            focus_ticker="TSLA",
            model_instance=proposal_model,
        )
        assert res_ok.status == "SUBMITTED"
        assert len(state.orders) == 1
        assert res_ok.model_provider == "provider_beta"
        assert res_ok.model_name == "beta-direct"

        # KILL_SWITCH halts confirmed direct_llm immediately and records DENIED
        ks_path.write_text("ACTIVE\n", encoding="utf-8")
        res_ks = await run_direct_llm_trader(
            run_id="2026-12-23",
            prompt="Buy 1 TSLA at market",
            policy=confirmed_policy,
            workspace_dir=ws,
            ledger=ledger,
            router=router,
            mcp_client=client,
            model_instance=proposal_model,
        )
        assert res_ks.status == "DENIED"
        assert "kill_switch_active" in res_ks.reason
        assert len(state.orders) == 1

    d_sum = ledger.summarize("direct_llm")
    assert d_sum.open_positions == 1
    assert d_sum.denied_or_aborted_count == 1
    assert "Autonomous momentum entry" in res_ok.dossier_path.read_text(encoding="utf-8")


async def test_openai_router_hot_swap_two_providers_and_no_vendor_sdks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    providers_path = tmp_path / "providers.yaml"
    _write_providers(providers_path, active_provider="provider_alpha", active_model="alpha-model-1")
    monkeypatch.setenv("TEST_ALPHA_KEY", "sk-alpha-secret")
    monkeypatch.setenv("TEST_BETA_KEY", "sk-beta-secret")

    seen: list[tuple[str, str | None, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode())
        seen.append((str(request.url), request.headers.get("authorization"), body["model"]))
        tool_name = body["tools"][0]["function"]["name"]
        payload = {
            "run_id": "2026-12-22",
            "ticker": "EQNR",
            "decision": "CONFIRM",
            "red_flags": [],
            "catalyst_summary": "OK",
            "confidence": 0.85,
            "cited_timestamps": [],
        }
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 1700000000,
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": tool_name, "arguments": json.dumps(payload)},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            },
        )

    router = OpenAIRouter(providers_path)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as hc:
        model_a = router.build_model("market_scout", http_client=hc)
        res_a = await build_scout_agent(model_a).run("check EQNR")
        assert res_a.output.decision == "CONFIRM"

        # Hot-swap providers.yaml on disk (bump mtime deterministically)
        _write_providers(providers_path, active_provider="provider_beta", active_model="beta-model-2")
        stat = providers_path.stat()
        os.utime(providers_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

        model_b = router.build_model("market_scout", http_client=hc)
        res_b = await build_scout_agent(model_b).run("check EQNR")
        assert res_b.output.decision == "CONFIRM"

    assert seen == [
        ("https://alpha.example.local/v1/chat/completions", "Bearer sk-alpha-secret", "alpha-model-1"),
        ("https://beta.example.local/v1/chat/completions", "Bearer sk-beta-secret", "beta-model-2"),
    ]

    # Verify zero vendor-specific SDK imports inside src/gateway/
    gateway_dir = Path(__file__).resolve().parent.parent / "src" / "gateway"
    banned = ("import openai", "from openai", "import anthropic", "from anthropic", "import mistralai", "from google.genai")
    for py_file in gateway_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        for needle in banned:
            assert needle not in text, f"Forbidden vendor SDK import {needle!r} in {py_file}"
