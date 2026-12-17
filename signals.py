#!/usr/bin/env python3
"""Crypto-only signal engine: multi-timeframe scalp + small-trade setups."""

import threading
import time

import indicators as ind
from botutil import http_json
import signal_history
from discovery import structure_snapshot
from entry_engine import evaluate_entry
from expansion import classify_expansion
from adaptive import adaptive_thresholds
from target_quality import optimize_targets
from traps import detect_price_trap
from smart_money.volume_cvd import compute_volume_cvd_analytics

BN = "https://data-api.binance.vision"
VALID_INTERVALS = {"5m", "15m", "1h", "4h", "1d"}
_TREND_CACHE = {}
_TREND_LOCK = threading.Lock()
_TREND_CACHE_TTL_SEC = 60.0
_BTC_RET6_CACHE = {}
_BTC_RET6_LOCK = threading.Lock()
_BTC_RET6_TTL_SEC = 120.0

# Strategy-specific BUY profiles. 24h volume remains a liquidity filter only.\n# Recall is intentionally relaxed modestly; core entry confirmation, R:R, target\n# envelope, regime protection, and outcome-aware adaptive screening remain hard gates.\n# These are not an 80% win-rate guarantee; precision is validated out-of-sample.
STRATEGY_PROFILES = {
    "scalp_5m": {"kind": "Scalp", "interval": "5m", "min_vol_x": 1.25, "min_score": 59, "min_rr": 1.80, "stop_atr": 1.15, "target_atr": 3.0},
    "scalp_15m": {"kind": "Scalp", "interval": "15m", "min_vol_x": 1.15, "min_score": 57, "min_rr": 1.70, "stop_atr": 1.40, "target_atr": 4.0},
    "small_trade_1h": {"kind": "Small Trade", "interval": "1h", "min_vol_x": 1.05, "min_score": 55, "min_rr": 1.60, "stop_atr": 1.80, "target_atr": 5.5},
    "swing_4h": {"kind": "Swing 4h", "interval": "4h", "min_vol_x": 1.05, "min_score": 55, "min_rr": 1.50, "stop_atr": 2.00, "target_atr": 4.0},
    "swing_1d": {"kind": "Swing 1d", "interval": "1d", "min_vol_x": 1.05, "min_score": 55, "min_rr": 1.50, "stop_atr": 2.00, "target_atr": 4.8},
}


def _higher_trend_interval(interval):
    if interval in ("4h", "1d"):
        return "1d"
    return "4h"


def _interval_params(interval, cfg=None):
    """Return timeframe-specific stop/target and precision parameters."""
    cfg = cfg or {}
    if interval == "4h":
        return {
            "stop_atr": 2.0,
            "max_stop_pct": min(0.08, max(0.02, float(cfg.get("swing_4h_max_stop_pct", 0.055) or 0.055))),
            "min_stop_pct": 0.015,
            "max_atr_pct": float(cfg.get("swing_4h_max_atr_pct", 0.030) or 0.030),
            "rsi_max": float(cfg.get("swing_4h_rsi_max", 36.0) or 36.0),
            "min_body_ratio": float(cfg.get("swing_4h_min_body_ratio", 0.52) or 0.52),
            "max_upper_wick": float(cfg.get("absorption_max_upper_wick", 0.30) or 0.30),
            "min_ema20_atr": float(cfg.get("absorption_min_ema20_atr", -2.5)),
            "tp1_atr": 1.00,
            "tp2_atr": 2.20,
            "tp3_atr": 4.00,
            "tp1_min_pct": 0.013,
            "require_cvd": bool(cfg.get("swing_require_cvd", False)),
        }
    if interval == "1d":
        return {
            "stop_atr": 2.0,
            "max_stop_pct": min(0.12, max(0.03, float(cfg.get("swing_1d_max_stop_pct", 0.085) or 0.085))),
            "min_stop_pct": 0.020,
            "max_atr_pct": float(cfg.get("swing_1d_max_atr_pct", 0.075) or 0.075),
            "rsi_max": float(cfg.get("swing_1d_rsi_max", 44.0) or 44.0),
            "min_body_ratio": float(cfg.get("swing_1d_min_body_ratio", 0.50) or 0.50),
            "max_upper_wick": float(cfg.get("absorption_max_upper_wick", 0.30) or 0.30),
            "min_ema20_atr": float(cfg.get("absorption_min_ema20_atr", -2.5)),
            "tp1_atr": 1.05,
            "tp2_atr": 2.60,
            "tp3_atr": 4.80,
            "tp1_min_pct": 0.020,
            "require_cvd": bool(cfg.get("swing_require_cvd", False)),
        }
    return {
        "stop_atr": 1.8,
        "max_stop_pct": min(0.045, max(0.01, float(cfg.get("max_stop_pct", 0.035) or 0.035))),
        "min_stop_pct": 0.008,
        "max_atr_pct": float(cfg.get("absorption_max_atr_pct", 0.022) or 0.022),
        "rsi_max": float(cfg.get("absorption_rsi_max", 42.0) or 42.0),
        "min_body_ratio": float(cfg.get("absorption_min_body_ratio", 0.55) or 0.55),
        "max_upper_wick": float(cfg.get("absorption_max_upper_wick", 0.30) or 0.30),
        "min_ema20_atr": float(cfg.get("absorption_min_ema20_atr", -2.5)),
        "tp1_atr": 1.00,
        "tp2_atr": 2.20,
        "tp3_atr": 3.80,
        "tp1_min_pct": 0.0085,
        "require_cvd": bool(cfg.get("signal_require_cvd", True)),
    }


