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
from typing import Any, Literal

ExecutionMode = Literal["shadow", "guarded_approval", "direct_llm"]
OutcomeStatus = Literal[
    "PENDING_APPROVAL",
    "OPEN",
    "CLOSED",
    "VETOED",
    "EXCLUDED",
    "SHADOW",
    "ABORTED",
    "DENIED",
]
FeeClass = Literal["mini", "normal", "bonus", "vip", "student", "zero"]

# Nordnet Norway Nordic equity fee schedule (Oslo Børs / Nordic markets):
# - Mini:    0.15% commission, minimum 29 NOK per side (break-even vs % at 19,333 NOK)
# - Normal:  0.049% commission, minimum 79 NOK per side (0-15 trades/mo; cheaper than Mini > 52,667 NOK)
# - Bonus:   0.040% commission, minimum 69 NOK per side (16-30 trades/mo; cheaper than Mini > 46,000 NOK)
# - VIP:     0.035% commission, minimum 39 NOK per side (31+ trades/mo; cheaper than Mini > 26,000 NOK)
# - Student: 0.15% commission, minimum 1 NOK per side (eligible students under 25)
# - Zero:    0.00% commission, 0 NOK minimum (slippage-only baseline)
NORDNET_FEE_SCHEDULE: dict[str, tuple[float, float]] = {
    "mini": (0.0015, 29.0),
    "normal": (0.00049, 79.0),
    "bonus": (0.0004, 69.0),
    "vip": (0.00035, 39.0),
    "student": (0.0015, 1.0),
    "zero": (0.0, 0.0),
}

NORDNET_FEE_METADATA: dict[str, dict[str, str]] = {
    "mini": {
        "label": "Nordnet Mini (0.15%, min 29 NOK)",
        "description": "Best for smaller tickets up to ~52,667 NOK; must be selected manually.",
    },
    "normal": {
        "label": "Nordnet Normal (0.049%, min 79 NOK)",
        "description": "Default tier (0-15 trades/mo). Cheaper than Mini above ~52,667 NOK.",
    },
    "bonus": {
        "label": "Nordnet Bonus (0.040%, min 69 NOK)",
        "description": "Active tier (16-30 trades/mo). Cheaper than Mini above ~46,000 NOK.",
    },
    "vip": {
        "label": "Nordnet VIP (0.035%, min 39 NOK)",
        "description": "High-activity tier (31+ trades/mo). Cheaper than Mini above ~26,000 NOK.",
    },
    "student": {
        "label": "Nordnet Student (0.15%, min 1 NOK)",
        "description": "Eligible students under 25; removes minimum-fee drag on small orders.",
    },
    "zero": {
        "label": "Zero Commission (0%, 0 NOK)",
        "description": "Slippage-only baseline for measuring pure brokerage fee impact.",
    },
}

STANDARD_NORDNET_TIERS: tuple[FeeClass, ...] = ("mini", "normal", "bonus", "vip")


def normalize_fee_class(value: str | None, *, default: FeeClass = "mini") -> FeeClass:
    if value is None or not str(value).strip():
        return default
    cleaned = str(value).strip().lower()
    if cleaned not in NORDNET_FEE_SCHEDULE:
        valid = ", ".join(NORDNET_FEE_SCHEDULE.keys())
        raise ValueError(f"Unsupported fee_class {value!r}; expected one of: {valid}")
    return cleaned  # type: ignore[return-value]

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


@dataclass(frozen=True)
class FeeImpactEstimate:
    fee_class: FeeClass
    label: str
    description: str
    order_nok: float
    rate_pct: float
    min_fee_nok: float
    min_fee_breakeven_nok: float
    one_way_fee_nok: float
    round_trip_fee_nok: float
    round_trip_slippage_nok: float
    round_trip_total_cost_nok: float
    breakeven_move_pct: float
    cost_r: float | None
    min_fee_binding: bool
    high_drag_warning: bool


def estimate_fee_impact(
    order_nok: float,
    *,
    fee_class: FeeClass = "mini",
    slippage_bps_per_side: float = 5.0,
    planned_risk_nok: float | None = 300.0,
) -> FeeImpactEstimate:
    """Compute one-way/round-trip cost, break-even %, and R-drag for an order size."""
    fc = normalize_fee_class(fee_class)
    notional = max(0.0, float(order_nok))
    slip_bps = max(0.0, float(slippage_bps_per_side))
    rate, min_fee = NORDNET_FEE_SCHEDULE[fc]
    meta = NORDNET_FEE_METADATA[fc]

    one_way_fee = compute_nordnet_fee_nok(notional, fc)
    rt_fee = round(one_way_fee * 2.0, 2)
    rt_slip = round(notional * 2.0 * (slip_bps / 10_000.0), 2)
    rt_total = compute_round_trip_cost_nok(
        notional,
        notional,
        fee_class=fc,
        slippage_bps_per_side=slip_bps,
    )
    breakeven_pct = round((rt_total / notional) * 100.0, 3) if notional > 0 else 0.0
    cost_r = (
        round(rt_total / float(planned_risk_nok), 4)
        if planned_risk_nok is not None and float(planned_risk_nok) > 0 and notional > 0
        else None
    )
    breakeven_nok = round(min_fee / rate, 2) if rate > 0 and min_fee > 0 else 0.0
    min_binding = bool(notional > 0 and min_fee > 0 and (notional * rate) < min_fee)
    high_drag = bool(
        notional > 0 and ((cost_r is not None and cost_r > 0.15) or breakeven_pct > 1.0)
    )
    return FeeImpactEstimate(
        fee_class=fc,
        label=meta["label"],
        description=meta["description"],
        order_nok=round(notional, 2),
        rate_pct=round(rate * 100.0, 4),
        min_fee_nok=min_fee,
        min_fee_breakeven_nok=breakeven_nok,
        one_way_fee_nok=one_way_fee,
        round_trip_fee_nok=rt_fee,
        round_trip_slippage_nok=rt_slip,
        round_trip_total_cost_nok=rt_total,
        breakeven_move_pct=breakeven_pct,
        cost_r=cost_r,
        min_fee_binding=min_binding,
        high_drag_warning=high_drag,
    )


