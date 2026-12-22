"""Offline P1 tests: shadow lifecycle, momentum floor, readiness warnings, data quality, and APIs."""

from __future__ import annotations

import csv
import io
import json
import shutil
from datetime import date
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from src.gateway.app import _build_default_state, create_app
from src.gateway.llm_router import OpenAIRouter
from src.gateway.pipeline import run_eod_scan_job
from src.quant.ingest import (
    DEFAULT_NEWSWEB_API_URL,
    NewsAnnouncement,
    NewsCategory,
    detect_earnings_blackout_tickers,
    hydrate_newsweb_bodies,
)
from src.quant.ledger import HonestOutcomeLedger
from src.quant.readiness import evaluate_shadow_readiness
from src.quant.trend_engine import score_buy_candidate

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_WORKSPACE = REPO_ROOT / "workspace"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _make_ohlcv(
    bars: int = 260,
    start_price: float = 150.0,
    daily_step: float = 0.4,
    spread: float = 2.0,
    volume: float = 100_000.0,
    end_date: str = "2026-12-22",
    crash_last_days: int = 0,
) -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=bars)
    closes = np.array([max(1.0, start_price + i * daily_step) for i in range(bars)], dtype=float)
    if crash_last_days > 0:
        anchor = closes[-crash_last_days - 1]
        for idx in range(1, crash_last_days + 1):
            closes[-idx] = anchor * 0.80
    return pd.DataFrame(
        {
            "Open": closes - 0.1,
            "High": closes + spread / 2.0,
            "Low": np.maximum(0.5, closes - spread / 2.0),
            "Close": closes,
            "Volume": np.full(bars, volume, dtype=float),
        },
        index=pd.DatetimeIndex(dates, name="Date"),
    )


def _confirm_model(run_id: str, ticker: str) -> FunctionModel:
    def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tool_name = info.output_tools[0].name if info.output_tools else "final_result"
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name=tool_name,
                    args={
                        "run_id": run_id,
                        "ticker": ticker,
                        "decision": "CONFIRM",
                        "red_flags": [],
                        "catalyst_summary": "Clean filing, no dilution.",
                        "confidence": 0.90,
                        "cited_timestamps": [],
                    },
                )
            ]
        )

    return FunctionModel(_respond)


def test_score_buy_candidate_rejects_non_positive_momentum() -> None:
    # Gently rising then flat high-volatility series: Close > SMA200 but negative composite_score
    bars = 260
    dates = pd.bdate_range(end="2026-12-22", periods=bars)
    closes = np.concatenate(
        [
            np.linspace(100.0, 120.0, 130),
            np.linspace(120.0, 118.0, 130),
        ]
    )
    df = pd.DataFrame(
        {
            "Open": closes,
            "High": closes + 6.0,
            "Low": closes - 6.0,
            "Close": closes,
            "Volume": np.full(bars, 200_000.0),
        },
        index=pd.DatetimeIndex(dates, name="Date"),
    )
    sig = score_buy_candidate("FLATVOL", df)
    assert sig.eligible is False
    assert sig.rejection_reason == "non_positive_momentum"
    assert sig.composite_score <= 0.0


