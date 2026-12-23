"""Fail-closed FastMCP policy proxy in front of Nordnet MCP (or paper-trading MCP).

Only this process holds NORDNET_MCP_TOKEN. Supports shadow, guarded_approval (default),
and opt-in direct_llm modes configured via read-only config/policy.yaml.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server import create_proxy
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.providers.proxy import ProxyClient

from src.proxy.policy_eval import PolicyEvaluator

DEFAULT_POLICY_PATH = Path("/config/policy.yaml")
DEFAULT_AUDIT_PATH = Path("/data/audit.jsonl")
OSLO_TZ = ZoneInfo("Europe/Oslo")
QuoteFetcher = Callable[[str], Awaitable[Decimal | None]]
PositionFetcher = Callable[[str], Awaitable[Decimal | None]]


def _to_positive_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return dec


def _extract_price_from_payload(payload: Any) -> Decimal | None:
    if isinstance(payload, dict):
        for key in ("price", "last", "last_price", "mid"):
            if key in payload:
                dec = _to_positive_decimal(payload[key])
                if dec is not None:
                    return dec
        bid = _to_positive_decimal(payload.get("bid"))
        ask = _to_positive_decimal(payload.get("ask"))
        if bid is not None and ask is not None:
            return (bid + ask) / Decimal(2)
        return None
    return _to_positive_decimal(payload)


def extract_quote_price(result: Any) -> Decimal | None:
    """Extract a positive finite Decimal reference price from a FastMCP CallToolResult."""
    if result is None:
        return None

    for attr in ("data", "structured_content"):
        candidate = getattr(result, attr, None)
        if candidate is not None:
            price = _extract_price_from_payload(candidate)
            if price is not None:
                return price

    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if not text:
            continue
        try:
            decoded = json.loads(text)
        except (ValueError, TypeError):
            decoded = text
        price = _extract_price_from_payload(decoded)
        if price is not None:
            return price

    return None


def _extract_positions_list(result: Any) -> list[dict[str, Any]] | None:
    if result is None:
        return None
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
    return None


def extract_held_quantity(result: Any, ticker: str) -> Decimal | None:
    """Extract held share quantity (>= 0) for ticker from a get_positions CallToolResult."""
    items = _extract_positions_list(result)
    if items is None:
        return None
    wanted = ticker.strip().upper().removesuffix(".OL")
    for row in items:
        raw_sym = row.get("ticker") or row.get("symbol") or row.get("instrument_id")
        if raw_sym is None:
            continue
        sym = str(raw_sym).strip().upper().removesuffix(".OL")
        if sym != wanted:
            continue
        raw_qty = row.get("quantity") if row.get("quantity") is not None else row.get("qty", row.get("volume"))
        if raw_qty is None or isinstance(raw_qty, bool):
            return None
        try:
            dec = Decimal(str(raw_qty))
        except (InvalidOperation, ValueError, TypeError):
            return None
        return dec if dec.is_finite() else None
    return Decimal(0)


def _make_proxy_positions_fetcher(
    backend: ProxyClient,
    *,
    positions_tool: str = "get_positions",
) -> PositionFetcher:
    async def _fetch_held_qty(ticker: str) -> Decimal | None:
        try:
            async with backend.new() as client:
                result = await client.call_tool(positions_tool, {})
            if getattr(result, "is_error", False):
                return None
            return extract_held_quantity(result, ticker)
        except Exception:  # noqa: BLE001 - fail closed if position lookup fails
            return None

    return _fetch_held_qty


def _make_proxy_quote_fetcher(
    backend: ProxyClient,
    *,
    quote_tool: str = "get_quote",
    quote_ticker_arg: str = "ticker",
) -> QuoteFetcher:
    async def _fetch_quote(ticker: str) -> Decimal | None:
        try:
            async with backend.new() as client:
                result = await client.call_tool(quote_tool, {quote_ticker_arg: ticker})
            if getattr(result, "is_error", False):
                return None
            return extract_quote_price(result)
        except Exception:  # noqa: BLE001 - fail closed on any quote lookup error
            return None

    return _fetch_quote


class TradingPolicyMiddleware(Middleware):
    def __init__(
        self,
        policy: dict,
        *,
        policy_path: Path | None = None,
        audit_path: Path | None = None,
        backend: ProxyClient | None = None,
        quote_fetcher: QuoteFetcher | None = None,
        position_fetcher: PositionFetcher | None = None,
    ) -> None:
        self.evaluator = PolicyEvaluator(policy)
        self._policy_path = policy_path
        self._policy_mtime_ns: int = (
            policy_path.stat().st_mtime_ns
            if policy_path is not None and policy_path.exists()
            else -1
        )
        self._reload_error: str | None = None
        self._backend = backend
        self._custom_quote_fetcher = quote_fetcher
        self._custom_position_fetcher = position_fetcher
        self.audit_path = audit_path or Path(os.environ.get("AUDIT_PATH", str(DEFAULT_AUDIT_PATH)))
        self._lock = asyncio.Lock()
        self._session_started_at_env = os.environ.get("NORDNET_SESSION_STARTED_AT", "").strip()
        self._quote_fetcher: QuoteFetcher | None = None
        self._position_fetcher: PositionFetcher | None = None
        self._rebuild_fetchers()

    def _current_session_age_hours(self) -> float | None:
        raw = self._session_started_at_env or os.environ.get("NORDNET_SESSION_STARTED_AT", "").strip()
        if not raw and self._policy_path is not None:
            marker_env = os.environ.get("NORDCLAW_SETUP_MARKER", "").strip()
            marker = Path(marker_env) if marker_env else (self._policy_path.parent / "setup_complete.json")
            if marker.exists():
                try:
                    meta = json.loads(marker.read_text(encoding="utf-8"))
                    if isinstance(meta, dict) and meta.get("broker_mode") == "nordnet_mcp":
                        raw = str(meta.get("session_started_at") or "").strip()
                except (OSError, ValueError):
                    raw = ""
        if not raw:
            return None
        try:
            started = datetime.fromisoformat(raw)
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            delta = (datetime.now(UTC) - started.astimezone(UTC)).total_seconds() / 3600.0
            return max(0.0, delta)
        except ValueError:
            return None

    def _rebuild_fetchers(self) -> None:
        self._quote_fetcher = self._custom_quote_fetcher or (
            _make_proxy_quote_fetcher(
                self._backend,
                quote_tool=self.evaluator.quote_tool,
                quote_ticker_arg=self.evaluator.quote_ticker_arg,
            )
            if self._backend is not None
            else None
        )
        self._position_fetcher = self._custom_position_fetcher or (
            _make_proxy_positions_fetcher(
                self._backend,
                positions_tool=self.evaluator.positions_tool,
            )
            if self._backend is not None and self.evaluator.positions_tool in self.evaluator.read_tools
            else None
        )

    def _ensure_fresh_policy(self) -> None:
        """Reload policy.yaml on mtime change; fail closed if file vanishes or becomes invalid."""
        if self._policy_path is None:
            return
        if not self._policy_path.exists():
            self._reload_error = "policy_file_missing"
            return
        try:
            stat = self._policy_path.stat()
        except OSError as exc:
            self._reload_error = f"policy_stat_error:{type(exc).__name__}"
            return
        if stat.st_mtime_ns == self._policy_mtime_ns and self._reload_error is None:
            return
        try:
            loaded = yaml.safe_load(self._policy_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise TypeError("policy.yaml root must be a mapping")
            self.evaluator = PolicyEvaluator(loaded)
            self._policy_mtime_ns = stat.st_mtime_ns
            self._reload_error = None
            self._rebuild_fetchers()
        except Exception as exc:  # noqa: BLE001 - fail closed on invalid runtime policy update
            self._reload_error = f"policy_reload_failed:{type(exc).__name__}"

    def _audit(
        self,
        decision: str,
        tool: str,
        args: dict,
        reason: str = "",
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "execution_mode": self.evaluator.execution_mode,
            "decision": decision,
            "tool": tool,
            "args": args,
            "reason": reason,
        }
        idem_key = self.evaluator.extract_idempotency_key(args)
        if idem_key:
            entry["idempotency_key"] = idem_key
        if extra:
            entry.update(extra)
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _scan_audit(self) -> tuple[int, int, set[str]]:
        if not self.audit_path.exists():
            return 0, 0, set()
        now_utc = datetime.now(UTC)
        today_oslo = now_utc.astimezone(OSLO_TZ).date()
        orders_today = 0
        orders_last_minute = 0
        seen_keys: set[str] = set()
        with self.audit_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                row = json.loads(line)
                decision = row.get("decision")
                if decision not in {"FORWARD_ORDER", "FORWARD_DIRECT_ORDER"}:
                    continue
                row_args = row.get("args") or {}
                is_same_day = False
                raw_ts = str(row.get("ts", ""))
                if raw_ts:
                    try:
                        parsed_ts = datetime.fromisoformat(raw_ts)
                        if parsed_ts.tzinfo is None:
                            parsed_ts = parsed_ts.replace(tzinfo=UTC)
                        is_same_day = parsed_ts.astimezone(OSLO_TZ).date() == today_oslo
                        age_sec = (now_utc - parsed_ts.astimezone(UTC)).total_seconds()
                        if 0.0 <= age_sec <= 60.0:
                            orders_last_minute += 1
                    except ValueError:
                        is_same_day = raw_ts.startswith(today_oslo.isoformat())
                # Verified position-closing SELL exits in guarded_approval do not consume BUY quota.
                if is_same_day and not (
                    decision == "FORWARD_ORDER"
                    and self.evaluator.extract_side(row_args) == "SELL"
                    and row.get("reason") == "passed_guarded_sell_exit"
                ):
                    orders_today += 1
                key = row.get("idempotency_key")
                if key is None:
                    key = self.evaluator.extract_idempotency_key(row_args)
                if key is not None and str(key).strip():
                    seen_keys.add(str(key).strip())
        return orders_today, orders_last_minute, seen_keys

    async def on_list_tools(self, context: MiddlewareContext, call_next):
        self._ensure_fresh_policy()
        if self._reload_error is not None:
            return []
        tools = await call_next(context)
        return [t for t in tools if t.name in self.evaluator.allowed_tools]

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        self._ensure_fresh_policy()
        name = context.message.name
        args = dict(context.message.arguments or {})

        if self._reload_error is not None:
            self._audit("DENY", name, args, self._reload_error)
            raise ToolError(f"Blocked by policy [reload_error]: {self._reload_error}")

        if name not in self.evaluator.allowed_tools:
            decision = self.evaluator.evaluate(name, args)
            self._audit(decision.code, name, args, decision.reason)
            raise ToolError(f"Blocked by policy [{decision.execution_mode}]: {decision.reason}")

        if name in self.evaluator.read_tools:
            decision = self.evaluator.evaluate(name, args)
            self._audit(decision.code, name, args, decision.reason)
            return await call_next(context)

        async with self._lock:
            self._ensure_fresh_policy()
            if self._reload_error is not None:
                self._audit("DENY", name, args, self._reload_error)
                raise ToolError(f"Blocked by policy [reload_error]: {self._reload_error}")

            orders_today, orders_last_minute, seen_keys = self._scan_audit()
            session_age_hours = self._current_session_age_hours()
            side = self.evaluator.extract_side(args)
            ticker = self.evaluator.extract_ticker(args) or ""
            held_qty: Decimal | None = None
            if (
                self.evaluator.execution_mode == "guarded_approval"
                and side == "SELL"
                and ticker
                and self._position_fetcher is not None
            ):
                held_qty = await self._position_fetcher(ticker)

            pre = self.evaluator.evaluate(
                name,
                args,
                orders_today=orders_today,
                orders_last_minute=orders_last_minute,
                session_age_hours=session_age_hours,
                seen_idempotency_keys=seen_keys,
                enforce_price_band=False,
                held_quantity=held_qty,
            )
            direct_needs_quote = (
                self.evaluator.execution_mode == "direct_llm"
                and self.evaluator.direct_max_order_nok is not None
                and self.evaluator.resolve_arg(args, "price") is None
                and pre.reason == "price_required_for_direct_cap_check"
                and bool(ticker)
                and self._quote_fetcher is not None
            )
            if not pre.allowed and not direct_needs_quote:
                self._audit(pre.code, name, args, pre.reason)
                raise ToolError(f"Blocked by policy [{pre.execution_mode}]: {pre.reason}")

            extra: dict[str, Any] | None = None
            if self.evaluator.execution_mode == "guarded_approval":
                ref_price = (
                    await self._quote_fetcher(ticker)
                    if self._quote_fetcher is not None and ticker
                    else None
                )
                decision = self.evaluator.evaluate(
                    name,
                    args,
                    orders_today=orders_today,
                    orders_last_minute=orders_last_minute,
                    session_age_hours=session_age_hours,
                    seen_idempotency_keys=seen_keys,
                    reference_price=ref_price,
                    enforce_price_band=True,
                    held_quantity=held_qty,
                )
                extra = {"reference_price": str(ref_price) if ref_price is not None else None}
                if held_qty is not None:
                    extra["held_quantity"] = str(held_qty)
                if not decision.allowed:
                    self._audit(decision.code, name, args, decision.reason, extra=extra)
                    raise ToolError(
                        f"Blocked by policy [{decision.execution_mode}]: {decision.reason}"
                    )
            elif direct_needs_quote:
                assert self._quote_fetcher is not None
                ref_price = await self._quote_fetcher(ticker)
                decision = self.evaluator.evaluate(
                    name,
                    args,
                    orders_today=orders_today,
                    orders_last_minute=orders_last_minute,
                    session_age_hours=session_age_hours,
                    seen_idempotency_keys=seen_keys,
                    reference_price=ref_price,
                )
                extra = {
                    "reference_price": str(ref_price) if ref_price is not None else None,
                    "notional_estimated_from_quote": True,
                }
                if not decision.allowed:
                    self._audit(decision.code, name, args, decision.reason, extra=extra)
                    raise ToolError(
                        f"Blocked by policy [{decision.execution_mode}]: {decision.reason}"
                    )
            else:
                decision = pre

            self._audit(decision.code, name, args, decision.reason, extra=extra)
            try:
                return await call_next(context)
            except Exception as exc:
                err_txt = str(exc).lower()
                if any(tok in err_txt for tok in ("401", "403", "unauthorized", "session expired")):
                    self._audit("DENY", name, args, "upstream_nordnet_auth_or_12h_session_expired")
                raise


def create_guarded_proxy(
    policy: dict,
    backend: ProxyClient,
    *,
    audit_path: Path,
    policy_path: Path | None = None,
    quote_fetcher: QuoteFetcher | None = None,
    position_fetcher: PositionFetcher | None = None,
    name: str = "nordnet-guard",
):
    proxy = create_proxy(backend, name=name)
    proxy.add_middleware(
        TradingPolicyMiddleware(
            policy,
            policy_path=policy_path,
            audit_path=audit_path,
            backend=backend,
            quote_fetcher=quote_fetcher,
            position_fetcher=position_fetcher,
        )
    )
    return proxy


def build_proxy():
    policy_path = Path(os.environ.get("POLICY_PATH", str(DEFAULT_POLICY_PATH)))
    audit_path = Path(os.environ.get("AUDIT_PATH", str(DEFAULT_AUDIT_PATH)))
    upstream_url = os.environ["NORDNET_MCP_URL"]
    upstream_token = os.environ["NORDNET_MCP_TOKEN"]

    policy = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    transport = StreamableHttpTransport(
        upstream_url,
        headers={"Authorization": f"Bearer {upstream_token}"},
    )
    backend = ProxyClient(transport, forward_incoming_headers=False)
    return create_guarded_proxy(policy, backend, audit_path=audit_path, policy_path=policy_path)


def main() -> None:
    proxy = build_proxy()
    transport_mode = os.environ.get("PROXY_TRANSPORT", "stdio")
    if transport_mode == "http":
        host = os.environ.get("PROXY_HOST", "127.0.0.1")
        port = int(os.environ.get("PROXY_PORT", "8001"))
        proxy.run(transport="http", host=host, port=port)
    else:
        proxy.run()


if __name__ == "__main__":
    main()
