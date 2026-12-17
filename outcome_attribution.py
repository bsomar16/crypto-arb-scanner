#!/usr/bin/env python3
"""Descriptive live-outcome attribution and weekly live-vs-OOS scorecard."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os

COMPONENTS = (
    "compression", "liquidity_sweep", "reclaim", "bos", "retest",
    "volume_acceleration", "early_expansion", "expansion",
)
COMBINATIONS = (
    ("liquidity_sweep", "reclaim", "bos"),
    ("compression", "volume_acceleration", "early_expansion"),
    ("reclaim", "retest"),
)
MILESTONES = (5, 10, 20)


def _is_live_outcome(row):
    return (
        str(row.get("outcome", "")).upper() in ("WIN", "LOSS")
        and str(row.get("outcome_source", "live")).lower() == "live"
    )


def _stats(rows):
    wins = sum(str(r.get("outcome", "")).upper() == "WIN" for r in rows)
    rates = {}
    for milestone in MILESTONES:
        key = str(milestone)
        rates[key] = round(
            sum(bool((r.get("milestones") or {}).get(key)) for r in rows)
            / len(rows) * 100.0, 2
        )
    return {
        "sample": len(rows),
        "wins": wins,
        "losses": len(rows) - wins,
        "win_pct": round(wins / len(rows) * 100.0, 2),
        "milestone_rates": rates,
    }


def aggregate(records, min_samples=20):
    """Return live component/combo stats, optionally scoped by timeframe/setup.

    This is measurement only. Sparse buckets are omitted and no simulated
    outcomes are mixed into the live evidence.
    """
    rows = [r for r in (records or []) if _is_live_outcome(r)]
    minimum = max(1, int(min_samples))
    result = {"components": {}, "combinations": {}, "buckets": {}}

    def add(container, key, chosen):
        if len(chosen) < minimum:
            return
        result[container][key] = _stats(chosen)

    for component in COMPONENTS:
        add("components", component, [
            r for r in rows
            if bool((r.get("component_flags") or {}).get(component))
        ])

    for combo in COMBINATIONS:
        add("combinations", "+".join(combo), [
            r for r in rows
            if all(bool((r.get("component_flags") or {}).get(c)) for c in combo)
        ])

    # More actionable attribution: same interval + setup + component.
    intervals = sorted({str(r.get("interval", "")) for r in rows if r.get("interval")})
    setups = sorted({str(r.get("setup_type", "")) for r in rows if r.get("setup_type")})
    for interval in intervals:
        for setup in setups:
            bucket_rows = [
                r for r in rows
                if str(r.get("interval")) == interval
                and str(r.get("setup_type")) == setup
            ]
            for component in COMPONENTS:
                chosen = [
                    r for r in bucket_rows
                    if bool((r.get("component_flags") or {}).get(component))
                ]
                if len(chosen) >= minimum:
                    result["buckets"][f"{interval}|{setup}|{component}"] = _stats(chosen)

    # Preserve the historical flat component keys while exposing the newer grouped shape.
    for key, value in result["components"].items():
        result.setdefault(key, value)
    return result


def _read_jsonl(path):
    rows = []
    if not path or not os.path.exists(path):
        return rows
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except ValueError:
                    continue
    except OSError:
        return []
    return rows


def _parse_iso(ts):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def build_weekly_scorecard(
    days=7,
    journal_path="state/trade_journal.jsonl",
    history_path="state/signal_history.jsonl",
    wf_path="state/walk_forward_stats.json",
    cfg=None,
    now=None,
):
    """Build a live-vs-backtest performance & ML calibration readiness scorecard."""
    cfg = cfg or {}
    now_dt = now or datetime.now(timezone.utc)
    cutoff = now_dt - timedelta(days=max(1, int(days)))

    journal_rows = _read_jsonl(journal_path)
    weekly_closes = []
    for row in journal_rows:
        if row.get("event") != "close":
            continue
        outcome = str(row.get("outcome", "")).upper()
        if outcome not in ("WIN", "LOSS"):
            continue
        dt = _parse_iso(row.get("ts"))
        if dt is not None and dt >= cutoff:
            weekly_closes.append(row)

    wins = sum(1 for r in weekly_closes if str(r.get("outcome", "")).upper() == "WIN")
    losses = len(weekly_closes) - wins
    n = len(weekly_closes)
    live_wr = round(wins / n * 100.0, 2) if n else None
    tp1_rate = round(sum(1 for r in weekly_closes if r.get("tp1_hit")) / n * 100.0, 1) if n else None
    tp2_rate = round(sum(1 for r in weekly_closes if r.get("tp2_hit")) / n * 100.0, 1) if n else None
    tp3_rate = round(sum(1 for r in weekly_closes if r.get("tp3_hit")) / n * 100.0, 1) if n else None
    pnls_pct = [float(r["realized_pnl_pct"]) for r in weekly_closes if r.get("realized_pnl_pct") is not None]
    pnls_usdt = [float(r["realized_pnl_usdt"]) for r in weekly_closes if r.get("realized_pnl_usdt") is not None]
    gw = sum(x for x in pnls_pct if x > 0)
    gl = abs(sum(x for x in pnls_pct if x <= 0))
    live_pf = round(gw / gl, 3) if gl > 0 else (None if gw == 0 else 999.0)

    history_rows = _read_jsonl(history_path)
    live_outcomes = [r for r in history_rows if r.get("kind") == "outcome" and _is_live_outcome(r)]
    ml_min_samples = int(cfg.get("ml_min_samples", 100) or 100)

    oos_wr = None
    oos_pf = None
    oos_rp_pf = None
    oos_rate = None
    if wf_path and os.path.exists(wf_path):
        try:
            with open(wf_path, "r", encoding="utf-8") as fh:
                wf_data = json.load(fh)
            inv_sum = wf_data.get("interval_summary") or {}
            tot_w = sum(int(v.get("wins", 0) or 0) for v in inv_sum.values())
            tot_c = sum(int(v.get("closed", 0) or 0) for v in inv_sum.values())
            if tot_c > 0:
                oos_wr = round(tot_w / tot_c * 100.0, 2)
            oos_rate = wf_data.get("combined_signals_per_week")
            # Pull combined profit factors across all window trades if present
            all_rets = []
            all_rp = []
            for res in wf_data.get("results") or []:
                for w in (res.get("report") or {}).get("windows") or []:
                    for t in w.get("trades") or []:
                        if t.get("ret_pct") is not None:
                            all_rets.append(float(t["ret_pct"]))
                        if t.get("risk_parity_ret_pct") is not None:
                            all_rp.append(float(t["risk_parity_ret_pct"]))
            if all_rets:
                ogw = sum(x for x in all_rets if x > 0)
                ogl = abs(sum(x for x in all_rets if x <= 0))
                oos_pf = round(ogw / ogl, 3) if ogl > 0 else None
            if all_rp:
                rgw = sum(x for x in all_rp if x > 0)
                rgl = abs(sum(x for x in all_rp if x <= 0))
                oos_rp_pf = round(rgw / rgl, 3) if rgl > 0 else None
        except Exception:
            pass

    return {
        "generated_at": now_dt.isoformat(timespec="seconds"),
        "days": int(days),
        "live": {
            "closed": n,
            "wins": wins,
            "losses": losses,
            "win_pct": live_wr,
            "profit_factor": live_pf,
            "net_pnl_pct": round(sum(pnls_pct), 2) if pnls_pct else 0.0,
            "net_pnl_usdt": round(sum(pnls_usdt), 2) if pnls_usdt else 0.0,
            "tp1_hit_rate_pct": tp1_rate,
            "tp2_hit_rate_pct": tp2_rate,
            "tp3_hit_rate_pct": tp3_rate,
        },
        "oos_baseline": {
            "win_pct": oos_wr,
            "profit_factor": oos_pf,
            "risk_parity_pf": oos_rp_pf,
            "signals_per_week": oos_rate,
        },
        "ml_readiness": {
            "live_labeled_samples": len(live_outcomes),
            "required_samples": ml_min_samples,
            "status": "READY" if len(live_outcomes) >= ml_min_samples else "COLLECTING",
        },
    }


def format_scorecard_message(card):
    """Format weekly live-vs-backtest scorecard for Telegram / console."""
    live = card.get("live") or {}
    oos = card.get("oos_baseline") or {}
    ml = card.get("ml_readiness") or {}
    n = int(live.get("closed", 0) or 0)
    wr_s = f"{live['win_pct']:.1f}%" if live.get("win_pct") is not None else "n/a"
    pf_s = f"{live['profit_factor']:.2f}" if live.get("profit_factor") is not None else "n/a"
    oos_wr = f"{oos['win_pct']:.1f}%" if oos.get("win_pct") is not None else "n/a"
    oos_pf = f"{oos['profit_factor']:.2f}" if oos.get("profit_factor") is not None else "n/a"
    lines = [
        f"📊 <b>WEEKLY SCORECARD ({card.get('days', 7)}d)</b>",
        f"<b>Live Closed:</b> {n} ({live.get('wins', 0)}W / {live.get('losses', 0)}L) · WR {wr_s} · PF {pf_s}",
        f"<b>Net P&L:</b> {float(live.get('net_pnl_pct', 0.0)):+.2f}% (${float(live.get('net_pnl_usdt', 0.0)):+.2f})",
    ]
    if n > 0:
        lines.append(
            f"<b>TP Funnel:</b> TP1 {live.get('tp1_hit_rate_pct', 0):.0f}% · TP2 {live.get('tp2_hit_rate_pct', 0):.0f}% · TP3 {live.get('tp3_hit_rate_pct', 0):.0f}%"
        )
    lines.extend([
        f"<b>OOS Baseline:</b> WR {oos_wr} · PF {oos_pf}" + (f" · {oos['signals_per_week']}/wk" if oos.get("signals_per_week") else ""),
        f"<b>ML Gate:</b> {ml.get('status', 'COLLECTING')} ({ml.get('live_labeled_samples', 0)} / {ml.get('required_samples', 100)} live outcomes)",
    ])
    return "\n".join(lines)
