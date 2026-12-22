"""Honest Outcome Ledger (SQLite) inspired by naimkatiman/tradeclaw.

Records every signal, exclusion, veto, shadow fill, and live trade tagged by
execution_mode ('shadow', 'guarded_approval', or 'direct_llm'). Calculates
modeled Nordnet brokerage fees, slippage, net NOK PnL, R-multiples, win rate,
net expectancy, and max drawdown without dropping losing or excluded rows.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

ExecutionMode = Literal["shadow", "guarded_approval", "direct_llm"]
OutcomeStatus = Literal["OPEN", "CLOSED", "VETOED", "EXCLUDED", "SHADOW", "ABORTED", "DENIED"]
FeeClass = Literal["mini", "normal"]

# Nordnet Norway Nordic equity fee schedule (checked Dec 2026):
# - Mini:   0.15% commission, minimum 29 NOK per side (break-even vs % at 19,333 NOK)
# - Normal: 0.049% commission, minimum 79 NOK per side
NORDNET_FEE_SCHEDULE: dict[str, tuple[float, float]] = {
    "mini": (0.0015, 29.0),
    "normal": (0.00049, 79.0),
}

LEDGER_COLUMNS: list[str] = [
    "id",
    "entry_id",
    "recorded_at",
    "run_id",
    "execution_mode",
    "strategy_id",
    "model_provider",
    "model_name",
    "ticker",
    "side",
    "status",
    "reason",
    "quantity",
    "entry_price",
    "planned_stop",
    "exit_price",
    "closed_at",
    "gross_pnl_nok",
    "modeled_costs_nok",
    "net_pnl_nok",
    "gross_r",
    "cost_r",
    "net_r",
    "provenance_sha256",
]


def compute_nordnet_fee_nok(notional_nok: float, fee_class: FeeClass = "mini") -> float:
    if notional_nok <= 0:
        return 0.0
    rate, min_fee = NORDNET_FEE_SCHEDULE[fee_class]
    return round(max(min_fee, notional_nok * rate), 2)


def compute_round_trip_cost_nok(
    entry_notional_nok: float,
    exit_notional_nok: float,
    *,
    fee_class: FeeClass = "mini",
    slippage_bps_per_side: float = 5.0,
) -> float:
    entry_fee = compute_nordnet_fee_nok(entry_notional_nok, fee_class)
    exit_fee = compute_nordnet_fee_nok(exit_notional_nok, fee_class)
    slip_rate = slippage_bps_per_side / 10_000.0
    slippage = (entry_notional_nok + exit_notional_nok) * slip_rate
    return round(entry_fee + exit_fee + slippage, 2)


def compute_provenance_hash(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class LedgerSummary:
    execution_mode: str
    total_rows: int
    closed_trades: int
    open_positions: int
    vetoed_count: int
    excluded_count: int
    denied_or_aborted_count: int
    win_rate_pct: float | None
    total_gross_pnl_nok: float
    total_modeled_costs_nok: float
    total_net_pnl_nok: float
    avg_net_r: float | None
    max_drawdown_nok: float
    shadow_count: int = 0


class HonestOutcomeLedger:
    def __init__(
        self,
        db_path: Path,
        *,
        fee_class: FeeClass = "mini",
        slippage_bps_per_side: float = 5.0,
    ) -> None:
        self.db_path = db_path
        self.fee_class = fee_class
        self.slippage_bps_per_side = slippage_bps_per_side
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS outcome_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT UNIQUE NOT NULL,
                    recorded_at TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    model_provider TEXT,
                    model_name TEXT,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT,
                    quantity INTEGER,
                    entry_price REAL,
                    planned_stop REAL,
                    exit_price REAL,
                    closed_at TEXT,
                    gross_pnl_nok REAL,
                    modeled_costs_nok REAL,
                    net_pnl_nok REAL,
                    gross_r REAL,
                    cost_r REAL,
                    net_r REAL,
                    provenance_sha256 TEXT NOT NULL
                )
                """
            )

    def record_event(
        self,
        *,
        entry_id: str,
        run_id: str,
        execution_mode: ExecutionMode,
        strategy_id: str,
        ticker: str,
        side: str,
        status: OutcomeStatus,
        reason: str = "",
        model_provider: str | None = None,
        model_name: str | None = None,
        quantity: int | None = None,
        entry_price: float | None = None,
        planned_stop: float | None = None,
        provenance_payload: dict | None = None,
    ) -> None:
        now_iso = datetime.now(UTC).isoformat()
        prov_hash = compute_provenance_hash(
            provenance_payload
            or {
                "entry_id": entry_id,
                "run_id": run_id,
                "ticker": ticker,
                "side": side,
                "status": status,
                "reason": reason,
            }
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO outcome_ledger (
                    entry_id, recorded_at, run_id, execution_mode, strategy_id,
                    model_provider, model_name, ticker, side, status, reason,
                    quantity, entry_price, planned_stop, provenance_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    now_iso,
                    run_id,
                    execution_mode,
                    strategy_id,
                    model_provider,
                    model_name,
                    ticker.upper(),
                    side.upper(),
                    status,
                    reason,
                    quantity,
                    entry_price,
                    planned_stop,
                    prov_hash,
                ),
            )

    def close_position(
        self,
        *,
        entry_id: str,
        exit_price: float,
        actual_fees_nok: float | None = None,
        closed_at: str | None = None,
    ) -> None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM outcome_ledger WHERE entry_id = ?",
                (entry_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Ledger entry not found: {entry_id}")
            if row["quantity"] is None or row["entry_price"] is None:
                raise ValueError(f"Ledger entry {entry_id} lacks quantity or entry_price.")

            qty = int(row["quantity"])
            entry_price = float(row["entry_price"])
            side = str(row["side"]).upper()
            direction = 1.0 if side == "BUY" else -1.0

            gross_pnl = round((exit_price - entry_price) * qty * direction, 2)
            if actual_fees_nok is not None:
                costs = round(actual_fees_nok, 2)
            else:
                costs = compute_round_trip_cost_nok(
                    entry_price * qty,
                    exit_price * qty,
                    fee_class=self.fee_class,
                    slippage_bps_per_side=self.slippage_bps_per_side,
                )
            net_pnl = round(gross_pnl - costs, 2)

            gross_r = cost_r = net_r = None
            planned_stop = row["planned_stop"]
            if planned_stop is not None:
                risk_per_share = abs(entry_price - float(planned_stop))
                total_risk = risk_per_share * qty
                if total_risk > 0:
                    gross_r = round(gross_pnl / total_risk, 4)
                    cost_r = round(costs / total_risk, 4)
                    net_r = round(net_pnl / total_risk, 4)

            conn.execute(
                """
                UPDATE outcome_ledger
                SET status = 'CLOSED',
                    exit_price = ?,
                    closed_at = ?,
                    gross_pnl_nok = ?,
                    modeled_costs_nok = ?,
                    net_pnl_nok = ?,
                    gross_r = ?,
                    cost_r = ?,
                    net_r = ?
                WHERE entry_id = ?
                """,
                (
                    exit_price,
                    closed_at or datetime.now(UTC).isoformat(),
                    gross_pnl,
                    costs,
                    net_pnl,
                    gross_r,
                    cost_r,
                    net_r,
                    entry_id,
                ),
            )

    def summarize(self, execution_mode: str | None = None) -> LedgerSummary:
        query = "SELECT * FROM outcome_ledger"
        params: tuple = ()
        if execution_mode:
            query += " WHERE execution_mode = ?"
            params = (execution_mode,)
        query += " ORDER BY id ASC"

        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()

        closed = [r for r in rows if r["status"] == "CLOSED"]
        open_pos = sum(1 for r in rows if r["status"] == "OPEN")
        vetoed = sum(1 for r in rows if r["status"] == "VETOED")
        excluded = sum(1 for r in rows if r["status"] == "EXCLUDED")
        denied_aborted = sum(1 for r in rows if r["status"] in {"DENIED", "ABORTED"})
        shadow_count = sum(1 for r in rows if r["status"] == "SHADOW")

        gross_total = round(sum(float(r["gross_pnl_nok"] or 0.0) for r in closed), 2)
        costs_total = round(sum(float(r["modeled_costs_nok"] or 0.0) for r in closed), 2)
        net_total = round(sum(float(r["net_pnl_nok"] or 0.0) for r in closed), 2)

        win_rate = None
        if closed:
            wins = sum(1 for r in closed if float(r["net_pnl_nok"] or 0.0) > 0)
            win_rate = round((wins / len(closed)) * 100.0, 2)

        r_values = [float(r["net_r"]) for r in closed if r["net_r"] is not None]
        avg_net_r = round(sum(r_values) / len(r_values), 4) if r_values else None

        equity = 0.0
        peak = 0.0
        max_dd = 0.0
        for r in closed:
            equity += float(r["net_pnl_nok"] or 0.0)
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)

        return LedgerSummary(
            execution_mode=execution_mode or "ALL",
            total_rows=len(rows),
            closed_trades=len(closed),
            open_positions=open_pos,
            vetoed_count=vetoed,
            excluded_count=excluded,
            denied_or_aborted_count=denied_aborted,
            win_rate_pct=win_rate,
            total_gross_pnl_nok=gross_total,
            total_modeled_costs_nok=costs_total,
            total_net_pnl_nok=net_total,
            avg_net_r=avg_net_r,
            max_drawdown_nok=round(max_dd, 2),
            shadow_count=shadow_count,
        )

    def list_rows(self, limit: int = 100, execution_mode: str | None = None) -> list[dict]:
        query = "SELECT * FROM outcome_ledger"
        params: list = []
        if execution_mode:
            query += " WHERE execution_mode = ?"
            params.append(execution_mode)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(query, tuple(params)).fetchall()]

    def export_csv(self, output_path: Path, *, execution_mode: str | None = None) -> Path:
        query = "SELECT * FROM outcome_ledger"
        params: tuple = ()
        if execution_mode:
            query += " WHERE execution_mode = ?"
            params = (execution_mode,)
        query += " ORDER BY id ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fieldnames = list(rows[0].keys()) if rows else LEDGER_COLUMNS
        tmp_path = output_path.parent / f".{output_path.name}.{os.getpid()}.tmp"
        try:
            with tmp_path.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=fieldnames)
                writer.writeheader()
                for r in rows:
                    writer.writerow(dict(r))
            os.replace(tmp_path, output_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return output_path

    def export_json(self, output_path: Path, *, execution_mode: str | None = None) -> Path:
        query = "SELECT * FROM outcome_ledger"
        params: tuple = ()
        if execution_mode:
            query += " WHERE execution_mode = ?"
            params = (execution_mode,)
        query += " ORDER BY id ASC"
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute(query, params).fetchall()]
        payload = {
            "execution_mode": execution_mode or "ALL",
            "summary": asdict(self.summarize(execution_mode=execution_mode)),
            "rows": rows,
        }
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = output_path.parent / f".{output_path.name}.{os.getpid()}.tmp"
        try:
            tmp_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, output_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return output_path
