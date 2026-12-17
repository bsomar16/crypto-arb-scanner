#!/usr/bin/env python3
"""Deterministic partial-take-profit state machine for SPOT positions.

This module manages quantities and risk-state only. It does not submit exchange
orders; live exits must pass through the existing execution engine and SPOT
adapter boundary.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any, Dict, Optional, Tuple


@dataclass(frozen=True)
class TPPlan:
    tp1_allocation_pct: float = 30.0
    tp2_allocation_pct: float = 30.0
    tp3_allocation_pct: float = 40.0
    move_sl_to_breakeven: bool = True
    breakeven_buffer_pct: float = 0.0
    tp4_allocation_pct: float = 0.0
    tp5_allocation_pct: float = 0.0

    def validate(self) -> None:
        values = (
            self.tp1_allocation_pct,
            self.tp2_allocation_pct,
            self.tp3_allocation_pct,
            self.tp4_allocation_pct,
            self.tp5_allocation_pct,
        )
        if any(v < 0 or v > 100 for v in values):
            raise ValueError("TP allocations must be between 0 and 100 percent")
        if abs(sum(values) - 100.0) > 1e-9:
            raise ValueError("TP allocations must total 100 percent")
        if self.breakeven_buffer_pct < 0:
            raise ValueError("breakeven buffer cannot be negative")

    @classmethod
    def from_config(cls, cfg: Dict[str, Any]) -> "TPPlan":
        plan = cls(
            tp1_allocation_pct=float(cfg.get("tp1_allocation_pct", 30.0)),
            tp2_allocation_pct=float(cfg.get("tp2_allocation_pct", 30.0)),
            tp3_allocation_pct=float(cfg.get("tp3_allocation_pct", 40.0)),
            move_sl_to_breakeven=bool(cfg.get("move_sl_to_breakeven", True)),
            breakeven_buffer_pct=float(cfg.get("breakeven_buffer_pct", 0.0)),
            tp4_allocation_pct=float(cfg.get("tp4_allocation_pct", 0.0)),
            tp5_allocation_pct=float(cfg.get("tp5_allocation_pct", 0.0)),
        )
        plan.validate()
        return plan


@dataclass
class TPState:
    entry_qty: float
    remaining_qty: float
    tp1_hit: bool = False
    tp2_hit: bool = False
    tp3_hit: bool = False
    tp4_hit: bool = False
    tp5_hit: bool = False
    sl: Optional[float] = None
    breakeven_activated: bool = False

    def __post_init__(self) -> None:
        if self.entry_qty <= 0:
            raise ValueError("entry_qty must be positive")
        if self.remaining_qty < 0 or self.remaining_qty > self.entry_qty + 1e-12:
            raise ValueError("remaining_qty must be within the entry quantity")

    def snapshot(self) -> Dict[str, Any]:
        return asdict(self)


def _allocation(plan: TPPlan, target: str) -> float:
    return {
        "tp1": plan.tp1_allocation_pct,
        "tp2": plan.tp2_allocation_pct,
        "tp3": plan.tp3_allocation_pct,
        "tp4": plan.tp4_allocation_pct,
        "tp5": plan.tp5_allocation_pct,
    }[target]


def hit_target(state: TPState, plan: TPPlan, target: str, entry_price: float) -> Tuple[float, Dict[str, Any]]:
    """Apply one TP hit and return (quantity_to_exit, event metadata).

    A target can only be consumed once. Quantity is calculated from the original
    entry quantity, so repeated monitor polls remain idempotent.
    """
    plan.validate()
    if target not in {"tp1", "tp2", "tp3", "tp4", "tp5"}:
        raise ValueError("unknown TP target")
    if entry_price <= 0:
        raise ValueError("entry_price must be positive")
    attr = f"{target}_hit"
    if getattr(state, attr):
        return 0.0, {"target": target, "already_hit": True, "remaining_qty": state.remaining_qty}

    qty = state.entry_qty * _allocation(plan, target) / 100.0
    qty = min(qty, state.remaining_qty)
    state.remaining_qty = max(0.0, state.remaining_qty - qty)
    setattr(state, attr, True)

    if target == "tp1" and plan.move_sl_to_breakeven and not state.breakeven_activated:
        state.sl = entry_price * (1.0 + plan.breakeven_buffer_pct / 100.0)
        state.breakeven_activated = True

    return qty, {
        "target": target,
        "exit_qty": qty,
        "remaining_qty": state.remaining_qty,
        "breakeven_activated": state.breakeven_activated,
        "new_sl": state.sl,
    }


def load_plan(cfg: Dict[str, Any]) -> TPPlan:
    return TPPlan.from_config(cfg)


def apply_partial_exit(
    pos: Dict[str, Any],
    target: str,
    price: float,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Apply partial TP allocation, breakeven SL move (+fee buffer), and leg tracking on a position dict."""
    if target not in {"tp1", "tp2", "tp3", "tp4", "tp5"}:
        raise ValueError("unknown TP target")
    cfg = cfg or {}
    entry = float(pos.get("entry") or 0.0)
    plan = TPPlan(
        tp1_allocation_pct=float(cfg.get("tp1_allocation_pct", 50.0)),
        tp2_allocation_pct=float(cfg.get("tp2_allocation_pct", 30.0)),
        tp3_allocation_pct=float(cfg.get("tp3_allocation_pct", 20.0)),
        move_sl_to_breakeven=bool(cfg.get("move_sl_to_breakeven", True)),
        breakeven_buffer_pct=float(cfg.get("breakeven_buffer_pct", 0.0)),
        tp4_allocation_pct=float(cfg.get("tp4_allocation_pct", 0.0)),
        tp5_allocation_pct=float(cfg.get("tp5_allocation_pct", 0.0)),
    )
    plan.validate()

    remaining = float(pos.get("remaining_fraction", 1.0) if pos.get("remaining_fraction") is not None else 1.0)
    alloc_frac = _allocation(plan, target) / 100.0
    exit_frac = min(remaining, alloc_frac)
    has_5tp = (pos.get("tp4") is not None or pos.get("tp5") is not None or plan.tp4_allocation_pct > 0 or plan.tp5_allocation_pct > 0)
    if target == "tp5" or (target == "tp3" and not has_5tp):
        exit_frac = remaining

    legs = list(pos.get("realized_legs") or [])
    if exit_frac > 0.0 and entry > 0.0:
        legs.append({
            "target": target,
            "price": float(price),
            "fraction": round(exit_frac, 6),
            "pnl_pct": round((float(price) / entry - 1.0) * 100.0, 4),
        })
    pos["realized_legs"] = legs
    pos["remaining_fraction"] = round(max(0.0, remaining - exit_frac), 6)

    be_activated = False
    if target == "tp1" and plan.move_sl_to_breakeven and not pos.get("sl_breakeven") and entry > 0.0:
        be_sl = entry * (1.0 + plan.breakeven_buffer_pct / 100.0)
        cur_sl = float(pos.get("sl") or 0.0)
        pos["sl"] = max(cur_sl, be_sl)
        pos["sl_breakeven"] = True
        be_activated = True

    return {
        "target": target,
        "exit_fraction": exit_frac,
        "remaining_fraction": pos["remaining_fraction"],
        "breakeven_activated": be_activated,
        "new_sl": pos.get("sl"),
    }


