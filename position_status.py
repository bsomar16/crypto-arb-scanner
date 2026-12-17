#!/usr/bin/env python3
"""Run one position-tracking cycle with lifecycle-only Telegram trade status."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import position_state
import positions
import partial_tp
import signal_history
import signal_lifecycle
import store
import trade_journal
from botutil import fmt_price, log, esc, env_float, telegram_msg, load_json, save_json


def load_config():
    try:
        with open("config.json", "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log("POSITION_STATUS", "config load error:", exc)
        return {}


def _cfg_num(cfg, key, env_name, default):
    return env_float(env_name, cfg.get(key, default))


def _target_line(label, value, hit, closed=False):
    if closed:
        icon = "❌"
    else:
        icon = "✅" if hit else "⏳"
    return f"{icon} <b>{label}:</b> {fmt_price(value)}"


def _status_message(pos, price, terminal_event=None):
    entry = float(pos.get("entry") or 0)
    pct = (price / entry - 1) * 100 if entry else 0.0
    pnl_icon = "🟩" if pct >= 0 else "🟥"
    pnl_emoji = "🚀" if pct >= 0 else "🛑"
    coin = esc(pos.get("coin", "?"))

    if terminal_event == "sl":
        progress = "Stopped Out"
        sl_suffix = "💥 *(Stopped Out)*"
        target_closed = True
    elif terminal_event == "tp1_be":
        progress = "Closed in Profit (TP1 + Breakeven/Trail)"
        sl_suffix = "🛡️ *(Secured Profit Stop)*"
        target_closed = False
    elif terminal_event == "expired":
        progress = "Expired"
        sl_suffix = "⏰ *(Expired)*"
        target_closed = True
    elif pos.get("tp5_hit") or (pos.get("tp3_hit") and pos.get("tp4") is None and pos.get("tp5") is None):
        progress = "All Targets Hit"
        sl_suffix = "🛡️ *(Moved to Breakeven)*" if pos.get("sl_breakeven") else "⛔"
        target_closed = False
    elif pos.get("tp4_hit"):
        progress = "TP4 Hit — Runner Trailing for TP5"
        sl_suffix = "🛡️ *(Trailing Runner)*" if pos.get("trailing_active") else "🛡️ *(Moved to Breakeven)*"
        target_closed = False
    elif pos.get("tp3_hit"):
        progress = "TP3 Hit — Runner Trailing for TP4 / TP5"
        sl_suffix = "🛡️ *(Trailing Runner)*" if pos.get("trailing_active") else "🛡️ *(Moved to Breakeven)*"
        target_closed = False
    elif pos.get("tp1_hit"):
        next_tp = "TP4 / TP5" if pos.get("tp4") is not None else "TP2 / TP3"
        progress = f"TP1 Hit — Waiting for {next_tp}" if pos.get("tp2_hit") else "TP1 Hit — Waiting for TP2 / TP3"
        sl_suffix = "🛡️ *(Moved to Breakeven)*" if pos.get("sl_breakeven") else "⛔"
        target_closed = False
    else:
        progress = "Target Hit"
        sl_suffix = "⛔"
        target_closed = False

    extra_lines = ""
    if pos.get("tp4") is not None:
        extra_lines += f"\n{_target_line('TP4', pos.get('tp4'), bool(pos.get('tp4_hit')), target_closed)}"
    if pos.get("tp5") is not None:
        extra_lines += f"\n{_target_line('TP5', pos.get('tp5'), bool(pos.get('tp5_hit')), target_closed)}"

    return (
        f"📊 <b>${coin} Trade Status</b>\n"
        f"<b>Current Status:</b> {progress}\n"
        f"{pnl_icon} <b>P&L:</b> {pct:+.2f}% {pnl_emoji}\n\n"
        f"<b>Entry:</b> {fmt_price(entry)} ➡️ <b>Now:</b> {fmt_price(price)}\n"
        f"<b>SL:</b> {fmt_price(pos.get('sl'))} {sl_suffix}\n\n"
        f"<b>🎯 Targets:</b>\n"
        f"{_target_line('TP1', pos.get('tp1'), bool(pos.get('tp1_hit')), target_closed)}\n"
        f"{_target_line('TP2', pos.get('tp2'), bool(pos.get('tp2_hit')), target_closed)}\n"
        f"{_target_line('TP3', pos.get('tp3'), bool(pos.get('tp3_hit')), target_closed)}"
        f"{extra_lines}"
    )


def _apply_tp(pos, event, price, cfg=None):
    key = f"{event}_hit"
    pos[key] = True
    pct = ((price / float(pos.get("entry") or 0)) - 1) * 100 if pos.get("entry") else 0.0
    be_before = bool(pos.get("sl_breakeven"))
    partial_tp.apply_partial_exit(pos, event, price, cfg=cfg)
    store.position_event(event, pos["coin"], pos["entry"], price=price)
    trade_journal.record(
        "target", pos["position_id"], coin=pos["coin"], status=pos["status"],
        target=event, price=price, pct=round(pct, 4),
        tp1_hit=pos.get("tp1_hit"), tp2_hit=pos.get("tp2_hit"), tp3_hit=pos.get("tp3_hit"),
        tp4_hit=pos.get("tp4_hit") if pos.get("tp4") is not None else None,
        tp5_hit=pos.get("tp5_hit") if pos.get("tp5") is not None else None,
    )
    if event == "tp1" and not be_before and pos.get("sl_breakeven"):
        trade_journal.record(
            "breakeven", pos["position_id"], coin=pos["coin"], status=pos["status"],
            sl=pos["sl"], reason="TP1 hit",
        )


def _close(pos, status, price, now, outcome):
    entry = float(pos.get("entry") or 0)
    pos["status"] = status
    pos["close_ts"] = now.isoformat(timespec="seconds")
    pos["close_price"] = price
    pos["realized_pnl_pct"] = partial_tp.compute_blended_pnl_pct(pos, price)
    try:
        pos["realized_pnl_usdt"] = round(float(pos.get("notional_usdt") or 0) * pos["realized_pnl_pct"] / 100.0, 8)
    except (TypeError, ValueError):
        pos["realized_pnl_usdt"] = None
    store.position_event("close", pos["coin"], entry, price=price, outcome=status)
    trade_journal.record(
        "close", pos["position_id"], coin=pos["coin"], status=status, outcome=outcome,
        price=price, realized_pnl_pct=pos["realized_pnl_pct"],
        realized_pnl_usdt=pos.get("realized_pnl_usdt"), notional_usdt=pos.get("notional_usdt"),
        tp1_hit=pos.get("tp1_hit"), tp2_hit=pos.get("tp2_hit"), tp3_hit=pos.get("tp3_hit"),
        exchange=pos.get("exchange"), order_id=pos.get("order_id"), mode=pos.get("mode", "paper"),
    )


NOTIFICATION_FILE = "state/position_notifications.json"

def _load_notifications():
    data = load_json(NOTIFICATION_FILE, {})
    return data if isinstance(data, dict) else {}

def _save_notifications(data):
    save_json(NOTIFICATION_FILE, data)

def _send(token, chat_id, message):
    if not message:
        return False
    try:
        telegram_msg(token, chat_id, message)
        return True
    except Exception as exc:
        log("POSITION_STATUS", "telegram error:", exc)
        return False

def _emit_event(token, chat_id, pos, event, message, notifications):
    # Only positions created by the current notification protocol may emit.
    # This silences legacy positions so their old TP/SL events are not replayed.
    if not pos.get("notification_enabled", False) or int(pos.get("notification_version", 0) or 0) < 2:
        return False
    pid = str(pos.get("position_id", "") or "")
    if not pid:
        return False
    sent = notifications.setdefault(pid, {})
    if sent.get(event):
        return False
    if _send(token, chat_id, message):
        sent[event] = True
        _save_notifications(notifications)
        return True
    return False


def run_cycle(token, chat_id, cfg):
    migrated = position_state.migrate_positions()
    if migrated:
        log("POSITION_STATUS", f"migrated {migrated} legacy position field(s)")

    positions_list = positions.load()
    if not positions_list:
        return 0

    expiry_days = _cfg_num(cfg, "position_expiry_days", "POSITION_EXPIRY_DAYS", 14.0)
    now = datetime.now(timezone.utc)
    keep = []
    emitted = 0
    notifications = _load_notifications()

    # Positions created before notification gating was added stay silent.
    # New positions.py records explicitly set notification_enabled=True.
    for existing in positions_list:
        if "notification_enabled" not in existing:
            existing["notification_enabled"] = False
        # Legacy records intentionally remain silent; only newly created
        # notification_version=2 positions can generate Telegram lifecycle alerts.
        pid = str(existing.get("position_id", "") or "")
        if pid:
            sent = notifications.setdefault(pid, {})
            for event in ("tp1", "tp2", "tp3", "tp4", "tp5"):
                if existing.get(f"{event}_hit"):
                    sent.setdefault(event, True)

    for pos in positions_list:
        if pos.get("status") != "open":
            continue
        coin = pos.get("coin", "")
        price = positions._public_price(pos.get("exchange") or "BINANCE", coin)
        if price is None:
            keep.append(pos)
            continue

        pos["last_price"] = price
        entry = float(pos.get("entry") or 0)
        pos["last_pct"] = round((price / entry - 1) * 100 if entry else 0, 2)
        try:
            entry_t = datetime.fromisoformat(pos["entry_ts"])
        except (TypeError, ValueError):
            entry_t = now
        age_days = (now - entry_t).total_seconds() / 86400

        partial_tp.ratchet_trailing_stop(pos, price, cfg)

        def _outcome_details():
            hits = {
                "t1": bool(pos.get("tp1_hit")),
                "t2": bool(pos.get("tp2_hit")),
                "t3": bool(pos.get("tp3_hit")),
            }
            if pos.get("tp4") is not None:
                hits["t4"] = bool(pos.get("tp4_hit"))
            if pos.get("tp5") is not None:
                hits["t5"] = bool(pos.get("tp5_hit"))
            return {
                "staged_targets": pos.get("staged_targets") or {
                    k: v for k, v in (("t1", pos.get("tp1")), ("t2", pos.get("tp2")), ("t3", pos.get("tp3")), ("t4", pos.get("tp4")), ("t5", pos.get("tp5"))) if v is not None
                },
                "staged_target_hits": hits,
                "realized_pnl_pct": pos.get("realized_pnl_pct"),
            }

        pos_expiry_days = max(expiry_days, float(cfg.get("swing_1d_expiry_days", 30))) if pos.get("interval") == "1d" else expiry_days
        profit_protected = bool(cfg.get("profit_protected_no_expiry", True)) and bool(pos.get("tp1_hit"))
        if not profit_protected and age_days >= pos_expiry_days:
            pos["expiry_days"] = round(age_days, 1)
            blended_net = partial_tp.compute_blended_pnl_pct(pos, price, round_trip_cost_pct=0.30)
            outcome = "WIN" if (pos.get("tp1_hit") and blended_net > 0.0) else "EXPIRED"
            _close(pos, "expired", price, now, outcome)
            if _emit_event(token, chat_id, pos, "expired", _status_message(pos, price, "expired"), notifications):
                emitted += 1
            signal_history.record_outcome(pos, outcome, price, details=_outcome_details())
            continue

        if price <= float(pos.get("sl") or 0):
            blended_net = partial_tp.compute_blended_pnl_pct(pos, price, round_trip_cost_pct=0.30)
            if pos.get("tp1_hit") and blended_net > 0.0:
                status = "closed_trail" if pos.get("trailing_active") else "closed_tp1_be"
                _close(pos, status, price, now, "WIN")
                if _emit_event(token, chat_id, pos, "tp1_be", _status_message(pos, price, "tp1_be"), notifications):
                    emitted += 1
                signal_history.record_outcome(pos, "WIN", price, details=_outcome_details())
            else:
                _close(pos, "closed_sl", price, now, "LOSS")
                if _emit_event(token, chat_id, pos, "sl", _status_message(pos, price, "sl"), notifications):
                    emitted += 1
                trade_journal.record("stop", pos["position_id"], coin=coin, price=price, outcome="LOSS")
                signal_history.record_outcome(pos, "LOSS", price, details=_outcome_details())
            continue

        terminal_target = "tp5" if pos.get("tp5") is not None else ("tp4" if pos.get("tp4") is not None else "tp3")
        for event, level in (
            ("tp1", pos.get("tp1")),
            ("tp2", pos.get("tp2")),
            ("tp3", pos.get("tp3")),
            ("tp4", pos.get("tp4")),
            ("tp5", pos.get("tp5")),
        ):
            if level is None:
                continue
            if price >= float(level) and not pos.get(f"{event}_hit"):
                _apply_tp(pos, event, price, cfg=cfg)
                try:
                    signal_lifecycle.record_target(pos, int(event[-1]), price=price)
                except Exception as exc:
                    log("POSITION_STATUS", "lifecycle target error:", exc)
                if event == terminal_target:
                    _close(pos, f"closed_{event}", price, now, "WIN")
                    if _emit_event(token, chat_id, pos, event, _status_message(pos, price), notifications):
                        emitted += 1
                    signal_history.record_outcome(pos, "WIN", price, details=_outcome_details())
                    break
                if _emit_event(token, chat_id, pos, event, _status_message(pos, price), notifications):
                    emitted += 1

        if pos.get("status") == "open":
            keep.append(pos)

    positions.save(keep)
    return emitted


def main() -> int:
    cfg = load_config()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    try:
        alerts = run_cycle(token, chat_id, cfg)
        log("POSITION_STATUS", f"cycle complete; emitted {alerts} status/lifecycle message(s)")
        return 0
    except Exception as exc:
        log("POSITION_STATUS", "cycle failed:", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
