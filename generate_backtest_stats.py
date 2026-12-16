#!/usr/bin/env python3
"""Generate compact backtest statistics consumed by live signal alerts."""

import json
import os
from datetime import datetime, timezone

import backtest
from botutil import load_json

OUT = "state/backtest_stats.json"


def main():
    cfg = load_json("config.json", {}) or {}
    symbols = [str(x).upper() for x in (cfg.get("backtest_symbols", []) or ["BTC", "ETH", "SOL"])]
    intervals = tuple(x for x in cfg.get("backtest_intervals", backtest.INTERVALS) if x in backtest.INTERVALS) or backtest.INTERVALS
    bars = int(cfg.get("backtest_bars", 3000))
    kwargs = dict(
        min_vol_x=float(cfg.get("buy_min_vol_x", 1.05)),
        min_potential_pct=float(cfg.get("signal_min_potential_pct", 1.2)),
        max_potential_pct=float(cfg.get("signal_max_potential_pct", 25.0)),
        min_score=float(cfg.get("signal_min_score", 58)),
        min_rr=float(cfg.get("signal_min_rr", 1.4)),
        require_retest=bool(cfg.get("signal_require_retest", False)),
        require_cvd=bool(cfg.get("signal_require_cvd", True)),
        max_stop_pct=float(cfg.get("max_stop_pct", backtest.MAX_STOP_PCT)),
        max_atr_pct=float(cfg.get("absorption_max_atr_pct", 0.022) or 0.022),
        min_body_ratio=float(cfg.get("absorption_min_body_ratio", 0.55) or 0.55),
        max_upper_wick=float(cfg.get("absorption_max_upper_wick", 0.30) or 0.30),
        min_ema20_atr=float(cfg.get("absorption_min_ema20_atr", -2.5)),
    )
    stats = {}
    for symbol in symbols:
        for interval in intervals:
            try:
                result = backtest.run_symbol(symbol, interval=interval, bars=bars, **kwargs)
                if result:
                    key = f"{symbol}|{interval}"
                    pf_val = result.get("pf")
                    stats[key] = {
                        "symbol": symbol,
                        "interval": interval,
                        "setups": result.get("n", 0),
                        "wins": result.get("wins", 0),
                        "losses": result.get("losses", 0),
                        "expired": result.get("expired", 0),
                        "win_pct": result.get("win_pct"),
                        "avg_win": result.get("avg_win"),
                        "avg_loss": result.get("avg_loss"),
                        "profit_factor": None if pf_val == float("inf") else pf_val,
                        "avg_potential": result.get("avg_potential"),
                        "avg_rr": result.get("avg_rr"),
                    }
                    print(f"[BACKTEST-STATS] {key}: {stats[key]}")
            except Exception as exc:
                print(f"[BACKTEST-STATS] {symbol} {interval}: error {exc}")

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "bars": bars,
        "source": "Binance historical OHLCV",
        "cost_pct_round_trip": backtest.COST_PCT,
        "stats": stats,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, allow_nan=False)
    print(f"[BACKTEST-STATS] wrote {OUT} ({len(stats)} rows)")


if __name__ == "__main__":
    main()
