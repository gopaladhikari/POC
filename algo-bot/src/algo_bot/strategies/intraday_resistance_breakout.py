from dataclasses import dataclass

import numpy as np
import pandas
import yfinance as yf
from pandas import DataFrame, Series


@dataclass
class BacktestConfig:
    symbol: str = "GC=F"
    period: str = "60d"
    interval: str = "5m"
    initial_capital: float = 10_000.0
    risk_per_trade_pct: float = 0.005
    breakout_lookback: int = 20
    vol_lookback: int = 20
    vol_mult: float = 1.5
    atr_period: int = 14
    stop_atr_mult: float = 1.5
    reward_r: float = 3.0
    fee_bps: float = 2.0
    slippage_ticks_atr: float = 0.05


def fetch_data(cfg: BacktestConfig) -> DataFrame:
    raw = yf.Ticker(cfg.symbol).history(period=cfg.period, interval=cfg.interval)
    if raw is None or raw.empty:
        raise RuntimeError(f"Error: No data was downloaded for {cfg.symbol}.")
    df = raw[["Open", "High", "Low", "Close", "Volume"]].dropna().copy()
    zero_vol_pct = float((df["Volume"] <= 0).mean())
    if zero_vol_pct > 0.25:
        print(
            f"Warning: {zero_vol_pct:.1%} of {cfg.symbol} bars have zero/negative volume; "
            "volume breakouts may be unreliable on this feed."
        )
    df["ret"] = df["Close"].pct_change()
    return df


def bars_per_year_from_index(d: DataFrame, trading_days: int = 252) -> float:
    idx = pandas.to_datetime(d.index)
    counts = d.groupby(idx.normalize()).size()
    median_bars_per_day = float(counts.median()) if not counts.empty else 78.0
    return median_bars_per_day * trading_days


def ATR(d: DataFrame, period: int = 14) -> Series:
    prev_close = d["Close"].shift(1)
    tr = np.maximum.reduce(
        [
            (d["High"] - d["Low"]).to_numpy(),
            (d["High"] - prev_close).abs().to_numpy(),
            (d["Low"] - prev_close).abs().to_numpy(),
        ]
    )
    return Series(tr, index=d.index).rolling(period).mean()


def max_drawdown(equity: Series) -> float:
    peak = equity.cummax()
    return float(((peak - equity) / peak).max())


def sharpe_from_equity(
    equity: Series, periods_per_year: float, rf: float = 0.0
) -> float:
    ret = equity.pct_change().dropna()
    vol = float(ret.std() * np.sqrt(periods_per_year))
    if vol == 0 or ret.empty:
        return float("nan")
    ann_ret = float(ret.mean() * periods_per_year)
    return (ann_ret - rf) / vol


