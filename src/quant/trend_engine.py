"""Deterministic quantitative trend scoring, position sizing, and hard trailing-stop exits."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

import numpy as np
import pandas as pd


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
    raw = f"{run_id}:{ticker.upper()}:{side.upper()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]
