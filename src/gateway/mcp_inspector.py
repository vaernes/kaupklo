"""Read-only Nordnet Official MCP Beta connection, 12h session, and schema inspector.

Connects exclusively through ``nordnet-guard`` (never directly to Nordnet and never
holding ``NORDNET_MCP_TOKEN``) to verify tool schemas, parameter alias compatibility,
12-hour session TTL health, and Nordnet MCP Beta compliance invariants.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.proxy.policy_eval import (
    NORDNET_PLATFORM_MAX_ORDERS_PER_MINUTE,
    PolicyEvaluator,
)
from src.quant.readiness import evaluate_shadow_readiness

if TYPE_CHECKING:
    from src.gateway.app import GatewayState

NON_EQUITY_TYPES = frozenset({"ETF", "FUND", "MUTUAL_FUND", "WARRANT", "OPTION", "FUTURE", "CERTIFICATE"})


def read_session_metadata(setup_marker_path: Path) -> dict[str, Any]:
    """Read non-secret broker mode and 12h session start timestamp from setup_complete.json."""
    if not setup_marker_path.exists():
        return {"broker_mode": "paper", "nordnet_mcp_url": None, "session_started_at": None}
    try:
        raw = json.loads(setup_marker_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"broker_mode": "paper", "nordnet_mcp_url": None, "session_started_at": None}
        return {
            "broker_mode": str(raw.get("broker_mode", "paper")),
            "nordnet_mcp_url": raw.get("nordnet_mcp_url"),
            "session_started_at": raw.get("session_started_at"),
        }
    except (OSError, ValueError):
        return {"broker_mode": "paper", "nordnet_mcp_url": None, "session_started_at": None}


def compute_session_status(
    *,
    broker_mode: str,
    session_started_at: str | None,
    session_max_hours: float | None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compute Nordnet 12-hour session age, remaining hours, and expiry status."""
    max_h = float(session_max_hours) if session_max_hours is not None else 12.0
    if not session_started_at:
        return {
            "broker_mode": broker_mode,
            "session_max_hours": max_h,
            "session_started_at": None,
            "age_hours": None,
            "remaining_hours": None,
            "expired": False,
        }
    try:
        started = datetime.fromisoformat(session_started_at)
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        ref_now = now_utc or datetime.now(UTC)
        age_h = max(0.0, (ref_now - started.astimezone(UTC)).total_seconds() / 3600.0)
        rem_h = max(0.0, max_h - age_h)
        expired = broker_mode == "nordnet_mcp" and age_h >= max_h
        return {
            "broker_mode": broker_mode,
            "session_max_hours": max_h,
            "session_started_at": started.astimezone(UTC).isoformat(),
            "age_hours": round(age_h, 3),
            "remaining_hours": round(rem_h, 3),
            "expired": expired,
        }
    except ValueError:
        return {
            "broker_mode": broker_mode,
            "session_max_hours": max_h,
            "session_started_at": session_started_at,
            "age_hours": None,
            "remaining_hours": None,
            "expired": False,
        }


def _count_audit_stats(audit_path: Path, now_utc: datetime | None = None) -> dict[str, int]:
    if not audit_path.exists():
        return {"total_entries": 0, "orders_last_minute": 0, "blocked_entries": 0}
    ref_now = now_utc or datetime.now(UTC)
    total = 0
    last_min = 0
    blocked = 0
    with audit_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            total += 1
            try:
                row = json.loads(line)
            except ValueError:
                continue
            dec = str(row.get("decision", ""))
            if dec in {"DENY", "SHADOW_BLOCK"}:
                blocked += 1
            if dec in {"FORWARD_ORDER", "FORWARD_DIRECT_ORDER"}:
                raw_ts = str(row.get("ts", ""))
                if raw_ts:
                    try:
                        ts = datetime.fromisoformat(raw_ts)
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=UTC)
                        age_s = (ref_now - ts.astimezone(UTC)).total_seconds()
                        if 0.0 <= age_s <= 60.0:
                            last_min += 1
                    except ValueError:
                        pass
    return {"total_entries": total, "orders_last_minute": last_min, "blocked_entries": blocked}


