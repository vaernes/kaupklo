"""Offline tests for multi-exchange registry, FX spread, official filings, and news APIs."""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient

from src.desktop.paths import resolve_desktop_paths
from src.desktop.secrets import InMemorySecretStore, build_gateway_env, build_guard_env
from src.gateway.app import create_app
from src.quant.exchanges import ExchangeRegistry
from src.quant.ingest import ingest_daily_snapshot
from src.quant.news_sources import (
    NewsSourceRegistry,
    fetch_alpha_vantage_news,
    fetch_finnhub_company_news,
    fetch_marketaux_news,
    fetch_sec_edgar_filings,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_WORKSPACE = REPO_ROOT / "workspace"


def _make_ohlcv(bars: int = 220) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-22", periods=bars)
    closes = np.linspace(100.0, 140.0, bars)
    return pd.DataFrame(
        {
            "Open": closes,
            "High": closes + 1.0,
            "Low": closes - 1.0,
            "Close": closes,
            "Volume": np.full(bars, 100_000.0),
        },
        index=pd.DatetimeIndex(dates, name="Date"),
    )


def test_exchange_registry_resolution_and_fx_spread() -> None:
    reg = ExchangeRegistry(REPO_ROOT / "config" / "exchanges.yaml")
    mics = {e.mic for e in reg.list_exchanges(enabled_only=True)}
    assert {"XOSL", "XSTO", "XCSE", "XHEL", "XNAS", "XNYS", "XETR", "XLON"}.issubset(mics)

    ex_no, c_no, y_no = reg.resolve_ticker("EQNR.OL")
    assert (ex_no.mic, c_no, y_no, ex_no.currency) == ("XOSL", "EQNR", "EQNR.OL", "NOK")
    assert reg.resolve_ticker("EQNR") == (ex_no, "EQNR", "EQNR.OL")

    ex_se, c_se, y_se = reg.resolve_ticker("VOLV-B.ST")
    assert (ex_se.mic, c_se, y_se, ex_se.currency) == ("XSTO", "VOLV-B.ST", "VOLV-B.ST", "SEK")

    ex_dk, c_dk, y_dk = reg.resolve_ticker("NOVO-B.CO")
    assert (ex_dk.mic, c_dk, y_dk, ex_dk.currency) == ("XCSE", "NOVO-B.CO", "NOVO-B.CO", "DKK")

    ex_fi, c_fi, y_fi = reg.resolve_ticker("NOKIA.HE")
    assert (ex_fi.mic, c_fi, y_fi, ex_fi.currency) == ("XHEL", "NOKIA.HE", "NOKIA.HE", "EUR")

    ex_us, c_us, y_us = reg.resolve_ticker("XNAS:AAPL")
    assert (ex_us.mic, c_us, y_us, ex_us.currency) == ("XNAS", "AAPL", "AAPL", "USD")

    ex_de, c_de, y_de = reg.resolve_ticker("SAP.DE")
    assert (ex_de.mic, c_de, y_de, ex_de.currency) == ("XETR", "SAP.DE", "SAP.DE", "EUR")

    ex_uk, c_uk, y_uk = reg.resolve_ticker("AZN.L")
    assert (ex_uk.mic, c_uk, y_uk, ex_uk.currency) == ("XLON", "AZN.L", "AZN.L", "GBP")

    # NOK has 0 FX spread; non-NOK adds auto_fx (25 bps/side) on top of 5 bps base
    assert reg.effective_slippage_bps_per_side("EQNR", 5.0) == 5.0
    assert reg.effective_slippage_bps_per_side("XNAS:AAPL", 5.0) == 30.0
    assert reg.effective_slippage_bps_per_side("VOLV-B.ST", 5.0) == 30.0


def test_sec_edgar_finnhub_alpha_vantage_and_marketaux_connectors() -> None:
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "www.sec.gov":
            return httpx.Response(
                200,
                json={"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}},
            )
        if req.url.host == "data.sec.gov":
            return httpx.Response(
                200,
                json={
                    "name": "Apple Inc.",
                    "filings": {
                        "recent": {
                            "form": ["8-K", "4"],
                            "filingDate": ["2026-12-20", "2026-12-21"],
                            "accessionNumber": ["0000320193-26-000100", "0000320193-26-000101"],
                            "primaryDocument": ["aapl-8k.htm", "form4.xml"],
                            "primaryDocDescription": ["Current report", "Ownership"],
                        }
                    },
                },
            )
        if req.url.host == "finnhub.io":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 42,
                        "headline": "Finnhub AAPL headline",
                        "datetime": 1766385600,
                        "url": "https://example.com/fh",
                        "summary": "Summary text",
                    }
                ],
            )
        if req.url.host == "www.alphavantage.co":
            return httpx.Response(
                200,
                json={
                    "feed": [
                        {
                            "title": "AV AAPL news",
                            "time_published": "20261222T083000",
                            "url": "https://example.com/av",
                            "summary": "AV summary",
                        }
                    ]
                },
            )
        if req.url.host == "api.marketaux.com":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "uuid": "mx-99",
                            "title": "Marketaux SAP headline",
                            "published_at": "2026-12-22T09:00:00Z",
                            "url": "https://example.com/mx",
                            "description": "MX summary",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as hc:
        sec = fetch_sec_edgar_filings(
            "AAPL",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 22),
            client=hc,
        )
        assert len(sec) == 1
        assert sec[0].source == "sec_edgar"
        assert "SEC 8-K" in sec[0].title

        fh = fetch_finnhub_company_news(
            "AAPL",
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 22),
            api_key="fh-key",
            client=hc,
        )
        assert len(fh) == 1 and fh[0].source == "finnhub"

        av = fetch_alpha_vantage_news(
            "AAPL",
            from_date=date(2026, 12, 1),
            api_key="av-key",
            client=hc,
        )
        assert len(av) == 1 and av[0].source == "alpha_vantage"
        assert av[0].published_at == "2026-12-22T08:30:00Z"

        mx = fetch_marketaux_news(
            "SAP.DE",
            from_date=date(2026, 12, 1),
            api_key="mx-key",
            client=hc,
        )
        assert len(mx) == 1 and mx[0].source == "marketaux"


