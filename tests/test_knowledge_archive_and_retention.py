"""Offline tests for SQLite FTS5 Market Knowledge Archive, retention pruning, and LLM retrieval."""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import yaml
from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from src.gateway.app import _build_default_state, create_app
from src.gateway.pipeline import run_eod_scan_job
from src.quant.exchanges import ExchangeRegistry
from src.quant.ingest import NewsAnnouncement
from src.quant.knowledge import (
    MarketKnowledgeStore,
    RetentionPolicy,
    load_retention_policy,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_WORKSPACE = REPO_ROOT / "workspace"


def _make_ohlcv(bars: int = 260, end_date: str = "2026-12-22") -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=bars)
    closes = np.linspace(200.0, 280.0, bars)
    return pd.DataFrame(
        {
            "Open": closes - 0.5,
            "High": closes + 2.0,
            "Low": closes - 2.0,
            "Close": closes,
            "Volume": np.full(bars, 150_000.0),
        },
        index=pd.DatetimeIndex(dates, name="Date"),
    )


def test_knowledge_store_fts5_search_dedup_snapshots_and_llm_context(tmp_path: Path) -> None:
    store = MarketKnowledgeStore(tmp_path / "market_knowledge.sqlite")
    ex_reg = ExchangeRegistry(REPO_ROOT / "config" / "exchanges.yaml")

    # 1. Upsert announcements (including dedup + body upgrade on second upsert)
    ann_headline_only = NewsAnnouncement(
        message_id="msg-1",
        ticker="EQNR",
        title="Equinor share buyback tranche",
        published_at="2026-12-20T07:00:00Z",
        url="https://newsweb.oslobors.no/message/1",
        source="newsweb_json",
    )
    ann_hydrated = ann_headline_only.model_copy(
        update={"body": "Fourth tranche of USD 1.2 billion buyback completed with zero dilution."}
    )
    ann_us = NewsAnnouncement(
        message_id="sec:8k-1",
        ticker="XNAS:AAPL",
        title="SEC 8-K: Quarterly earnings release",
        published_at="2026-12-19T14:00:00Z",
        url="https://www.sec.gov/Archives/edgar/data/320193/8k.htm",
        body="Services revenue increased 14 percent year over year.",
        source="sec_edgar",
    )
    store.upsert_announcements([ann_headline_only, ann_us], exchanges=ex_reg)
    store.upsert_announcements([ann_hydrated], exchanges=ex_reg)

    # 2. Index manual user research drop folder
    ws = tmp_path / "workspace"
    research_file = ws / "reference" / "research" / "EQNR" / "dn_excerpt.md"
    research_file.parent.mkdir(parents=True, exist_ok=True)
    research_file.write_text(
        "# DN Capex Analysis\nManagement guided disciplined offshore wind capex for 2027.\n",
        encoding="utf-8",
    )
    assert store.index_manual_research(ws, exchanges=ex_reg) == 1

    # 3. Upsert daily OHLCV market snapshots
    assert (
        store.upsert_market_snapshots(
            "2026-12-22",
            {"EQNR": _make_ohlcv(), "XNAS:AAPL": _make_ohlcv()},
            exchanges=ex_reg,
        )
        == 2
    )

    # FTS5 keyword search (handles punctuation/symbols safely)
    hits_buyback = store.search("buyback billion?", ticker="EQNR")
    assert len(hits_buyback) == 1
    assert "zero dilution" in hits_buyback[0]["body"]

    hits_manual = store.search("offshore wind capex", ticker="EQNR")
    assert len(hits_manual) == 1
    assert hits_manual[0]["doc_type"] == "manual_research"

    # LLM context block includes latest snapshot + archived docs wrapped in untrusted tags
    ctx_block = store.build_llm_context_block(query="buyback capex", ticker="EQNR")
    assert "<UNTRUSTED_MARKET_KNOWLEDGE>" in ctx_block
    assert "</UNTRUSTED_MARKET_KNOWLEDGE>" in ctx_block
    assert "Latest Market Snapshot (EQNR · XOSL" in ctx_block
    assert "DN Capex Analysis" in ctx_block
    assert "zero dilution" in ctx_block