async def test_shadow_lifecycle_prevents_duplicates_closes_on_exit_and_renders_eod_charts(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "execution_mode": "shadow",
                "kill_switch_file": str(tmp_path / "KILL_SWITCH"),
                "max_order_nok": 5000,
                "max_orders_per_day": 3,
                "allowed_order_types": ["LIMIT"],
                "allowed_tickers": ["EQNR"],
                "direct_llm": {"confirm_opt_in": False},
                "cost_model": {"fee_class": "mini", "slippage_bps_per_side": 5.0},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    state = _build_default_state(
        providers_path=REPO_ROOT / "config" / "providers.yaml",
        policy_path=policy_path,
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=tmp_path / "KILL_SWITCH",
        audit_path=tmp_path / "audit.jsonl",
        proxy_mcp_url="http://127.0.0.1:59999/mcp",
    )

    eqnr_up_day1 = _make_ohlcv(bars=260, start_price=150.0, daily_step=0.4, end_date="2026-12-18")
    eqnr_up_day2 = _make_ohlcv(bars=260, start_price=150.0, daily_step=0.41, end_date="2026-12-21")
    eqnr_crash_day3 = _make_ohlcv(
        bars=260, start_price=150.0, daily_step=0.41, end_date="2026-12-22", crash_last_days=3
    )

    def _news_handler(req: httpx.Request) -> httpx.Response:
        if "/v1/newsreader/list" in req.url.path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "messages": [
                            {
                                "messageId": 700001,
                                "issuerSign": "EQNR",
                                "title": "Operational update",
                                "publishedTime": "2026-12-18T07:00:00Z",
                                "category": [],
                                "test": False,
                            }
                        ]
                    }
                },
            )
        if "/v1/newsreader/message" in req.url.path:
            return httpx.Response(
                200,
                json={"data": {"message": {"body": "Full hydrated body text for EQNR."}}},
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_news_handler)) as hc:
        # Day 1: Enters SHADOW BUY, hydrates NewsWeb body, renders 17:00 approval chart
        res1 = await run_eod_scan_job(
            state,
            run_id="2026-12-18",
            ohlcv_fetcher=lambda _t, _d: eqnr_up_day1,
            http_client=hc,
            scout_model=_confirm_model("2026-12-18", "EQNR"),
            rate_limit_sec=0.0,
            render_charts=True,
        )
        assert res1["ranked_buys"] == 1
        assert res1["confirmed_leads"] == 1
        assert res1["charts_rendered"] == 1
        buy_chart = ws / "runs" / "2026-12-18" / "charts" / "EQNR.png"
        assert buy_chart.exists() and buy_chart.read_bytes().startswith(PNG_MAGIC)
        news_saved = json.loads((ws / "runs" / "2026-12-18" / "01_newsweb.json").read_text(encoding="utf-8"))
        assert news_saved["announcements"][0]["body"] == "Full hydrated body text for EQNR."

        # Readiness warns that no shadow trades have closed yet
        r1 = evaluate_shadow_readiness(state.ledger, min_trading_days=1)
        assert r1.ready_for_live is True
        assert "no_closed_shadow_trades_yet" in r1.warnings
        r1_strict = evaluate_shadow_readiness(state.ledger, min_trading_days=1, min_closed_trades=1)
        assert r1_strict.ready_for_live is False
        assert "insufficient_closed_trades:0/1" in r1_strict.blocking_reasons

        # Day 2: Already held in shadow -> excluded as already_held (no duplicate SHADOW BUY)
        res2 = await run_eod_scan_job(
            state,
            run_id="2026-12-21",
            ohlcv_fetcher=lambda _t, _d: eqnr_up_day2,
            http_client=hc,
            scout_model=_confirm_model("2026-12-21", "EQNR"),
            rate_limit_sec=0.0,
            render_charts=False,
        )
        assert res2["ranked_buys"] == 0
        assert res2["excluded"] == 1
        day2_rows = [r for r in state.ledger.list_rows(execution_mode="shadow") if r["run_id"] == "2026-12-21"]
        assert day2_rows[0]["reason"] == "already_held"

        # Day 3: Stop breach closes the SHADOW BUY into CLOSED with modeled fees & net_r!
        res3 = await run_eod_scan_job(
            state,
            run_id="2026-12-22",
            ohlcv_fetcher=lambda _t, _d: eqnr_crash_day3,
            http_client=hc,
            scout_model=_confirm_model("2026-12-22", "EQNR"),
            rate_limit_sec=0.0,
            render_charts=True,
        )
        assert res3["mandatory_exits"] == 1
        assert res3["charts_rendered"] == 1
        sell_chart = ws / "runs" / "2026-12-22" / "charts" / "EQNR.png"
        assert sell_chart.exists() and sell_chart.read_bytes().startswith(PNG_MAGIC)

    summary = state.ledger.summarize("shadow")
    assert summary.closed_trades == 1
    assert summary.total_modeled_costs_nok > 0
    assert summary.avg_net_r is not None
    assert summary.total_net_pnl_nok < 0

    r3 = evaluate_shadow_readiness(
        state.ledger,
        min_trading_days=1,
        min_closed_trades=1,
        require_positive_expectancy=True,
    )
    assert r3.ready_for_live is False
    assert "non_positive_net_pnl_after_costs" in r3.blocking_reasons
    assert any(w.startswith("non_positive_net_pnl:") for w in r3.warnings)


