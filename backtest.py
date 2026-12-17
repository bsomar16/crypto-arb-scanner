#!/usr/bin/env python3
"""Historical backtest for the crypto multi-timeframe signal engine.

The backtest evaluates closed candles only, then walks forward candle-by-candle
and records whether stop or target was reached first. If both are inside one
OHLC candle, the conservative assumption is that the stop was hit first.
"""

from datetime import datetime, timezone
from statistics import mean
import json
import os

import indicators as ind
from botutil import http_json
from entry_engine import evaluate_entry
from expansion import classify_expansion
from traps import detect_price_trap
from smart_money.volume_cvd import compute_volume_cvd_analytics
from signals import compute_dynamic_5tp

BN = "https://data-api.binance.vision"
INTERVALS = ("5m", "15m", "1h", "4h", "1d")
HORIZON_BARS = {"5m": 72, "15m": 48, "1h": 48, "4h": 48, "1d": 35}
STOP_MULT = {"5m": 1.8, "15m": 1.8, "1h": 1.8, "4h": 2.0, "1d": 2.0}
TARGET_MULT = {"5m": 3.8, "15m": 3.8, "1h": 3.8, "4h": 4.0, "1d": 4.8}
STAGED_TP_ATR = {
    "5m": (1.00, 2.20, 3.80),
    "15m": (1.00, 2.20, 3.80),
    "1h": (1.00, 2.20, 3.80),
    "4h": (1.00, 2.20, 4.00),
    "1d": (1.05, 2.60, 4.80),
}
COST_PCT = 0.30
MAX_STOP_PCT = 0.035
BREAKEVEN_BUFFER_PCT = 0.35
TP1_ALLOC = 0.40
TP2_ALLOC = 0.25
TP3_ALLOC = 0.15
TP4_ALLOC = 0.10
TP5_ALLOC = 0.10


def interval_risk_defaults(interval, cfg=None):
    """Return timeframe-appropriate risk and absorption defaults."""
    cfg = cfg or {}
    if interval == "4h":
        return {
            "max_stop_pct": float(cfg.get("swing_4h_max_stop_pct", 0.055) or 0.055),
            "min_stop_pct": 0.015,
            "hard_cap_pct": 0.08,
            "max_atr_pct": float(cfg.get("swing_4h_max_atr_pct", 0.030) or 0.030),
            "rsi_max": float(cfg.get("swing_4h_rsi_max", 36.0) or 36.0),
            "min_body_ratio": float(cfg.get("swing_4h_min_body_ratio", 0.52) or 0.52),
            "tp1_min_pct": 0.013,
            "require_cvd": bool(cfg.get("swing_require_cvd", False)),
        }
    if interval == "1d":
        return {
            "max_stop_pct": float(cfg.get("swing_1d_max_stop_pct", 0.085) or 0.085),
            "min_stop_pct": 0.020,
            "hard_cap_pct": 0.12,
            "max_atr_pct": float(cfg.get("swing_1d_max_atr_pct", 0.075) or 0.075),
            "rsi_max": float(cfg.get("swing_1d_rsi_max", 44.0) or 44.0),
            "min_body_ratio": float(cfg.get("swing_1d_min_body_ratio", 0.50) or 0.50),
            "tp1_min_pct": 0.020,
            "require_cvd": bool(cfg.get("swing_require_cvd", False)),
        }
    return {
        "max_stop_pct": float(cfg.get("max_stop_pct", MAX_STOP_PCT) or MAX_STOP_PCT),
        "min_stop_pct": 0.008,
        "hard_cap_pct": 0.045,
        "max_atr_pct": float(cfg.get("absorption_max_atr_pct", 0.022) or 0.022),
        "rsi_max": float(cfg.get("absorption_rsi_max", 42.0) or 42.0),
        "min_body_ratio": float(cfg.get("absorption_min_body_ratio", 0.55) or 0.55),
        "tp1_min_pct": 0.0085,
        "require_cvd": bool(cfg.get("signal_require_cvd", True)),
    }