def strategy_profile(interval):
    return next((p for p in STRATEGY_PROFILES.values() if p["interval"] == interval), None)


def rating(s):
    if s >= 85: return "VERY STRONG"
    if s >= 75: return "STRONG BUY"
    if s >= 65: return "BUY"
    if s >= 55: return "WATCH"
    return "AVOID"


def score_daily(dc, vol_ratio, chg24, fng_nudge=0.0):
    s = 0.0
    if dc["close"] > dc["e20"]: s += 15
    if dc["e20"] > dc["e50"]: s += 15
    r = dc["rsi"] or 50
    if 45 <= r <= 68: s += 15
    elif 35 <= r < 45 or 68 < r <= 75: s += 8
    elif 25 <= r < 35 or 75 < r <= 80: s += 3
    if r > 82: s -= 15
    if r < 28: s -= 10
    if dc["macd"] > dc["macd_sig"]: s += 12
    if dc["macd"] > 0: s += 8
    if vol_ratio >= 3: s += 15
    elif vol_ratio >= 2: s += 12
    elif vol_ratio >= 1.5: s += 9
    elif vol_ratio >= 1: s += 5
    elif vol_ratio >= 0.7: s += 2
    if 0 <= chg24 <= 10: s += 10
    elif 10 < chg24 <= 20: s += 6
    elif -5 <= chg24 < 0: s += 4
    elif chg24 > 30: s -= 6
    if dc["macd"] > 0 and dc["macd"] > dc["macd_sig"] and dc["close"] > dc["e20"]: s += 5
    s += fng_nudge
    return max(0.0, min(100.0, s))


def daily_indicators(closes):
    if len(closes) < 15: return None
    e12, e26 = ind.ema(closes, 12), ind.ema(closes, 26)
    macd = [a - b for a, b in zip(e12, e26)]
    sig = ind.ema(macd, 9)
    e20, e50 = ind.ema(closes, 20), ind.ema(closes, 50)
    return {"rsi": ind.rsi(closes), "macd": macd[-1], "macd_sig": sig[-1], "e20": e20[-1], "e50": e50[-1], "close": closes[-1]}


def analyze_coin_daily(coin, fng_nudge=0.0, min_bars=35, vol_map=None):
    try:
        data = http_json(f"{BN}/api/v3/klines?symbol={coin}USDT&interval=1d&limit=70", timeout=15)
        if len(data) < min_bars: return None
        closes = [float(k[4]) for k in data][:-1]; highs = [float(k[2]) for k in data][:-1]; lows = [float(k[3]) for k in data][:-1]
        dc = daily_indicators(closes)
        if dc is None: return None
        t24 = http_json(f"{BN}/api/v3/ticker/24hr?symbol={coin}USDT", timeout=15)
        chg24, qv = float(t24["priceChangePercent"]), float(t24["quoteVolume"])
        vols = [float(k[5]) for k in data][:-1]; vol_x = 1.0
        if vol_map and coin in vol_map: vol_x = vol_map[coin] or 1.0
        elif len(vols) >= 12:
            last, avg = (vols[-1] + vols[-2]) / 2, sum(vols[-22:-2]) / len(vols[-22:-2]); vol_x = last / avg if avg > 0 else 0
        s = score_daily(dc, vol_x, chg24, fng_nudge); a = ind.atr(highs, lows, closes)
        return {"coin":coin,"price":dc["close"],"rsi":round(dc["rsi"],1),"vol_x":round(vol_x,2),"chg":round(chg24,2),"vol_x6":round(vol_x,1),"atr":a,"score":round(s,1),"rating":rating(s),"qv":qv/1e6,"above_e20":dc["close"]>dc["e20"],"macd_bull":dc["macd"]>dc["macd_sig"] and dc["macd"]>0}
    except Exception: return None


def _pct(a,b): return (a/b-1.0)*100.0 if b else 0.0