def test_hydrate_newsweb_bodies_and_detect_earnings_blackout() -> None:
    anns = [
        NewsAnnouncement(
            message_id="1",
            ticker="EQNR",
            title="Key information relating to Q4 report",
            published_at="2026-12-22T07:00:00Z",
            url="https://newsweb.oslobors.no/message/1",
            categories=[NewsCategory(category_en="FINANCIAL CALENDAR")],
        ),
        NewsAnnouncement(
            message_id="2",
            ticker="KOG",
            title="Routine contract",
            published_at="2026-12-22T07:00:00Z",
            url="https://newsweb.oslobors.no/message/2",
        ),
        NewsAnnouncement(
            message_id="3",
            ticker="DNB",
            title="Error filing",
            published_at="2026-12-22T07:00:00Z",
            url="https://newsweb.oslobors.no/message/3",
        ),
    ]

    def _handler(req: httpx.Request) -> httpx.Response:
        mid = req.url.params.get("messageId")
        if mid == "1":
            return httpx.Response(
                200,
                json={"data": {"message": {"body": "Quarterly report scheduled for 2026-12-24."}}},
            )
        return httpx.Response(500, text="boom")

    with httpx.Client(transport=httpx.MockTransport(_handler)) as hc:
        hydrated = hydrate_newsweb_bodies(
            anns,
            ["EQNR", "DNB"],
            client=hc,
            api_base=DEFAULT_NEWSWEB_API_URL,
        )

    by_id = {a.message_id: a for a in hydrated}
    assert by_id["1"].body == "Quarterly report scheduled for 2026-12-24."
    assert by_id["2"].body is None  # not in selected tickers
    assert by_id["3"].body is None  # HTTP 500 degraded safely

    flagged = detect_earnings_blackout_tickers(
        ["EQNR", "KOG", "DNB"],
        hydrated,
        date(2026, 12, 22),
        lookahead_days=2,
        check_yfinance_calendar=False,
    )
    assert flagged == {"EQNR"}


