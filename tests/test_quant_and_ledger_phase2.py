"""Offline Phase 2 tests: quant indicators, mocked ingestion, charts, pipeline, and ledger exports."""

from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest

from src.quant.ingest import (
    DEFAULT_NEWSWEB_API_URL,
    compute_provenance_hash,
    fetch_newsweb_announcements,
    fetch_newsweb_message_body,
    ingest_daily_snapshot,
    normalize_ohlcv_df,
    sha256_file,
)
from src.quant.ledger import (
    HonestOutcomeLedger,
    compute_nordnet_fee_nok,
    compute_round_trip_cost_nok,
)
from src.quant.render_approval_chart import (
    compute_indicators,
    load_ohlcv,
    render_approval_chart,
)
from src.quant.trend_engine import (
    HoldingPosition,
    add_core_indicators,
    check_mandatory_exit,
    compute_order_quantity,
    load_snapshot_ohlcv,
    run_quant_pipeline,
    score_buy_candidate,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _make_ohlcv(
    bars: int = 420,
    start_price: float = 100.0,
    daily_step: float = 0.25,
    spread: float = 2.0,
    volume: float = 100_000.0,
    end_date: str = "2026-12-22",
) -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=bars)
    closes = np.array([max(1.0, start_price + i * daily_step) for i in range(bars)], dtype=float)
    opens = closes - 0.1
    highs = closes + spread / 2.0
    lows = np.maximum(0.5, closes - spread / 2.0)
    vols = np.full(bars, volume, dtype=float)
    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
        index=pd.DatetimeIndex(dates, name="Date"),
    )


def _sample_newsweb_json(ticker: str = "EQNR") -> dict:
    return {
        "header": {"status": "OK"},
        "data": {
            "overflow": False,
            "messages": [
                {
                    "id": 689570,
                    "messageId": 689570,
                    "newsId": 642228,
                    "title": f"{ticker}: Share buyback update",
                    "category": [
                        {
                            "id": 1007,
                            "category_no": "UTSTEDERS MELDEPLIKT",
                            "category_en": "OWN SHARES",
                        }
                    ],
                    "markets": ["XOSL"],
                    "issuerSign": ticker,
                    "issuerName": f"{ticker} ASA",
                    "publishedTime": "2026-12-22T07:00:09.170Z",
                    "test": False,
                    "numbAttachments": 1,
                    "oamMandatory": 1,
                    "infoRequired": 1,
                },
                {
                    "id": 999999,
                    "messageId": 999999,
                    "newsId": 999999,
                    "title": "TEST MESSAGE SHOULD BE SKIPPED",
                    "category": [],
                    "markets": ["XOSL"],
                    "issuerSign": ticker,
                    "issuerName": f"{ticker} ASA",
                    "publishedTime": "2026-12-22T08:00:00.000Z",
                    "test": True,
                    "numbAttachments": 0,
                    "oamMandatory": 0,
                    "infoRequired": 0,
                },
            ],
        },
    }


def _sample_rss_xml(ticker: str = "EQNR") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Oslo Bors RSS Fallback</title>
    <link>https://newsweb.oslobors.no</link>
    <description>Announcements</description>
    <item>
      <guid>rss-101</guid>
      <title>{ticker} Q4 operational statement</title>
      <link>https://newsweb.oslobors.no/message/101</link>
      <pubDate>Tue, 22 Dec 2026 07:30:00 GMT</pubDate>
      <description>Fallback summary body for {ticker}.</description>
    </item>
  </channel>
