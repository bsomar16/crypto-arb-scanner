#!/usr/bin/env python3
"""Trap registry: which coins were recently flagged, with expiry + migration.

Stores {coin: first_flagged_ts} so a coin stays quiet while its gap is
"known", but is allowed to re-alert once TRAP_EXPIRY_DAYS passes.
Auto-migrates the old flat-list format on first load.
"""

import json
import time


def load_traps(path, expiry_days=7.0, now=None):
    """Load trap map {coin: first_flagged_ts}, pruning expired entries.

    Migrates the legacy flat list ["COIN", ...] to the timestamp map
    (entries get `now` as their first-flagged time).
    """
    now = now if now is not None else time.time()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    if isinstance(raw, dict):
        traps = {}
        for k, v in raw.items():
            try:
                traps[str(k)] = float(v)
            except (TypeError, ValueError):
                traps[str(k)] = now
        return prune_expired_traps(traps, expiry_days, now=now)
    if isinstance(raw, list):
        out = {}
        for coin in raw:
            if isinstance(coin, str) and coin:
                out.setdefault(coin, now)
        return prune_expired_traps(out, expiry_days, now=now)
    return {}


def prune_expired_traps(traps, expiry_days=7.0, now=None):
    """Drop coins first-flagged more than expiry_days ago. Pure function."""
    now = now if now is not None else time.time()
    cutoff = now - float(expiry_days) * 86400
    return {k: ts for k, ts in traps.items() if ts >= cutoff}


def mark_flagged(traps, coins, now=None):
    """Tag coins as flagged, keeping each coin's original first-flag ts."""
    now = now if now is not None else time.time()
    for coin in coins:
        traps.setdefault(coin, now)
    return traps


def save_traps(path, traps):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(traps, f, indent=1, sort_keys=True)


def detect_price_trap(opens, highs, lows, closes, vols, atr, ema20=None):
    """Causal chart trap veto on closed candles: upper-wick sweeps, blow-offs, fakeouts.

    Returns (is_trap: bool, reason: str).
    """
    n = len(closes) if closes else 0
    if n < 22 or len(opens) != n or len(highs) != n or len(lows) != n or len(vols) != n:
        return False, "insufficient_bars"
    o = float(opens[-1])
    h = float(highs[-1])
    l = float(lows[-1])
    c = float(closes[-1])
    atr_val = float(atr or 0.0)
    bar_range = max(h - l, 1e-12)
    upper_wick = max(0.0, h - max(o, c))
    upper_wick_ratio = upper_wick / bar_range
    close_pos = (c - l) / bar_range
    body_ratio = abs(c - o) / bar_range

    # 1. Upper-wick liquidity sweep / rejection bar
    if upper_wick_ratio >= 0.48 and (close_pos <= 0.48 or c < o):
        return True, "upper_wick_rejection"

    # 2. Overextended blow-off candle relative to EMA20 or ATR
    if atr_val > 0:
        if ema20 is not None and (c - float(ema20)) / atr_val > 2.3:
            return True, "overextended_above_ema20"
        if bar_range / atr_val > 3.0 and upper_wick_ratio >= 0.35:
            return True, "blowoff_range_wick"

    # 3. Low-volume breakout fakeout above prior 12-bar high
    prior_high = max(float(x) for x in highs[-13:-1])
    base_vol = sum(float(x) for x in vols[-22:-2]) / 20.0
    recent_vol = float(vols[-1])
    vol_ratio = (recent_vol / base_vol) if base_vol > 0 else 1.0
    if c > prior_high and (vol_ratio < 1.15 or body_ratio < 0.30):
        return True, "low_volume_fake_breakout"

    return False, "ok"