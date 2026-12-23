"""Trade Manager (guarded_approval/shadow) and opt-in Direct Trader (direct_llm).

Holds NO broker credentials; communicates with the broker exclusively via FastMCP
Client pointing at nordnet-guard. Mandatory quant exits bypass all LLMs.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pandas as pd
from fastmcp.exceptions import ToolError
from pydantic_ai import Agent
from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings

from src.gateway.icm import (
    append_dossier_entry,
    atomic_write_json,
    list_approved_leads,
    list_inbox_leads,
    load_agent_context,
    move_lead_to_reviewed,
    sanitize_ticker,
)
from src.gateway.llm_router import OpenAIRouter
from src.gateway.schemas import DirectOrderProposal, StagedOrderIntent
from src.quant.ledger import ExecutionMode, HonestOutcomeLedger, compute_provenance_hash
from src.quant.render_approval_chart import render_approval_chart
from src.quant.trend_engine import (
    MandatoryExitSignal,
    compute_order_quantity,
    make_idempotency_key,
    score_buy_candidate,
)

logger = logging.getLogger(__name__)

DEFAULT_DIRECT_SYSTEM_PROMPT = (
    "You are NordClaw's Direct Trader agent running in opt-in direct_llm execution mode.\n"
    "Emit a single schema-validated DirectOrderProposal JSON matching the user's request.\n"
    "All order submissions still pass through nordnet-guard (KILL_SWITCH, audit.jsonl, "
    "credential isolation, and any configured outer ceilings)."
)


def _extract_dict_payload(result: Any) -> dict[str, Any]:
    for attr in ("data", "structured_content"):
        candidate = getattr(result, attr, None)
        if isinstance(candidate, dict):
            return candidate
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if not text:
            continue
        try:
            decoded = json.loads(text)
            if isinstance(decoded, dict):
                return decoded
        except (ValueError, TypeError):
            continue
    return {}


def check_post_open_quote(
    reference_close: float,
    quote_data: Mapping[str, Any],
    *,
    max_spread_pct: float = 1.0,
    max_gap_pct: float = 3.0,
) -> tuple[bool, str, float | None]:
    """Validate live bid/ask spread (<=1.0%) and overnight gap (<=3.0%)."""
    raw_price = quote_data.get("price") or quote_data.get("last") or quote_data.get("last_price")
    bid = quote_data.get("bid")
    ask = quote_data.get("ask")

    live_price: float | None = None
    try:
        if raw_price is not None:
            live_price = float(raw_price)
        elif bid is not None and ask is not None:
            live_price = (float(bid) + float(ask)) / 2.0
    except (ValueError, TypeError):
        return False, "quote_unavailable", None

    if live_price is None or live_price <= 0:
        return False, "quote_unavailable", None

    if bid is not None and ask is not None:
        try:
            bid_f = float(bid)
            ask_f = float(ask)
        except (ValueError, TypeError):
            return False, "invalid_bid_ask", None
        if bid_f <= 0 or ask_f <= 0 or ask_f < bid_f:
            return False, "invalid_bid_ask", None
        mid = (bid_f + ask_f) / 2.0
        spread_pct = ((ask_f - bid_f) / mid) * 100.0
        if spread_pct > max_spread_pct:
            return False, f"spread_exceeded:{spread_pct:.2f}%>{max_spread_pct}%", live_price

    if reference_close > 0:
        gap_pct = (abs(live_price - reference_close) / reference_close) * 100.0
        if gap_pct > max_gap_pct:
            return False, f"overnight_gap_exceeded:{gap_pct:.2f}%>{max_gap_pct}%", live_price

    return True, "quote_ok", live_price


def _is_blackout(
    ticker: str,
    run_id: str,
    earnings_blackout: Callable[[str, str], bool] | Collection[str] | None,
) -> bool:
    if earnings_blackout is None:
        return False
    if callable(earnings_blackout):
        return bool(earnings_blackout(ticker, run_id))
    return sanitize_ticker(ticker) in {sanitize_ticker(t) for t in earnings_blackout}


def _maybe_render_chart(
    *,
    workspace_dir: Path,
    run_id: str,
    ticker: str,
    side: Literal["BUY", "SELL"],
    limit_price: float,
    entry_date: str | None = None,
) -> str | None:
    parquet_path = workspace_dir / "runs" / run_id / "ohlcv" / f"{ticker}.parquet"
    if not parquet_path.exists():
        return None
    out = render_approval_chart(
        ohlcv_path=parquet_path,
        ticker=ticker,
        side=side,
        limit_price=limit_price,
        workspace_dir=workspace_dir,
        run_date=run_id,
        entry_date=entry_date,
    )
    return str(out.relative_to(workspace_dir))


@dataclass(frozen=True)
class TradeManagerCycleResult:
    run_id: str
    execution_mode: ExecutionMode
    staged_intents: list[StagedOrderIntent]
    reviewed_leads: list[Path]
    staged_orders_path: Path


async def run_trade_manager_cycle(
    *,
    run_id: str,
    policy: Mapping[str, Any],
    ohlcv_by_ticker: Mapping[str, pd.DataFrame],
    workspace_dir: Path,
    ledger: HonestOutcomeLedger,
    mcp_client: Any,
    mandatory_exits: Sequence[MandatoryExitSignal] = (),
    earnings_blackout: Callable[[str, str], bool] | Collection[str] | None = None,
    strategy_id: str = "trend_momentum_v1",
    account_equity_nok: float = 100_000.0,
    target_risk_nok: float = 300.0,
    max_position_pct: float = 0.10,
    min_daily_turnover_nok: float = 10_000_000.0,
    atr_mult: float = 2.5,
    max_spread_pct: float = 1.0,
    max_gap_pct: float = 3.0,
    render_charts: bool = True,
) -> TradeManagerCycleResult:
    """Re-verify inbox leads deterministically, run mandatory exits, and submit via nordnet-guard."""
    execution_mode: ExecutionMode = policy.get("execution_mode", "guarded_approval")
    allowed_tickers = {sanitize_ticker(t) for t in policy.get("allowed_tickers", [])}
    max_order_nok = float(policy.get("max_order_nok", 5000.0))
    normalized_frames = {sanitize_ticker(t): df for t, df in ohlcv_by_ticker.items()}

    staged_intents: list[StagedOrderIntent] = []
    reviewed_leads: list[Path] = []

    # 1. Mandatory exits always bypass LLM veto.
    open_buys_by_ticker: dict[str, dict[str, Any]] = {}
    if hasattr(ledger, "list_open_positions"):
        for open_row in ledger.list_open_positions(execution_mode=execution_mode):
            t_open = sanitize_ticker(str(open_row["ticker"]))
            open_buys_by_ticker.setdefault(t_open, open_row)

    for exit_sig in mandatory_exits:
        if not exit_sig.should_exit:
            continue
        ticker = sanitize_ticker(exit_sig.ticker)
        limit_price = round(exit_sig.latest_close, 2)
        try:
            exit_quote_res = await mcp_client.call_tool("get_quote", {"ticker": ticker})
            exit_quote_data = _extract_dict_payload(exit_quote_res)
            raw_live = (
                exit_quote_data.get("price")
                or exit_quote_data.get("last")
                or exit_quote_data.get("last_price")
            )
            if raw_live is None and exit_quote_data.get("bid") and exit_quote_data.get("ask"):
                raw_live = (float(exit_quote_data["bid"]) + float(exit_quote_data["ask"])) / 2.0
            if raw_live is not None and float(raw_live) > 0:
                limit_price = round(float(raw_live), 2)
        except Exception as exc:  # noqa: BLE001 - fall back to snapshot close if quote check fails
            logger.debug("Falling back to snapshot close for %s SELL exit: %s", ticker, exc)
        chart_path = (
            _maybe_render_chart(
                workspace_dir=workspace_dir,
                run_id=run_id,
                ticker=ticker,
                side="SELL",
                limit_price=limit_price,
                entry_date=exit_sig.entry_date,
            )
            if render_charts
            else None
        )
        intent_status: Literal["STAGED", "SUBMITTED", "ABORTED", "DENIED", "SHADOW"] = "STAGED"
        reason = exit_sig.reason
        try:
            await mcp_client.call_tool(
                "place_order",
                {
                    "ticker": ticker,
                    "side": "SELL",
                    "order_type": "LIMIT",
                    "quantity": exit_sig.quantity,
                    "price": limit_price,
                    "idempotency_key": exit_sig.idempotency_key,
                },
            )
            intent_status = "SUBMITTED"
            matched_open = open_buys_by_ticker.pop(ticker, None)
            if matched_open is not None:
                ledger.close_position(
                    entry_id=str(matched_open["entry_id"]),
                    exit_price=limit_price,
                )
            else:
                ledger.record_event(
                    entry_id=f"{run_id}:{ticker}:SELL_ORDER",
                    run_id=run_id,
                    execution_mode=execution_mode,
                    strategy_id=strategy_id,
                    ticker=ticker,
                    side="SELL",
                    status="OPEN",
                    reason=reason,
                    quantity=exit_sig.quantity,
                    entry_price=limit_price,
                    planned_stop=exit_sig.active_trailing_stop,
                    provenance_payload={
                        "run_id": run_id,
                        "ticker": ticker,
                        "side": "SELL",
                        "reason": reason,
                    },
                )
            append_dossier_entry(
                workspace_dir,
                ticker,
                run_date=run_id,
                execution_mode=execution_mode,
                action="SELL",
                summary=f"Mandatory exit submitted ({exit_sig.quantity} @ {limit_price:.2f}): {reason}",
            )
        except ToolError as exc:
            err_msg = str(exc)
            if "shadow_mode_blocks_orders" in err_msg:
                intent_status = "SHADOW"
                ledger.record_event(
                    entry_id=f"{run_id}:{ticker}:SELL_SHADOW",
                    run_id=run_id,
                    execution_mode=execution_mode,
                    strategy_id=strategy_id,
                    ticker=ticker,
                    side="SELL",
                    status="SHADOW",
                    reason=err_msg,
                    quantity=exit_sig.quantity,
                    entry_price=limit_price,
                    planned_stop=exit_sig.active_trailing_stop,
                )
            else:
                intent_status = "DENIED"
                ledger.record_event(
                    entry_id=f"{run_id}:{ticker}:SELL_DENIED",
                    run_id=run_id,
                    execution_mode=execution_mode,
                    strategy_id=strategy_id,
                    ticker=ticker,
                    side="SELL",
                    status="DENIED",
                    reason=err_msg,
                    quantity=exit_sig.quantity,
                    entry_price=limit_price,
                    planned_stop=exit_sig.active_trailing_stop,
                )
            reason = err_msg

        staged_intents.append(
            StagedOrderIntent(
                idempotency_key=exit_sig.idempotency_key,
                run_id=run_id,
                execution_mode=execution_mode,
                ticker=ticker,
                side="SELL",
                order_type="LIMIT",
                quantity=exit_sig.quantity,
                proposed_limit_price=limit_price,
                planned_stop=exit_sig.active_trailing_stop,
                estimated_notional_nok=round(limit_price * exit_sig.quantity, 2),
                reason=reason,
                chart_path=chart_path,
                status=intent_status,
            )
        )

    # 2. Evaluate queued leads with full deterministic re-verification.
    # lead_approval_mode == "manual_promote": only user-promoted leads in leads/approved/ execute.
    # lead_approval_mode == "auto_unless_dismissed": both leads/approved/ and leads/inbox/ execute.
    lead_approval_mode = str(
        policy.get("lead_approval_mode", "auto_unless_dismissed")
    ).strip().lower()
    queued_leads = list(list_approved_leads(workspace_dir))
    if lead_approval_mode != "manual_promote":
        seen_lead_ids = {item.lead_id for item in queued_leads}
        for inbox_item in list_inbox_leads(workspace_dir):
            if inbox_item.lead_id not in seen_lead_ids:
                queued_leads.append(inbox_item)
                seen_lead_ids.add(inbox_item.lead_id)

    for lead in queued_leads:
        try:
            ticker = sanitize_ticker(lead.ticker)
        except ValueError:
            reviewed_leads.append(move_lead_to_reviewed(workspace_dir, lead, "REJECTED"))
            continue

        reject_reason: str | None = None
        if not lead.verdict.passes_gate():
            reject_reason = "verdict_did_not_pass_gate"
        elif ticker not in allowed_tickers:
            reject_reason = f"ticker_not_allowlisted:{ticker}"
        elif ticker not in normalized_frames or len(normalized_frames[ticker]) < 200:
            reject_reason = "insufficient_bars"

        sig = None
        qty = 0
        if reject_reason is None:
            sig = score_buy_candidate(
                ticker,
                normalized_frames[ticker],
                min_daily_turnover_nok=min_daily_turnover_nok,
                earnings_blackout=_is_blackout(ticker, run_id, earnings_blackout),
            )
            if not sig.eligible:
                reject_reason = sig.rejection_reason or "quant_screen_failed"
            else:
                qty = compute_order_quantity(
                    sig.close,
                    sig.atr14,
                    account_equity_nok=account_equity_nok,
                    target_risk_nok=target_risk_nok,
                    max_position_pct=max_position_pct,
                    max_order_nok=max_order_nok,
                    atr_mult=atr_mult,
                )
                if qty <= 0:
                    reject_reason = "zero_sized_quantity"

        if reject_reason is not None or sig is None:
            reviewed_leads.append(move_lead_to_reviewed(workspace_dir, lead, "REJECTED"))
            ledger.record_event(
                entry_id=f"{run_id}:{ticker}:TRADER_REJECTED",
                run_id=run_id,
                execution_mode=execution_mode,
                strategy_id=strategy_id,
                ticker=ticker,
                side="BUY",
                status="EXCLUDED",
                reason=f"trader_reverify_failed:{reject_reason}",
                provenance_payload={
                    "run_id": run_id,
                    "lead_id": lead.lead_id,
                    "ticker": ticker,
                    "reason": reject_reason,
                },
            )
            continue

        reviewed_leads.append(move_lead_to_reviewed(workspace_dir, lead, "APPROVED"))
        planned_stop = round(sig.close - atr_mult * sig.atr14, 2)
        idem_key = make_idempotency_key(run_id, ticker, "BUY")

        # Post-open live quote check via nordnet-guard
        try:
            quote_res = await mcp_client.call_tool("get_quote", {"ticker": ticker})
            quote_data = _extract_dict_payload(quote_res)
            quote_ok, quote_reason, live_price = check_post_open_quote(
                sig.close,
                quote_data,
                max_spread_pct=max_spread_pct,
                max_gap_pct=max_gap_pct,
            )
        except ToolError as exc:
            quote_ok, quote_reason, live_price = False, f"quote_error:{exc}", None

        if not quote_ok or live_price is None:
            ledger.record_event(
                entry_id=f"{run_id}:{ticker}:BUY_ABORTED",
                run_id=run_id,
                execution_mode=execution_mode,
                strategy_id=strategy_id,
                ticker=ticker,
                side="BUY",
                status="ABORTED",
                reason=quote_reason,
                quantity=qty,
                entry_price=sig.close,
                planned_stop=planned_stop,
            )
            staged_intents.append(
                StagedOrderIntent(
                    idempotency_key=idem_key,
                    run_id=run_id,
                    execution_mode=execution_mode,
                    ticker=ticker,
                    side="BUY",
                    order_type="LIMIT",
                    quantity=qty,
                    proposed_limit_price=round(sig.close, 2),
                    planned_stop=planned_stop,
                    estimated_notional_nok=round(sig.close * qty, 2),
                    reason=quote_reason,
                    status="ABORTED",
                )
            )
            continue

        limit_price = round(live_price, 2)
        chart_path = (
            _maybe_render_chart(
                workspace_dir=workspace_dir,
                run_id=run_id,
                ticker=ticker,
                side="BUY",
                limit_price=limit_price,
            )
            if render_charts
            else None
        )

        prov_payload = {
            "run_id": run_id,
            "execution_mode": execution_mode,
            "strategy_id": strategy_id,
            "lead_id": lead.lead_id,
            "ticker": ticker,
            "quantity": qty,
            "limit_price": limit_price,
            "planned_stop": planned_stop,
            "idempotency_key": idem_key,
        }
        try:
            order_res = await mcp_client.call_tool(
                "place_order",
                {
                    "ticker": ticker,
                    "side": "BUY",
                    "order_type": "LIMIT",
                    "quantity": qty,
                    "price": limit_price,
                    "idempotency_key": idem_key,
                },
            )
            order_payload = _extract_dict_payload(order_res)
            broker_status = str(order_payload.get("status") or "").strip().upper()
            is_filled = broker_status in {"PAPER_FILLED", "FILLED", "EXECUTED"}
            raw_fill = order_payload.get("fill_price")
            fill_price = float(raw_fill) if raw_fill is not None and float(raw_fill) > 0 else limit_price
            ledger_buy_status: Literal["OPEN", "PENDING_APPROVAL"] = (
                "OPEN" if is_filled else "PENDING_APPROVAL"
            )
            intent_status = "SUBMITTED"
            intent_reason = (
                "filled_via_nordnet_guard" if is_filled else "pending_nordnet_approval"
            )
            ledger.record_event(
                entry_id=f"{run_id}:{ticker}:BUY_OPEN",
                run_id=run_id,
                execution_mode=execution_mode,
                strategy_id=strategy_id,
                ticker=ticker,
                side="BUY",
                status=ledger_buy_status,
                reason=intent_reason,
                quantity=qty,
                entry_price=fill_price,
                planned_stop=planned_stop,
                provenance_payload={
                    **prov_payload,
                    "broker_status": broker_status or "UNKNOWN",
                },
            )
            append_dossier_entry(
                workspace_dir,
                ticker,
                run_date=run_id,
                execution_mode=execution_mode,
                action="BUY" if is_filled else "BUY_PENDING",
                summary=(
                    f"LIMIT BUY {'filled' if is_filled else 'pending approval'} "
                    f"({qty} @ {fill_price:.2f}, stop {planned_stop:.2f})"
                ),
            )
        except ToolError as exc:
            err_msg = str(exc)
            if "shadow_mode_blocks_orders" in err_msg:
                intent_status = "SHADOW"
                ledger_status: Literal["SHADOW", "DENIED"] = "SHADOW"
            else:
                intent_status = "DENIED"
                ledger_status = "DENIED"
            intent_reason = err_msg
            ledger.record_event(
                entry_id=f"{run_id}:{ticker}:BUY_{ledger_status}",
                run_id=run_id,
                execution_mode=execution_mode,
                strategy_id=strategy_id,
                ticker=ticker,
                side="BUY",
                status=ledger_status,
                reason=err_msg,
                quantity=qty,
                entry_price=limit_price,
                planned_stop=planned_stop,
                provenance_payload=prov_payload,
            )

        staged_intents.append(
            StagedOrderIntent(
                idempotency_key=idem_key,
                run_id=run_id,
                execution_mode=execution_mode,
                ticker=ticker,
                side="BUY",
                order_type="LIMIT",
                quantity=qty,
                proposed_limit_price=limit_price,
                planned_stop=planned_stop,
                estimated_notional_nok=round(limit_price * qty, 2),
                reason=intent_reason,
                chart_path=chart_path,
                status=intent_status,
            )
        )

    staged_orders_path = workspace_dir / "runs" / run_id / "04_staged_orders.json"
    atomic_write_json(
        staged_orders_path,
        {
            "run_id": run_id,
            "execution_mode": execution_mode,
            "intents": [i.model_dump(mode="json") for i in staged_intents],
        },
    )
    return TradeManagerCycleResult(
        run_id=run_id,
        execution_mode=execution_mode,
        staged_intents=staged_intents,
        reviewed_leads=reviewed_leads,
        staged_orders_path=staged_orders_path,
    )


@dataclass(frozen=True)
class DirectTradeResult:
    run_id: str
    proposal: DirectOrderProposal
    idempotency_key: str
    status: Literal["SUBMITTED", "DENIED"]
    reason: str
    broker_response: dict[str, Any] | None
    dossier_path: Path
    model_provider: str
    model_name: str
    provenance_sha256: str


async def run_direct_llm_trader(
    *,
    run_id: str,
    prompt: str,
    policy: Mapping[str, Any],
    workspace_dir: Path,
    ledger: HonestOutcomeLedger,
    router: OpenAIRouter,
    mcp_client: Any,
    focus_ticker: str | None = None,
    strategy_id: str = "direct_llm_prompt",
    provider_override: str | None = None,
    model_override: str | None = None,
    model_instance: Model | None = None,
    http_client: Any = None,
) -> DirectTradeResult:
    """Opt-in autonomous direct_llm execution routed strictly through nordnet-guard."""
    mode = str(policy.get("execution_mode", "guarded_approval")).strip().lower()
    confirm_opt_in = bool((policy.get("direct_llm") or {}).get("confirm_opt_in", False))
    if mode != "direct_llm" or not confirm_opt_in:
        raise PermissionError(
            "direct_llm requires BOTH execution_mode='direct_llm' AND direct_llm.confirm_opt_in=true"
        )

    icm_context = load_agent_context(workspace_dir, "direct", focus_ticker)
    selection = router.resolve_selection("direct_trader", provider_override, model_override)
    model: Model = model_instance or router.build_model(
        "direct_trader",
        provider_override=provider_override,
        model_override=model_override,
        http_client=http_client,
    )
    agent = Agent(
        model,
        output_type=DirectOrderProposal,
        system_prompt=DEFAULT_DIRECT_SYSTEM_PROMPT,
        model_settings=ModelSettings(temperature=selection.temperature),
        tools=(),
    )
    context_text = "\n\n".join(f"### {path}\n{body}" for path, body in icm_context.items())
    full_prompt = f"## Selective ICM Context\n{context_text}\n\n## User Request\n{prompt}"
    run_result = await agent.run(full_prompt)
    proposal = run_result.output
    safe_ticker = sanitize_ticker(proposal.ticker)
    idem_key = make_idempotency_key(run_id, safe_ticker, f"DIRECT_{proposal.side}")

    order_args: dict[str, Any] = {
        "ticker": safe_ticker,
        "side": proposal.side,
        "order_type": proposal.order_type,
        "quantity": proposal.quantity,
        "idempotency_key": idem_key,
    }
    if proposal.price is not None:
        order_args["price"] = proposal.price

    prov_payload = {
        "run_id": run_id,
        "execution_mode": "direct_llm",
        "strategy_id": strategy_id,
        "model_provider": selection.provider_name,
        "model_name": selection.model_name,
        "proposal": proposal.model_dump(mode="json"),
        "idempotency_key": idem_key,
    }
    prov_hash = compute_provenance_hash(prov_payload)

    broker_response: dict[str, Any] | None = None
    try:
        raw_resp = await mcp_client.call_tool("place_order", order_args)
        broker_response = _extract_dict_payload(raw_resp)
        broker_status = str(broker_response.get("status") or "").strip().upper()
        is_filled = broker_status in {"PAPER_FILLED", "FILLED", "EXECUTED"}
        fill_price = proposal.price or broker_response.get("fill_price")
        status: Literal["SUBMITTED", "DENIED"] = "SUBMITTED"
        reason = (
            "submitted_direct_via_nordnet_guard"
            if is_filled
            else "direct_pending_nordnet_approval"
        )
        ledger.record_event(
            entry_id=f"{run_id}:{safe_ticker}:DIRECT:{idem_key}",
            run_id=run_id,
            execution_mode="direct_llm",
            strategy_id=strategy_id,
            ticker=safe_ticker,
            side=proposal.side,
            status="OPEN" if is_filled else "PENDING_APPROVAL",
            reason=reason,
            model_provider=selection.provider_name,
            model_name=selection.model_name,
            quantity=proposal.quantity,
            entry_price=float(fill_price) if fill_price is not None else None,
            planned_stop=proposal.planned_stop,
            provenance_payload=prov_payload,
        )
    except ToolError as exc:
        status = "DENIED"
        reason = str(exc)
        ledger.record_event(
            entry_id=f"{run_id}:{safe_ticker}:DIRECT_DENIED:{idem_key}",
            run_id=run_id,
            execution_mode="direct_llm",
            strategy_id=strategy_id,
            ticker=safe_ticker,
            side=proposal.side,
            status="DENIED",
            reason=reason,
            model_provider=selection.provider_name,
            model_name=selection.model_name,
            quantity=proposal.quantity,
            entry_price=proposal.price,
            planned_stop=proposal.planned_stop,
            provenance_payload=prov_payload,
        )

    dossier_path = append_dossier_entry(
        workspace_dir,
        safe_ticker,
        run_date=run_id,
        execution_mode="direct_llm",
        action=f"DIRECT_{proposal.side}_{status}",
        summary=f"{proposal.order_type} {proposal.quantity} — {proposal.thesis}",
    )

    return DirectTradeResult(
        run_id=run_id,
        proposal=proposal,
        idempotency_key=idem_key,
        status=status,
        reason=reason,
        broker_response=broker_response,
        dossier_path=dossier_path,
        model_provider=selection.provider_name,
        model_name=selection.model_name,
        provenance_sha256=prov_hash,
    )