</rss>
"""


def test_core_indicators_and_score_buy_candidate_math() -> None:
    df = _make_ohlcv(bars=420, start_price=100.0, daily_step=0.25, spread=2.0, volume=100_000.0)
    ind = add_core_indicators(df)

    # Full 180-day chart window has valid SMA200 when >=380 bars are supplied.
    assert ind["SMA200"].tail(180).notna().all()
    assert ind["SMA50"].tail(180).notna().all()
    assert ind["ATR14"].tail(180).notna().all()

    # Exact linear close & constant TR = 2.0 => ATR14 converges exactly to 2.0.
    assert ind["ATR14"].iloc[-1] == pytest.approx(2.0, abs=1e-6)
    expected_sma50 = df["Close"].tail(50).mean()
    expected_sma200 = df["Close"].tail(200).mean()
    assert ind["SMA50"].iloc[-1] == pytest.approx(expected_sma50, abs=1e-6)
    assert ind["SMA200"].iloc[-1] == pytest.approx(expected_sma200, abs=1e-6)
    expected_turnover = (df["Close"] * df["Volume"]).tail(20).mean()
    assert ind["AvgTurnover20"].iloc[-1] == pytest.approx(expected_turnover, abs=1e-6)

    sig = score_buy_candidate("KOG", df, min_daily_turnover_nok=10_000_000.0)
    assert sig.eligible is True
    assert sig.rejection_reason is None
    close = float(df["Close"].iloc[-1])
    mom_6m = (close / float(df["Close"].iloc[-1 - 126])) - 1.0
    ma_spread = (expected_sma50 / expected_sma200) - 1.0
    atr_pct = 2.0 / close
    expected_composite = round((mom_6m * 2.0) + (ma_spread * 3.0) - (atr_pct * 4.0), 4)
    assert sig.composite_score == expected_composite

    # Rejection cases
    below_sma = _make_ohlcv(bars=260, start_price=300.0, daily_step=-0.5, volume=100_000.0)
    assert score_buy_candidate("BEAR", below_sma).rejection_reason == "below_sma200"

    low_liq = _make_ohlcv(bars=260, start_price=100.0, daily_step=0.2, volume=10_000.0)
    assert score_buy_candidate("THIN", low_liq).rejection_reason == "below_liquidity_floor"

    blackout = score_buy_candidate("EQNR", df, earnings_blackout=True)
    assert blackout.eligible is False
    assert blackout.rejection_reason == "earnings_blackout"

    with pytest.raises(ValueError, match="at least 200 bars"):
        score_buy_candidate("SHORT", _make_ohlcv(bars=150))


def test_compute_order_quantity_and_ratcheting_trailing_stop() -> None:
    # stop_distance = 2.5 * 4.0 = 10.0 => vol_shares = 300 // 10 = 30
    # max_notional = min(100_000 * 0.10, 5_000) = 5_000 => cap_shares = 5000 // 250 = 20
    assert (
        compute_order_quantity(
            price=250.0,
            atr14=4.0,
            account_equity_nok=100_000.0,
            target_risk_nok=300.0,
            max_position_pct=0.10,
            max_order_nok=5000.0,
            atr_mult=2.5,
        )
        == 20
    )
    # Volatility-constrained case
    assert (
        compute_order_quantity(
            price=100.0,
            atr14=20.0,
            account_equity_nok=100_000.0,
            target_risk_nok=300.0,
            max_position_pct=0.10,
            max_order_nok=5000.0,
            atr_mult=2.5,
        )
        == 6
    )
    assert compute_order_quantity(price=0.0, atr14=2.0, account_equity_nok=100_000.0) == 0
    assert compute_order_quantity(price=100.0, atr14=0.0, account_equity_nok=100_000.0) == 0

    # Hold case on smooth uptrend
    up = _make_ohlcv(bars=260, start_price=100.0, daily_step=0.4, spread=2.0)
    entry_date = up.index[-20].strftime("%Y-%m-%d")
    should_exit, reason, stop_up = check_mandatory_exit(up, entry_date, atr_mult=2.5)
    assert should_exit is False
    assert reason is None
    assert stop_up > 0

    # Ratchet check: rally -> high ATR pullback must NOT lower the ratcheted stop.
    ratchet = up.copy()
    peak_idx = ratchet.index[-5]
    entry_dt = ratchet.index[-15].strftime("%Y-%m-%d")
    ratchet.loc[peak_idx, ["Open", "High", "Low", "Close"]] = [260.0, 261.0, 259.0, 260.0]
    for i, dt in enumerate(ratchet.index[-4:]):
        px = 258.0 - i * 1.0
        ratchet.loc[dt, ["Open", "High", "Low", "Close"]] = [px, px + 15.0, px - 15.0, px]
    ind = add_core_indicators(ratchet)
    since = ind.loc[ind.index >= pd.Timestamp(entry_dt)]
    raw_at_peak = float(since.loc[peak_idx, "Close"] - 2.5 * since.loc[peak_idx, "ATR14"])
    _, _, active_stop = check_mandatory_exit(ratchet, entry_dt, atr_mult=2.5)
    assert active_stop >= raw_at_peak - 1e-6

    # Trailing stop breach on sharp drop (still above SMA50 if rally was huge, or flagged breach)
    breach = up.copy()
    breach.loc[breach.index[-1], ["Open", "High", "Low", "Close"]] = [
        breach["Close"].iloc[-2] - 12.0,
        breach["Close"].iloc[-2] - 11.0,
        breach["Close"].iloc[-2] - 13.0,
        breach["Close"].iloc[-2] - 12.0,
    ]
    did_exit, exit_reason, _ = check_mandatory_exit(breach, entry_date, atr_mult=2.5)
    assert did_exit is True
    assert exit_reason is not None
    assert exit_reason.startswith("trailing_stop_breach")

    # Below SMA50 breach with very wide ATR multiplier so SMA50 triggers first
    sma_breach = _make_ohlcv(bars=260, start_price=100.0, daily_step=0.2, spread=2.0)
    sma_entry = sma_breach.index[-10].strftime("%Y-%m-%d")
    sma_breach.loc[sma_breach.index[-1], ["Open", "High", "Low", "Close"]] = [130.0, 131.0, 129.0, 130.0]
    did_exit_sma, reason_sma, _ = check_mandatory_exit(sma_breach, sma_entry, atr_mult=20.0)
    assert did_exit_sma is True
    assert reason_sma is not None
    assert reason_sma.startswith("below_sma50")


def test_normalize_multiindex_ohlcv_and_tz_strip() -> None:
    base = _make_ohlcv(bars=10)
    base.index = base.index.tz_localize("UTC")
    cols = pd.MultiIndex.from_tuples([(c, "EQNR.OL") for c in base.columns])
    multi = pd.DataFrame(base.to_numpy(), index=base.index, columns=cols)

    norm = normalize_ohlcv_df(multi, "eqnr")
    assert list(norm.columns) == ["Open", "High", "Low", "Close", "Volume"]
    assert norm.index.tz is None
    assert norm.index.name == "Date"
    assert len(norm) == 10


def test_ingest_snapshot_atomic_provenance_and_immutability(tmp_path: Path) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if "/v1/newsreader/list" in request.url.path:
            issuer = request.url.params["issuer"]
            return httpx.Response(200, json=_sample_newsweb_json(issuer))
        if "/v1/newsreader/message" in request.url.path:
            return httpx.Response(200, json={"data": {"message": {"body": "Full disclosure text"}}})
        return httpx.Response(404)

    frames = {
        "EQNR": _make_ohlcv(bars=400, start_price=250.0, daily_step=0.2),
        "KOG": _make_ohlcv(bars=400, start_price=800.0, daily_step=0.8),
    }

    def fake_fetcher(ticker: str, end_date: date) -> pd.DataFrame:
        return frames[ticker]

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        manifest = ingest_daily_snapshot(
            ["EQNR.OL", "KOG"],
            workspace_dir=tmp_path,
            run_date="2026-12-22",
            ohlcv_fetcher=fake_fetcher,
            http_client=client,
            newsweb_api_base=DEFAULT_NEWSWEB_API_URL,
            rate_limit_sec=0.0,
        )
        body = fetch_newsweb_message_body(689570, client=client, api_base=DEFAULT_NEWSWEB_API_URL)

    assert body == "Full disclosure text"
    assert set(manifest.tickers_ingested.keys()) == {"EQNR", "KOG"}
    assert manifest.tickers_failed == {}
    # test=True messages filtered out => 1 real announcement per ticker
    assert manifest.news_count == 2

    run_dir = tmp_path / "runs" / "2026-12-22"
    # Verify no leftover .tmp files anywhere under run_dir
    assert list(run_dir.rglob("*.tmp")) == []

    # Verify byte-level SHA-256 digests match manifest
    for meta in manifest.tickers_ingested.values():
        assert sha256_file(run_dir / meta.relpath) == meta.sha256
    assert sha256_file(run_dir / manifest.news_relpath) == manifest.news_sha256

    expected_snapshot_sha = compute_provenance_hash(
        {
            "run_id": "2026-12-22",
            "ohlcv": {t: m.sha256 for t, m in sorted(manifest.tickers_ingested.items())},
            "news_sha256": manifest.news_sha256,
        }
    )
    assert manifest.snapshot_sha256 == expected_snapshot_sha

    news_json = json.loads((run_dir / "01_newsweb.json").read_text(encoding="utf-8"))
    assert all(a["url"].startswith("https://newsweb.oslobors.no/message/") for a in news_json["announcements"])
    assert all("TEST MESSAGE" not in a["title"] for a in news_json["announcements"])

    # Immutable guard rejects overwrite=False
    with pytest.raises(FileExistsError, match="Immutable snapshot already exists"):
        ingest_daily_snapshot(
            ["EQNR"],
            workspace_dir=tmp_path,
            run_date="2026-12-22",
            ohlcv_fetcher=fake_fetcher,
            newsweb_api_base=DEFAULT_NEWSWEB_API_URL,
            rate_limit_sec=0.0,
        )


def test_newsweb_rss_fallback_on_503() -> None:
    calls = {"list": 0, "rss": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if "/v1/newsreader/list" in request.url.path:
            calls["list"] += 1
            return httpx.Response(503, text="Service Unavailable")
        if request.url.host == "feeds.example.local":
            calls["rss"] += 1
            return httpx.Response(200, text=_sample_rss_xml("MOWI"), headers={"content-type": "application/xml"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        items = fetch_newsweb_announcements(
            ["MOWI"],
            from_date=date(2026, 12, 8),
            to_date=date(2026, 12, 22),
            client=client,
            api_base=DEFAULT_NEWSWEB_API_URL,
            max_retries=1,
            rate_limit_sec=0.0,
            sleep_fn=lambda _: None,
            rss_fallback_urls={"MOWI": "https://feeds.example.local/mowi.rss"},
        )

    assert calls["list"] == 2
    assert calls["rss"] == 1
    assert len(items) == 1
    assert items[0].source == "rss_fallback"
    assert items[0].ticker == "MOWI"
    assert items[0].message_id == "rss-101"
    assert items[0].body == "Fallback summary body for MOWI."


def test_render_approval_chart_buy_and_sell(tmp_path: Path) -> None:
    df = _make_ohlcv(bars=420, start_price=150.0, daily_step=0.25, spread=3.0)
    buy_parquet = tmp_path / "eqnr.parquet"
    sell_parquet = tmp_path / "kog.parquet"
    df.to_parquet(buy_parquet)
    df.to_parquet(sell_parquet)

    loaded = load_ohlcv(buy_parquet)
    ind = compute_indicators(loaded)
    assert ind["SMA200"].tail(180).notna().all()

    buy_png = render_approval_chart(
        ohlcv_path=buy_parquet,
        ticker="EQNR",
        side="BUY",
        limit_price=float(df["Close"].iloc[-1]),
        workspace_dir=tmp_path,
        run_date="2026-12-22",
    )
    sell_png = render_approval_chart(
        ohlcv_path=sell_parquet,
        ticker="KOG",
        side="SELL",
        limit_price=float(df["Close"].iloc[-1]) * 0.99,
        workspace_dir=tmp_path,
        run_date="2026-12-22",
        entry_date=df.index[-30].strftime("%Y-%m-%d"),
    )

    for png in (buy_png, sell_png):
        assert png.exists()
        raw = png.read_bytes()
        assert raw.startswith(PNG_MAGIC)
        assert len(raw) > 10_000
    assert list((tmp_path / "runs" / "2026-12-22" / "charts").glob("*.tmp.png")) == []


def test_pipeline_wiring_exports_and_hand_calculated_ledger(tmp_path: Path) -> None:
    # Build synthetic snapshot via ingest_daily_snapshot
    frames = {
        "KOG": _make_ohlcv(bars=420, start_price=200.0, daily_step=0.4, spread=2.0, volume=100_000.0),
        "EQNR": _make_ohlcv(bars=420, start_price=200.0, daily_step=0.25, spread=2.0, volume=100_000.0),
        "DNB": _make_ohlcv(bars=260, start_price=300.0, daily_step=-0.5, spread=2.0, volume=100_000.0),
        "LOWLIQ": _make_ohlcv(bars=260, start_price=100.0, daily_step=0.2, spread=2.0, volume=10_000.0),
        "BLACKOUT": _make_ohlcv(bars=260, start_price=150.0, daily_step=0.3, spread=2.0, volume=100_000.0),
        "SHORT": _make_ohlcv(bars=120, start_price=100.0, daily_step=0.2, spread=2.0, volume=100_000.0),
        "EXITME": _make_ohlcv(bars=260, start_price=120.0, daily_step=0.3, spread=2.0, volume=100_000.0),
    }
    # Force EXITME trailing-stop breach on final bar
    frames["EXITME"].loc[frames["EXITME"].index[-1], ["Open", "High", "Low", "Close"]] = [
        frames["EXITME"]["Close"].iloc[-2] - 12.0,
        frames["EXITME"]["Close"].iloc[-2] - 11.0,
        frames["EXITME"]["Close"].iloc[-2] - 13.0,
        frames["EXITME"]["Close"].iloc[-2] - 12.0,
    ]

    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": {"messages": []}}))
    ) as client:
        ingest_daily_snapshot(
            list(frames.keys()),
            workspace_dir=tmp_path,
            run_date="2026-12-22",
            ohlcv_fetcher=lambda t, d: frames[t],
            http_client=client,
            newsweb_api_base=DEFAULT_NEWSWEB_API_URL,
            rate_limit_sec=0.0,
        )

    loaded_frames, ticker_hashes, snapshot_sha = load_snapshot_ohlcv(tmp_path, "2026-12-22")
    assert set(loaded_frames.keys()) == set(frames.keys())
    assert snapshot_sha is not None and len(snapshot_sha) == 64

    ledger = HonestOutcomeLedger(
        tmp_path / "ledger.sqlite",
        fee_class="mini",
        slippage_bps_per_side=5.0,
    )
    holding = HoldingPosition(
        ticker="EXITME",
        quantity=10,
        entry_price=180.0,
        entry_date=frames["EXITME"].index[-20].strftime("%Y-%m-%d"),
    )

    guarded_result = run_quant_pipeline(
        run_id="2026-12-22",
        ohlcv_by_ticker=loaded_frames,
        ledger=ledger,
        execution_mode="guarded_approval",
        holdings=[holding],
        earnings_blackout=lambda ticker, _run_id: ticker == "BLACKOUT",
        account_equity_nok=100_000.0,
        target_risk_nok=300.0,
        max_position_pct=0.10,
        max_order_nok=5000.0,
        top_n=2,
        ticker_hashes=ticker_hashes,
        snapshot_sha256=snapshot_sha,
        workspace_dir=tmp_path,
    )
    assert guarded_result.output_path is not None and guarded_result.output_path.exists()
    assert [m.ticker for m in guarded_result.mandatory_exits] == ["EXITME"]
    assert [b.ticker for b in guarded_result.ranked_buys] == ["KOG", "EQNR"]
    excluded_reasons = {e.ticker: e.reason for e in guarded_result.excluded}
    assert excluded_reasons == {
        "BLACKOUT": "earnings_blackout",
        "DNB": "below_sma200",
        "EXITME": "mandatory_exit_triggered",
        "LOWLIQ": "below_liquidity_floor",
        "SHORT": "insufficient_bars",
    }
    assert list((tmp_path / "runs" / "2026-12-22").glob("*.tmp")) == []

    # Run shadow mode on same universe -> logs SHADOW_BUY + SHADOW_SELL + EXCLUDED rows
    run_quant_pipeline(
        run_id="2026-12-22-shadow",
        ohlcv_by_ticker=loaded_frames,
        ledger=ledger,
        execution_mode="shadow",
        holdings=[holding],
        earnings_blackout={"BLACKOUT"},
        top_n=2,
        ticker_hashes=ticker_hashes,
        snapshot_sha256=snapshot_sha,
    )

    # Hand-calculated closed trades:
    # Trade 1 (guarded_approval, win): 10 shares BUY 500 -> SELL 550, stop 450 (risk = 500 NOK)
    #   entry_notional = 5000, exit_notional = 5500
    #   mini fee = 29 + 29 = 58.0; slippage = (5000+5500)*0.0005 = 5.25 => cost = 63.25
    #   gross = +500.0, net = +436.75, gross_r = 1.0, cost_r = 0.1265, net_r = 0.8735
    ledger.record_event(
        entry_id="g-win",
        run_id="2026-12-22",
        execution_mode="guarded_approval",
        strategy_id="trend_momentum_v1",
        ticker="KOG",
        side="BUY",
        status="OPEN",
        quantity=10,
        entry_price=500.0,
        planned_stop=450.0,
    )
    ledger.close_position(entry_id="g-win", exit_price=550.0)

    # Trade 2 (guarded_approval, loss): 10 shares BUY 500 -> SELL 470, stop 450 (risk = 500 NOK)
    #   entry_notional = 5000, exit_notional = 4700
    #   mini fee = 29 + 29 = 58.0; slippage = 9700*0.0005 = 4.85 => cost = 62.85
    #   gross = -300.0, net = -362.85, gross_r = -0.6, cost_r = 0.1257, net_r = -0.7257
    ledger.record_event(
        entry_id="g-loss",
        run_id="2026-12-22",
        execution_mode="guarded_approval",
        strategy_id="trend_momentum_v1",
        ticker="EQNR",
        side="BUY",
        status="OPEN",
        quantity=10,
        entry_price=500.0,
        planned_stop=450.0,
    )
    ledger.close_position(entry_id="g-loss", exit_price=470.0)

    # Trade 3 (direct_llm, win with fee > min): 200 shares BUY 100 -> SELL 110, stop 90 (risk = 2000 NOK)
    #   entry_notional = 20000 (mini fee = 30.0), exit_notional = 22000 (mini fee = 33.0)
    #   slippage = 42000*0.0005 = 21.0 => cost = 84.0
    #   gross = +2000.0, net = +1916.0, gross_r = 1.0, cost_r = 0.042, net_r = 0.958
    ledger.record_event(
        entry_id="d-win",
        run_id="2026-12-22",
        execution_mode="direct_llm",
        strategy_id="direct_llm_prompt",
        ticker="TEL",
        side="BUY",
        status="OPEN",
        quantity=200,
        entry_price=100.0,
        planned_stop=90.0,
    )
    ledger.close_position(entry_id="d-win", exit_price=110.0)

    assert compute_nordnet_fee_nok(20_000, "mini") == 30.0
    assert compute_round_trip_cost_nok(20_000, 22_000, fee_class="mini", slippage_bps_per_side=5.0) == 84.0

    g_sum = ledger.summarize("guarded_approval")
    assert g_sum.excluded_count == 5
    assert g_sum.closed_trades == 2
    assert g_sum.shadow_count == 0
    assert g_sum.win_rate_pct == 50.0
    assert g_sum.total_gross_pnl_nok == 200.0
    assert g_sum.total_modeled_costs_nok == 126.1
    assert g_sum.total_net_pnl_nok == 73.9
    assert g_sum.avg_net_r == pytest.approx((0.8735 - 0.7257) / 2, abs=1e-4)
    assert g_sum.max_drawdown_nok == 362.85

    s_sum = ledger.summarize("shadow")
    assert s_sum.shadow_count == 3  # 2 SHADOW_BUY + 1 SHADOW_SELL
    assert s_sum.excluded_count == 5

    d_sum = ledger.summarize("direct_llm")
    assert d_sum.closed_trades == 1
    assert d_sum.total_gross_pnl_nok == 2000.0
    assert d_sum.total_modeled_costs_nok == 84.0
    assert d_sum.total_net_pnl_nok == 1916.0
    assert d_sum.avg_net_r == 0.958

    # Verify atomic CSV & JSON exports
    csv_all = ledger.export_csv(tmp_path / "exports" / "all.csv")
    csv_guarded = ledger.export_csv(
        tmp_path / "exports" / "guarded.csv", execution_mode="guarded_approval"
    )
    json_all = ledger.export_json(tmp_path / "exports" / "all.json")
    json_direct = ledger.export_json(
        tmp_path / "exports" / "direct.json", execution_mode="direct_llm"
    )
    assert list((tmp_path / "exports").glob("*.tmp")) == []

    with csv_all.open("r", encoding="utf-8") as fh:
        all_csv_rows = list(csv.DictReader(fh))
    assert len(all_csv_rows) == 16  # 5+2 guarded + 5+3 shadow + 1 direct
    assert all(len(r["provenance_sha256"]) == 64 for r in all_csv_rows)

    with csv_guarded.open("r", encoding="utf-8") as fh:
        guarded_csv_rows = list(csv.DictReader(fh))
    assert len(guarded_csv_rows) == 7
    assert all(r["execution_mode"] == "guarded_approval" for r in guarded_csv_rows)

    by_id = {r["entry_id"]: r for r in all_csv_rows}
    assert float(by_id["g-win"]["gross_r"]) == 1.0
    assert float(by_id["g-win"]["cost_r"]) == 0.1265
    assert float(by_id["g-win"]["net_r"]) == 0.8735
    assert float(by_id["g-loss"]["gross_r"]) == -0.6
    assert float(by_id["g-loss"]["cost_r"]) == 0.1257
    assert float(by_id["g-loss"]["net_r"]) == -0.7257
    assert float(by_id["d-win"]["gross_r"]) == 1.0
    assert float(by_id["d-win"]["cost_r"]) == 0.042
    assert float(by_id["d-win"]["net_r"]) == 0.958

    all_json = json.loads(json_all.read_text(encoding="utf-8"))
    assert all_json["execution_mode"] == "ALL"
    assert len(all_json["rows"]) == 16
    assert all_json["summary"]["total_net_pnl_nok"] == 1989.9
    assert all_json["summary"]["shadow_count"] == 3

    direct_json = json.loads(json_direct.read_text(encoding="utf-8"))
    assert direct_json["execution_mode"] == "direct_llm"
    assert len(direct_json["rows"]) == 1
    assert direct_json["summary"]["avg_net_r"] == 0.958