def test_retention_pruning_rules_preserve_manual_research_and_newest_run(tmp_path: Path) -> None:
    policy = load_retention_policy(REPO_ROOT / "config" / "news_sources.yaml")
    assert policy.news_articles_days == 90
    assert policy.official_filings_days == 365
    assert policy.ohlcv_run_snapshots_days == 30

    store = MarketKnowledgeStore(tmp_path / "market_knowledge.sqlite")
    ws = tmp_path / "workspace"
    manual_file = ws / "reference" / "research" / "EQNR" / "thesis_note.md"
    manual_file.parent.mkdir(parents=True, exist_ok=True)
    manual_file.write_text("# Permanent Note\nNever prune this.\n", encoding="utf-8")
    store.index_manual_research(ws)

    # Seed old & fresh news, old & fresh filings, and old & fresh market snapshots
    store.upsert_announcements(
        [
            NewsAnnouncement(
                message_id="old-news",
                ticker="EQNR",
                title="Stale finnhub news",
                published_at="2026-08-01T10:00:00Z",
                url="https://example.com/1",
                source="finnhub",
            ),
            NewsAnnouncement(
                message_id="fresh-news",
                ticker="EQNR",
                title="Fresh finnhub news",
                published_at="2026-12-10T10:00:00Z",
                url="https://example.com/2",
                source="finnhub",
            ),
            NewsAnnouncement(
                message_id="old-filing",
                ticker="EQNR",
                title="Old 2025 NewsWeb filing",
                published_at="2025-10-01T07:00:00Z",
                url="https://newsweb.oslobors.no/message/10",
                source="newsweb_json",
            ),
            NewsAnnouncement(
                message_id="mid-filing",
                ticker="EQNR",
                title="6-month-old NewsWeb filing",
                published_at="2026-06-15T07:00:00Z",
                url="https://newsweb.oslobors.no/message/11",
                source="newsweb_json",
            ),
        ]
    )
    store.upsert_market_snapshots("2025-05-01", {"EQNR": _make_ohlcv(end_date="2025-05-01")})
    store.upsert_market_snapshots("2026-12-22", {"EQNR": _make_ohlcv(end_date="2026-12-22")})

    # Seed 3 dated run folders: very old (>180d), mid (>30d), and newest
    for run_id in ("2026-01-10", "2026-11-01", "2026-12-22"):
        pq = ws / "runs" / run_id / "ohlcv" / "EQNR.parquet"
        pq.parent.mkdir(parents=True, exist_ok=True)
        pq.write_bytes(b"parquet")
        (ws / "runs" / run_id / "01_ingest_manifest.json").write_text("{}", encoding="utf-8")

    pruned = store.prune(
        RetentionPolicy(
            news_articles_days=90,
            official_filings_days=365,
            market_snapshots_days=365,
            ohlcv_run_snapshots_days=30,
            run_artifacts_days=180,
            max_docs_per_ticker=500,
        ),
        workspace_dir=ws,
        reference_date=date(2026, 12, 22),
    )

    assert pruned["deleted_news_articles"] == 1
    assert pruned["deleted_official_filings"] == 1
    assert pruned["deleted_market_snapshots"] == 1
    assert pruned["pruned_run_dirs"] == 1
    assert pruned["pruned_ohlcv_files"] == 1

    # Verify survivors: fresh news, 6m filing, manual research, latest snapshot, newest run parquet
    remaining_ids = {d["doc_id"] for d in store.search(ticker="EQNR", limit=20)}
    assert remaining_ids == {"fresh-news", "mid-filing", "thesis_note.md"}
    assert not (ws / "runs" / "2026-01-10").exists()
    assert (ws / "runs" / "2026-11-01" / "01_ingest_manifest.json").exists()
    assert not (ws / "runs" / "2026-11-01" / "ohlcv" / "EQNR.parquet").exists()
    assert (ws / "runs" / "2026-12-22" / "ohlcv" / "EQNR.parquet").exists()


async def test_eod_pipeline_archives_feeds_scout_and_exposes_knowledge_api(tmp_path: Path) -> None:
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
        exchanges_path=REPO_ROOT / "config" / "exchanges.yaml",
        news_sources_path=REPO_ROOT / "config" / "news_sources.yaml",
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        knowledge_db_path=tmp_path / "market_knowledge.sqlite",
        kill_switch_path=tmp_path / "KILL_SWITCH",
        audit_path=tmp_path / "audit.jsonl",
        proxy_mcp_url="http://127.0.0.1:59999/mcp",
    )

    seen_prompts: list[str] = []

    def _capture_scout(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen_prompts.append(str(messages))
        tool_name = info.output_tools[0].name if info.output_tools else "final_result"
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name=tool_name,
                    args={
                        "run_id": "2026-12-22",
                        "ticker": "EQNR",
                        "decision": "CONFIRM",
                        "red_flags": [],
                        "catalyst_summary": "Clean archived context.",
                        "confidence": 0.90,
                        "cited_timestamps": [],
                    },
                )
            ]
        )

    def _news_handler(req: httpx.Request) -> httpx.Response:
        if "/v1/newsreader/list" in req.url.path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "messages": [
                            {
                                "messageId": 8801,
                                "issuerSign": "EQNR",
                                "title": "Equinor dividend guidance confirmed",
                                "publishedTime": "2026-12-22T07:00:00Z",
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
                json={"data": {"message": {"body": "Quarterly dividend guidance remains unchanged."}}},
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_news_handler)) as hc:
        res = await run_eod_scan_job(
            state,
            run_id="2026-12-22",
            ohlcv_fetcher=lambda _t, _d: _make_ohlcv(),
            http_client=hc,
            scout_model=FunctionModel(_capture_scout),
            rate_limit_sec=0.0,
            render_charts=False,
        )

    assert res["confirmed_leads"] == 1
    assert "pruned" in res
    assert any("<UNTRUSTED_MARKET_KNOWLEDGE>" in p for p in seen_prompts)
    assert any("dividend guidance" in p for p in seen_prompts)

    app = create_app(state=state, enable_scheduler=False, mount_ui=False)
    with TestClient(app) as client:
        st = client.get("/api/knowledge/stats").json()
        assert st["total_docs"] == 1
        assert st["total_market_snapshots"] == 1
        assert st["retention_policy"]["news_articles_days"] == 90

        srch = client.get("/api/knowledge/search?q=dividend&ticker=EQNR").json()
        assert len(srch["docs"]) == 1
        assert srch["snapshot"]["ticker"] == "EQNR"

        pr = client.post("/api/knowledge/prune").json()
        assert "pruned" in pr