def _fetch_history(symbol, interval, bars=3000):
    """Fetch closed historical Binance candles with forward pagination."""
    rows = []
    end = None
    while len(rows) < bars:
        limit = min(1000, bars - len(rows))
        url = f"{BN}/api/v3/klines?symbol={symbol}USDT&interval={interval}&limit={limit}"
        if end is not None:
            url += f"&endTime={end}"
        data = http_json(url, timeout=20)
        if not data:
            break
        data.sort(key=lambda x: int(x[0]))
        if rows:
            oldest = min(int(x[0]) for x in rows)
            batch = [x for x in data if int(x[0]) < oldest]
        else:
            batch = data
        if not batch:
            break
        rows = batch + rows
        end = int(batch[0][0]) - 1
        if len(data) < limit:
            break
    seen_ts = {}
    for x in rows:
        seen_ts[int(x[0])] = x
    rows = [seen_ts[t] for t in sorted(seen_ts)]
    # Exclude the currently forming candle.
    return rows[:-1] if rows else rows


def _trend_state(closes):
    if len(closes) < 55:
        return None, 0
    e20 = ind.ema(closes, 20)[-1]
    e50 = ind.ema(closes, 50)[-1]
    m, sig, _ = ind.macd(closes)
    if closes[-1] > e20 > e50 and m[-1] >= sig[-1]:
        return "BULLISH", 12
    if closes[-1] < e20 < e50 and m[-1] < sig[-1]:
        return "BEARISH", -10
    return "MIXED", 3