def compare_fee_models(
    order_nok: float,
    *,
    active_fee_class: FeeClass = "mini",
    slippage_bps_per_side: float = 5.0,
    planned_risk_nok: float | None = 300.0,
) -> dict[str, Any]:
    """Compare all supported fee models side-by-side at a target order size."""
    active_fc = normalize_fee_class(active_fee_class)
    models = [
        estimate_fee_impact(
            order_nok,
            fee_class=fc,  # type: ignore[arg-type]
            slippage_bps_per_side=slippage_bps_per_side,
            planned_risk_nok=planned_risk_nok,
        )
        for fc in NORDNET_FEE_SCHEDULE
    ]
    by_class = {m.fee_class: m for m in models}
    active = by_class[active_fc]
    cheapest_std = min(
        (by_class[t] for t in STANDARD_NORDNET_TIERS),
        key=lambda m: (m.round_trip_total_cost_nok, m.min_fee_nok),
    )
    savings_vs_normal = round(
        by_class["normal"].round_trip_total_cost_nok - active.round_trip_total_cost_nok,
        2,
    )
    return {
        "order_nok": round(max(0.0, float(order_nok)), 2),
        "planned_risk_nok": planned_risk_nok,
        "slippage_bps_per_side": float(slippage_bps_per_side),
        "active_fee_class": active_fc,
        "active": asdict(active),
        "cheapest_standard_tier": cheapest_std.fee_class,
        "savings_vs_normal_nok": savings_vs_normal,
        "models": [asdict(m) for m in models],
    }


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
    pending_approval_count: int = 0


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
        pending_approval = sum(1 for r in rows if r["status"] == "PENDING_APPROVAL")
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
            pending_approval_count=pending_approval,
        )

    def list_pending_approvals(self, execution_mode: str | None = None) -> list[dict]:
        """Return BUY/SELL rows awaiting manual Nordnet approval."""
        query = "SELECT * FROM outcome_ledger WHERE status = 'PENDING_APPROVAL'"
        params: list[Any] = []
        if execution_mode:
            query += " AND execution_mode = ?"
            params.append(execution_mode)
        query += " ORDER BY id ASC"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(query, tuple(params)).fetchall()]

    def update_pending_status(
        self,
        *,
        entry_id: str,
        new_status: Literal["OPEN", "ABORTED"],
        reason: str = "",
        fill_price: float | None = None,
        filled_quantity: int | None = None,
    ) -> None:
        """Promote a PENDING_APPROVAL row to OPEN on fill confirmation, or mark ABORTED."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM outcome_ledger WHERE entry_id = ?",
                (entry_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Ledger entry not found: {entry_id}")
            if row["status"] != "PENDING_APPROVAL":
                return
            next_price = float(fill_price) if fill_price is not None and fill_price > 0 else row["entry_price"]
            next_qty = int(filled_quantity) if filled_quantity is not None and filled_quantity > 0 else row["quantity"]
            next_reason = reason or row["reason"]
            conn.execute(
                """
                UPDATE outcome_ledger
                SET status = ?, entry_price = ?, quantity = ?, reason = ?
                WHERE entry_id = ?
                """,
                (new_status, next_price, next_qty, next_reason, entry_id),
            )

    def list_open_positions(
        self,
        execution_mode: str | None = None,
        *,
        include_shadow: bool = False,
    ) -> list[dict]:
        """Return currently OPEN BUY rows (and optionally unclosed SHADOW BUY rows)."""
        statuses = "('OPEN', 'SHADOW')" if include_shadow else "('OPEN')"
        query = (
            f"SELECT * FROM outcome_ledger "
            f"WHERE status IN {statuses} AND side = 'BUY' "
            f"AND closed_at IS NULL AND quantity IS NOT NULL AND entry_price IS NOT NULL"
        )
        params: list[Any] = []
        if execution_mode:
            query += " AND execution_mode = ?"
            params.append(execution_mode)
        query += " ORDER BY id ASC"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(query, tuple(params)).fetchall()]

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
