"""End-to-end daily two-window pipeline orchestration wired to gateway heartbeats."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Collection, Sequence
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx
from fastmcp import Client
from pydantic_ai.models import Model

from src.gateway.agents.scout import evaluate_buy_candidate_catalyst
from src.gateway.agents.trader import (
    _extract_dict_payload,
    _maybe_render_chart,
    run_trade_manager_cycle,
)
from src.gateway.icm import atomic_write_json
from src.gateway.notifications import AlertEvent
from src.quant.ingest import (
    NewsAnnouncement,
    OhlcvFetcher,
    canonical_ticker,
    detect_earnings_blackout_tickers,
    hydrate_newsweb_bodies,
    ingest_daily_snapshot,
)
from src.quant.knowledge import load_retention_policy
from src.quant.trend_engine import (
    HoldingPosition,
    MandatoryExitSignal,
    load_snapshot_ohlcv,
    run_quant_pipeline,
)

if TYPE_CHECKING:
    from src.gateway.app import GatewayState

logger = logging.getLogger(__name__)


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


def _load_mandatory_exits_for_run(state: GatewayState, run_id: str) -> list[MandatoryExitSignal]:
    signals_path = state.workspace_dir / "runs" / run_id / "02_quant_signals.json"
    if not signals_path.exists():
        return []
    raw = json.loads(signals_path.read_text(encoding="utf-8"))
    exits: list[MandatoryExitSignal] = []
    for item in raw.get("mandatory_exits") or []:
        if isinstance(item, dict):
            exits.append(MandatoryExitSignal(**item))
    return exits


def _extract_list_payload(result: Any) -> list[dict[str, Any]]:
    for attr in ("data", "structured_content"):
        candidate = getattr(result, attr, None)
        if isinstance(candidate, list):
            return [x for x in candidate if isinstance(x, dict)]
        if isinstance(candidate, dict) and isinstance(candidate.get("positions"), list):
            return [x for x in candidate["positions"] if isinstance(x, dict)]
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if not text:
            continue
        try:
            decoded = json.loads(text)
        except (ValueError, TypeError):
            continue
        if isinstance(decoded, list):
            return [x for x in decoded if isinstance(x, dict)]
        if isinstance(decoded, dict) and isinstance(decoded.get("positions"), list):
            return [x for x in decoded["positions"] if isinstance(x, dict)]
    return []


async def _resolve_portfolio_context(
    state: GatewayState,
    *,
    execution_mode: str,
    fallback_entry_date: str,
    default_equity_nok: float = 100_000.0,
    mcp_client: Any = None,
    query_broker: bool = True,
) -> tuple[list[HoldingPosition], float]:
    """Reconcile open ledger BUY rows and optional live broker positions/balance."""
    ledger_by_ticker: dict[str, dict[str, Any]] = {}
    if hasattr(state.ledger, "list_open_positions"):
        for row in state.ledger.list_open_positions(
            execution_mode=execution_mode,
            include_shadow=(execution_mode == "shadow"),
        ):
            t_sym = canonical_ticker(str(row["ticker"]))
            ledger_by_ticker.setdefault(t_sym, row)

    broker_positions: dict[str, int] = {}
    broker_queried_ok = False
    equity_nok = default_equity_nok

    async def _fetch_from_client(client: Any) -> None:
        nonlocal broker_queried_ok, equity_nok
        pos_res = await client.call_tool("get_positions", {})
        for p in _extract_list_payload(pos_res):
            raw_t = p.get("ticker") or p.get("symbol") or p.get("instrument_id")
            raw_q = p.get("quantity") if p.get("quantity") is not None else p.get("qty", p.get("volume"))
            if raw_t is not None and raw_q is not None:
                qty_i = int(float(raw_q))
                if qty_i > 0:
                    broker_positions[canonical_ticker(str(raw_t))] = qty_i
        broker_queried_ok = True

        bal_res = await client.call_tool("get_account_balance", {})
        bal = _extract_dict_payload(bal_res)
        for key in ("total_equity_nok", "equity_nok", "cash_nok", "available_cash"):
            if bal.get(key) is not None and float(bal[key]) > 0:
                equity_nok = float(bal[key])
                break

    if mcp_client is not None:
        try:
            await _fetch_from_client(mcp_client)
        except Exception as exc:  # noqa: BLE001 - degrade gracefully if mock client omits read tools
            logger.debug("Skipping live portfolio fetch from injected mcp_client: %s", exc)
    elif query_broker and state.proxy_mcp_url:
        try:
            async def _connect_and_fetch() -> None:
                async with Client(state.proxy_mcp_url) as client:
                    await _fetch_from_client(client)

            await asyncio.wait_for(_connect_and_fetch(), timeout=2.0)
        except Exception as exc:  # noqa: BLE001 - offline EOD scan falls back to open ledger positions
            logger.debug("Proxy unreachable during portfolio reconciliation; using ledger fallback: %s", exc)

    if broker_queried_ok and hasattr(state.ledger, "list_pending_approvals"):
        for pending in state.ledger.list_pending_approvals(execution_mode=execution_mode):
            p_ticker = canonical_ticker(str(pending["ticker"]))
            if str(pending["side"]).upper() == "BUY" and p_ticker in broker_positions:
                state.ledger.update_pending_status(
                    entry_id=str(pending["entry_id"]),
                    new_status="OPEN",
                    reason="confirmed_in_broker_positions",
                    filled_quantity=broker_positions[p_ticker],
                )
                ledger_by_ticker.setdefault(p_ticker, dict(pending, status="OPEN"))

    holdings: list[HoldingPosition] = []
    if broker_queried_ok and broker_positions:
        for ticker, qty in sorted(broker_positions.items()):
            lrow = ledger_by_ticker.get(ticker)
            entry_date = (
                str(lrow["run_id"])[:10]
                if lrow and lrow.get("run_id")
                else fallback_entry_date
            )
            entry_price = float(lrow["entry_price"]) if lrow and lrow.get("entry_price") else 0.0
            holdings.append(
                HoldingPosition(
                    ticker=ticker,
                    quantity=qty,
                    entry_price=entry_price,
                    entry_date=entry_date,
                    ledger_entry_id=str(lrow["entry_id"]) if lrow else None,
                )
            )
    else:
        for ticker, lrow in sorted(ledger_by_ticker.items()):
            qty = int(lrow.get("quantity") or 0)
            if qty <= 0:
                continue
            holdings.append(
                HoldingPosition(
                    ticker=ticker,
                    quantity=qty,
                    entry_price=float(lrow.get("entry_price") or 0.0),
                    entry_date=str(lrow.get("run_id") or fallback_entry_date)[:10],
                    ledger_entry_id=str(lrow["entry_id"]),
                )
            )

    return holdings, equity_nok


async def run_eod_scan_job(
    state: GatewayState,
    *,
    run_id: str | None = None,
    ohlcv_fetcher: OhlcvFetcher | None = None,
    http_client: httpx.Client | None = None,
    scout_model: Model | None = None,
    mcp_client: Any = None,
    holdings: Sequence[HoldingPosition] | None = None,
    earnings_blackout: Callable[[str, str], bool] | Collection[str] | None = None,
    top_n: int = 5,
    rate_limit_sec: float = 0.25,
    render_charts: bool = True,
) -> dict[str, Any]:
    """17:00 CET window: ingest snapshot -> quant screen/exits -> Market Scout veto."""
    target_run = run_id or date.today().isoformat()
    policy = state.load_policy()
    mode, _ = state.execution_mode_info()
    default_equity = float(policy.get("account_equity_nok", 100_000.0))

    if holdings is None:
        resolved_holdings, account_equity_nok = await _resolve_portfolio_context(
            state,
            execution_mode=mode,
            fallback_entry_date=target_run[:10],
            default_equity_nok=default_equity,
            mcp_client=mcp_client,
            query_broker=True,
        )
    else:
        resolved_holdings = list(holdings)
        account_equity_nok = default_equity

    allowed = [canonical_ticker(t) for t in (policy.get("allowed_tickers") or [])]
    held_tickers = [canonical_ticker(h.ticker) for h in resolved_holdings]
    tickers = list(dict.fromkeys([*allowed, *held_tickers]))
    max_order_nok = float(policy.get("max_order_nok", 5000.0))

    manifest_path = state.workspace_dir / "runs" / target_run / "01_ingest_manifest.json"
    if not manifest_path.exists():
        ingest_daily_snapshot(
            tickers,
            workspace_dir=state.workspace_dir,
            run_date=target_run,
            ohlcv_fetcher=ohlcv_fetcher,
            http_client=http_client,
            news_source_registry=state.news_sources,
            exchange_registry=state.exchanges,
            rate_limit_sec=rate_limit_sec,
        )

    frames, ticker_hashes, snapshot_sha = load_snapshot_ohlcv(state.workspace_dir, target_run)
    announcements = _load_news_for_run(state, target_run)

    effective_blackout = earnings_blackout
    if effective_blackout is None:
        try:
            target_dt = date.fromisoformat(target_run[:10])
        except ValueError:
            target_dt = date.today()
        effective_blackout = detect_earnings_blackout_tickers(
            tickers,
            announcements,
            target_dt,
            check_yfinance_calendar=(ohlcv_fetcher is None),
        )

    quant_res = run_quant_pipeline(
        run_id=target_run,
        ohlcv_by_ticker=frames,
        ledger=state.ledger,
        execution_mode=mode,  # type: ignore[arg-type]
        holdings=resolved_holdings,
        account_equity_nok=account_equity_nok,
        earnings_blackout=effective_blackout,
        max_order_nok=max_order_nok,
        top_n=top_n,
        ticker_hashes=ticker_hashes,
        snapshot_sha256=snapshot_sha,
        workspace_dir=state.workspace_dir,
        close_triggered_exits_in_ledger=(mode == "shadow"),
    )

    # Hydrate full NewsWeb disclosure bodies for top quant candidates before Market Scout veto.
    if quant_res.ranked_buys and announcements:
        candidate_tickers = [c.ticker for c in quant_res.ranked_buys]
        prev_bodies = sum(1 for a in announcements if a.body is not None)
        announcements = hydrate_newsweb_bodies(
            announcements,
            candidate_tickers,
            client=http_client,
        )
        new_bodies = sum(1 for a in announcements if a.body is not None)
        if new_bodies > prev_bodies:
            news_path = state.workspace_dir / "runs" / target_run / "01_newsweb.json"
            if news_path.exists():
                raw_news = json.loads(news_path.read_text(encoding="utf-8"))
                raw_news["announcements"] = [a.model_dump() for a in announcements]
                raw_news["count"] = len(announcements)
                atomic_write_json(news_path, raw_news)

    # Persist collected OHLCV snapshots, filings/news, and manual research into FTS5 knowledge archive.
    if state.knowledge is not None:
        state.knowledge.upsert_market_snapshots(
            target_run,
            frames,
            exchanges=state.exchanges,
            ticker_hashes=ticker_hashes,
        )
        state.knowledge.upsert_announcements(announcements, exchanges=state.exchanges)
        state.knowledge.index_manual_research(state.workspace_dir, exchanges=state.exchanges)

    confirmed_leads = 0
    vetoed_leads = 0
    charts_rendered = 0
    for candidate in quant_res.ranked_buys:
        hist_ctx = (
            state.knowledge.build_llm_context_block(
                query="dilution emisjon profit warning guidance dividend earnings",
                ticker=candidate.ticker,
                max_docs=5,
            )
            if state.knowledge is not None
            else ""
        )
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
            historical_context=hist_ctx,
        )
        if scout_res.passed_gate:
            confirmed_leads += 1
            if render_charts:
                try:
                    rendered = _maybe_render_chart(
                        workspace_dir=state.workspace_dir,
                        run_id=target_run,
                        ticker=candidate.ticker,
                        side="BUY",
                        limit_price=round(candidate.signal.close, 2),
                    )
                    if rendered is not None:
                        charts_rendered += 1
                except Exception as exc:  # noqa: BLE001 - charting must not abort EOD scan
                    logger.warning("Failed to render EOD BUY chart for %s: %s", candidate.ticker, exc)
        else:
            vetoed_leads += 1

    if render_charts:
        for exit_sig in quant_res.mandatory_exits:
            try:
                rendered = _maybe_render_chart(
                    workspace_dir=state.workspace_dir,
                    run_id=target_run,
                    ticker=exit_sig.ticker,
                    side="SELL",
                    limit_price=round(exit_sig.latest_close, 2),
                    entry_date=exit_sig.entry_date,
                )
                if rendered is not None:
                    charts_rendered += 1
            except Exception as exc:  # noqa: BLE001 - charting must not abort EOD scan
                logger.warning("Failed to render EOD SELL chart for %s: %s", exit_sig.ticker, exc)

    if quant_res.ranked_buys or quant_res.mandatory_exits:
        await state.notifier.send(
            AlertEvent(
                title=f"NordClaw EOD Scan ({target_run})",
                message=(
                    f"Mode={mode} | buys={len(quant_res.ranked_buys)} "
                    f"(confirmed={confirmed_leads}, vetoed={vetoed_leads}) | "
                    f"exits={len(quant_res.mandatory_exits)} | excluded={len(quant_res.excluded)}"
                ),
                severity="info",
                external_id=f"eod-{target_run}",
            )
        )

    # Enforce configured retention & pruning rules on archive and old run caches.
    pruned_counts: dict[str, int] = {}
    if state.knowledge is not None:
        ret_cfg_path = state.news_sources.config_path if state.news_sources is not None else None
        ret_policy = load_retention_policy(ret_cfg_path)
        try:
            ref_dt = date.fromisoformat(target_run[:10])
        except ValueError:
            ref_dt = date.today()
        pruned_counts = state.knowledge.prune(
            ret_policy,
            workspace_dir=state.workspace_dir,
            reference_date=ref_dt,
        )

    return {
        "run_id": target_run,
        "execution_mode": mode,
        "ranked_buys": len(quant_res.ranked_buys),
        "confirmed_leads": confirmed_leads,
        "vetoed_leads": vetoed_leads,
        "mandatory_exits": len(quant_res.mandatory_exits),
        "excluded": len(quant_res.excluded),
        "charts_rendered": charts_rendered,
        "pruned": pruned_counts,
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
    mode, _ = state.execution_mode_info()
    default_equity = float(policy.get("account_equity_nok", 100_000.0))
    frames, _hashes, _sha = load_snapshot_ohlcv(state.workspace_dir, target_run)
    mandatory_exits = _load_mandatory_exits_for_run(state, target_run)

    async def _execute_cycle(client: Any) -> Any:
        _holdings, live_equity = await _resolve_portfolio_context(
            state,
            execution_mode=mode,
            fallback_entry_date=target_run[:10],
            default_equity_nok=default_equity,
            mcp_client=client,
        )
        return await run_trade_manager_cycle(
            run_id=target_run,
            policy=policy,
            ohlcv_by_ticker=frames,
            workspace_dir=state.workspace_dir,
            ledger=state.ledger,
            mcp_client=client,
            mandatory_exits=mandatory_exits,
            account_equity_nok=live_equity,
            render_charts=render_charts,
        )

    if mcp_client is not None:
        cycle = await _execute_cycle(mcp_client)
    else:
        async with Client(state.proxy_mcp_url) as client:
            cycle = await _execute_cycle(client)

    if cycle.staged_intents:
        await state.notifier.send(
            AlertEvent(
                title=f"NordClaw Open Pricing ({target_run})",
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