def _signal_at(rows, i, interval, min_vol_x=1.05, min_potential_pct=1.2,
               max_potential_pct=40.0, min_score=58.0, min_rr=1.4,
               trend_rows=None, require_retest=False, require_cvd=True,
               max_stop_pct=None, legacy_mode=False, btc_trend_rows=None,
               max_atr_pct=None, min_body_ratio=None, max_upper_wick=0.30,
               min_ema20_atr=-2.5, rsi_max=None, min_trend_rsi_1h=42.0):
    """Recreate the live signal rules using data available at candle i only."""
    if i < 70:
        return None
    iv_def = interval_risk_defaults(interval)
    eff_max_stop_pct = iv_def["max_stop_pct"] if max_stop_pct is None else float(max_stop_pct)
    eff_max_atr_pct = iv_def["max_atr_pct"] if max_atr_pct is None else float(max_atr_pct)
    eff_min_body_ratio = iv_def["min_body_ratio"] if min_body_ratio is None else float(min_body_ratio)
    eff_rsi_max = iv_def["rsi_max"] if rsi_max is None else float(rsi_max)
    closed = rows[max(0, i - 199):i + 1]
    vols = [float(k[5]) for k in closed]
    if len(vols) < 70:
        return None
    recent_vol = (vols[-1] if not legacy_mode else sum(vols[-2:]) / 2)
    base_vol = sum(vols[-22:-2]) / 20
    vol_x = recent_vol / base_vol if base_vol > 0 else 0
    if vol_x < min_vol_x:
        return None

    opens = [float(k[1]) for k in closed]
    closes = [float(k[4]) for k in closed]
    highs = [float(k[2]) for k in closed]
    lows = [float(k[3]) for k in closed]

    e9 = ind.ema(closes, 9); e20 = ind.ema(closes, 20); e21 = ind.ema(closes, 21)
    macd, sig, hist = ind.macd(closes)
    rsi = ind.rsi(closes, 14) or 50.0
    rsi_prev = ind.rsi(closes[:-1], 14) or 50.0
    atr = ind.atr(highs, lows, closes) or closes[-1] * 0.01
    price = closes[-1]

    if not legacy_mode:
        if atr / max(price, 1e-12) > eff_max_atr_pct:
            return None
        if atr > 0 and ((price - e20[-1]) / atr) < min_ema20_atr:
            return None
        rng = max(highs[-1] - lows[-1], 1e-12)
        body_ratio = (closes[-1] - opens[-1]) / rng
        upper_wick_ratio = max(0.0, highs[-1] - max(opens[-1], closes[-1])) / rng
        if not (22.0 <= rsi_prev <= eff_rsi_max and rsi > rsi_prev):
            return None
        if not (closes[-1] > opens[-1] and body_ratio >= eff_min_body_ratio and upper_wick_ratio <= max_upper_wick):
            return None
        if not (hist[-1] > hist[-2]):
            return None
        is_trap, _ = detect_price_trap(opens, highs, lows, closes, vols, atr, ema20=e20[-1])
        if is_trap:
            return None
        if len(closed[0]) >= 10:
            tbr = float(closed[-1][9]) / max(vols[-1], 1e-9)
            if tbr < 0.52:
                return None
        if require_cvd and len(closed[0]) >= 10:
            try:
                cvd_res = compute_volume_cvd_analytics(closed[-65:])
                if cvd_res.data_confidence >= 40.0 and not (
                    cvd_res.cvd_slope_normalized >= -0.01
                    or cvd_res.absorption_detected
                    or cvd_res.cvd_bullish_divergence
                ):
                    return None
            except Exception:
                pass
        if btc_trend_rows:
            ts = rows[i][0]
            b_elig = [x for x in btc_trend_rows if x[0] <= ts][-80:]
            if len(b_elig) >= 55:
                bc = [float(k[4]) for k in b_elig]
                be20 = ind.ema(bc, 20)[-1]; be50 = ind.ema(bc, 50)[-1]
                if interval in ("4h", "1d"):
                    bmom = (bc[-1] / bc[-8] - 1.0) * 100.0 if len(bc) >= 8 else 0.0
                    bmom_block = bmom <= -5.0
                else:
                    bmom = (bc[-1] / bc[-13] - 1.0) * 100.0 if len(bc) >= 13 else 0.0
                    bmom_block = bmom <= -2.5
                if (bc[-1] < be20 < be50) or bmom_block:
                    return None
        if require_retest:
            entry_info = evaluate_entry(
                closes, highs, lows, opens, interval, atr=atr,
                require_retest=True, require_sweep=False,
            )
            if not entry_info:
                return None

    resistance = max(highs[-21:-1])
    support = min(lows[-21:-1])
    range_high = max(highs[-12:-1])
    macd_rising = hist[-1] > hist[-2]
    ema_bull = e9[-1] > e21[-1] and price > e20[-1]

    if trend_rows:
        ts = rows[i][0]
        eligible = [x for x in trend_rows if x[0] <= ts]
        if len(eligible) < 55:
            return None
        tcloses = [float(k[4]) for k in eligible]
        trend_state, trend_score = _trend_state(tcloses)
    else:
        trend_state, trend_score = "MIXED", 3

    if not legacy_mode and trend_state == "BEARISH":
        return None
    if not legacy_mode and interval == "1h" and trend_rows and min_trend_rsi_1h and float(min_trend_rsi_1h) > 0:
        t_rsi = ind.rsi(tcloses, 14) or 50.0
        if t_rsi < float(min_trend_rsi_1h):
            return None

    near_res = resistance > 0 and abs(price / resistance - 1) <= 0.006
    near_support = support > 0 and abs(price / support - 1) <= 0.012
    if price > resistance and vol_x >= 1.25:
        setup = "BREAKOUT"
    elif price > e20[-1] and near_res and macd_rising:
        setup = "MOMENTUM"
    elif price > e20[-1] and (near_support or price <= e20[-1] * 1.012):
        setup = "PULLBACK"
    elif rsi < 45 and macd_rising and near_support:
        setup = "REVERSAL"
    else:
        setup = "MOMENTUM"

    if setup == "REVERSAL":
        structure_score = 14 if near_support else 5
    elif setup == "BREAKOUT":
        structure_score = 22 if price >= range_high else 12
    elif setup == "PULLBACK":
        structure_score = 18
    else:
        structure_score = 15

    score = 0.0
    if ema_bull:
        score += 18
    elif price > e20[-1]:
        score += 10
    else:
        score -= 5
    if macd[-1] > sig[-1]: score += 12
    if macd_rising: score += 7
    if 48 <= rsi <= 70: score += 10
    elif 40 <= rsi < 48: score += 5
    elif rsi > 78: score -= 8
    if vol_x >= 2: score += 15
    elif vol_x >= 1.5: score += 11
    else: score += 7
    score += structure_score + trend_score
    score = max(0.0, min(100.0, score))

    if legacy_mode:
        stop_dist = max(STOP_MULT.get(interval, 1.5) * atr, price * 0.006)
        stop = price - stop_dist
        risk_pct = (price / stop - 1) * 100
        structure_target = resistance if resistance > price else range_high
        volatility_target = price + TARGET_MULT.get(interval, 4.0) * atr
        target = max(structure_target, volatility_target)
        potential = (target / price - 1) * 100
        if potential < min_potential_pct:
            return None
        potential = min(max_potential_pct, potential)
        target = price * (1 + potential / 100)
        t1 = price + (target - price) * 0.35
        t2 = price + (target - price) * 0.65
    else:
        stop_atr = min(2.0, STOP_MULT.get(interval, 1.6))
        cap_pct = min(iv_def["hard_cap_pct"], max(0.01, eff_max_stop_pct))
        stop_dist = min(max(stop_atr * atr, price * iv_def["min_stop_pct"]), price * cap_pct)
        stop = price - stop_dist
        risk_pct = (price / stop - 1) * 100
        tp1_atr, tp2_atr, tp3_atr = STAGED_TP_ATR.get(interval, (1.40, 2.60, 3.80))
        swing_highs = [
            highs[idx] for idx in range(1, len(highs) - 1)
            if highs[idx] >= highs[idx - 1] and highs[idx] >= highs[idx + 1] and highs[idx] > price
        ]
        if resistance > price:
            swing_highs.append(resistance)
        dyn5 = compute_dynamic_5tp(
            price, atr, interval,
            strategy_name="ABSORPTION_BOUNCE",
            trend_state=trend_state,
            swing_highs=swing_highs,
            cfg=None,
            params={"tp1_atr": tp1_atr, "tp1_min_pct": iv_def["tp1_min_pct"], "tp2_atr": tp2_atr, "tp3_atr": tp3_atr},
        )
        max_env_px = price * (1.0 + float(max_potential_pct) / 100.0)
        t1 = min(max_env_px, dyn5["t1"])
        t2 = min(max_env_px, max(t1, dyn5["t2"]))
        t3 = min(max_env_px, max(t2, dyn5["t3"]))
        t4 = min(max_env_px, max(t3, dyn5["t4"]))
        t5 = min(max_env_px, max(t4, dyn5["t5"]))
        potential_core = (t3 / price - 1) * 100
        if potential_core < min_potential_pct:
            return None
        target = t5
        potential = (t5 / price - 1) * 100
        score = max(score, 62.0)

    rr = (potential_core if not legacy_mode else potential) / risk_pct if risk_pct > 0 else 0
    if score < min_score or rr < min_rr:
        return None
    if trend_state == "BEARISH" and (not legacy_mode or setup != "REVERSAL"):
        return None

    sig_out = {
        "timestamp": rows[i][0], "entry": price, "stop": stop,
        "t1": t1, "t2": t2, "t3": target if legacy_mode else t3, "target": target,
        "atr": atr, "potential_pct": potential, "risk_pct": risk_pct,
        "rr": rr, "score": score, "setup_type": setup,
        "interval": interval, "trend_4h": trend_state, "rsi": rsi,
        "vol_x": vol_x,
    }
    if not legacy_mode:
        sig_out["t4"] = t4
        sig_out["t5"] = t5
        sig_out["tp5_pct"] = round(potential, 2)
    return sig_out


