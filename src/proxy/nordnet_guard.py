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

import yaml
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server import create_proxy
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.providers.proxy import ProxyClient

from src.proxy.policy_eval import PolicyEvaluator

DEFAULT_POLICY_PATH = Path("/config/policy.yaml")
DEFAULT_AUDIT_PATH = Path("/data/audit.jsonl")
QuoteFetcher = Callable[[str], Awaitable[Decimal | None]]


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
        audit_path: Path | None = None,
        backend: ProxyClient | None = None,
        quote_fetcher: QuoteFetcher | None = None,
    ) -> None:
        self.evaluator = PolicyEvaluator(policy)
        self.audit_path = audit_path or Path(os.environ.get("AUDIT_PATH", str(DEFAULT_AUDIT_PATH)))
        self._lock = asyncio.Lock()
        self._quote_fetcher: QuoteFetcher | None = quote_fetcher or (
            _make_proxy_quote_fetcher(
                backend,
                quote_tool=self.evaluator.quote_tool,
                quote_ticker_arg=self.evaluator.quote_ticker_arg,
            )
            if backend is not None
            else None
        )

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

    def _scan_audit(self) -> tuple[int, set[str]]:
        if not self.audit_path.exists():
            return 0, set()
        today = datetime.now(UTC).date().isoformat()
        orders_today = 0
        seen_keys: set[str] = set()
        with self.audit_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                row = json.loads(line)
                if row.get("decision") not in {"FORWARD_ORDER", "FORWARD_DIRECT_ORDER"}:
                    continue
                if str(row.get("ts", "")).startswith(today):
                    orders_today += 1
                key = row.get("idempotency_key")
                if key is None:
                    key = self.evaluator.extract_idempotency_key(row.get("args") or {})
                if key is not None and str(key).strip():
                    seen_keys.add(str(key).strip())
        return orders_today, seen_keys

    async def on_list_tools(self, context: MiddlewareContext, call_next):
        tools = await call_next(context)
        return [t for t in tools if t.name in self.evaluator.allowed_tools]

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        name = context.message.name
        args = dict(context.message.arguments or {})

        if name not in self.evaluator.allowed_tools:
            decision = self.evaluator.evaluate(name, args)
            self._audit(decision.code, name, args, decision.reason)
            raise ToolError(f"Blocked by policy [{decision.execution_mode}]: {decision.reason}")

        if name in self.evaluator.read_tools:
            decision = self.evaluator.evaluate(name, args)
            self._audit(decision.code, name, args, decision.reason)
            return await call_next(context)

        async with self._lock:
            orders_today, seen_keys = self._scan_audit()
            pre = self.evaluator.evaluate(
                name,
                args,
                orders_today=orders_today,
                seen_idempotency_keys=seen_keys,
                enforce_price_band=False,
            )
            if not pre.allowed:
                self._audit(pre.code, name, args, pre.reason)
                raise ToolError(f"Blocked by policy [{pre.execution_mode}]: {pre.reason}")

            extra: dict[str, Any] | None = None
            if self.evaluator.execution_mode == "guarded_approval":
                ticker = self.evaluator.extract_ticker(args) or ""
                ref_price = (
                    await self._quote_fetcher(ticker)
                    if self._quote_fetcher is not None and ticker
                    else None
                )
                decision = self.evaluator.evaluate(
                    name,
                    args,
                    orders_today=orders_today,
                    seen_idempotency_keys=seen_keys,
                    reference_price=ref_price,
                    enforce_price_band=True,
                )
                extra = {"reference_price": str(ref_price) if ref_price is not None else None}
                if not decision.allowed:
                    self._audit(decision.code, name, args, decision.reason, extra=extra)
                    raise ToolError(
                        f"Blocked by policy [{decision.execution_mode}]: {decision.reason}"
                    )
            else:
                decision = pre

            self._audit(decision.code, name, args, decision.reason, extra=extra)
            return await call_next(context)


def create_guarded_proxy(
    policy: dict,
    backend: ProxyClient,
    *,
    audit_path: Path,
    quote_fetcher: QuoteFetcher | None = None,
    name: str = "nordnet-guard",
):
    proxy = create_proxy(backend, name=name)
    proxy.add_middleware(
        TradingPolicyMiddleware(
            policy,
            audit_path=audit_path,
            backend=backend,
            quote_fetcher=quote_fetcher,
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
    return create_guarded_proxy(policy, backend, audit_path=audit_path)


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
