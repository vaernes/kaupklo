"""End-to-end daily two-window pipeline orchestration wired to gateway heartbeats."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Sequence
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx
from fastmcp import Client
from pydantic_ai.models import Model

from src.gateway.agents.scout import evaluate_buy_candidate_catalyst
from src.gateway.agents.trader import run_trade_manager_cycle
from src.gateway.notifications import AlertEvent
from src.quant.ingest import NewsAnnouncement, OhlcvFetcher, ingest_daily_snapshot
from src.quant.trend_engine import (
    HoldingPosition,
    load_snapshot_ohlcv,
    run_quant_pipeline,
)

if TYPE_CHECKING:
    from src.gateway.app import GatewayState


def _latest_snapshot_run_id(state: GatewayState) -> str | None:
    runs_dir = state.workspace_dir / "runs"
    if not runs_dir.exists():
        return None
    manifests = sorted(runs_dir.glob("*/01_ingest_manifest.json"), reverse=True)
    if not manifests:
        return None
    return manifests[0].parent.name


def _load_news_for_run(state: GatewayState, run_id: str) -> list[NewsAnnouncement]:
    news_path = state.workspace_dir / "runs" / run_id / "01_newsweb.json"
    if not news_path.exists():
        return []
    raw = json.loads(news_path.read_text(encoding="utf-8"))
    return [NewsAnnouncement.model_validate(item) for item in (raw.get("announcements") or [])]


async def run_eod_scan_job(
    state: GatewayState,
    *,
    run_id: str | None = None,
    ohlcv_fetcher: OhlcvFetcher | None = None,
    http_client: httpx.Client | None = None,
    scout_model: Model | None = None,
    holdings: Sequence[HoldingPosition] = (),
    earnings_blackout: Callable[[str, str], bool] | Collection[str] | None = None,
    top_n: int = 5,
    rate_limit_sec: float = 0.25,
) -> dict[str, Any]:
    """17:00 CET window: ingest snapshot -> quant screen/exits -> Market Scout veto."""
    target_run = run_id or date.today().isoformat()
    policy = state.load_policy()
    mode, _ = state.execution_mode_info()
    tickers = list(policy.get("allowed_tickers") or [])
    max_order_nok = float(policy.get("max_order_nok", 5000.0))

    manifest_path = state.workspace_dir / "runs" / target_run / "01_ingest_manifest.json"
    if not manifest_path.exists():
        ingest_daily_snapshot(
            tickers,
            workspace_dir=state.workspace_dir,
            run_date=target_run,
            ohlcv_fetcher=ohlcv_fetcher,
            http_client=http_client,
            rate_limit_sec=rate_limit_sec,
        )

    frames, ticker_hashes, snapshot_sha = load_snapshot_ohlcv(state.workspace_dir, target_run)
    announcements = _load_news_for_run(state, target_run)

    quant_res = run_quant_pipeline(
        run_id=target_run,
        ohlcv_by_ticker=frames,
        ledger=state.ledger,
        execution_mode=mode,  # type: ignore[arg-type]
        holdings=holdings,
        earnings_blackout=earnings_blackout,
        max_order_nok=max_order_nok,
        top_n=top_n,
        ticker_hashes=ticker_hashes,
        snapshot_sha256=snapshot_sha,
        workspace_dir=state.workspace_dir,
    )

    confirmed_leads = 0
    vetoed_leads = 0
    for candidate in quant_res.ranked_buys:
        scout_res = await evaluate_buy_candidate_catalyst(
            run_id=target_run,
            ticker=candidate.ticker,
            quant_score=candidate.signal.composite_score,
            announcements=announcements,
            workspace_dir=state.workspace_dir,
            ledger=state.ledger,
            router=state.router,
            execution_mode=mode,  # type: ignore[arg-type]
            model_instance=scout_model,
        )
        if scout_res.passed_gate:
            confirmed_leads += 1
        else:
            vetoed_leads += 1

    if quant_res.ranked_buys or quant_res.mandatory_exits:
        await state.notifier.send(
            AlertEvent(
                title=f"Kaupklo EOD Scan ({target_run})",
                message=(
                    f"Mode={mode} | buys={len(quant_res.ranked_buys)} "
                    f"(confirmed={confirmed_leads}, vetoed={vetoed_leads}) | "
                    f"exits={len(quant_res.mandatory_exits)} | excluded={len(quant_res.excluded)}"
                ),
                severity="info",
                external_id=f"eod-{target_run}",
            )
        )

    return {
        "run_id": target_run,
        "execution_mode": mode,
        "ranked_buys": len(quant_res.ranked_buys),
        "confirmed_leads": confirmed_leads,
        "vetoed_leads": vetoed_leads,
        "mandatory_exits": len(quant_res.mandatory_exits),
        "excluded": len(quant_res.excluded),
    }


async def run_open_pricing_job(
    state: GatewayState,
    *,
    run_id: str | None = None,
    mcp_client: Any = None,
    render_charts: bool = True,
) -> dict[str, Any]:
    """09:05 CET window: load latest snapshot -> re-verify inbox -> submit via nordnet-guard."""
    target_run = run_id or _latest_snapshot_run_id(state)
    if target_run is None:
        return {"run_id": None, "status": "no_snapshot", "intents": 0}

    policy = state.load_policy()
    frames, _hashes, _sha = load_snapshot_ohlcv(state.workspace_dir, target_run)

    if mcp_client is not None:
        cycle = await run_trade_manager_cycle(
            run_id=target_run,
            policy=policy,
            ohlcv_by_ticker=frames,
            workspace_dir=state.workspace_dir,
            ledger=state.ledger,
            mcp_client=mcp_client,
            render_charts=render_charts,
        )
    else:
        async with Client(state.proxy_mcp_url) as client:
            cycle = await run_trade_manager_cycle(
                run_id=target_run,
                policy=policy,
                ohlcv_by_ticker=frames,
                workspace_dir=state.workspace_dir,
                ledger=state.ledger,
                mcp_client=client,
                render_charts=render_charts,
            )

    if cycle.staged_intents:
        await state.notifier.send(
            AlertEvent(
                title=f"Kaupklo Open Pricing ({target_run})",
                message=(
                    f"Mode={cycle.execution_mode} | intents={len(cycle.staged_intents)} | "
                    f"reviewed={len(cycle.reviewed_leads)}"
                ),
                severity="action_required",
                external_id=f"open-{target_run}",
            )
        )

    return {
        "run_id": target_run,
        "execution_mode": cycle.execution_mode,
        "intents": len(cycle.staged_intents),
        "reviewed_leads": len(cycle.reviewed_leads),
        "staged_orders_path": str(cycle.staged_orders_path),
    }

