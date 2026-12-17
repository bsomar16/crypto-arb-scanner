#!/usr/bin/env python3
"""Chronological walk-forward backtesting for the crypto SPOT signal engine.

The evaluator keeps training evidence strictly before each validation/test
window. It never writes to live signal history and labels all results as
walk_forward/backtest evidence.
"""

from __future__ import annotations

from datetime import datetime, timezone
from statistics import mean
from typing import Any, Callable, Iterable, Sequence
import json
import os

import risk_engine


DEFAULT_TRAIN_BARS = 2000
DEFAULT_TEST_BARS = 500
DEFAULT_STEP_BARS = 500
DEFAULT_MIN_TRAIN_BARS = 500
DEFAULT_MAX_WINDOWS = 20
PATH = "state/walk_forward_stats.json"


def _ts(row: Sequence[Any]) -> int:
    return int(row[0])


def validate_rows(rows: Iterable[Sequence[Any]]) -> list[Sequence[Any]]:
    """Return chronologically sorted rows and reject duplicate timestamps."""
    data = list(rows or [])
    data.sort(key=_ts)
    stamps = [_ts(row) for row in data]
    if len(stamps) != len(set(stamps)):
        raise ValueError("walk-forward input contains duplicate candle timestamps")
    return data


def build_windows(
    rows: Sequence[Sequence[Any]],
    train_bars: int = DEFAULT_TRAIN_BARS,
    test_bars: int = DEFAULT_TEST_BARS,
    step_bars: int = DEFAULT_STEP_BARS,
    min_train_bars: int | None = None,
    max_windows: int = DEFAULT_MAX_WINDOWS,
) -> list[dict[str, Any]]:
    """Build non-overlapping chronological test windows.

    Each window is [train_start, split) for training and [split, test_end)
    for testing. Metadata uses inclusive ``train_end`` and exclusive
    ``test_end`` indices so the boundary itself is never part of training. A test window never contributes observations to its own
    training set or to an earlier window.
    """
    data = validate_rows(rows)
    n = len(data)
    train_bars = max(1, int(train_bars))
    test_bars = max(1, int(test_bars))
    step_bars = max(test_bars, int(step_bars))
    min_train_bars = train_bars if min_train_bars is None else max(1, int(min_train_bars))
    max_windows = max(1, int(max_windows))

    windows = []
    start = 0
    while start + max(train_bars, min_train_bars) + test_bars <= n:
        train_end = start + train_bars
        test_end = train_end + test_bars
        train_start = start
        if train_end - train_start < min_train_bars:
            break
        windows.append({
            "index": len(windows),
            "train_start": train_start,
            "train_end": train_end - 1,
            "test_start": train_end,
            "test_end": test_end,
            "train_start_ts": _ts(data[train_start]),
            "train_end_ts": _ts(data[train_end - 1]),
            "test_start_ts": _ts(data[train_end]),
            "test_end_ts": _ts(data[test_end - 1]),
        })
        if len(windows) >= max_windows:
            break
        start += step_bars
    return windows


