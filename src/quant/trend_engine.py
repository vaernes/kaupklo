"""Deterministic quantitative trend scoring, position sizing, and hard trailing-stop exits."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from src.quant.ingest import atomic_write_json, canonical_ticker
from src.quant.ledger import (
    ExecutionMode,
    HonestOutcomeLedger,
    compute_nordnet_fee_nok,
    compute_provenance_hash,
    compute_round_trip_cost_nok,
)
from src.quant.render_approval_chart import load_ohlcv


@dataclass(frozen=True)
class TrendSignal:
    ticker: str
    close: float
    sma50: float
    sma200: float
    atr14: float
    avg_turnover_20d: float
    composite_score: float
    eligible: bool
    rejection_reason: str | None = None


def add_core_indicators(df: pd.DataFrame) -> pd.DataFrame:
    out = df.sort_index().copy()
    out["SMA50"] = out["Close"].rolling(50).mean()
    out["SMA200"] = out["Close"].rolling(200).mean()

    prev_close = out["Close"].shift(1)
    tr = pd.concat(
        [
            out["High"] - out["Low"],
            (out["High"] - prev_close).abs(),
            (out["Low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["ATR14"] = tr.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    out["Turnover"] = out["Close"] * out["Volume"]
    out["AvgTurnover20"] = out["Turnover"].rolling(20).mean()
    return out


def score_buy_candidate(
    ticker: str,
    df: pd.DataFrame,
    min_daily_turnover_nok: float = 10_000_000.0,
    earnings_blackout: bool = False,
    min_composite_score: float = 0.0,
) -> TrendSignal:
    ind = add_core_indicators(df)
    if len(ind) < 200:
        raise ValueError(f"{ticker}: need at least 200 bars for SMA200 calculation.")

    latest = ind.iloc[-1]
    close = float(latest["Close"])
    sma50 = float(latest["SMA50"])
    sma200 = float(latest["SMA200"])
    atr14 = float(latest["ATR14"])
    avg_turnover = float(latest["AvgTurnover20"])

    if any(np.isnan(v) for v in (close, sma50, sma200, atr14, avg_turnover)):
        return TrendSignal(ticker, close, sma50, sma200, atr14, avg_turnover, -999.0, False, "nan_indicators")
    if earnings_blackout:
        return TrendSignal(ticker, close, sma50, sma200, atr14, avg_turnover, -999.0, False, "earnings_blackout")
    if close <= sma200:
        return TrendSignal(ticker, close, sma50, sma200, atr14, avg_turnover, -999.0, False, "below_sma200")
    if avg_turnover < min_daily_turnover_nok:
        return TrendSignal(ticker, close, sma50, sma200, atr14, avg_turnover, -999.0, False, "below_liquidity_floor")

    lookback_126 = min(126, len(ind) - 1)
    mom_6m = (close / float(ind["Close"].iloc[-1 - lookback_126])) - 1.0
    ma_spread = (sma50 / sma200) - 1.0
    atr_pct = atr14 / close
    composite = round((mom_6m * 2.0) + (ma_spread * 3.0) - (atr_pct * 4.0), 4)

    if composite <= min_composite_score:
        return TrendSignal(
            ticker=ticker,
            close=close,
            sma50=sma50,
            sma200=sma200,
            atr14=atr14,
            avg_turnover_20d=avg_turnover,
            composite_score=composite,
            eligible=False,
            rejection_reason="non_positive_momentum",
        )

    return TrendSignal(
        ticker=ticker,
        close=close,
        sma50=sma50,
        sma200=sma200,
        atr14=atr14,
        avg_turnover_20d=avg_turnover,
        composite_score=composite,
        eligible=True,
    )


def check_mandatory_exit(
    df: pd.DataFrame,
    entry_date: str,
    atr_mult: float = 2.5,
) -> tuple[bool, str | None, float]:
    """Return (should_exit, reason, active_trailing_stop). Bypasses LLM veto in guarded_approval."""
    ind = add_core_indicators(df)
    since_entry = ind.loc[ind.index >= pd.Timestamp(entry_date)]
    if since_entry.empty:
        raise ValueError(f"No market bars found on or after entry_date={entry_date}")

    raw_stop = since_entry["Close"].cummax() - atr_mult * since_entry["ATR14"]
    ratcheted_stop = raw_stop.cummax()

    latest_close = float(since_entry["Close"].iloc[-1])
    latest_sma50 = float(since_entry["SMA50"].iloc[-1])
    latest_stop = float(ratcheted_stop.iloc[-1])

    if latest_close < latest_stop:
        return True, f"trailing_stop_breach ({latest_close:.2f} < {latest_stop:.2f})", latest_stop
    if latest_close < latest_sma50:
        return True, f"below_sma50 ({latest_close:.2f} < {latest_sma50:.2f})", latest_stop
    return False, None, latest_stop


def compute_order_quantity(
    price: float,
    atr14: float,
    account_equity_nok: float,
    target_risk_nok: float = 300.0,
    max_position_pct: float = 0.10,
    max_order_nok: float = 5000.0,
    atr_mult: float = 2.5,
) -> int:
    """Inverse-volatility sizing capped by portfolio percentage and hard order cap."""
    if price <= 0 or atr14 <= 0:
        return 0
    stop_distance = atr_mult * atr14
    vol_shares = int(target_risk_nok // stop_distance)
    max_notional = min(account_equity_nok * max_position_pct, max_order_nok)
    cap_shares = int(max_notional // price)
    return max(0, min(vol_shares, cap_shares))


def make_idempotency_key(run_id: str, ticker: str, side: str) -> str:
    raw = f"{run_id}:{ticker.upper()}:{side.upper()}".encode()
    return hashlib.sha256(raw).hexdigest()[:24]


@dataclass(frozen=True)
class HoldingPosition:
    ticker: str
    quantity: int
    entry_price: float
    entry_date: str
    ledger_entry_id: str | None = None


@dataclass(frozen=True)
class RankedBuyCandidate:
    rank: int
    ticker: str
    signal: TrendSignal
    quantity: int
    planned_stop: float
    estimated_notional_nok: float
    modeled_entry_fee_nok: float
    modeled_round_trip_cost_nok: float
    idempotency_key: str
    provenance_sha256: str


@dataclass(frozen=True)
class MandatoryExitSignal:
    ticker: str
    quantity: int
    entry_date: str
    latest_close: float
    active_trailing_stop: float
    should_exit: bool
    reason: str
    modeled_exit_fee_nok: float
    idempotency_key: str
    provenance_sha256: str


@dataclass(frozen=True)
class ExcludedTickerRecord:
    ticker: str
    reason: str
    provenance_sha256: str


@dataclass(frozen=True)
class QuantPipelineResult:
    run_id: str
    execution_mode: ExecutionMode
    ranked_buys: list[RankedBuyCandidate]
    mandatory_exits: list[MandatoryExitSignal]
    excluded: list[ExcludedTickerRecord]
    output_path: Path | None = None


def _is_in_earnings_blackout(
    ticker: str,
    run_id: str,
    earnings_blackout: Callable[[str, str], bool] | Collection[str] | None,
) -> bool:
    if earnings_blackout is None:
        return False
    if callable(earnings_blackout):
        return bool(earnings_blackout(ticker, run_id))
    return canonical_ticker(ticker) in {canonical_ticker(t) for t in earnings_blackout}


def load_snapshot_ohlcv(
    workspace_dir: Path,
    run_id: str,
) -> tuple[dict[str, pd.DataFrame], dict[str, str], str | None]:
    """Load daily OHLCV Parquet snapshots and provenance hashes for a run."""
    run_dir = workspace_dir / "runs" / run_id
    ohlcv_dir = run_dir / "ohlcv"
    frames: dict[str, pd.DataFrame] = {}
    if ohlcv_dir.exists():
        for path in sorted(ohlcv_dir.glob("*.parquet")):
            ticker = canonical_ticker(path.stem)
            frames[ticker] = load_ohlcv(path)

    ticker_hashes: dict[str, str] = {}
    snapshot_sha256: str | None = None
    manifest_path = run_dir / "01_ingest_manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        snapshot_sha256 = manifest.get("snapshot_sha256")
        for raw_t, meta in (manifest.get("tickers_ingested") or {}).items():
            if isinstance(meta, dict) and meta.get("sha256"):
                ticker_hashes[canonical_ticker(raw_t)] = str(meta["sha256"])

    return frames, ticker_hashes, snapshot_sha256


def _safe_float(val: float) -> float | None:
    return None if np.isnan(val) else round(float(val), 4)


def run_quant_pipeline(
    *,
    run_id: str,
    ohlcv_by_ticker: Mapping[str, pd.DataFrame],
    ledger: HonestOutcomeLedger,
    execution_mode: ExecutionMode = "guarded_approval",
    strategy_id: str = "trend_momentum_v1",
    holdings: Sequence[HoldingPosition] = (),
    earnings_blackout: Callable[[str, str], bool] | Collection[str] | None = None,
    account_equity_nok: float = 100_000.0,
    target_risk_nok: float = 300.0,
    max_position_pct: float = 0.10,
    max_order_nok: float = 5000.0,
    min_daily_turnover_nok: float = 10_000_000.0,
    atr_mult: float = 2.5,
    top_n: int = 5,
    ticker_hashes: Mapping[str, str] | None = None,
    snapshot_sha256: str | None = None,
    workspace_dir: Path | None = None,
    close_triggered_exits_in_ledger: bool = False,
) -> QuantPipelineResult:
    """Run deterministic Phase 2 screening, mandatory exits, sizing, and ledger logging."""
    normalized_frames = {canonical_ticker(t): df for t, df in ohlcv_by_ticker.items()}
    norm_hashes = {canonical_ticker(t): h for t, h in (ticker_hashes or {}).items()}

    mandatory_exits: list[MandatoryExitSignal] = []
    exited_tickers: set[str] = set()
    excluded: list[ExcludedTickerRecord] = []

    def _record_excluded(ticker: str, reason: str, extra: Mapping[str, object] | None = None) -> None:
        prov_payload: dict[str, object] = {
            "run_id": run_id,
            "execution_mode": execution_mode,
            "strategy_id": strategy_id,
            "ticker": ticker,
            "status": "EXCLUDED",
            "reason": reason,
            "data_sha256": norm_hashes.get(ticker),
            "snapshot_sha256": snapshot_sha256,
            "fee_class": ledger.fee_class,
            "slippage_bps_per_side": ledger.slippage_bps_per_side,
        }
        if extra:
            prov_payload.update(extra)
        prov_hash = compute_provenance_hash(prov_payload)
        ledger.record_event(
            entry_id=f"{run_id}:{ticker}:EXCLUDED",
            run_id=run_id,
            execution_mode=execution_mode,
            strategy_id=strategy_id,
            ticker=ticker,
            side="BUY",
            status="EXCLUDED",
            reason=reason,
            provenance_payload=prov_payload,
        )
        excluded.append(ExcludedTickerRecord(ticker=ticker, reason=reason, provenance_sha256=prov_hash))

    # Step A: Mandatory exits (always bypass LLM veto).
    held_tickers_active: set[str] = set()
    for holding in holdings:
        ticker = canonical_ticker(holding.ticker)
        df = normalized_frames.get(ticker)
        if df is None or df.empty:
            continue
        should_exit, reason, active_stop = check_mandatory_exit(
            df, holding.entry_date, atr_mult=atr_mult
        )
        if not should_exit:
            held_tickers_active.add(ticker)
            continue

        exited_tickers.add(ticker)
        latest_close = float(df.sort_index()["Close"].iloc[-1])
        exit_fee = compute_nordnet_fee_nok(latest_close * holding.quantity, ledger.fee_class)
        exit_reason = reason or "mandatory_exit"
        prov_payload: dict[str, object] = {
            "run_id": run_id,
            "execution_mode": execution_mode,
            "strategy_id": strategy_id,
            "ticker": ticker,
            "side": "SELL",
            "entry_date": holding.entry_date,
            "latest_close": round(latest_close, 4),
            "active_trailing_stop": round(active_stop, 4),
            "reason": exit_reason,
            "data_sha256": norm_hashes.get(ticker),
            "snapshot_sha256": snapshot_sha256,
            "fee_class": ledger.fee_class,
            "slippage_bps_per_side": ledger.slippage_bps_per_side,
        }
        prov_hash = compute_provenance_hash(prov_payload)
        mandatory_exits.append(
            MandatoryExitSignal(
                ticker=ticker,
                quantity=holding.quantity,
                entry_date=holding.entry_date,
                latest_close=round(latest_close, 4),
                active_trailing_stop=round(active_stop, 4),
                should_exit=True,
                reason=exit_reason,
                modeled_exit_fee_nok=exit_fee,
                idempotency_key=make_idempotency_key(run_id, ticker, "SELL"),
                provenance_sha256=prov_hash,
            )
        )
        if close_triggered_exits_in_ledger and holding.ledger_entry_id:
            ledger.close_position(entry_id=holding.ledger_entry_id, exit_price=latest_close)
        elif execution_mode == "shadow":
            ledger.record_event(
                entry_id=f"{run_id}:{ticker}:SHADOW_SELL",
                run_id=run_id,
                execution_mode="shadow",
                strategy_id=strategy_id,
                ticker=ticker,
                side="SELL",
                status="SHADOW",
                reason=exit_reason,
                quantity=holding.quantity,
                entry_price=latest_close,
                planned_stop=round(active_stop, 2),
                provenance_payload=prov_payload,
            )

    # Step B: Deterministic buy screening, ranking, and inverse-volatility sizing.
    sized_pool: list[tuple[TrendSignal, int, float, dict[str, object]]] = []
    for ticker in sorted(normalized_frames.keys()):
        if ticker in exited_tickers:
            _record_excluded(ticker, "mandatory_exit_triggered")
            continue
        if ticker in held_tickers_active:
            _record_excluded(ticker, "already_held")
            continue

        df = normalized_frames[ticker]
        if len(df) < 200:
            _record_excluded(ticker, "insufficient_bars", {"bars": len(df)})
            continue

        in_blackout = _is_in_earnings_blackout(ticker, run_id, earnings_blackout)
        sig = score_buy_candidate(
            ticker,
            df,
            min_daily_turnover_nok=min_daily_turnover_nok,
            earnings_blackout=in_blackout,
        )
        sig_meta: dict[str, object] = {
            "close": _safe_float(sig.close),
            "sma50": _safe_float(sig.sma50),
            "sma200": _safe_float(sig.sma200),
            "atr14": _safe_float(sig.atr14),
            "avg_turnover_20d": _safe_float(sig.avg_turnover_20d),
            "composite_score": _safe_float(sig.composite_score),
            "earnings_blackout": in_blackout,
        }
        if not sig.eligible:
            _record_excluded(ticker, sig.rejection_reason or "ineligible", sig_meta)
            continue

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
            _record_excluded(ticker, "zero_sized_quantity", sig_meta)
            continue

        planned_stop = round(sig.close - atr_mult * sig.atr14, 2)
        sized_pool.append((sig, qty, planned_stop, sig_meta))

    sized_pool.sort(key=lambda item: (-item[0].composite_score, item[0].ticker))

    ranked_buys: list[RankedBuyCandidate] = []
    for idx, (sig, qty, planned_stop, sig_meta) in enumerate(sized_pool, start=1):
        if idx > top_n:
            _record_excluded(sig.ticker, "rank_below_cutoff", {**sig_meta, "rank": idx})
            continue

        notional = round(sig.close * qty, 2)
        entry_fee = compute_nordnet_fee_nok(notional, ledger.fee_class)
        rt_cost = compute_round_trip_cost_nok(
            notional,
            notional,
            fee_class=ledger.fee_class,
            slippage_bps_per_side=ledger.slippage_bps_per_side,
        )
        prov_payload = {
            "run_id": run_id,
            "execution_mode": execution_mode,
            "strategy_id": strategy_id,
            "ticker": sig.ticker,
            "side": "BUY",
            "rank": idx,
            "quantity": qty,
            "planned_stop": planned_stop,
            "data_sha256": norm_hashes.get(sig.ticker),
            "snapshot_sha256": snapshot_sha256,
            "fee_class": ledger.fee_class,
            "slippage_bps_per_side": ledger.slippage_bps_per_side,
            **sig_meta,
        }
        prov_hash = compute_provenance_hash(prov_payload)
        ranked_buys.append(
            RankedBuyCandidate(
                rank=idx,
                ticker=sig.ticker,
                signal=sig,
                quantity=qty,
                planned_stop=planned_stop,
                estimated_notional_nok=notional,
                modeled_entry_fee_nok=entry_fee,
                modeled_round_trip_cost_nok=rt_cost,
                idempotency_key=make_idempotency_key(run_id, sig.ticker, "BUY"),
                provenance_sha256=prov_hash,
            )
        )
        if execution_mode == "shadow":
            ledger.record_event(
                entry_id=f"{run_id}:{sig.ticker}:SHADOW_BUY",
                run_id=run_id,
                execution_mode="shadow",
                strategy_id=strategy_id,
                ticker=sig.ticker,
                side="BUY",
                status="SHADOW",
                reason=f"composite_score={sig.composite_score}",
                quantity=qty,
                entry_price=sig.close,
                planned_stop=planned_stop,
                provenance_payload=prov_payload,
            )

    output_path: Path | None = None
    if workspace_dir is not None:
        output_path = workspace_dir / "runs" / run_id / "02_quant_signals.json"
        artifact_payload = {
            "run_id": run_id,
            "execution_mode": execution_mode,
            "strategy_id": strategy_id,
            "snapshot_sha256": snapshot_sha256,
            "ranked_buys": [asdict(item) for item in ranked_buys],
            "mandatory_exits": [asdict(item) for item in mandatory_exits],
            "excluded": [asdict(item) for item in excluded],
        }
        atomic_write_json(output_path, artifact_payload)

    return QuantPipelineResult(
        run_id=run_id,
        execution_mode=execution_mode,
        ranked_buys=ranked_buys,
        mandatory_exits=mandatory_exits,
        excluded=excluded,
        output_path=output_path,
    )