def _fetch_klines(coin, interval, limit, min_len=70):
    data = http_json(f"{BN}/api/v3/klines?symbol={coin}USDT&interval={interval}&limit={limit}", timeout=15)
    return data if len(data) >= min_len else None


def _trend_filter(coin, interval="4h"):
    cache_key = (str(coin).upper(), interval)
    now = time.monotonic()
    with _TREND_LOCK:
        cached = _TREND_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _TREND_CACHE_TTL_SEC:
            return dict(cached[1]) if cached[1] is not None else None

    used_tf = interval
    min_len = 55 if interval == "1w" else 70
    data = _fetch_klines(coin, interval, 100, min_len=min_len)
    if not data and interval == "1w":
        used_tf = "1d"
        data = _fetch_klines(coin, "1d", 100, min_len=55)
    if not data:
        return None
    closes = [float(k[4]) for k in data]
    if len(closes) < 55:
        return None
    e20 = ind.ema(closes, 20)[-1]
    e50 = ind.ema(closes, 50)[-1]
    m, sig, _ = ind.macd(closes)
    trend_rsi = round(float(ind.rsi(closes, 14) or 50.0), 2)
    if closes[-1] > e20 > e50 and m[-1] >= sig[-1]:
        out = {"state": "BULLISH", "score": 12, "tf": used_tf, "rsi": trend_rsi}
    elif closes[-1] < e20 < e50 and m[-1] < sig[-1]:
        out = {"state": "BEARISH", "score": -10, "tf": used_tf, "rsi": trend_rsi}
    else:
        out = {"state": "MIXED", "score": 3, "tf": used_tf, "rsi": trend_rsi}
    with _TREND_LOCK:
        _TREND_CACHE[cache_key] = (now, dict(out))
    return out


def _btc_ret6_cached(interval="1h"):
    """Fetch closed-candle BTC 6-bar return with TTL cache; returns None on failure."""
    now = time.monotonic()
    with _BTC_RET6_LOCK:
        cached = _BTC_RET6_CACHE.get(interval)
        if cached and (now - cached[0]) < _BTC_RET6_TTL_SEC:
            return cached[1]
    try:
        data = _fetch_klines("BTC", interval, 16, min_len=9)
        if not data or len(data) < 9:
            return None
        # Exclude forming candle cleanly
        closed = data[:-1]
        if len(closed) < 7 or float(closed[-7][4]) <= 0:
            return None
        ret6 = (float(closed[-1][4]) / float(closed[-7][4])) - 1.0
    except Exception:
        return None
    with _BTC_RET6_LOCK:
        _BTC_RET6_CACHE[interval] = (now, ret6)
    return ret6


def compute_dynamic_5tp(
    price,
    atr_val,
    interval,
    strategy_name="ABSORPTION_BOUNCE",
    trend_state="MIXED",
    swing_highs=None,
    cfg=None,
    params=None,
):
    """Compute dynamic Barbell 5-TP targets scaled by ATR, strategy, regime, and resistance."""
    cfg = cfg or {}
    params = params or {}
    px = float(price)
    a = max(float(atr_val or 0.0), px * 0.002)

    tp1_atr = float(params.get("tp1_atr", 1.05 if interval == "1d" else 1.0))
    tp1_min_pct = float(params.get("tp1_min_pct", 0.0115))
    tp2_atr = float(params.get("tp2_atr", 2.4))
    tp3_atr = float(params.get("tp3_atr", 4.0 if interval == "4h" else (4.8 if interval == "1d" else 3.8)))

    t1 = max(px * (1.0 + tp1_min_pct), px + tp1_atr * a)
    t2 = max(t1 * 1.008, px + tp2_atr * a)

    strat_mults = {
        "ABSORPTION_BOUNCE": 1.00,
        "LIQUIDITY_SWEEP": 1.25,
        "SQUEEZE_BREAKOUT": 1.60,
    }
    regime_mults = {
        "SIDEWAYS": 0.85,
        "MIXED": 0.85,
        "NEUTRAL": 0.85,
        "BEARISH": 0.85,
        "BULLISH": 1.15,
        "BULL_EXPANSION": 1.50,
    }
    tf_expansions = {"5m": 1.0, "15m": 1.0, "1h": 1.2, "4h": 1.5, "1d": 2.2}
    strat_m = strat_mults.get(str(strategy_name or "").upper(), 1.00)
    reg_m = regime_mults.get(str(trend_state or "MIXED").upper(), 0.85)
    tf_exp = tf_expansions.get(interval, 1.0)
    dyn_scale = strat_m * reg_m

    default_caps = {"15m": 15.0, "1h": 35.0, "4h": 100.0, "1d": 200.0}
    cap_pct = float(cfg.get(f"tp_cap_{interval}_pct", default_caps.get(interval, 15.0)) or default_caps.get(interval, 15.0))
    cap_px = px * (1.0 + cap_pct / 100.0)

    t3_floor = max(t2 * 1.008, px + tp3_atr * a)
    t3_raw = max(t3_floor, px + tp3_atr * dyn_scale * a)
    t4_raw = max(t3_raw * 1.012, px + 6.5 * dyn_scale * tf_exp * a)
    t5_raw = max(t4_raw * 1.015, px + 11.5 * dyn_scale * tf_exp * a)

    highs_sorted = sorted(float(h) for h in (swing_highs or []) if h and float(h) > t2)

    def _snap(raw_lvl, floor_lvl):
        chosen = raw_lvl
        for res in highs_sorted:
            if raw_lvl * 0.90 <= res <= raw_lvl * 1.08:
                snapped = res * 0.995
                if snapped >= floor_lvl:
                    chosen = snapped
                    break
        return min(cap_px, max(floor_lvl, chosen))

    t1 = min(cap_px, t1)
    t2 = min(cap_px, max(t1, t2))
    t3 = _snap(t3_raw, min(cap_px, t3_floor))
    t4 = _snap(t4_raw, min(cap_px, max(t3 * 1.005, t3)))
    t5 = _snap(t5_raw, min(cap_px, max(t4 * 1.005, t4)))
    t3 = min(t3, cap_px)
    t4 = min(max(t4, t3), cap_px)
    t5 = min(max(t5, t4), cap_px)
    return {
        "t1": t1,
        "t2": t2,
        "t3": t3,
        "t4": t4,
        "t5": t5,
        "cap_pct": cap_pct,
        "dyn_scale": round(dyn_scale, 3),
    }