def test_news_source_secret_isolation_and_multi_exchange_ingest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = resolve_desktop_paths(tmp_path / "home")
    store = InMemorySecretStore(
        {
            "FINNHUB_API_KEY": "secret-finnhub-key",
            "MARKETAUX_API_KEY": "secret-marketaux-key",
            "NORDNET_MCP_TOKEN": "secret-broker-token",
        }
    )
    guard_env = build_guard_env(
        paths,
        store,
        upstream_url="http://127.0.0.1:8002/mcp",
        proxy_port=8001,
        base_env={"FINNHUB_API_KEY": "parent-leak"},
    )
    assert "FINNHUB_API_KEY" not in guard_env
    assert "MARKETAUX_API_KEY" not in guard_env

    gw_env = build_gateway_env(paths, store, proxy_port=8001, gateway_port=8000, base_env={})
    assert gw_env["FINNHUB_API_KEY"] == "secret-finnhub-key"
    assert gw_env["MARKETAUX_API_KEY"] == "secret-marketaux-key"
    assert "NORDNET_MCP_TOKEN" not in gw_env

    # Multi-exchange ingest with mixed Oslo + US tickers
    ex_reg = ExchangeRegistry(REPO_ROOT / "config" / "exchanges.yaml")
    ns_cfg = tmp_path / "news_sources.yaml"
    ns_cfg.write_text(
        yaml.safe_dump(
            {
                "sources": {
                    "oslobors_newsweb": {
                        "type": "newsweb_json",
                        "base_url": "https://api3.oslo.oslobors.no",
                        "exchanges": ["XOSL"],
                        "requires_api_key": False,
                        "enabled": True,
                    },
                    "sec_edgar": {
                        "type": "sec_edgar",
                        "base_url": "https://data.sec.gov",
                        "tickers_url": "https://www.sec.gov/files/company_tickers.json",
                        "exchanges": ["XNAS", "XNYS"],
                        "requires_api_key": False,
                        "enabled": True,
                    },
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    ns_reg = NewsSourceRegistry(ns_cfg)

    def _mixed_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api3.oslo.oslobors.no":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "messages": [
                            {
                                "messageId": 1001,
                                "issuerSign": "EQNR",
                                "title": "Oslo filing",
                                "publishedTime": "2026-12-22T07:00:00Z",
                                "category": [],
                                "test": False,
                            }
                        ]
                    }
                },
            )
        if req.url.host == "www.sec.gov":
            return httpx.Response(200, json={"0": {"cik_str": 320193, "ticker": "AAPL"}})
        if req.url.host == "data.sec.gov":
            return httpx.Response(
                200,
                json={
                    "name": "Apple Inc.",
                    "filings": {
                        "recent": {
                            "form": ["8-K"],
                            "filingDate": ["2026-12-21"],
                            "accessionNumber": ["0000320193-26-000200"],
                            "primaryDocument": ["8k.htm"],
                            "primaryDocDescription": ["Report"],
                        }
                    },
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_mixed_handler)) as hc:
        manifest = ingest_daily_snapshot(
            ["EQNR.OL", "XNAS:AAPL"],
            workspace_dir=tmp_path / "ws",
            run_date="2026-12-22",
            ohlcv_fetcher=lambda _t, _d: _make_ohlcv(),
            http_client=hc,
            news_source_registry=ns_reg,
            exchange_registry=ex_reg,
            rate_limit_sec=0.0,
        )
    assert set(manifest.tickers_ingested.keys()) == {"EQNR", "AAPL"}
    assert manifest.news_count == 2

    # Gateway REST endpoints (/api/exchanges, /api/news-sources, /api/news-sources/configure)
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    ws = tmp_path / "gw_ws"
    shutil.copytree(REPO_WORKSPACE, ws)
    ns_api_path = tmp_path / "api_news_sources.yaml"
    shutil.copyfile(REPO_ROOT / "config" / "news_sources.yaml", ns_api_path)
    api_store = InMemorySecretStore()
    app = create_app(
        enable_scheduler=False,
        mount_ui=False,
        providers_path=REPO_ROOT / "config" / "providers.yaml",
        policy_path=REPO_ROOT / "config" / "policy.yaml",
        exchanges_path=REPO_ROOT / "config" / "exchanges.yaml",
        news_sources_path=ns_api_path,
        workspace_dir=ws,
        ledger_db_path=tmp_path / "ledger.sqlite",
        kill_switch_path=tmp_path / "KILL_SWITCH",
        audit_path=tmp_path / "audit.jsonl",
        secret_store=api_store,
    )
    with TestClient(app) as client:
        ex_payload = client.get("/api/exchanges").json()
        assert len(ex_payload["exchanges"]) == 8

        cfg_resp = client.post(
            "/api/news-sources/configure",
            json={"source_id": "finnhub", "enabled": True, "api_key": "API_SECRET_FH_777"},
        )
        assert cfg_resp.status_code == 200
        assert "API_SECRET_FH_777" not in cfg_resp.text
        assert cfg_resp.json()["enabled"] is True
        assert cfg_resp.json()["api_key_configured"] is True

        assert api_store.get_secret("FINNHUB_API_KEY") == "API_SECRET_FH_777"
        assert "API_SECRET_FH_777" not in ns_api_path.read_text(encoding="utf-8")
