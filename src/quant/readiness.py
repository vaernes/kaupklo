"""Shadow mode cutover readiness evaluator (20-trading-day gate before live trading)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from src.quant.ledger import HonestOutcomeLedger


@dataclass(frozen=True)
class ShadowReadinessReport:
    distinct_trading_days: int
    required_days: int
    ready_for_live: bool
    total_shadow_rows: int
    closed_trades: int
    excluded_count: int
    vetoed_count: int
    total_net_pnl_nok: float
    total_modeled_costs_nok: float
    avg_net_r: float | None
    max_drawdown_nok: float
    blocking_reasons: list[str]
    warnings: list[str] = field(default_factory=list)


def evaluate_shadow_readiness(
    ledger: HonestOutcomeLedger,
    *,
    min_trading_days: int = 20,
    min_closed_trades: int = 0,
    require_positive_expectancy: bool = False,
    execution_modes: Sequence[str] = ("shadow",),
) -> ShadowReadinessReport:
    """Evaluate whether the ledger satisfies shadow-mode readiness before live cutover."""
    modes = tuple(m.strip().lower() for m in execution_modes if m.strip())
    if not modes:
        modes = ("shadow",)

    placeholders = ",".join("?" for _ in modes)
    with ledger._connect() as conn:
        distinct_row = conn.execute(
            f"""
            SELECT COUNT(DISTINCT SUBSTR(run_id, 1, 10)) AS days, COUNT(*) AS total
            FROM outcome_ledger
            WHERE execution_mode IN ({placeholders})
            """,
            modes,
        ).fetchone()
    distinct_days = int(distinct_row["days"] or 0) if distinct_row else 0
    total_rows = int(distinct_row["total"] or 0) if distinct_row else 0

    # Reuse ledger.summarize for the primary mode ("shadow" by default).
    summary = ledger.summarize(execution_mode=modes[0] if len(modes) == 1 else None)

    blocking: list[str] = []
    warnings: list[str] = []
    if distinct_days < min_trading_days:
        blocking.append(
            f"insufficient_shadow_days:{distinct_days}/{min_trading_days}"
        )
    if min_closed_trades > 0 and summary.closed_trades < min_closed_trades:
        blocking.append(
            f"insufficient_closed_trades:{summary.closed_trades}/{min_closed_trades}"
        )
    if summary.closed_trades == 0:
        warnings.append("no_closed_shadow_trades_yet")
    elif summary.total_net_pnl_nok <= 0:
        warnings.append(f"non_positive_net_pnl:{summary.total_net_pnl_nok:.2f}_nok")
        if require_positive_expectancy:
            blocking.append("non_positive_net_pnl_after_costs")
    if summary.avg_net_r is not None and summary.avg_net_r <= 0:
        warnings.append(f"non_positive_avg_net_r:{summary.avg_net_r:.4f}R")
        if require_positive_expectancy:
            blocking.append("non_positive_avg_net_r")

    return ShadowReadinessReport(
        distinct_trading_days=distinct_days,
        required_days=min_trading_days,
        ready_for_live=len(blocking) == 0,
        total_shadow_rows=total_rows,
        closed_trades=summary.closed_trades,
        excluded_count=summary.excluded_count,
        vetoed_count=summary.vetoed_count,
        total_net_pnl_nok=summary.total_net_pnl_nok,
        total_modeled_costs_nok=summary.total_modeled_costs_nok,
        avg_net_r=summary.avg_net_r,
        max_drawdown_nok=summary.max_drawdown_nok,
        blocking_reasons=blocking,
        warnings=warnings,
    )