def _setup_type(price,resistance,support,e20,vol_ratio,macd_rising,rsi):
    near_res=resistance>0 and abs(price/resistance-1)<=0.006; near_support=support>0 and abs(price/support-1)<=0.012
    if price>resistance and vol_ratio>=1.25: return "BREAKOUT"
    if price>e20 and near_res and macd_rising: return "MOMENTUM"
    if price>e20 and (near_support or price<=e20*1.012): return "PULLBACK"
    if rsi<45 and macd_rising and near_support: return "REVERSAL"
    return "MOMENTUM"


def _audit_reject(audit, stage):
    if audit is not None:
        audit.reject(stage)
    return None


def _rsi_pair(closes, period=14):
    """Causal (prev_rsi, curr_rsi) using closed candles only."""
    if len(closes) < period + 2:
        return None, None
    return ind.rsi(closes[:-1], period), ind.rsi(closes, period)


def _evaluate_absorption_bounce(
    opens, highs, lows, closes, vols, rsi_prev, rsi_curr, hist, atr,
    cvd_res=None, taker_buy_ratio=None, rsi_max=42.0,
    ema20=None, max_atr_pct=0.022, min_body_ratio=0.55,
    max_upper_wick=0.30, min_ema20_atr=-2.5,
):
    """Causal oversold institutional-absorption bounce confirmation."""
    if rsi_prev is None or rsi_curr is None:
        return None
    o, h, l, c = opens[-1], highs[-1], lows[-1], closes[-1]
    rng = max(h - l, 1e-12)
    body_ratio = (c - o) / rng
    upper_wick_ratio = max(0.0, h - max(o, c)) / rng
    if not (22.0 <= rsi_prev <= rsi_max and rsi_curr > rsi_prev):
        return None
    if not (c > o and body_ratio >= min_body_ratio and upper_wick_ratio <= max_upper_wick):
        return None
    if len(hist) < 2 or not (hist[-1] > hist[-2]):
        return None
    if atr > 0 and c > 0:
        if (atr / c) > max_atr_pct:
            return None
        if ema20 is not None and ((c - float(ema20)) / atr) < min_ema20_atr:
            return None
    if taker_buy_ratio is not None and taker_buy_ratio < 0.52:
        return None
    if cvd_res is not None and cvd_res.data_confidence >= 40.0:
        if not (cvd_res.cvd_slope_normalized >= -0.01 or cvd_res.absorption_detected or cvd_res.cvd_bullish_divergence):
            return None
    return {
        "entry_price": c,
        "entry_quality": round(min(96.0, 68.0 + body_ratio * 20.0 + max(0.0, (rsi_curr - rsi_prev) * 2.0)), 1),
        "entry_trigger": "ABSORPTION_BOUNCE",
        "liquidity_sweep_confirmed": False,
        "reclaim_confirmed": True,
        "bos_confirmed": False,
        "retest_confirmed": True,
        "confirmation_candle": True,
        "bos_level": None,
        "sweep_level": None,
        "retest_level": c,
        "retest_distance_pct": 0.0,
        "extension_pct": 0.0,
        "confirmation_body": round(body_ratio, 3),
    }