EXPANSION_MILESTONES = (5, 10, 20, 30, 50, 80)

def _evaluate(rows, signal_i, signal, horizon, legacy_mode=False):
    """Evaluate stop/partial-TP/trailing-stop plus milestone attainment without look-ahead.

    A candle that touches both active SL and a target is treated conservatively:
    SL happens first.
    """
    eff_end = min(len(rows), signal_i + 1 + horizon)
    runner_end = min(len(rows), signal_i + 1 + max(horizon * 4, 180))
    entry = float(signal["entry"])
    active_stop = float(signal["stop"])
    target = float(signal["target"])
    t1 = signal.get("t1")
    t2 = signal.get("t2")
    t3 = signal.get("t3")
    t4 = signal.get("t4")
    t5 = signal.get("t5")
    use_partial = (not legacy_mode) and (t1 is not None) and (t2 is not None)
    use_5tp = use_partial and ((t4 is not None) or (t5 is not None))
    atr_val = float(signal.get("atr") or entry * 0.015)

    reached = {str(p): False for p in EXPANSION_MILESTONES}
    tp1_hit = False
    tp2_hit = False
    tp3_hit = False
    tp4_hit = False
    tp5_hit = False
    rem = 1.0
    realized = 0.0
    peak = entry
    max_high = entry
    min_low = entry

    j = signal_i + 1
    while j < eff_end:
        row = rows[j]
        open_p = float(row[1])
        high = float(row[2])
        low = float(row[3])
        close = float(row[4])
        vol_j = float(row[5]) if len(row) > 5 else 0.0
        max_high = max(max_high, high)
        min_low = min(min_low, low)
        mfe_pct = (max_high / entry - 1.0) * 100.0
        mae_pct = (min_low / entry - 1.0) * 100.0

        # 1. Conservative stop check before any intra-bar target credit
        if low <= active_stop:
            ret_pct = realized + rem * ((active_stop / entry - 1.0) * 100.0) - COST_PCT
            outcome = "WIN" if (use_partial and tp1_hit and ret_pct > 0.0) else "LOSS"
            return {
                "outcome": outcome, "exit_i": j,
                "tp1_hit": tp1_hit, "tp2_hit": tp2_hit, "tp3_hit": tp3_hit,
                "tp4_hit": tp4_hit, "tp5_hit": tp5_hit,
                "ret_pct": ret_pct, "mfe_pct": mfe_pct, "mae_pct": mae_pct,
                "max_gain_pct": round(mfe_pct, 2), "milestones": reached,
            }

        for pct in EXPANSION_MILESTONES:
            if high >= entry * (1 + pct / 100):
                reached[str(pct)] = True

        if use_partial:
            if not tp1_hit and high >= float(t1):
                tp1_hit = True
                leg = min(rem, TP1_ALLOC)
                realized += leg * ((float(t1) / entry - 1.0) * 100.0)
                rem -= leg
                active_stop = max(active_stop, entry * (1.0 + BREAKEVEN_BUFFER_PCT / 100.0))
                if use_5tp:
                    eff_end = runner_end
            if tp1_hit and not tp2_hit and high >= float(t2):
                tp2_hit = True
                leg = min(rem, TP2_ALLOC)
                realized += leg * ((float(t2) / entry - 1.0) * 100.0)
                rem -= leg

            if use_5tp:
                if tp2_hit and t3 is not None and not tp3_hit and high >= float(t3):
                    tp3_hit = True
                    leg = min(rem, TP3_ALLOC)
                    realized += leg * ((float(t3) / entry - 1.0) * 100.0)
                    rem -= leg
                if tp3_hit and t4 is not None and not tp4_hit and high >= float(t4):
                    tp4_hit = True
                    leg = min(rem, TP4_ALLOC) if t5 is not None else rem
                    realized += leg * ((float(t4) / entry - 1.0) * 100.0)
                    rem -= leg
                    if t5 is None or rem <= 1e-9:
                        ret_pct = realized - COST_PCT
                        return {
                            "outcome": "WIN", "exit_i": j,
                            "tp1_hit": True, "tp2_hit": True, "tp3_hit": True,
                            "tp4_hit": True, "tp5_hit": False,
                            "ret_pct": ret_pct, "mfe_pct": mfe_pct, "mae_pct": mae_pct,
                            "max_gain_pct": round(mfe_pct, 2), "milestones": reached,
                        }
                term_tp5 = float(t5 if t5 is not None else target)
                if high >= term_tp5:
                    tp5_hit = True
                    ret_pct = realized + rem * ((term_tp5 / entry - 1.0) * 100.0) - COST_PCT
                    return {
                        "outcome": "WIN", "exit_i": j,
                        "tp1_hit": True, "tp2_hit": True, "tp3_hit": True,
                        "tp4_hit": True, "tp5_hit": True,
                        "ret_pct": ret_pct, "mfe_pct": mfe_pct, "mae_pct": mae_pct,
                        "max_gain_pct": round(mfe_pct, 2), "milestones": reached,
                    }
                if tp3_hit:
                    peak = max(peak, high)
                    base_vol = (
                        sum(float(rows[k][5]) for k in range(max(0, j - 20), j)) / max(1, min(20, j))
                        if j > 0 else 0.0
                    )
                    vol_x_j = (vol_j / base_vol) if base_vol > 0 else 0.0
                    rng_j = max(high - low, 1e-12)
                    uwick_j = max(0.0, high - max(open_p, close)) / rng_j
                    mult = 1.0 if (vol_x_j >= 4.0 and uwick_j >= 0.45) else 2.5
                    trail_dist = max(atr_val * mult, entry * 0.010)
                    be_floor = entry * (1.0 + BREAKEVEN_BUFFER_PCT / 100.0)
                    active_stop = max(active_stop, min(close, max(be_floor, peak - trail_dist)))
            else:
                if high >= target:
                    ret_pct = realized + rem * ((target / entry - 1.0) * 100.0) - COST_PCT
                    return {
                        "outcome": "WIN", "exit_i": j,
                        "tp1_hit": True, "tp2_hit": True, "tp3_hit": True,
                        "tp4_hit": False, "tp5_hit": False,
                        "ret_pct": ret_pct, "mfe_pct": mfe_pct, "mae_pct": mae_pct,
                        "max_gain_pct": round(mfe_pct, 2), "milestones": reached,
                    }
                if tp2_hit:
                    peak = max(peak, high)
                    trail_dist = max(atr_val * 1.8, entry * 0.010)
                    be_floor = entry * (1.0 + BREAKEVEN_BUFFER_PCT / 100.0)
                    active_stop = max(active_stop, min(close, max(be_floor, peak - trail_dist)))
        else:
            if high >= target:
                return {
                    "outcome": "WIN", "exit_i": j,
                    "tp1_hit": True, "tp2_hit": True, "tp3_hit": True,
                    "tp4_hit": False, "tp5_hit": False,
                    "ret_pct": (target / entry - 1.0) * 100.0 - COST_PCT,
                    "mfe_pct": mfe_pct, "mae_pct": mae_pct,
                    "max_gain_pct": round(mfe_pct, 2), "milestones": reached,
                }
        j += 1

    last_idx = max(signal_i + 1, eff_end - 1)
    last = float(rows[min(last_idx, len(rows) - 1)][4])
    mfe_pct = (max_high / entry - 1.0) * 100.0
    mae_pct = (min_low / entry - 1.0) * 100.0
    ret_pct = realized + rem * ((last / entry - 1.0) * 100.0) - COST_PCT
    outcome = "WIN" if (use_partial and tp1_hit and ret_pct > 0.0) else "EXPIRED"
    return {
        "outcome": outcome, "exit_i": min(last_idx, len(rows) - 1),
        "tp1_hit": tp1_hit, "tp2_hit": tp2_hit, "tp3_hit": tp3_hit,
        "tp4_hit": tp4_hit, "tp5_hit": tp5_hit,
        "ret_pct": ret_pct, "mfe_pct": mfe_pct, "mae_pct": mae_pct,
        "max_gain_pct": round(mfe_pct, 2), "milestones": reached,
    }