def ratchet_trailing_stop(
    pos: Dict[str, Any],
    price: float,
    cfg: Optional[Dict[str, Any]] = None,
    vol_x: float = 0.0,
    upper_wick: float = 0.0,
    rsi: Optional[float] = None,
) -> bool:
    """Monotonically trail stop-loss after TP3 (or TP2/TP1) with climax tightening."""
    cfg = cfg or {}
    if not bool(cfg.get("trailing_stop_enabled", True)):
        return False
    require_tp3 = bool(cfg.get("trailing_after_tp3", False))
    require_tp2 = bool(cfg.get("trailing_after_tp2", True))
    if require_tp3:
        if not pos.get("tp3_hit"):
            return False
    elif require_tp2:
        if not pos.get("tp2_hit"):
            return False
    elif not pos.get("tp1_hit"):
        return False
    entry = float(pos.get("entry") or 0.0)
    if entry <= 0.0 or price <= 0.0:
        return False
    peak = max(float(pos.get("peak_price") or entry), float(price))
    pos["peak_price"] = peak
    atr_val = float(pos.get("atr") or 0.0)
    if pos.get("tp3_hit"):
        trail_mult = float(cfg.get("runner_trail_atr_mult", 2.5) or 2.5)
        climax = (float(vol_x or 0.0) >= 4.0 and float(upper_wick or 0.0) >= 0.45) or (
            rsi is not None and float(rsi) > 82.0
        )
        if climax:
            trail_mult = float(cfg.get("climax_trail_atr_mult", 1.0) or 1.0)
    else:
        trail_mult = float(cfg.get("trailing_atr_mult", 1.8) or 1.8)
    trail_dist = (atr_val * trail_mult) if atr_val > 0.0 else (peak * 0.012)
    be_buf = float(cfg.get("breakeven_buffer_pct", 0.0) or 0.0)
    be_floor = entry * (1.0 + be_buf / 100.0)
    candidate = max(be_floor, peak - trail_dist)
    cur_sl = float(pos.get("sl") or 0.0)
    if candidate > cur_sl:
        pos["sl"] = candidate
        pos["trailing_active"] = True
        return True
    return False


def compute_blended_pnl_pct(
    pos: Dict[str, Any],
    close_price: float,
    round_trip_cost_pct: float = 0.0,
) -> float:
    """Compute blended gross or net PnL% across partial TP legs plus remaining close leg."""
    entry = float(pos.get("entry") or 0.0)
    if entry <= 0.0:
        return 0.0
    legs = pos.get("realized_legs") or []
    if not legs:
        gross = (float(close_price) / entry - 1.0) * 100.0
        return round(gross - float(round_trip_cost_pct or 0.0), 4)

    total_frac = 0.0
    blended = 0.0
    for leg in legs:
        frac = float(leg.get("fraction") or 0.0)
        leg_px = float(leg.get("price") or entry)
        blended += frac * ((leg_px / entry - 1.0) * 100.0)
        total_frac += frac
    rem_frac = max(0.0, 1.0 - total_frac)
    if rem_frac > 1e-9:
        blended += rem_frac * ((float(close_price) / entry - 1.0) * 100.0)
    return round(blended - float(round_trip_cost_pct or 0.0), 4)