def evaluate_windows(
    rows: Sequence[Sequence[Any]],
    signal_fn: Callable[[int, Sequence[Sequence[Any]], Sequence[Sequence[Any]]], Any],
    outcome_fn: Callable[[int, Any, Sequence[Sequence[Any]]], dict[str, Any] | None],
    *,
    train_bars: int = DEFAULT_TRAIN_BARS,
    test_bars: int = DEFAULT_TEST_BARS,
    step_bars: int = DEFAULT_STEP_BARS,
    min_train_bars: int = DEFAULT_MIN_TRAIN_BARS,
    max_windows: int = DEFAULT_MAX_WINDOWS,
) -> dict[str, Any]:
    """Evaluate a caller-supplied signal engine without look-ahead.

    signal_fn(index, train_rows, rows) may use the full historical prefix
    ending at index, but train_rows is the only permitted source for learned
    statistics/thresholds. outcome_fn may inspect future candles only.
    """
    data = validate_rows(rows)
    windows = build_windows(
        data, train_bars, test_bars, step_bars, min_train_bars, max_windows
    )
    all_trades: list[dict[str, Any]] = []
    window_reports = []

    for window in windows:
        train = data[window["train_start"]:window["train_end"] + 1]
        trades = []
        for i in range(window["test_start"], window["test_end"]):
            signal = signal_fn(i, train, data)
            if not signal:
                continue
            result = outcome_fn(i, signal, data)
            if not result:
                continue
            row = dict(result)
            row.setdefault("signal_index", i)
            row["walk_forward_window"] = window["index"]
            row["outcome_source"] = "walk_forward"
            trades.append(row)
            all_trades.append(row)
        closed = [t for t in trades if str(t.get("outcome", "")).upper() in ("WIN", "LOSS")]
        wins = sum(str(t.get("outcome", "")).upper() == "WIN" for t in closed)
        losses = sum(str(t.get("outcome", "")).upper() == "LOSS" for t in closed)
        window_reports.append({
            **window,
            "signals": len(trades),
            "wins": wins,
            "losses": losses,
            "expired": sum(str(t.get("outcome", "")).upper() == "EXPIRED" for t in trades),
            "win_pct": wins / len(closed) * 100.0 if closed else None,
            "trades": trades,
        })

    closed = [t for t in all_trades if str(t.get("outcome", "")).upper() in ("WIN", "LOSS")]
    wins = sum(str(t.get("outcome", "")).upper() == "WIN" for t in closed)
    losses = sum(str(t.get("outcome", "")).upper() == "LOSS" for t in closed)
    def avg(key: str):
        vals = [float(t[key]) for t in all_trades if t.get(key) is not None]
        return mean(vals) if vals else None

    milestone_rates = {}
    for pct in (5, 10, 20, 30, 50, 80):
        vals = [bool((t.get("milestones") or {}).get(str(pct))) for t in all_trades]
        milestone_rates[str(pct)] = sum(vals) / len(vals) * 100.0 if vals else 0.0

    def _risk_parity_metrics(items: Sequence[dict[str, Any]]) -> dict[str, Any]:
        r_mults = [float(t["r_multiple"]) for t in items if t.get("r_multiple") is not None]
        rp_rets = [float(t["risk_parity_ret_pct"]) for t in items if t.get("risk_parity_ret_pct") is not None]
        if not rp_rets:
            return {
                "r_expectancy": None,
                "risk_parity_pf": None,
                "risk_parity_net_expectancy_pct": None,
                "risk_parity_max_drawdown_pct": 0.0,
            }
        rp_gw = sum(r for r in rp_rets if r > 0)
        rp_gl = abs(sum(r for r in rp_rets if r <= 0))
        rp_pf = (rp_gw / rp_gl) if rp_gl > 0 else (float("inf") if rp_gw > 0 else 0.0)
        rp_eq = rp_peak = rp_mdd = 0.0
        for r in rp_rets:
            rp_eq += r
            if rp_eq > rp_peak:
                rp_peak = rp_eq
            rp_mdd = max(rp_mdd, rp_peak - rp_eq)
        return {
            "r_expectancy": round(mean(r_mults), 4) if r_mults else None,
            "risk_parity_pf": round(rp_pf, 3) if rp_pf != float("inf") else None,
            "risk_parity_net_expectancy_pct": round(mean(rp_rets), 4),
            "risk_parity_max_drawdown_pct": round(rp_mdd, 2),
        }

    def _trade_metrics(items):
        rets = [float(t["ret_pct"]) for t in items if t.get("ret_pct") is not None]
        rp = _risk_parity_metrics(items)
        if not rets:
            return {"profit_factor": None, "net_expectancy_pct": None, "avg_win_pct": None, "avg_loss_pct": None, "max_drawdown_pct": 0.0, **rp}
        pos_rets = [r for r in rets if r > 0]
        neg_rets = [r for r in rets if r <= 0]
        gw = sum(pos_rets)
        gl = abs(sum(neg_rets))
        pf = (gw / gl) if gl > 0 else (float("inf") if gw > 0 else 0.0)
        eq = 0.0
        peak = 0.0
        mdd = 0.0
        for r in rets:
            eq += r
            if eq > peak:
                peak = eq
            mdd = max(mdd, peak - eq)
        return {
            "profit_factor": round(pf, 3) if pf != float("inf") else None,
            "net_expectancy_pct": round(sum(rets) / len(rets), 4),
            "avg_win_pct": round(mean(pos_rets), 3) if pos_rets else None,
            "avg_loss_pct": round(mean(neg_rets), 3) if neg_rets else None,
            "max_drawdown_pct": round(mdd, 2),
            **rp,
        }

    metrics = _trade_metrics(all_trades)
    span_weeks = max(1e-9, ((data[windows[-1]["test_end"] - 1][0] - data[windows[0]["test_start"]][0]) / 1000.0) / (7 * 86400)) if windows and len(data) else 0.0

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "method": "fixed-length rolling walk-forward",
        "outcome_source": "walk_forward",
        "config": {
            "train_bars": int(train_bars),
            "test_bars": int(test_bars),
            "step_bars": int(step_bars),
            "min_train_bars": int(min_train_bars),
            "max_windows": int(max_windows),
        },
        "windows": window_reports,
        "summary": {
            "windows": len(window_reports),
            "signals": len(all_trades),
            "closed": len(closed),
            "wins": wins,
            "losses": losses,
            "expired": sum(str(t.get("outcome", "")).upper() == "EXPIRED" for t in all_trades),
            "win_pct": wins / len(closed) * 100.0 if closed else None,
            "profit_factor": metrics["profit_factor"],
            "net_expectancy_pct": metrics["net_expectancy_pct"],
            "avg_win_pct": metrics["avg_win_pct"],
            "avg_loss_pct": metrics["avg_loss_pct"],
            "max_drawdown_pct": metrics["max_drawdown_pct"],
            "r_expectancy": metrics["r_expectancy"],
            "risk_parity_pf": metrics["risk_parity_pf"],
            "risk_parity_net_expectancy_pct": metrics["risk_parity_net_expectancy_pct"],
            "risk_parity_max_drawdown_pct": metrics["risk_parity_max_drawdown_pct"],
            "signals_per_week": round(len(all_trades) / span_weeks, 2) if span_weeks > 0 else None,
            "avg_mfe_pct": avg("mfe_pct"),
            "avg_mae_pct": avg("mae_pct"),
            "milestone_rates": milestone_rates,
        },
    }


