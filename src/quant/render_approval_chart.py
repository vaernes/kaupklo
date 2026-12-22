"""Headless mplfinance approval chart renderer writing atomically to ICM runs/."""

from __future__ import annotations

import argparse
import os
from datetime import date
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import mplfinance as mpf
import numpy as np
import pandas as pd
from matplotlib.lines import Line2D


def load_ohlcv(path: Path) -> pd.DataFrame:
    df = pd.read_parquet(path) if path.suffix.lower() == ".parquet" else pd.read_csv(path)
    col_map = {c.lower(): c for c in df.columns}
    date_col = col_map.get("date") or col_map.get("timestamp") or col_map.get("datetime")
    if date_col is not None:
        df[date_col] = pd.to_datetime(df[date_col])
        df = df.set_index(date_col)
    else:
        df.index = pd.to_datetime(df.index)

    rename_map = {}
    for target in ("Open", "High", "Low", "Close", "Volume"):
        src = col_map.get(target.lower())
        if src is None:
            raise ValueError(f"Missing required OHLCV column: {target}")
        rename_map[src] = target

    df = df.rename(columns=rename_map)[["Open", "High", "Low", "Close", "Volume"]]
    df = df.sort_index().astype(float)
    df.index = df.index.tz_localize(None) if df.index.tz is not None else df.index
    return df


def compute_indicators(
    df: pd.DataFrame,
    atr_mult: float = 2.5,
    entry_date: str | None = None,
) -> pd.DataFrame:
    out = df.copy()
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

    out["TrailingStop"] = np.nan
    if entry_date:
        mask = out.index >= pd.Timestamp(entry_date)
        if mask.any():
            raw_stop = out.loc[mask, "Close"].cummax() - atr_mult * out.loc[mask, "ATR14"]
            out.loc[mask, "TrailingStop"] = raw_stop.cummax()
    else:
        out["TrailingStop"] = out["Close"].rolling(22).max() - atr_mult * out["ATR14"]

    return out


def render_approval_chart(
    ohlcv_path: Path,
    ticker: str,
    side: str,
    limit_price: float,
    workspace_dir: Path,
    run_date: str | None = None,
    lookback_days: int = 180,
    atr_mult: float = 2.5,
    entry_date: str | None = None,
    currency: str = "NOK",
) -> Path:
    run_id = run_date or date.today().isoformat()
    side_upper = side.upper()
    if side_upper not in {"BUY", "SELL"}:
        raise ValueError("side must be BUY or SELL")

    full_df = compute_indicators(load_ohlcv(ohlcv_path), atr_mult=atr_mult, entry_date=entry_date)
    plot_df = full_df.tail(lookback_days)
    if plot_df.empty:
        raise ValueError("No rows available to plot after slicing.")

    addplots = []
    legend_handles = []

    if plot_df["SMA50"].notna().any():
        addplots.append(mpf.make_addplot(plot_df["SMA50"], color="#2563eb", width=1.4))
        legend_handles.append(Line2D([0], [0], color="#2563eb", lw=1.4, label="SMA50"))

    if plot_df["SMA200"].notna().any():
        addplots.append(mpf.make_addplot(plot_df["SMA200"], color="#f59e0b", width=1.6))
        legend_handles.append(Line2D([0], [0], color="#f59e0b", lw=1.6, label="SMA200"))

    if plot_df["TrailingStop"].notna().any():
        stop_label = f"Trailing Stop ({atr_mult}x ATR)"
        addplots.append(
            mpf.make_addplot(plot_df["TrailingStop"], color="#dc2626", linestyle=":", width=1.4)
        )
        legend_handles.append(Line2D([0], [0], color="#dc2626", lw=1.4, ls=":", label=stop_label))

    limit_color = "#16a34a" if side_upper == "BUY" else "#9333ea"
    limit_label = f"Proposed {side_upper} Limit ({limit_price:.2f} {currency})"
    legend_handles.append(Line2D([0], [0], color=limit_color, lw=1.6, ls="--", label=limit_label))

    last_close = plot_df["Close"].iloc[-1]
    title = f"{ticker} | {side_upper} Approval Chart ({run_id}) | Last Close: {last_close:.2f} {currency}"

    fig, axlist = mpf.plot(
        plot_df,
        type="candle",
        style="yahoo",
        volume=True,
        addplot=addplots,
        hlines={"hlines": [limit_price], "colors": [limit_color], "linestyle": "--", "linewidths": 1.6},
        panel_ratios=(3, 1),
        figsize=(12, 7),
        title=title,
        ylabel=f"Price ({currency})",
        ylabel_lower="Volume",
        returnfig=True,
    )

    axlist[0].legend(handles=legend_handles, loc="upper left", frameon=True, fontsize=9)

    charts_dir = workspace_dir / "runs" / run_id / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    safe_ticker = ticker.replace("/", "_")
    out_path = charts_dir / f"{safe_ticker}.png"
    tmp_path = charts_dir / f".{safe_ticker}.tmp.png"

    try:
        fig.savefig(tmp_path, dpi=150, bbox_inches="tight")
        os.replace(tmp_path, out_path)
    finally:
        plt.close(fig)

    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Render ICM approval chart with mplfinance.")
    parser.add_argument("--ohlcv", type=Path, required=True)
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--side", required=True, choices=["BUY", "SELL"])
    parser.add_argument("--limit-price", type=float, required=True)
    parser.add_argument("--workspace", type=Path, default=Path("./workspace"))
    parser.add_argument("--run-date", default=None)
    parser.add_argument("--lookback-days", type=int, default=180)
    parser.add_argument("--atr-mult", type=float, default=2.5)
    parser.add_argument("--entry-date", default=None)
    parser.add_argument("--currency", default="NOK")
    args = parser.parse_args()

    saved = render_approval_chart(
        ohlcv_path=args.ohlcv,
        ticker=args.ticker,
        side=args.side,
        limit_price=args.limit_price,
        workspace_dir=args.workspace,
        run_date=args.run_date,
        lookback_days=args.lookback_days,
        atr_mult=args.atr_mult,
        entry_date=args.entry_date,
        currency=args.currency,
    )
    print(f"Saved chart: {saved}")


if __name__ == "__main__":
    main()