async def test_router_presets_provider_test_endpoint_and_csv_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = OpenAIRouter(REPO_ROOT / "config" / "providers.yaml")
    assert router.default_model_for_provider("mistral_cloud") == "mistral-small-latest"
    assert router.default_model_for_provider("gemini_compat") == "gemini-2.5-flash"
    assert router.default_model_for_provider("openai_direct") == "gpt-4.1-mini"
    assert router.default_model_for_provider("local_ollama") == "llama3.2"

    # Mock OpenAI-compatible /models check
    def _models_handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path.endswith("/models")
        assert req.headers.get("authorization") == "Bearer SUPER_SECRET_PROBE_KEY"
        return httpx.Response(200, json={"data": [{"id": "mistral-small-latest"}, {"id": "mistral-medium-latest"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_models_handler)) as hc:
        ok_res = await router.test_provider_connection(
            "mistral_cloud",
            api_key_override="SUPER_SECRET_PROBE_KEY",
            http_client=hc,
        )
    assert ok_res["ok"] is True
    assert "SUPER_SECRET_PROBE_KEY" not in json.dumps(ok_res)
    assert "mistral-small-latest" in ok_res["models_sample"]

    # API tests: /api/providers/test (no secret echo), /api/providers default_model, /api/ledger/export/csv
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    db_path = tmp_path / "ledger.sqlite"
    ledger = HonestOutcomeLedger(db_path)
    ledger.record_event(
        entry_id="exp-1",
        run_id="2026-12-22",
        execution_mode="shadow",
        strategy_id="trend_momentum_v1",
        ticker="KOG",
        side="BUY",
        status="SHADOW",
        quantity=10,
        entry_price=390.0,
        planned_stop=365.0,
    )

    app = create_app(
        enable_scheduler=False,
        mount_ui=False,
        providers_path=REPO_ROOT / "config" / "providers.yaml",
        policy_path=REPO_ROOT / "config" / "policy.yaml",
        workspace_dir=ws,
        ledger_db_path=db_path,
        kill_switch_path=tmp_path / "KILL_SWITCH",
        audit_path=tmp_path / "audit.jsonl",
    )
    with TestClient(app) as client:
        prov_meta = client.get("/api/providers").json()
        by_name = {p["name"]: p for p in prov_meta["providers"]}
        assert by_name["gemini_compat"]["default_model"] == "gemini-2.5-flash"

        missing = client.post("/api/providers/test", json={"provider": "gemini_compat"}).json()
        assert missing["ok"] is False
        assert "Missing API key" in missing["detail"]

        csv_resp = client.get("/api/ledger/export/csv?execution_mode=shadow")
        assert csv_resp.status_code == 200
        assert "text/csv" in csv_resp.headers["content-type"]
        rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
        assert len(rows) == 1
        assert rows[0]["ticker"] == "KOG"

        assert client.get("/api/ledger/export/csv?execution_mode=bogus").status_code == 400

        ready_resp = client.get("/api/readiness?min_days=1&min_closed_trades=1").json()
        assert ready_resp["ready_for_live"] is False
        assert "no_closed_shadow_trades_yet" in ready_resp["warnings"]

    # Zero vendor SDK imports inside src/gateway/
    gateway_dir = REPO_ROOT / "src" / "gateway"
    banned = ("import openai", "from openai", "import anthropic", "from anthropic", "import mistralai", "from google.genai")
    for py_file in gateway_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        for needle in banned:
            assert needle not in text, f"Forbidden vendor SDK import {needle!r} in {py_file}"


async def test_pending_approval_order_lifecycle_and_reconciliation(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from src.gateway.agents.trader import run_trade_manager_cycle
    from src.gateway.icm import write_inbox_lead
    from src.gateway.pipeline import _resolve_portfolio_context
    from src.gateway.schemas import CatalystVerdict, LeadItem

    ws = tmp_path / "workspace"
    shutil.copytree(REPO_WORKSPACE, ws)
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "execution_mode": "guarded_approval",
                "kill_switch_file": str(tmp_path / "KILL_SWITCH"),
                "max_order_nok": 5000,
                "max_orders_per_day": 3,
                "allowed_order_types": ["LIMIT"],
                "allowed_tickers": ["EQNR"],
                "direct_llm": {"confirm_opt_in": False},
                "cost_model": {"fee_class": "mini", "slippage_bps_per_side": 5.0},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    state = _build_default_state(
        providers_path=REPO_ROOT / "config" / "providers.yaml",
        policy_path=policy_path,
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=tmp_path / "KILL_SWITCH",
        audit_path=tmp_path / "audit.jsonl",
    )

    eqnr_df = _make_ohlcv(bars=260, start_price=150.0, daily_step=0.4, end_date="2026-12-22")
    eqnr_close = float(eqnr_df["Close"].iloc[-1])

    write_inbox_lead(
        ws,
        LeadItem(
            lead_id="2026-12-22_EQNR",
            ticker="EQNR",
            direction="BUY",
            quant_score=1.1,
            verdict=CatalystVerdict(
                run_id="2026-12-22",
                ticker="EQNR",
                decision="CONFIRM",
                catalyst_summary="Clean trend",
                confidence=0.90,
            ),
        ),
    )

    class _PendingBrokerClient:
        def __init__(self, positions: list[dict]) -> None:
            self._positions = positions

        async def call_tool(self, name: str, args: dict):
            if name == "get_quote":
                return SimpleNamespace(
                    data={"price": eqnr_close, "bid": eqnr_close - 0.1, "ask": eqnr_close + 0.1}
                )
            if name == "place_order":
                return SimpleNamespace(data={"status": "PENDING_APPROVAL", "order_id": "NN-9001"})
            if name == "get_positions":
                return SimpleNamespace(data=self._positions)
            if name == "get_account_balance":
                return SimpleNamespace(data={"cash_nok": 100000.0})
            raise AssertionError(f"Unexpected tool call: {name}")

    # 1. Nordnet returns PENDING_APPROVAL -> ledger logs PENDING_APPROVAL (NOT OPEN)
    pending_client = _PendingBrokerClient(positions=[])
    await run_trade_manager_cycle(
        run_id="2026-12-22",
        policy=state.load_policy(),
        ohlcv_by_ticker={"EQNR": eqnr_df},
        workspace_dir=ws,
        ledger=state.ledger,
        mcp_client=pending_client,
        render_charts=False,
    )
    s1 = state.ledger.summarize("guarded_approval")
    assert s1.open_positions == 0
    assert s1.pending_approval_count == 1
    assert len(state.ledger.list_pending_approvals("guarded_approval")) == 1

    # 2. Once broker get_positions confirms the fill, reconciliation promotes PENDING_APPROVAL -> OPEN
    filled_client = _PendingBrokerClient(positions=[{"ticker": "EQNR", "quantity": 10}])
    holdings, equity = await _resolve_portfolio_context(
        state,
        execution_mode="guarded_approval",
        fallback_entry_date="2026-12-22",
        mcp_client=filled_client,
    )
    assert equity == 100000.0
    assert len(holdings) == 1 and holdings[0].ticker == "EQNR" and holdings[0].quantity == 10
    s2 = state.ledger.summarize("guarded_approval")
    assert s2.open_positions == 1
    assert s2.pending_approval_count == 0
    assert state.ledger.list_open_positions("guarded_approval")[0]["reason"] == "confirmed_in_broker_positions"

    # 3. Verify update_pending_status can also mark a rejected/expired row ABORTED
    state.ledger.record_event(
        entry_id="2026-12-23:KOG:BUY_OPEN",
        run_id="2026-12-23",
        execution_mode="guarded_approval",
        strategy_id="trend_momentum_v1",
        ticker="KOG",
        side="BUY",
        status="PENDING_APPROVAL",
        quantity=5,
        entry_price=400.0,
    )
    state.ledger.update_pending_status(
        entry_id="2026-12-23:KOG:BUY_OPEN",
        new_status="ABORTED",
        reason="expired_unapproved_in_nordnet",
    )
    s3 = state.ledger.summarize("guarded_approval")
    assert s3.pending_approval_count == 0
    assert s3.denied_or_aborted_count == 1