def run_symbol(symbol, interval="15m", bars=3000, warmup=100,
               min_vol_x=1.05, min_potential_pct=1.2,
               max_potential_pct=200.0, min_score=58.0, min_rr=1.4,
               require_retest=False, require_cvd=True, max_stop_pct=None,
               legacy_mode=False, rows=None, trend_rows=None, btc_trend_rows=None,
               max_atr_pct=None, min_body_ratio=None, max_upper_wick=0.30,
               min_ema20_atr=-2.5, rsi_max=None, min_trend_rsi_1h=42.0):
    eff_bars = min(bars, 1500) if interval == "1d" else (min(bars, 2500) if interval == "4h" else bars)
    rows = list(rows) if rows is not None else _fetch_history(symbol, interval, eff_bars)
    if trend_rows is not None:
        trend_rows = list(trend_rows)
    elif interval == "4h":
        trend_rows = _fetch_history(symbol, "1d", min(1500, max(500, eff_bars)))
    elif interval == "1d":
        trend_rows = rows
    else:
        trend_rows = _fetch_history(symbol, "4h", max(500, eff_bars // 4))

    if btc_trend_rows is not None:
        btc_trend_rows = list(btc_trend_rows)
    elif interval in ("4h", "1d"):
        btc_trend_rows = _fetch_history("BTC", "1d", min(1500, max(500, eff_bars)))
    else:
        btc_trend_rows = trend_rows if symbol == "BTC" else _fetch_history("BTC", "4h", max(500, eff_bars // 4))
    if len(rows) < warmup + 100:
        return None
    trades = []
    i = warmup
    while i < len(rows) - 2:
        signal = _signal_at(rows, i, interval, min_vol_x, min_potential_pct,
                            max_potential_pct, min_score, min_rr, trend_rows,
                            require_retest=require_retest, require_cvd=require_cvd,
                            max_stop_pct=max_stop_pct, legacy_mode=legacy_mode,
                            btc_trend_rows=btc_trend_rows,
                            max_atr_pct=max_atr_pct, min_body_ratio=min_body_ratio,
                            max_upper_wick=max_upper_wick, min_ema20_atr=min_ema20_atr,
                            rsi_max=rsi_max, min_trend_rsi_1h=min_trend_rsi_1h)
        if signal:
            result = _evaluate(rows, i, signal, HORIZON_BARS[interval])
            result.update(signal)
            trades.append(result)
            # Prevent overlapping positions; next setup starts after this one closes.
            i = max(i + 1, result["exit_i"] + 1)
        else:
            i += 1

    if not trades:
        return {"symbol": symbol, "interval": interval, "n": 0, "wins": 0,
                "losses": 0, "expired": 0, "win_pct": None, "avg_win": None,
                "avg_loss": None, "pf": None, "avg_potential": None,
                "avg_rr": None, "avg_hold_bars": None}

    wins = [t for t in trades if t["outcome"] == "WIN"]
    losses = [t for t in trades if t["outcome"] == "LOSS"]
    closed = wins + losses
    gross_wins = sum(max(0, t["ret_pct"]) for t in trades)
    gross_losses = -sum(min(0, t["ret_pct"]) for t in trades)
    milestone_stats = {}
    for pct in EXPANSION_MILESTONES:
        key = str(pct)
        hits = sum(1 for t in trades if t.get("milestones", {}).get(key))
        milestone_stats[key] = {"hits": hits, "rate_pct": hits / len(trades) * 100}

    return {
        "symbol": symbol, "interval": interval, "n": len(trades),
        "wins": len(wins), "losses": len(losses),
        "expired": len([t for t in trades if t["outcome"] == "EXPIRED"]),
        "win_pct": len(wins) / len(closed) * 100 if closed else None,
        "avg_win": mean([t["ret_pct"] for t in wins]) if wins else None,
        "avg_loss": mean([t["ret_pct"] for t in losses]) if losses else None,
        "pf": gross_wins / gross_losses if gross_losses else float("inf"),
        "avg_potential": mean([t["potential_pct"] for t in trades]),
        "avg_rr": mean([t["rr"] for t in trades]),
        "avg_hold_bars": mean([t["exit_i"] - next(i for i, r in enumerate(rows) if r[0] == t["timestamp"]) for t in trades]),
        "milestones": milestone_stats,
        "trades": trades,
    }


def run_backtest(cfg):
    symbols = [str(x).upper() for x in (cfg.get("backtest_symbols", []) or ["BTC", "ETH", "SOL"])]
    intervals = tuple(x for x in cfg.get("backtest_intervals", INTERVALS) if x in INTERVALS) or INTERVALS
    bars = int(cfg.get("backtest_bars", 3000))
    base_kwargs = dict(
        min_vol_x=float(cfg.get("buy_min_vol_x", 1.05)),
        min_potential_pct=float(cfg.get("signal_min_potential_pct", 1.2)),
        max_potential_pct=float(cfg.get("signal_max_potential_pct", 40.0)),
        min_score=float(cfg.get("signal_min_score", 58)),
        min_rr=float(cfg.get("signal_min_rr", 1.4)),
        require_retest=bool(cfg.get("signal_require_retest", False)),
        max_upper_wick=float(cfg.get("absorption_max_upper_wick", 0.30) or 0.30),
        min_ema20_atr=float(cfg.get("absorption_min_ema20_atr", -2.5)),
        min_trend_rsi_1h=float(cfg.get("min_trend_rsi_1h", 42.0) or 0.0),
    )
    results = []
    for sym in symbols:
        for interval in intervals:
            try:
                iv_def = interval_risk_defaults(interval, cfg)
                r = run_symbol(
                    sym,
                    interval=interval,
                    bars=bars,
                    require_cvd=iv_def["require_cvd"],
                    max_stop_pct=iv_def["max_stop_pct"],
                    max_atr_pct=iv_def["max_atr_pct"],
                    min_body_ratio=iv_def["min_body_ratio"],
                    rsi_max=iv_def["rsi_max"],
                    **base_kwargs,
                )
                if r:
                    results.append(r)
                print(f"[BACKTEST] {sym} {interval}: done")
            except Exception as e:
                print(f"[BACKTEST] {sym} {interval}: error {e}")
    if not results:
        return "Backtest: no data."

    stats_payload = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "stats": {}, "setup_stats": {}}
    setup_buckets = {}
    for r in results:
        if not r.get("n"):
            continue
        stats_payload["stats"][f"{r['symbol']}|{r['interval']}"] = {
            "wins": r["wins"], "losses": r["losses"], "expired": r["expired"],
            "win_pct": r["win_pct"], "sample": r["wins"] + r["losses"],
            "milestones": r.get("milestones", {}),
        }
        for trade in r.get("trades", []):
            if trade.get("outcome") not in ("WIN", "LOSS"):
                continue
            key = f"{r['interval']}|{trade.get('setup_type', 'UNKNOWN')}"
            bucket = setup_buckets.setdefault(key, {"wins": 0, "losses": 0})
            bucket["wins" if trade["outcome"] == "WIN" else "losses"] += 1
    for key, bucket in setup_buckets.items():
        sample = bucket["wins"] + bucket["losses"]
        stats_payload["setup_stats"][key] = {
            **bucket,
            "sample": sample,
            "win_pct": bucket["wins"] / sample * 100 if sample else None,
        }
    try:
        os.makedirs("state", exist_ok=True)
        with open("state/backtest_stats.json", "w", encoding="utf-8") as f:
            json.dump(stats_payload, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"[BACKTEST] unable to persist stats: {e}")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    horizons_str = ", ".join(f"{iv}={HORIZON_BARS[iv]} bars" for iv in intervals)
    lines = [f"📈 <b>MTF CRYPTO BACKTEST</b> · {now}",
             "Closed-candle walk-forward · no look-ahead · conservative same-candle SL/TP handling",
             f"Costs: {COST_PCT:.2f}% round trip · horizons: {horizons_str}",
             ""]
    for r in results:
        if r["win_pct"] is None:
            win = "-"
        else:
            win = f"{r['win_pct']:.1f}%"
        pf = "∞" if r["pf"] == float("inf") else (f"{r['pf']:.2f}" if r["pf"] is not None else "-")
        avgp = f"{r['avg_potential']:.1f}%" if r["avg_potential"] is not None else "-"
        avgr = f"{r['avg_rr']:.2f}" if r["avg_rr"] is not None else "-"
        milestones = r.get("milestones", {})
        expansion = " · ".join(f"+{p}% {milestones.get(str(p), {}).get('rate_pct', 0):.0f}%" for p in EXPANSION_MILESTONES)
        lines.append(f"<b>{r['symbol']} {r['interval']}</b> · setups {r['n']} · win {win} · W/L {r['wins']}/{r['losses']} · expired {r['expired']} · PF {pf} · avg potential {avgp} · avg R:R {avgr}")
        lines.append(f"  Expansion reached: {expansion}")

    closed = [r for r in results if r["n"]]
    total_wins = sum(r["wins"] for r in closed)
    total_losses = sum(r["losses"] for r in closed)
    total_closed = total_wins + total_losses
    if total_closed:
        lines.extend(["", f"<b>Comparable setups: {total_closed}</b> · historical target-before-stop rate {total_wins / total_closed * 100:.1f}%"])
    lines.extend(["", "⚠️ Historical results are descriptive backtest statistics, not a guarantee of future performance."])
    return "\n".join(lines)


if __name__ == "__main__":
    print(run_backtest({"backtest_symbols": ["BTC", "ETH", "SOL"], "backtest_intervals": ["15m", "1h"]}))