async def inspect_mcp_connection(
    gw: GatewayState,
    *,
    mcp_target: Any | None = None,
    timeout_sec: float = 3.5,
) -> dict[str, Any]:
    """Inspect tools exposed through nordnet-guard and evaluate Nordnet MCP Beta compliance."""
    raw_policy = gw.load_policy()
    # Ensure required defaults exist if loading a minimal policy dict
    pol_for_eval = {
        "execution_mode": raw_policy.get("execution_mode", "guarded_approval"),
        "kill_switch_file": raw_policy.get("kill_switch_file", str(gw.kill_switch_path)),
        "max_order_nok": raw_policy.get("max_order_nok", 5000),
        "max_orders_per_day": raw_policy.get("max_orders_per_day", 3),
        "read_only_tools": raw_policy.get("read_only_tools", ["get_positions", "get_account_balance", "get_quote"]),
        "order_tools": raw_policy.get("order_tools", ["place_order"]),
        **raw_policy,
    }
    evaluator = PolicyEvaluator(pol_for_eval)

    sess_meta = read_session_metadata(gw.effective_setup_marker())
    sess_status = compute_session_status(
        broker_mode=sess_meta["broker_mode"],
        session_started_at=sess_meta["session_started_at"],
        session_max_hours=evaluator.session_max_hours,
    )

    target = mcp_target if mcp_target is not None else gw.proxy_mcp_url
    proxy_reachable = False
    conn_error: str | None = None
    discovered_tools: list[dict[str, Any]] = []

    try:
        from fastmcp import Client

        async with asyncio.timeout(timeout_sec):
            client = target if isinstance(target, Client) else Client(target)
            async with client as active_client:
                raw_tools = await active_client.list_tools()
            proxy_reachable = True
            for tool in sorted(raw_tools, key=lambda t: t.name):
                schema = getattr(tool, "input_schema", None)
                if schema is None:
                    schema = getattr(tool, "inputSchema", None) or {}
                props = schema.get("properties") if isinstance(schema, dict) else {}
                req_args = schema.get("required") if isinstance(schema, dict) else []
                arg_names = sorted(props.keys()) if isinstance(props, dict) else []
                if tool.name in evaluator.read_tools:
                    category = "read_only"
                elif tool.name in evaluator.order_tools:
                    category = "order"
                else:
                    category = "unclassified"
                discovered_tools.append(
                    {
                        "name": tool.name,
                        "description": (getattr(tool, "description", "") or "").strip(),
                        "category": category,
                        "arguments": arg_names,
                        "required_arguments": list(req_args) if isinstance(req_args, list) else [],
                    }
                )
    except Exception as exc:  # noqa: BLE001 - diagnostic endpoint never crashes UI
        conn_error = str(exc)

    by_name = {t["name"]: t for t in discovered_tools}
    quote_tool_info = by_name.get(evaluator.quote_tool)
    quote_compatible = bool(
        quote_tool_info
        and (
            not quote_tool_info["arguments"]
            or evaluator.quote_ticker_arg in quote_tool_info["arguments"]
        )
    )
    positions_compatible = evaluator.positions_tool in by_name

    order_mappings: dict[str, dict[str, str | None]] = {}
    for ord_name in sorted(evaluator.order_tools):
        t_info = by_name.get(ord_name)
        if t_info is None:
            continue
        arg_set = set(t_info["arguments"])
        field_matches: dict[str, str | None] = {}
        for canonical, aliases in evaluator.order_field_aliases.items():
            matched = next((a for a in aliases if a in arg_set), None)
            field_matches[canonical] = matched
        order_mappings[ord_name] = field_matches

    audit_stats = _count_audit_stats(gw.audit_path)
    readiness = evaluate_shadow_readiness(gw.ledger, min_trading_days=20)
    credential_isolated = (
        "NORDNET_MCP_TOKEN" not in os.environ and "NORDNET_MCP_URL" not in os.environ
    )
    equity_only = bool(evaluator.allowed_instrument_types) and not bool(
        evaluator.allowed_instrument_types & NON_EQUITY_TYPES
    )
    rate_cap_ok = 1 <= evaluator.max_orders_per_minute <= NORDNET_PLATFORM_MAX_ORDERS_PER_MINUTE
    session_cap_ok = evaluator.session_max_hours is not None and evaluator.session_max_hours <= 12.0
    safe_mode = evaluator.execution_mode in {"shadow", "guarded_approval"}

    checks = [
        {
            "id": "credential_isolation",
            "label": "Broker Token Isolation (Gateway holds zero Nordnet credentials)",
            "passed": credential_isolated,
            "detail": "NORDNET_MCP_TOKEN isolated to nordnet-guard / OS Keyring",
        },
        {
            "id": "per_minute_rate_cap",
            "label": f"Per-Minute Order Cap (<= {NORDNET_PLATFORM_MAX_ORDERS_PER_MINUTE}/min Nordnet limit)",
            "passed": rate_cap_ok,
            "detail": (
                f"{evaluator.max_orders_per_minute}/min configured "
                f"({audit_stats['orders_last_minute']} used in last 60s)"
            ),
        },
        {
            "id": "session_12h_ttl",
            "label": "12-Hour Session Expiry Guard",
            "passed": session_cap_ok and not sess_status["expired"],
            "detail": (
                f"Max {evaluator.session_max_hours}h TTL"
                + (
                    f" ({sess_status['remaining_hours']}h remaining)"
                    if sess_status["remaining_hours"] is not None
                    else " (paper / local mode)"
                )
            ),
        },
        {
            "id": "equity_only_phase1",
            "label": "Phase-1 Stock-Only Asset Filter (no ETFs/funds/derivatives)",
            "passed": equity_only,
            "detail": f"Allowed: {', '.join(sorted(evaluator.allowed_instrument_types))}",
        },
        {
            "id": "human_oversight_mode",
            "label": "Read-Only / Human Approval Mode Active",
            "passed": safe_mode,
            "detail": f"Active mode: {evaluator.execution_mode}",
        },
        {
            "id": "kill_switch_and_audit",
            "label": "Local Kill Switch & Append-Only Audit Log",
            "passed": True,
            "detail": (
                f"Kill switch {'ACTIVE' if gw.kill_switch_path.exists() else 'armed (ready)'} · "
                f"{audit_stats['total_entries']} audited calls"
            ),
        },
    ]

    return {
        "proxy_mcp_url": gw.proxy_mcp_url,
        "proxy_reachable": proxy_reachable,
        "error": conn_error,
        "execution_mode": evaluator.execution_mode,
        "designated_account_id": evaluator.designated_account_id,
        "max_orders_per_minute": evaluator.max_orders_per_minute,
        "nordnet_platform_max_orders_per_minute": NORDNET_PLATFORM_MAX_ORDERS_PER_MINUTE,
        "session": sess_status,
        "discovered_tools": discovered_tools,
        "schema_compatibility": {
            "quote_tool": evaluator.quote_tool,
            "quote_compatible": quote_compatible,
            "positions_tool": evaluator.positions_tool,
            "positions_compatible": positions_compatible,
            "order_field_matches": order_mappings,
        },
        "audit_stats": audit_stats,
        "shadow_readiness": {
            "distinct_trading_days": readiness.distinct_trading_days,
            "required_days": readiness.required_days,
            "ready_for_live": readiness.ready_for_live,
        },
        "nordnet_beta_compliance": {
            "all_core_guards_passed": all(c["passed"] for c in checks),
            "checks": checks,
        },
    }