def run_backtest(df: DataFrame, cfg: BacktestConfig) -> tuple[DataFrame, DataFrame]:
    data = df.copy()
    data["atr"] = ATR(data, cfg.atr_period)
    data["high_n"] = data["High"].rolling(cfg.breakout_lookback).max().shift(1)
    data["low_n"] = data["Low"].rolling(cfg.breakout_lookback).min().shift(1)

    vol_sma = data["Volume"].rolling(cfg.vol_lookback).mean().shift(1)
    data["vol_ratio"] = data["Volume"] / vol_sma.replace(0, np.nan)
    data["vol_breakout"] = data["vol_ratio"] >= cfg.vol_mult

    equity = cfg.initial_capital
    position = 0  # 1 = long, -1 = short, 0 = flat
    entry_price = 0.0
    stop_price = 0.0
    tp_price = 0.0
    qty = 0.0
    risk_dollars = 0.0
    entry_time = None

    trades: list[dict] = []
    equity_curve: list[float] = []

    fee_rate = cfg.fee_bps / 10_000.0

    for ts, row in data.iterrows():
        _o, h, l, c, atr_val = (
            float(row["Open"]),
            float(row["High"]),
            float(row["Low"]),
            float(row["Close"]),
            row["atr"],
        )

        # 1. Manage open position (conservative: SL first if both hit on same bar)
        if position != 0:
            exit_price = None
            reason = ""
            if position == 1:
                if l <= stop_price:
                    exit_price = stop_price
                    reason = "SL"
                elif h >= tp_price:
                    exit_price = tp_price
                    reason = "TP"
            else:
                if h >= stop_price:
                    exit_price = stop_price
                    reason = "SL"
                elif l <= tp_price:
                    exit_price = tp_price
                    reason = "TP"

            if exit_price is not None:
                slip = (
                    float(atr_val) * cfg.slippage_ticks_atr
                    if pandas.notna(atr_val)
                    else 0.0
                )
                adj_exit = exit_price - slip if position == 1 else exit_price + slip
                gross_pnl = (adj_exit - entry_price) * qty * position
                fees = (entry_price * qty + adj_exit * qty) * fee_rate
                net_pnl = gross_pnl - fees
                equity += net_pnl

                trades.append(
                    {
                        "entry_time": entry_time,
                        "exit_time": ts,
                        "side": "long" if position == 1 else "short",
                        "entry": entry_price,
                        "exit": adj_exit,
                        "qty": qty,
                        "fees": fees,
                        "pnl": net_pnl,
                        "r_multiple": net_pnl / risk_dollars if risk_dollars else 0.0,
                        "reason": reason,
                    }
                )
                position = 0

        # 2. Check new price + volume breakout entry if flat
        if (
            position == 0
            and pandas.notna(atr_val)
            and float(atr_val) > 0
            and bool(row["vol_breakout"])
        ):
            atr_f = float(atr_val)
            slip = atr_f * cfg.slippage_ticks_atr
            risk_dollars = equity * cfg.risk_per_trade_pct
            stop_dist = atr_f * cfg.stop_atr_mult

            if pandas.notna(row["high_n"]) and c > float(row["high_n"]):
                entry_price = c + slip
                stop_price = entry_price - stop_dist
                tp_price = entry_price + stop_dist * cfg.reward_r
                qty = risk_dollars / stop_dist
                position = 1
                entry_time = ts
            elif pandas.notna(row["low_n"]) and c < float(row["low_n"]):
                entry_price = c - slip
                stop_price = entry_price + stop_dist
                tp_price = entry_price - stop_dist * cfg.reward_r
                qty = risk_dollars / stop_dist
                position = -1
                entry_time = ts

        equity_curve.append(equity)

    eq_series = Series(equity_curve, index=data.index, name="equity")
    trades_df = DataFrame(trades)
    return eq_series.to_frame(), trades_df


def summarize(
    df: DataFrame, equity_df: DataFrame, trades_df: DataFrame, cfg: BacktestConfig
) -> None:
    bpy = bars_per_year_from_index(df)
    eq = equity_df["equity"]
    total_ret = (eq.iloc[-1] / cfg.initial_capital) - 1.0
    mdd = max_drawdown(eq)
    sharpe = sharpe_from_equity(eq, bpy)

    print(f"Symbol: {cfg.symbol} | Bars: {len(df)} | Est. bars/yr: {bpy:.0f}")
    print(f"Final Equity: ${eq.iloc[-1]:,.2f} | Total Return: {total_ret:.2%}")
    print(f"Max Drawdown: {mdd:.2%} | Sharpe (approx): {sharpe:.2f}")

    if trades_df.empty:
        print("Trades: 0")
        return

    wins = trades_df[trades_df["pnl"] > 0]
    losses = trades_df[trades_df["pnl"] <= 0]
    pf = (
        wins["pnl"].sum() / abs(losses["pnl"].sum())
        if not losses.empty and losses["pnl"].sum() != 0
        else float("inf")
    )

    print(
        f"Trades: {len(trades_df)} | Win Rate: {len(wins) / len(trades_df):.2%} | "
        f"Profit Factor: {pf:.2f} | Expectancy: {trades_df['r_multiple'].mean():+.2f}R | "
        f"Total Fees: ${trades_df['fees'].sum():,.2f}"
    )


if __name__ == "__main__":
    cfg = BacktestConfig()
    price_df = fetch_data(cfg)
    eq_df, trades_df = run_backtest(price_df, cfg)
    summarize(price_df, eq_df, trades_df, cfg)
