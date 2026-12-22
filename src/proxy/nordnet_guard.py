"""Fail-closed FastMCP policy proxy in front of Nordnet MCP (or paper-trading MCP).

Only this process holds NORDNET_MCP_TOKEN. Supports shadow, guarded_approval (default),
and opt-in direct_llm modes configured via read-only config/policy.yaml.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import yaml
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server import create_proxy
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.providers.proxy import ProxyClient

from src.proxy.policy_eval import PolicyEvaluator

POLICY_PATH = Path(os.environ.get("POLICY_PATH", "/config/policy.yaml"))
AUDIT_PATH = Path(os.environ.get("AUDIT_PATH", "/data/audit.jsonl"))
UPSTREAM_URL = os.environ["NORDNET_MCP_URL"]
UPSTREAM_TOKEN = os.environ["NORDNET_MCP_TOKEN"]


class TradingPolicyMiddleware(Middleware):
    def __init__(self, policy: dict) -> None:
        self.evaluator = PolicyEvaluator(policy)
        self._lock = asyncio.Lock()

    def _audit(self, decision: str, tool: str, args: dict, reason: str = "") -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "execution_mode": self.evaluator.execution_mode,
            "decision": decision,
            "tool": tool,
            "args": args,
            "reason": reason,
        }
        AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _orders_today(self) -> int:
        if not AUDIT_PATH.exists():
            return 0
        today = datetime.now(timezone.utc).date().isoformat()
        count = 0
        with AUDIT_PATH.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                row = json.loads(line)
                if row.get("decision") in {"FORWARD_ORDER", "FORWARD_DIRECT_ORDER"} and row.get(
                    "ts", ""
                ).startswith(today):
                    count += 1
        return count

    async def on_list_tools(self, context: MiddlewareContext, call_next):
        tools = await call_next(context)
        return [t for t in tools if t.name in self.evaluator.allowed_tools]

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        name = context.message.name
        args = context.message.arguments or {}

        if name in self.evaluator.read_tools:
            decision = self.evaluator.evaluate(name, args)
            self._audit(decision.code, name, args, decision.reason)
            return await call_next(context)

        async with self._lock:
            decision = self.evaluator.evaluate(
                name,
                args,
                orders_today=self._orders_today(),
            )
            self._audit(decision.code, name, args, decision.reason)
            if not decision.allowed:
                raise ToolError(f"Blocked by policy [{decision.execution_mode}]: {decision.reason}")

            # TODO (Phase 1): In guarded_approval mode, query upstream get_quote via
            # ProxyClient to enforce max_price_deviation_pct and deduplicate idempotency keys.
            return await call_next(context)


def build_proxy():
    policy = yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8"))
    transport = StreamableHttpTransport(
        UPSTREAM_URL,
        headers={"Authorization": f"Bearer {UPSTREAM_TOKEN}"},
    )
    backend = ProxyClient(transport, forward_incoming_headers=False)
    proxy = create_proxy(backend, name="nordnet-guard")
    proxy.add_middleware(TradingPolicyMiddleware(policy))
    return proxy


if __name__ == "__main__":
    proxy = build_proxy()
    transport_mode = os.environ.get("PROXY_TRANSPORT", "stdio")
    if transport_mode == "http":
        host = os.environ.get("PROXY_HOST", "127.0.0.1")
        port = int(os.environ.get("PROXY_PORT", "8001"))
        proxy.run(transport="http", host=host, port=port)
    else:
        proxy.run()