def intraday_signal(coin, interval="15m", limit=180, min_vol_x=None, min_hour_vol=0, chg24=None, min_potential_pct=5.0, max_potential_pct=80.0, min_score=None, min_rr=None, realtime_bars=None, cfg=None, audit=None):
    """Generate a strategy-specific scalp/small-trade setup with structure and liquidity confirmation."""
    profile = strategy_profile(interval)
    if not profile:
        return None
    try:
        effective_min_vol_x = 1.05 if min_vol_x is None else min(profile["min_vol_x"], float(min_vol_x))
        effective_min_score = 58.0 if min_score is None else float(min_score)
        effective_min_rr = 1.4 if min_rr is None else float(min_rr)
        data = _fetch_klines(coin, interval, limit)
        if not data:
            return _audit_reject(audit, "data_fetch")
        # Binance REST includes the currently forming candle. Never score an
        # unclosed candle; realtime_bars are already filtered to closed candles.
        data = data[:-1]
        if realtime_bars:
            # Replace only overlapping closed candles; keep REST history for warm-up.
            merged = {int(k[0]): k for k in data}
            for b in realtime_bars:
                merged[int(b["open_time"])] = [
                    b["open_time"], b["open"], b["high"], b["low"], b["close"],
                    b["volume"], 0, b["quote_volume"]
                ]
            data = [merged[k] for k in sorted(merged)][-limit:]
        opens = [float(k[1]) for k in data]
        closes = [float(k[4]) for k in data]
        highs = [float(k[2]) for k in data]
        lows = [float(k[3]) for k in data]
        vols = [float(k[5]) for k in data]
        qvols = [float(k[7]) for k in data]
        if len(closes) < 70 or (min_hour_vol and sum(qvols[-4:]) < min_hour_vol):
            return _audit_reject(audit, "liquidity")

        e9 = ind.ema(closes, 9)
        e20 = ind.ema(closes, 20)
        e21 = ind.ema(closes, 21)
        m, sig, hist = ind.macd(closes)
        r = ind.rsi(closes, 14) or 50
        a = ind.atr(highs, lows, closes) or closes[-1] * 0.01
        price = closes[-1]
        recent_vol = sum(vols[-2:]) / 2
        base_vol = sum(vols[-22:-2]) / 20
        vol_ratio = recent_vol / base_vol if base_vol > 0 else 0
        strategy_min_vol_x = max(1.05, float(min_vol_x) if min_vol_x is not None else 1.05)
        if vol_ratio < strategy_min_vol_x:
            return _audit_reject(audit, "volume")

        is_trap, _trap_reason = detect_price_trap(opens, highs, lows, closes, vols, a, ema20=e20[-1])
        if is_trap:
            return _audit_reject(audit, "price_trap")

        params = _interval_params(interval, cfg)
        cvd_res = None
        if len(data[0]) >= 10:
            try:
                cvd_res = compute_volume_cvd_analytics(data)
            except Exception:
                cvd_res = None
        if params["require_cvd"] and cvd_res is not None and cvd_res.data_confidence >= 40.0:
            cvd_ok = (
                cvd_res.cvd_slope_normalized >= -0.01
                or cvd_res.absorption_detected
                or cvd_res.cvd_bullish_divergence
            )
            if not cvd_ok:
                return _audit_reject(audit, "cvd_filter")

        resistance = max(highs[-21:-1])
        support = min(lows[-21:-1])
        range_high = max(highs[-12:-1])
        macd_rising = hist[-1] > hist[-2]
        ema_bull = e9[-1] > e21[-1] and price > e20[-1]
        htf = _higher_trend_interval(interval)
        trend = _trend_filter(coin) if htf == "4h" else _trend_filter(coin, htf)
        if not trend:
            return _audit_reject(audit, "trend_data")
        htf_used = trend.get("tf", htf)
        if bool((cfg or {}).get("signal_block_bearish_regime", True)) and trend["state"] == "BEARISH":
            return _audit_reject(audit, "bearish_trend")
        if interval == "1h" and trend.get("rsi") is not None:
            min_htf_rsi = float((cfg or {}).get("min_trend_rsi_1h", 42.0) or 0.0)
            if min_htf_rsi > 0 and float(trend["rsi"]) < min_htf_rsi:
                return _audit_reject(audit, "weak_htf_rsi")

        structure = structure_snapshot(closes, highs, lows)
        cfg_require_retest = bool(cfg.get("signal_require_retest", False)) if cfg else False
        cfg_require_sweep = bool(cfg.get("signal_require_sweep", False)) if cfg else False
        rsi_prev, rsi_curr = _rsi_pair(closes, 14)
        tbr = (cvd_res.taker_buy_ratio if cvd_res is not None else None)
        entry = None
        if not cfg_require_retest and not cfg_require_sweep:
            entry = _evaluate_absorption_bounce(
                opens, highs, lows, closes, vols, rsi_prev, rsi_curr, hist, a,
                cvd_res=(cvd_res if params["require_cvd"] else None), taker_buy_ratio=tbr,
                rsi_max=params["rsi_max"],
                ema20=e20[-1],
                max_atr_pct=params["max_atr_pct"],
                min_body_ratio=params["min_body_ratio"],
                max_upper_wick=params["max_upper_wick"],
                min_ema20_atr=params["min_ema20_atr"],
            )
        else:
            entry = evaluate_entry(
                closes, highs, lows, opens, interval, atr=a,
                require_retest=cfg_require_retest,
                require_sweep=cfg_require_sweep,
            )
        if not entry:
            return _audit_reject(audit, "entry_confirmation")
        near_support = abs(price / support - 1) <= 0.012 if support else False
        if entry.get("entry_trigger") == "ABSORPTION_BOUNCE":
            setup = "REVERSAL"
        else:
            setup = _setup_type(price, resistance, support, e20[-1], vol_ratio, macd_rising, r)
            if structure["choch"] and setup != "BREAKOUT":
                setup = "REVERSAL"
            elif structure["bos"] and price >= range_high and vol_ratio >= 1.15:
                setup = "BREAKOUT"

        if setup == "REVERSAL":
            structure_score = 14 if near_support else 5
        elif setup == "BREAKOUT":
            structure_score = 22 if price >= range_high else 12
        elif setup == "PULLBACK":
            structure_score = 18
        else:
            structure_score = 15

        score = 0.0
        reasons = []
        if ema_bull:
            score += 18
            reasons.append("EMA structure bullish")
        elif price > e20[-1]:
            score += 10
            reasons.append("price above EMA20")
        else:
            score -= 5
        if m[-1] > sig[-1]:
            score += 12
            reasons.append("MACD bullish")
        if macd_rising:
            score += 7
            reasons.append("MACD histogram rising")
        if 48 <= r <= 70:
            score += 10
            reasons.append("RSI healthy")
        elif 40 <= r < 48:
            score += 5
            reasons.append("RSI recovering")
        elif r > 78:
            score -= 8
            reasons.append("RSI extended")
        if vol_ratio >= 2:
            score += 15
            reasons.append(f"volume x{vol_ratio:.1f}")
        elif vol_ratio >= 1.5:
            score += 11
            reasons.append(f"volume x{vol_ratio:.1f}")
        else:
            score += 7
            reasons.append(f"volume x{vol_ratio:.1f}")

        score += structure_score + trend["score"]
        score += min(18.0, structure["score"] * 0.25)
        if structure["higher_lows"]:
            reasons.append("higher lows")
        if structure["bos"]:
            reasons.append("BOS")
        if structure["choch"]:
            reasons.append("CHOCH")
        if structure["liquidity_sweep"]:
            reasons.append("liquidity sweep + reclaim")
        if structure["compression"] > 0.15:
            reasons.append("compression before expansion")
        reasons.append(f"{htf_used} {trend['state'].lower()}")
        score = max(0, min(100, score))

        stop_atr = min(2.0, params["stop_atr"])
        stop_dist = min(max(stop_atr * a, price * params["min_stop_pct"]), price * params["max_stop_pct"])
        stop = price - stop_dist
        risk_pct = _pct(price, stop)
        swing_highs = [
            highs[i] for i in range(1, len(highs) - 1)
            if highs[i] >= highs[i - 1] and highs[i] >= highs[i + 1] and highs[i] > price
        ]
        if resistance > price:
            swing_highs.append(resistance)
        strategy_name = entry.get("entry_trigger") or setup
        dyn5 = compute_dynamic_5tp(
            price, a, interval,
            strategy_name=strategy_name,
            trend_state=trend["state"],
            swing_highs=swing_highs,
            cfg=cfg,
            params=params,
        )
        max_env_px = price * (1.0 + float(max_potential_pct) / 100.0)
        t1_base = dyn5["t1"]
        t2_base = dyn5["t2"]
        target = min(max_env_px, dyn5["t3"])
        t4 = min(max_env_px, max(target, dyn5["t4"]))
        t5 = min(max_env_px, max(t4, dyn5["t5"]))
        potential_core = _pct(target, price)
        if potential_core < min_potential_pct:
            return _audit_reject(audit, "target_potential")
        rr = potential_core / risk_pct if risk_pct > 0 else 0
        potential = _pct(t5, price)
        if trend["state"] == "BEARISH" and (bool((cfg or {}).get("signal_block_bearish_regime", True)) or setup != "REVERSAL"):
            return _audit_reject(audit, "bearish_trend")

        expansion = classify_expansion(closes, highs, lows, vols, a)
        entry_quality = float(entry["entry_quality"])
        if entry["extension_pct"] > 4.0:
            score -= min(10.0, entry["extension_pct"] * 1.5)
        score = max(0.0, min(100.0, score))
        expansion_score = max(0.0, min(100.0, score + min(15.0, max(0.0, potential - 15.0))))
        # Prefer early expansion without accepting a late pump merely because
        # its absolute potential is large.
        expansion_score = round(
            max(0.0, min(100.0, expansion_score * 0.70 + expansion["score"] * 0.30)), 1
        )
        if expansion["state"] == "LATE_EXTENSION" and setup != "REVERSAL":
            return _audit_reject(audit, "late_extension")
        if entry.get("entry_trigger") == "ABSORPTION_BOUNCE":
            score = max(score, 62.0)
            reasons.append("oversold absorption bounce + CVD")
        if expansion["state"] == "EARLY_EXPANSION":
            reasons.append("early expansion")
        elif expansion["state"] == "EXPANSION":
            reasons.append("expansion confirmed")

        provisional = {"coin": coin, "interval": interval, "setup_type": setup}
        outcome_stats = signal_history.comparable_stats(provisional, min_samples=20)
        adaptive_cfg = cfg or {}
        adaptive = adaptive_thresholds(
            interval, setup, effective_min_score, effective_min_vol_x,
            effective_min_rr, outcome_stats, adaptive_cfg,
        )
        if adaptive_cfg.get("adaptive_thresholds_enabled", True):
            if score < adaptive["min_score"] or vol_ratio < adaptive["min_vol_x"] or rr < adaptive["min_rr"]:
                return _audit_reject(audit, "adaptive_thresholds")
        elif score < effective_min_score or vol_ratio < effective_min_vol_x or rr < effective_min_rr:
            return _audit_reject(audit, "thresholds")
        reasons.append(
            f"thresholds {adaptive['mode'].lower()}"
            + (f" ({adaptive['sample']} outcomes)" if adaptive["sample"] else "")
        )

        # Stage the three targets across the modelled move. Mature live
        # TP reach evidence may make a bounded adjustment, but the technical
        # target, R:R, and 5-80% potential envelope remain hard constraints.
        target_evidence = signal_history.staged_target_stats(
            min_samples=int((cfg or {}).get("target_min_samples", 30) or 30)
        )
        target_plan = optimize_targets(
            {
                "entry": price,
                "t1": t1_base,
                "t2": t2_base,
                "t3": target,
                "target": target,
                "risk_pct": risk_pct,
                "rr": effective_min_rr,
                "interval": interval,
                "setup_type": setup,
                "min_potential_pct": min_potential_pct,
                "max_potential_pct": max_potential_pct,
            },
            target_evidence,
            min_samples=int((cfg or {}).get("target_min_samples", 30) or 30),
            enabled=bool((cfg or {}).get("target_optimization_enabled", True)),
        )
        if target_plan["mode"] != "BASE":
            t1, t2, target = target_plan["t1"], target_plan["t2"], target_plan["t3"]
        else:
            t1, t2 = t1_base, t2_base
        t4 = min(max_env_px, max(target, t4))
        t5 = min(max_env_px, max(t4, t5))
        potential_core = _pct(target, price)
        potential = _pct(t5, price)
        rr = potential_core / risk_pct if risk_pct > 0 else 0
        if rr < effective_min_rr or potential_core < min_potential_pct or potential > max_potential_pct + 1e-6:
            return _audit_reject(audit, "target_quality")
        if target_plan["mode"] != "BASE":
            reasons.append(
                f"targets {target_plan['mode'].lower()} "
                f"({target_plan['evidence_sample']} live outcomes)"
            )

        atr50 = ind.atr(highs, lows, closes, 50) if len(closes) >= 52 else a
        vol_compression = round(a / atr50, 4) if (atr50 and atr50 > 0) else 1.0
        coin_ret6 = (closes[-1] / closes[-7] - 1.0) if (len(closes) >= 7 and closes[-7] > 0) else 0.0
        if str(coin).upper() == "BTC":
            rs_btc_6bar = 0.0
        else:
            btc_ret6 = _btc_ret6_cached(interval)
            rs_btc_6bar = round(coin_ret6 - btc_ret6, 5) if btc_ret6 is not None else 0.0

        result = {
            "coin": coin, "interval": interval, "strategy": profile["kind"],
            "candle_open_time": int(data[-1][0]),
            "strategy_id": next(k for k, v in STRATEGY_PROFILES.items() if v is profile),
            "price": price, "entry": price, "stop": stop,
            "t1": t1, "t2": t2, "t3": target, "t4": t4, "t5": t5, "target": t5,
            "dynamic_tp_scale": dyn5["dyn_scale"], "tp_cap_pct": dyn5["cap_pct"],
            "rs_btc_6bar": rs_btc_6bar, "vol_compression": vol_compression,
            "taker_buy_ratio": round(float(tbr), 4) if tbr is not None else 0.5,
            "rsi": round(r, 1), "vol_x": round(vol_ratio, 2), "chg24": round(float(chg24 or 0), 2),
            "st": round(score, 1), "score": round(score, 1), "potential_pct": round(potential, 1),
            "risk_pct": round(risk_pct, 2), "rr": round(rr, 2), "atr": round(a, 6),
            "resistance": resistance, "support": support, "setup_type": setup, "trend_4h": trend["state"], "trend_tf": htf_used,
            "e9_e21": e9[-1] > e21[-1], "macd_rising": macd_rising, "reasons": reasons,
            "entry_quality": round(entry_quality, 1), "expansion_score": round(expansion_score, 1),
            "target_quality_mode": target_plan["mode"],
            "target_quality_adjustment_pct": target_plan["adjustment_pct"],
            "target_quality_evidence_scope": target_plan["evidence_scope"],
            "target_quality_evidence_sample": target_plan["evidence_sample"],
            "expansion_state": expansion["state"], "expansion_volume_ratio": expansion["volume_ratio"],
            "expansion_range_ratio": expansion["expansion"], "expansion_extension_pct": expansion["extension_pct"],
            "entry_trigger": entry["entry_trigger"], "liquidity_sweep_confirmed": entry["liquidity_sweep_confirmed"],
            "reclaim_confirmed": entry["reclaim_confirmed"], "bos_confirmed": entry["bos_confirmed"],
            "retest_confirmed": entry["retest_confirmed"], "confirmation_candle": entry["confirmation_candle"],
            "bos_level": entry["bos_level"], "sweep_level": entry["sweep_level"],
            "retest_level": entry["retest_level"], "retest_distance_pct": entry["retest_distance_pct"],
            "entry_extension_pct": entry["extension_pct"], "confirmation_body": entry["confirmation_body"],
            "structure_score": round(structure["score"], 1), "bos": structure["bos"],
            "choch": structure["choch"], "liquidity_sweep": structure["liquidity_sweep"],
            "higher_lows": structure["higher_lows"], "compression": structure["compression"],
            "cvd_delta_norm": round(cvd_res.delta_norm, 4) if cvd_res is not None else 0.0,
            "cvd_slope": round(cvd_res.cvd_slope_normalized, 4) if cvd_res is not None else 0.0,
            "absorption_detected": bool(cvd_res.absorption_detected) if cvd_res is not None else False,
            "component_flags": {
                "compression": float(structure.get("compression", 0.0)) >= 0.15,
                "liquidity_sweep": bool(entry.get("liquidity_sweep_confirmed")),
                "reclaim": bool(entry.get("reclaim_confirmed")),
                "bos": bool(entry.get("bos_confirmed")),
                "retest": bool(entry.get("retest_confirmed")),
                "volume_acceleration": float(expansion.get("volume_ratio", 0.0)) >= 1.5,
                "early_expansion": expansion["state"] == "EARLY_EXPANSION",
                "expansion": expansion["state"] in ("EARLY_EXPANSION", "EXPANSION"),
                "cvd_positive": bool(cvd_res is not None and (cvd_res.delta_norm > 0 or cvd_res.cvd_slope_normalized >= 0)),
            },
        }
        stats = outcome_stats
        result["historical_win_pct"] = stats["win_pct"]
        result["historical_sample"] = stats["sample"]
        result["historical_wins"] = stats["wins"]
        result["historical_losses"] = stats["losses"]
        result["historical_scope"] = stats["scope"]
        result["historical_avg_mfe_pct"] = stats.get("avg_mfe_pct", 0.0)
        result["historical_avg_mae_pct"] = stats.get("avg_mae_pct", 0.0)
        result["historical_milestone_rates"] = stats.get("milestone_rates", {})
        if stats["win_pct"] is not None:
            scope = "exact setup" if stats["scope"] == "exact" else "setup/timeframe"
            reasons.append(f"historical {stats['win_pct']:.0f}% ({stats['sample']} {scope} results)")
        signal_history.record_signal(result)
        if audit is not None:
            audit.accept("qualified")
        return result
    except Exception:
        if audit is not None:
            audit.reject("exception")
        return None
