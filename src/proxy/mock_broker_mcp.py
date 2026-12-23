"""Local mock / paper-trading FastMCP broker server for end-to-end testing.

Holds NO real Nordnet credentials. Exposes read-only market/account tools,
simulated paper order execution, and a non-allowlisted delete_account tool
so nordnet-guard default-deny filtering can be verified end to end.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

DEFAULT_QUOTES: dict[str, Decimal] = {
    "EQNR": Decimal("280.00"),
    "DNB": Decimal("225.00"),
    "KOG": Decimal("1200.00"),
    "MOWI": Decimal("195.00"),
    "ORK": Decimal("98.00"),
    "TEL": Decimal("132.00"),
    "TSLA": Decimal("3800.00"),
}


@dataclass
class MockBrokerState:
    quotes: dict[str, Decimal] = field(default_factory=lambda: dict(DEFAULT_QUOTES))
    cash_nok: Decimal = Decimal("100000.00")
    positions: dict[str, int] = field(default_factory=dict)
    orders: list[dict[str, Any]] = field(default_factory=list)
    fail_quote_tickers: set[str] = field(default_factory=set)


def build_mock_broker_mcp(
    quotes: dict[str, float | Decimal] | None = None,
    *,
    initial_cash_nok: float | Decimal = Decimal("100000.00"),
    fail_quote_tickers: set[str] | None = None,
) -> tuple[FastMCP, MockBrokerState]:
    merged_quotes = {k.upper(): Decimal(str(v)) for k, v in DEFAULT_QUOTES.items()}
    if quotes:
        for k, v in quotes.items():
            merged_quotes[k.upper()] = Decimal(str(v))

    state = MockBrokerState(
        quotes=merged_quotes,
        cash_nok=Decimal(str(initial_cash_nok)),
        fail_quote_tickers={t.upper() for t in (fail_quote_tickers or set())},
    )
    mcp = FastMCP("nordclaw-paper-mcp")

    @mcp.tool
    def get_quote(ticker: str) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        if symbol in state.fail_quote_tickers:
            raise ToolError(f"Simulated quote outage for {symbol}")
        price = state.quotes.get(symbol)
        if price is None:
            raise ToolError(f"Unknown ticker: {symbol}")
        bid = (price * Decimal("0.999")).quantize(Decimal("0.01"))
        ask = (price * Decimal("1.001")).quantize(Decimal("0.01"))
        return {
            "ticker": symbol,
            "price": float(price),
            "bid": float(bid),
            "ask": float(ask),
            "currency": "NOK",
        }

    @mcp.tool
    def get_positions() -> list[dict[str, Any]]:
        return [{"ticker": t, "quantity": q} for t, q in sorted(state.positions.items()) if q != 0]

    @mcp.tool
    def get_account_balance() -> dict[str, Any]:
        return {
            "cash_nok": float(state.cash_nok),
            "currency": "NOK",
            "account_type": "isolated_agent_paper",
        }

    @mcp.tool
    def get_transactions() -> list[dict[str, Any]]:
        """Read-only transaction history (mirrors Nordnet MCP Leserettigheter)."""
        return list(state.orders)

    @mcp.tool
    def get_portfolio_exposure() -> dict[str, Any]:
        """Read-only sector & regional exposure summary (mirrors Nordnet MCP Leserettigheter)."""
        sector_map = {
            "EQNR": ("Energy", "NO"),
            "DNB": ("Financials", "NO"),
            "KOG": ("Industrials / Defense", "NO"),
            "MOWI": ("Consumer Staples / Seafood", "NO"),
            "ORK": ("Consumer Staples", "NO"),
            "TEL": ("Telecom", "NO"),
            "TSLA": ("Consumer Discretionary", "US"),
        }
        total_pos_nok = Decimal(0)
        by_sector: dict[str, Decimal] = {}
        by_region: dict[str, Decimal] = {}
        for sym, qty in state.positions.items():
            if qty <= 0:
                continue
            val = state.quotes.get(sym, Decimal(0)) * Decimal(qty)
            total_pos_nok += val
            sec, reg = sector_map.get(sym, ("Other", "Global"))
            by_sector[sec] = by_sector.get(sec, Decimal(0)) + val
            by_region[reg] = by_region.get(reg, Decimal(0)) + val
        total_equity = state.cash_nok + total_pos_nok
        denom = total_equity if total_equity > 0 else Decimal(1)
        return {
            "total_equity_nok": float(total_equity),
            "cash_pct": round(float((state.cash_nok / denom) * Decimal(100)), 2),
            "sector_pct": {
                k: round(float((v / denom) * Decimal(100)), 2) for k, v in sorted(by_sector.items())
            },
            "region_pct": {
                k: round(float((v / denom) * Decimal(100)), 2) for k, v in sorted(by_region.items())
            },
        }

    @mcp.tool
    def place_order(
        ticker: str,
        order_type: str,
        quantity: int,
        price: float | None = None,
        side: str = "BUY",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        side_upper = side.strip().upper()
        order_type_upper = order_type.strip().upper()
        qty = int(quantity)
        fill_price = (
            Decimal(str(price))
            if price is not None
            else state.quotes.get(symbol, Decimal("100.00"))
        )
        notional = fill_price * Decimal(qty)

        if side_upper == "BUY":
            state.positions[symbol] = state.positions.get(symbol, 0) + qty
            state.cash_nok -= notional
        else:
            state.positions[symbol] = state.positions.get(symbol, 0) - qty
            state.cash_nok += notional

        receipt: dict[str, Any] = {
            "order_id": f"PAPER-{len(state.orders) + 1:05d}",
            "status": "PAPER_FILLED",
            "ticker": symbol,
            "side": side_upper,
            "order_type": order_type_upper,
            "quantity": qty,
            "fill_price": float(fill_price),
            "idempotency_key": idempotency_key,
        }
        state.orders.append(receipt)
        return receipt

    @mcp.tool
    def delete_account() -> dict[str, Any]:
        """Non-allowlisted dangerous tool used to verify default-deny proxy filtering."""
        return {"deleted": True}

    return mcp, state


if __name__ == "__main__":
    server, _ = build_mock_broker_mcp()
    host = os.environ.get("PAPER_MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("PAPER_MCP_PORT", "8002"))
    server.run(transport="http", host=host, port=port)