def persist(report: dict[str, Any], path: str = PATH) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)


def run_walk_forward(
    rows: Sequence[Sequence[Any]],
    signal_fn: Callable[[int, Sequence[Sequence[Any]], Sequence[Sequence[Any]]], Any],
    outcome_fn: Callable[[int, Any, Sequence[Sequence[Any]]], dict[str, Any] | None],
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = cfg or {}
    report = evaluate_windows(
        rows, signal_fn, outcome_fn,
        train_bars=int(cfg.get("walk_forward_train_bars", DEFAULT_TRAIN_BARS)),
        test_bars=int(cfg.get("walk_forward_test_bars", DEFAULT_TEST_BARS)),
        step_bars=int(cfg.get("walk_forward_step_bars", DEFAULT_STEP_BARS)),
        min_train_bars=int(cfg.get("walk_forward_min_train_bars", DEFAULT_MIN_TRAIN_BARS)),
        max_windows=int(cfg.get("walk_forward_max_windows", DEFAULT_MAX_WINDOWS)),
    )
    persist(report, str(cfg.get("walk_forward_stats_path", PATH)))
    return report



def summarize_by_regime(trades: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Aggregate outcomes by the causal 4h regime at signal time."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for trade in trades or []:
        buckets.setdefault(str(trade.get("market_regime") or "UNKNOWN").upper(), []).append(trade)
    result = {}
    for regime, items in buckets.items():
        closed = [t for t in items if str(t.get("outcome", "")).upper() in ("WIN", "LOSS")]
        wins = sum(str(t.get("outcome", "")).upper() == "WIN" for t in closed)
        rets = [float(t["ret_pct"]) for t in items if t.get("ret_pct") is not None]
        gw = sum(r for r in rets if r > 0)
        gl = abs(sum(r for r in rets if r <= 0))
        mfe = [float(t["mfe_pct"]) for t in items if t.get("mfe_pct") is not None]
        mae = [float(t["mae_pct"]) for t in items if t.get("mae_pct") is not None]
        r_mults = [float(t["r_multiple"]) for t in items if t.get("r_multiple") is not None]
        rp_rets = [float(t["risk_parity_ret_pct"]) for t in items if t.get("risk_parity_ret_pct") is not None]
        rp_gw = sum(r for r in rp_rets if r > 0)
        rp_gl = abs(sum(r for r in rp_rets if r <= 0))
        result[regime] = {"signals": len(items), "closed": len(closed), "wins": wins,
                          "losses": len(closed)-wins,
                          "win_pct": wins / len(closed) * 100.0 if closed else None,
                          "profit_factor": round(gw / gl, 3) if gl > 0 else (None if gw == 0 else 999.0),
                          "net_expectancy_pct": round(mean(rets), 4) if rets else None,
                          "r_expectancy": round(mean(r_mults), 4) if r_mults else None,
                          "risk_parity_pf": round(rp_gw / rp_gl, 3) if rp_gl > 0 else (None if rp_gw == 0 else 999.0),
                          "avg_mfe_pct": mean(mfe) if mfe else None,
                          "avg_mae_pct": mean(mae) if mae else None}
    return result

def run_symbol(symbol: str, interval: str, cfg: dict[str, Any] | None = None,
               rows: Sequence[Sequence[Any]] | None = None,
               trend_rows: Sequence[Sequence[Any]] | None = None,
               btc_trend_rows: Sequence[Sequence[Any]] | None = None,
               legacy_mode: bool = False) -> dict[str, Any]:
    """Run the closed-candle signal rules through walk-forward windows.

    Enforces non-overlapping positions within each test window.
    """
    import backtest

    cfg = cfg or {}
    wf_cfg = dict(cfg)
    if interval == "4h":
        default_hist = 2500
        wf_cfg.setdefault("walk_forward_4h_train_bars", 600)
        wf_cfg["walk_forward_train_bars"] = int(wf_cfg.get("walk_forward_4h_train_bars", 600))
        wf_cfg["walk_forward_test_bars"] = int(wf_cfg.get("walk_forward_4h_test_bars", 300))
        wf_cfg["walk_forward_step_bars"] = int(wf_cfg.get("walk_forward_4h_step_bars", 300))
        wf_cfg["walk_forward_min_train_bars"] = int(wf_cfg.get("walk_forward_4h_min_train_bars", 300))
    elif interval == "1d":
        default_hist = 1500
        wf_cfg["walk_forward_train_bars"] = int(wf_cfg.get("walk_forward_1d_train_bars", 300))
        wf_cfg["walk_forward_test_bars"] = int(wf_cfg.get("walk_forward_1d_test_bars", 180))
        wf_cfg["walk_forward_step_bars"] = int(wf_cfg.get("walk_forward_1d_step_bars", 180))
        wf_cfg["walk_forward_min_train_bars"] = int(wf_cfg.get("walk_forward_1d_min_train_bars", 200))
    else:
        default_hist = (
            int(cfg.get("walk_forward_train_bars", DEFAULT_TRAIN_BARS))
            + int(cfg.get("walk_forward_test_bars", DEFAULT_TEST_BARS))
            + int(cfg.get("walk_forward_step_bars", DEFAULT_STEP_BARS)) * int(cfg.get("walk_forward_max_windows", DEFAULT_MAX_WINDOWS))
        )
    bars = int(cfg.get("walk_forward_history_bars", default_hist))
    if interval in ("4h", "1d"):
        bars = min(bars, default_hist)
    rows = list(rows) if rows is not None else backtest._fetch_history(symbol, interval, bars)
    if trend_rows is not None:
        trend_rows = list(trend_rows)
    elif interval == "4h":
        trend_rows = backtest._fetch_history(symbol, "1d", min(1500, max(500, bars)))
    elif interval == "1d":
        trend_rows = rows
    else:
        trend_rows = backtest._fetch_history(symbol, "4h", max(500, bars // 4))

    if btc_trend_rows is not None:
        btc_trend_rows = list(btc_trend_rows)
    elif interval in ("4h", "1d"):
        btc_trend_rows = backtest._fetch_history("BTC", "1d", min(1500, max(500, bars)))
    else:
        btc_trend_rows = trend_rows if str(symbol).upper() == "BTC" else backtest._fetch_history("BTC", "4h", max(500, bars // 4))
    if len(rows) < int(wf_cfg.get("walk_forward_min_train_bars", DEFAULT_MIN_TRAIN_BARS)) + int(wf_cfg.get("walk_forward_test_bars", DEFAULT_TEST_BARS)):
        return {"symbol": symbol, "interval": interval, "report": None, "reason": "insufficient_history"}

    iv_def = backtest.interval_risk_defaults(interval, cfg)
    min_vol_x = float(cfg.get("buy_min_vol_x", 1.15 if legacy_mode else 1.05))
    min_potential = float(cfg.get("signal_min_potential_pct", 5.0 if legacy_mode else 1.2))
    max_potential = float(cfg.get("signal_max_potential_pct", 80.0 if legacy_mode else 200.0))
    min_score = float(cfg.get("signal_min_score", 55.0 if legacy_mode else 58.0))
    min_rr = float(cfg.get("signal_min_rr", 1.5 if legacy_mode else 1.4))
    require_retest = bool(cfg.get("signal_require_retest", False)) and not legacy_mode
    require_cvd = bool(iv_def["require_cvd"]) and not legacy_mode
    max_stop_pct = iv_def["max_stop_pct"]
    max_atr_pct = iv_def["max_atr_pct"]
    min_body_ratio = iv_def["min_body_ratio"]
    rsi_max = iv_def["rsi_max"]
    max_upper_wick = float(cfg.get("absorption_max_upper_wick", 0.30) or 0.30)
    min_ema20_atr = float(cfg.get("absorption_min_ema20_atr", -2.5))
    min_trend_rsi_1h = float(cfg.get("min_trend_rsi_1h", 42.0) or 0.0)
    horizon = int(backtest.HORIZON_BARS.get(interval, 48))
    next_allowed_i = {"idx": -1}

    def signal_fn(i, train, all_rows):
        if i < next_allowed_i["idx"]:
            return None
        signal_ts = all_rows[i][0]
        eligible_trend = [x for x in trend_rows if x[0] <= signal_ts][-120:]
        eligible_btc = [x for x in btc_trend_rows if x[0] <= signal_ts][-120:] if not legacy_mode else None
        return backtest._signal_at(
            all_rows, i, interval, min_vol_x, min_potential,
            max_potential, min_score, min_rr, eligible_trend,
            require_retest=require_retest, require_cvd=require_cvd,
            max_stop_pct=max_stop_pct, legacy_mode=legacy_mode,
            btc_trend_rows=eligible_btc,
            max_atr_pct=max_atr_pct, min_body_ratio=min_body_ratio,
            max_upper_wick=max_upper_wick, min_ema20_atr=min_ema20_atr,
            rsi_max=rsi_max, min_trend_rsi_1h=min_trend_rsi_1h,
        )

    def outcome_fn(i, signal, all_rows):
        result = backtest._evaluate(all_rows, i, signal, horizon, legacy_mode=legacy_mode)
        next_allowed_i["idx"] = max(i + 1, int(result["exit_i"]) + 1)
        result = dict(result)
        result["timestamp"] = signal.get("timestamp")
        result["setup_type"] = signal.get("setup_type")
        result["entry"] = signal.get("entry")
        result["target"] = signal.get("target")
        result["potential_pct"] = signal.get("potential_pct")
        result["rr"] = signal.get("rr")
        result["risk_pct"] = float(signal.get("risk_pct") or 0.0)
        result["r_multiple"] = risk_engine.r_multiple(result.get("ret_pct", 0.0), result["risk_pct"])
        result["risk_parity_ret_pct"] = risk_engine.risk_parity_return_pct(
            result.get("ret_pct", 0.0),
            result["risk_pct"],
            float(cfg.get("risk_per_trade_pct", 1.0) or 1.0),
        )
        result["interval"] = interval
        result["market_regime"] = signal.get("trend_4h", "UNKNOWN")
        if signal.get("t5") is not None and signal.get("entry"):
            result["tp5_pct"] = round(((float(signal["t5"]) / float(signal["entry"])) - 1.0) * 100.0, 2)
        return result

    return {
        "symbol": symbol,
        "interval": interval,
        "report": run_walk_forward(rows, signal_fn, outcome_fn, wf_cfg),
    }


def summarize_intervals(results: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Compute true per-interval OOS metrics and combined weekly signal rate."""
    from statistics import median

    by_interval: dict[str, list[dict[str, Any]]] = {}
    for res in results or []:
        rep = res.get("report")
        if not rep or not (rep.get("windows") or []):
            continue
        inv = str(res.get("interval") or "UNKNOWN")
        by_interval.setdefault(inv, []).append(res)

    intervals_out: dict[str, dict[str, Any]] = {}
    combined_rate = 0.0
    for inv, items in sorted(by_interval.items()):
        trades: list[dict[str, Any]] = []
        spans: list[float] = []
        for item in items:
            windows = (item.get("report") or {}).get("windows") or []
            if not windows:
                continue
            t0 = windows[0].get("test_start_ts")
            t1 = windows[-1].get("test_end_ts")
            if t0 is not None and t1 is not None and int(t1) > int(t0):
                spans.append((int(t1) - int(t0)) / 1000.0 / (7.0 * 86400.0))
            for w in windows:
                trades.extend(w.get("trades") or [])

        span_weeks = round(median(spans), 2) if spans else 0.0
        sig_rate = round(len(trades) / span_weeks, 2) if span_weeks > 0 else 0.0
        combined_rate += sig_rate
        closed = [t for t in trades if str(t.get("outcome", "")).upper() in ("WIN", "LOSS")]
        wins = sum(str(t.get("outcome", "")).upper() == "WIN" for t in closed)
        rets = [float(t["ret_pct"]) for t in trades if t.get("ret_pct") is not None]
        gw = sum(r for r in rets if r > 0)
        gl = abs(sum(r for r in rets if r <= 0))
        r_mults = [float(t["r_multiple"]) for t in trades if t.get("r_multiple") is not None]
        rp_rets = [float(t["risk_parity_ret_pct"]) for t in trades if t.get("risk_parity_ret_pct") is not None]
        rp_gw = sum(r for r in rp_rets if r > 0)
        rp_gl = abs(sum(r for r in rp_rets if r <= 0))
        intervals_out[inv] = {
            "symbols": len(items),
            "signals": len(trades),
            "closed": len(closed),
            "wins": wins,
            "losses": len(closed) - wins,
            "win_pct": round(wins / len(closed) * 100.0, 2) if closed else None,
            "profit_factor": round(gw / gl, 3) if gl > 0 else (None if gw == 0 else 999.0),
            "net_expectancy_pct": round(mean(rets), 4) if rets else None,
            "r_expectancy": round(mean(r_mults), 4) if r_mults else None,
            "risk_parity_pf": round(rp_gw / rp_gl, 3) if rp_gl > 0 else (None if rp_gw == 0 else 999.0),
            "span_weeks": span_weeks,
            "signals_per_week": sig_rate,
        }

    return {
        "intervals": intervals_out,
        "combined_signals_per_week": round(combined_rate, 2),
    }


def run_config(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run configured symbols/intervals and persist one aggregate report."""
    cfg = cfg or {}
    if not bool(cfg.get("walk_forward_enabled", True)):
        return {"enabled": False}
    symbols = [str(x).upper() for x in (cfg.get("backtest_symbols") or ["BTC", "ETH", "SOL"])]
    intervals = [x for x in (cfg.get("backtest_intervals") or ("5m", "15m", "1h", "4h", "1d")) if x in ("5m", "15m", "1h", "4h", "1d")]
    results = [run_symbol(symbol, interval, cfg) for symbol in symbols for interval in intervals]
    all_trades = [
        trade
        for result in results
        for window in ((result.get("report") or {}).get("windows") or [])
        for trade in window.get("trades", [])
    ]
    inv_summary = summarize_intervals(results)
    aggregate = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "method": "fixed-length rolling walk-forward",
        "outcome_source": "walk_forward",
        "results": results,
        "interval_summary": inv_summary["intervals"],
        "combined_signals_per_week": inv_summary["combined_signals_per_week"],
        "regime_summary": summarize_by_regime(all_trades),
    }
    path = str(cfg.get("walk_forward_stats_path", PATH))
    persist(aggregate, path)
    return aggregate

    print("walk_forward.py provides the chronological evaluation API; use run_walk_forward().")
