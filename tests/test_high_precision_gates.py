import json
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import backtest
import exposure
import market_regime
import ml_classifier
import outcome_attribution
import partial_tp
import position_status
import risk_engine
import scanner
import signals
import smart_money_scanner
import traps
import walk_forward
from botutil import _format_buy_message


class HighPrecisionGatesTests(unittest.TestCase):
    def test_hard_regime_block(self):
        blocked, reason = market_regime.is_buy_regime_blocked({"state": "BEARISH", "btc_trend": "BEARISH", "breadth_pct": 30, "volatility": "NORMAL", "momentum_20": -1.0})
        self.assertTrue(blocked)
        self.assertIn("bearish", reason)

        blocked, reason = market_regime.is_buy_regime_blocked({"state": "SIDEWAYS", "btc_trend": "MIXED", "breadth_pct": 50, "volatility": "NORMAL", "momentum_20": -3.2})
        self.assertTrue(blocked)
        self.assertEqual(reason, "btc_dump_cascade")

        blocked, reason = market_regime.is_buy_regime_blocked({"state": "BULLISH", "btc_trend": "BULLISH", "breadth_pct": 62, "volatility": "NORMAL", "momentum_20": 2.4})
        self.assertFalse(blocked)

    def test_price_trap_veto(self):
        n = 25
        opens = [100.0] * n
        highs = [101.0] * n
        lows = [99.0] * n
        closes = [100.5] * n
        vols = [1000.0] * n

        # Clean bullish close
        opens[-1], highs[-1], lows[-1], closes[-1], vols[-1] = 100.0, 102.2, 99.8, 102.0, 1800.0
        is_trap, _ = traps.detect_price_trap(opens, highs, lows, closes, vols, atr=1.2, ema20=100.5)
        self.assertFalse(is_trap)

        # Upper-wick liquidity sweep rejection
        opens[-1], highs[-1], lows[-1], closes[-1], vols[-1] = 100.5, 106.0, 99.5, 100.8, 2000.0
        is_trap, reason = traps.detect_price_trap(opens, highs, lows, closes, vols, atr=1.5, ema20=100.0)
        self.assertTrue(is_trap)
        self.assertEqual(reason, "upper_wick_rejection")

        # Low-volume fake breakout above prior 12-bar high
        opens[-1], highs[-1], lows[-1], closes[-1], vols[-1] = 101.2, 101.6, 100.8, 101.4, 700.0
        is_trap, reason = traps.detect_price_trap(opens, highs, lows, closes, vols, atr=1.0, ema20=100.5)
        self.assertTrue(is_trap)
        self.assertEqual(reason, "low_volume_fake_breakout")

    def test_partial_tp_breakeven_buffer_and_blended_win(self):
        cfg = {
            "tp1_allocation_pct": 40,
            "tp2_allocation_pct": 40,
            "tp3_allocation_pct": 20,
            "move_sl_to_breakeven": True,
            "breakeven_buffer_pct": 0.35,
            "trailing_stop_enabled": True,
            "trailing_after_tp2": True,
            "trailing_atr_mult": 1.8,
        }
        pos = {
            "position_id": "p1",
            "coin": "SOL",
            "entry": 100.0,
            "sl": 97.0,
            "tp1": 102.0,
            "tp2": 104.0,
            "tp3": 106.0,
            "atr": 1.5,
            "tp1_hit": False,
            "tp2_hit": False,
            "tp3_hit": False,
            "status": "open",
        }
        with patch.object(position_status.store, "position_event"), patch.object(position_status.trade_journal, "record"):
            position_status._apply_tp(pos, "tp1", 102.2, cfg=cfg)
        self.assertAlmostEqual(pos["sl"], 100.35, places=4)
        self.assertAlmostEqual(pos["remaining_fraction"], 0.60, places=4)
        self.assertFalse(partial_tp.ratchet_trailing_stop(pos, 103.5, cfg=cfg))

        with patch.object(position_status.store, "position_event"), patch.object(position_status.trade_journal, "record"):
            position_status._apply_tp(pos, "tp2", 104.2, cfg=cfg)
        self.assertTrue(partial_tp.ratchet_trailing_stop(pos, 105.5, cfg=cfg))
        self.assertGreater(pos["sl"], 102.0)

        # Even if price drops back to secured breakeven SL, blended net PnL after 0.30% costs is positive
        net_pnl = partial_tp.compute_blended_pnl_pct(pos, 100.35, round_trip_cost_pct=0.30)
        self.assertGreater(net_pnl, 0.9)

    def test_backtest_evaluate_partial_tp_parity(self):
        # Bar 0: entry=100, stop=97, t1=102, t2=104, target=107
        # Bar 1: hits TP1 (high=102.5, low=99.5, close=102.0) -> 40% locked at +2%, BE SL -> 100.35
        # Bar 2: drops to BE SL (low=100.2, high=102.0, close=100.3) -> exits remaining 60% at 100.35 -> WIN
        rows = [
            [0, 100, 100.5, 99.5, 100, 1000],
            [1, 100, 102.5, 99.5, 102, 1000],
            [2, 102, 102.0, 100.2, 100.3, 1000],
        ]
        sig = {"entry": 100.0, "stop": 97.0, "t1": 102.0, "t2": 104.0, "target": 107.0, "atr": 1.5}
        res = backtest._evaluate(rows, 0, sig, 5, legacy_mode=False)
        self.assertEqual(res["outcome"], "WIN")
        self.assertTrue(res["tp1_hit"])
        self.assertAlmostEqual(res["ret_pct"], 0.71, places=4)

    def test_correlation_burst_protection(self):
        ranked = [
            {"coin": "SOL", "score": 90},
            {"coin": "AVAX", "score": 88},
            {"coin": "LINK", "score": 85},
            {"coin": "DOT", "score": 82},
        ]
        # SOL & AVAX highly correlated; LINK uncorrelated
        returns_map = {
            "SOL": [0.01, -0.02, 0.03, -0.01, 0.02] * 6,
            "AVAX": [0.01, -0.02, 0.03, -0.01, 0.02] * 6,
            "LINK": [-0.02, 0.01, -0.01, 0.03, -0.02] * 6,
            "DOT": [-0.02, 0.01, -0.01, 0.03, -0.02] * 6,
        }
        cfg = {
            "max_buy_signals_per_run": 2,
            "max_pairwise_correlation": 0.75,
            "max_cluster_positions": 1,
            "correlation_risk_hard_block": True,
        }
        selected, blocked = exposure.filter_correlated_batch(
            ranked, open_positions=[], cfg=cfg, returns_provider=lambda c: returns_map[c]
        )
        self.assertEqual([s["coin"] for s in selected], ["SOL", "LINK"])
        self.assertEqual(len(blocked), 2)

    def test_ml_purged_walk_forward_and_ms_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            model_path = os.path.join(tmp, "m.pkl")
            scaler_path = os.path.join(tmp, "s.pkl")
            meta_path = os.path.join(tmp, "meta.json")
            with patch.object(ml_classifier, "MODEL_PATH", model_path), \
                 patch.object(ml_classifier, "SCALER_PATH", scaler_path), \
                 patch.object(ml_classifier, "METADATA_PATH", meta_path):
                clf = ml_classifier.MLClassifier(model_type="randomforest", config={"ml_min_samples": 60, "ml_threshold": 0.72})
                # Verify millisecond candle_open_time does not fail extract_features
                vec = clf.extract_features({"entry": 100.0, "candle_open_time": 1_765_000_000_000, "rsi": 55, "vol_x": 1.6})
                self.assertIsNotNone(vec)

                # Verify chronological sorting in prepare_training_data
                hist_path = os.path.join(tmp, "hist.jsonl")
                with open(hist_path, "w", encoding="utf-8") as fh:
                    for cid, ts_ms, out_val in [("b", 1_765_000_900_000, "WIN"), ("a", 1_765_000_000_000, "LOSS")]:
                        fh.write(json.dumps({"kind": "signal", "id": cid, "entry": 100.0, "rsi": 50 if cid == "a" else 70, "candle_open_time": ts_ms}) + "\n")
                        fh.write(json.dumps({"kind": "outcome", "id": cid, "outcome": out_val}) + "\n")
                X_hist, y_hist = clf.prepare_training_data(hist_path)
                self.assertEqual(len(X_hist), 2)
                self.assertEqual(list(y_hist), [0, 1])  # "a" (LOSS) came earlier than "b" (WIN)

                if ml_classifier.SKLEARN_AVAILABLE:
                    rng = np.random.default_rng(42)
                    X = rng.normal(size=(120, len(ml_classifier.FEATURE_COLUMNS))).astype(np.float32)
                    y = (X[:, 1] > 0).astype(np.int32)
                    res = clf.train(X, y, embargo_samples=5)
                    self.assertIn("mean_auc", res)
                    self.assertEqual(clf.metadata["embargo_samples"], 5)
                    self.assertGreater(res["mean_auc"], 0.65)
                    self.assertGreater(clf.metadata["val_auc"], 0.65)

                # Fallback when train_samples < min_samples
                sig = {"entry": 100.0, "candle_open_time": 1_765_000_000_000}
                ml_classifier.enhance_signal_with_ml(sig, clf, min_samples=200)
                self.assertEqual(sig["ml_prediction"], "FALLBACK")

    def test_smart_money_telegram_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = smart_money_scanner.SmartMoneySignalEngine(
                telegram_token="tok",
                telegram_chat_id="cid",
                state_path=os.path.join(tmp, "s.json"),
                tracked_path=os.path.join(tmp, "t.json"),
                outcomes_path=os.path.join(tmp, "o.jsonl"),
                telegram_enabled=False,
            )
            with patch.object(smart_money_scanner, "telegram_msg") as tg, \
                 patch.object(smart_money_scanner, "log_signal_to_journal"):
                ok = eng.dispatch_digest([{
                    "signal_id": "1", "symbol": "BTCUSDT", "signal_type": "PRE_BREAKOUT",
                    "entry_price": 100, "stop_loss": 97, "sl_distance_pct": 3.0,
                    "tp1": 104.5, "tp1_gain_pct": 4.5, "tp2": 109, "tp2_gain_pct": 9.0,
                    "accumulation_score": 80, "accumulation_class": "PRE_BREAKOUT",
                    "trend_score": 75, "adx14": 25, "rvol": 1.5, "cvd_slope": 0.1,
                }], macro_regime="BULL", dry_run=False)
                self.assertTrue(ok)
                tg.assert_not_called()

    def test_walk_forward_summarize_intervals(self):
        week_ms = 7 * 86400 * 1000
        results = [
            {
                "symbol": "BTC",
                "interval": "15m",
                "report": {
                    "windows": [{
                        "test_start_ts": 0,
                        "test_end_ts": 4 * week_ms,
                        "trades": [
                            {"outcome": "WIN", "ret_pct": 1.2},
                            {"outcome": "WIN", "ret_pct": 0.9},
                        ] * 10,  # 20 signals over 4 weeks = 5.0/wk
                    }]
                },
            },
            {
                "symbol": "BTC",
                "interval": "1h",
                "report": {
                    "windows": [{
                        "test_start_ts": 0,
                        "test_end_ts": 16 * week_ms,
                        "trades": [
                            {"outcome": "WIN", "ret_pct": 1.5},
                            {"outcome": "LOSS", "ret_pct": -1.8},
                        ] * 16,  # 32 signals over 16 weeks = 2.0/wk
                    }]
                },
            },
        ]
        summary = walk_forward.summarize_intervals(results)
        self.assertAlmostEqual(summary["intervals"]["15m"]["signals_per_week"], 5.0, places=2)
        self.assertAlmostEqual(summary["intervals"]["1h"]["signals_per_week"], 2.0, places=2)
        self.assertAlmostEqual(summary["combined_signals_per_week"], 7.0, places=2)

    def test_concise_trader_signal_message_and_passthrough(self):
        sig = {
            "coin": "SOL",
            "interval": "15m",
            "entry": 100.0,
            "stop": 97.5,
            "t1": 102.0,
            "t2": 104.0,
            "t3": 106.0,
            "trend_4h": "BULLISH",
            "market_regime": "BULLISH",
            "risk_pct": 2.5,
            "potential_pct": 6.0,
            "rr": 2.4,
            "score": 80.0,
            "rsi": 42.0,
            "vol_x": 1.6,
            "chg24": 3.5,
            "star": True,
            "reasons": ["oversold absorption bounce"],
        }
        msg = "\n".join(scanner._signal_message(sig))
        self.assertIn("SPOT BUY · $SOL", msg)
        self.assertIn("Trend:", msg)
        self.assertIn("Entry:", msg)
        self.assertIn("SL:", msg)
        self.assertIn("TP1:", msg)
        self.assertIn("TP2:", msg)
        self.assertIn("TP3:", msg)
        self.assertNotIn("Score:", msg)
        self.assertNotIn("RSI", msg)
        self.assertNotIn("Why:", msg)
        self.assertEqual(_format_buy_message(msg), msg)

    def test_upgraded_absorption_precision_gates(self):
        opens = [100.0, 99.0]
        highs = [101.0, 101.2]
        lows = [98.5, 98.8]
        closes = [99.0, 101.0]
        vols = [1000.0, 1500.0]
        hist = [-0.2, 0.1]
        # Valid impulse bounce within ATR<=2.2%, body>=0.55, wick<=0.30, ema20>=-2.5 ATR
        ok = signals._evaluate_absorption_bounce(
            opens, highs, lows, closes, vols, rsi_prev=36.0, rsi_curr=42.0,
            hist=hist, atr=1.5, taker_buy_ratio=0.58, ema20=102.0,
        )
        self.assertIsNotNone(ok)

        # Rejects high-volatility ATR > 2.2%
        self.assertIsNone(signals._evaluate_absorption_bounce(
            opens, highs, lows, closes, vols, rsi_prev=36.0, rsi_curr=42.0,
            hist=hist, atr=3.0, taker_buy_ratio=0.58, ema20=102.0,
        ))
        # Rejects weak body < 0.55
        self.assertIsNone(signals._evaluate_absorption_bounce(
            [100.0, 100.2], [101.0, 101.5], [98.5, 99.5], [99.0, 100.9], vols,
            rsi_prev=36.0, rsi_curr=42.0, hist=hist, atr=1.5, taker_buy_ratio=0.58, ema20=102.0,
        ))
        # Rejects falling-knife > 2.5 ATR below EMA20
        self.assertIsNone(signals._evaluate_absorption_bounce(
            opens, highs, lows, closes, vols, rsi_prev=36.0, rsi_curr=42.0,
            hist=hist, atr=1.5, taker_buy_ratio=0.58, ema20=106.0,
        ))

    def test_swing_4h_1d_profiles_and_sl_caps(self):
        self.assertIn("swing_4h", signals.STRATEGY_PROFILES)
        self.assertIn("swing_1d", signals.STRATEGY_PROFILES)
        p15 = signals._interval_params("15m")
        p4h = signals._interval_params("4h")
        p1d = signals._interval_params("1d")
        self.assertLessEqual(p15["max_stop_pct"], 0.035)
        self.assertEqual(p4h["max_stop_pct"], 0.055)
        self.assertEqual(p1d["max_stop_pct"], 0.085)
        self.assertTrue(p15["require_cvd"])
        self.assertFalse(p4h["require_cvd"])
        self.assertFalse(p1d["require_cvd"])
        self.assertEqual(signals._higher_trend_interval("4h"), "1d")
        self.assertEqual(signals._higher_trend_interval("1d"), "1d")
        self.assertEqual(p15["tp1_atr"], 1.00)
        self.assertEqual(p4h["tp1_atr"], 1.00)
        self.assertEqual(p1d["tp1_atr"], 1.05)

    def test_swing_signal_message_trend_timeframes(self):
        base = {
            "coin": "ETH", "entry": 2000.0, "stop": 1880.0,
            "t1": 2060.0, "t2": 2120.0, "t3": 2200.0,
            "trend_4h": "BULLISH", "market_regime": "BULLISH",
            "risk_pct": 6.0, "potential_pct": 10.0, "rr": 1.67,
        }
        msg_4h = "\n".join(scanner._signal_message({**base, "interval": "4h"}))
        self.assertIn("SPOT BUY · $ETH</b> (4h)", msg_4h)
        self.assertIn("1d BULLISH · Market BULLISH", msg_4h)
        msg_1d = "\n".join(scanner._signal_message({**base, "interval": "1d"}))
        self.assertIn("SPOT BUY · $ETH</b> (1d)", msg_1d)
        self.assertIn("1d BULLISH · Market BULLISH", msg_1d)

    def test_swing_1d_position_uses_extended_expiry(self):
        from datetime import datetime, timedelta, timezone
        old_ts = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat(timespec="seconds")
        pos_1d = {
            "position_id": "p1d", "coin": "BTC", "interval": "1d", "status": "open",
            "entry": 100.0, "entry_ts": old_ts, "sl": 91.5, "tp1": 105.0, "tp2": 110.0, "tp3": 115.0,
            "notification_enabled": True, "notification_version": 2,
        }
        saved = []
        with patch.object(position_status.position_state, "migrate_positions", return_value=0), \
             patch.object(position_status.positions, "load", return_value=[dict(pos_1d)]), \
             patch.object(position_status.positions, "save", side_effect=saved.append), \
             patch.object(position_status.positions, "_public_price", return_value=101.0), \
             patch.object(position_status, "_load_notifications", return_value={}):
            position_status.run_cycle("tok", "cid", {"position_expiry_days": 14, "swing_1d_expiry_days": 30})
        self.assertEqual(len(saved), 1)
        self.assertEqual(len(saved[0]), 1)
        self.assertEqual(saved[0][0]["status"], "open")

    def test_tp1_floor_plus_breakeven_net_positive_after_costs(self):
        # 50% closed at min +0.85% TP1 floor + 50% closed at +0.35% BE buffer, minus 0.30% cost
        rows = [
            [0, 100.0, 100.2, 99.8, 100.0, 10.0],
            [1, 100.0, 100.90, 99.6, 100.5, 10.0],
            [2, 100.5, 100.6, 100.2, 100.35, 10.0],
        ]
        signal = {"entry": 100.0, "stop": 96.5, "t1": 100.85, "t2": 102.2, "target": 103.8, "atr": 0.7}
        res = backtest._evaluate(rows, 0, signal, 5, legacy_mode=False)
        self.assertEqual(res["outcome"], "WIN")
        self.assertGreater(res["ret_pct"], 0.20)

    def test_risk_parity_r_multiple_and_drawdown(self):
        self.assertAlmostEqual(risk_engine.r_multiple(-8.5, 8.5), -1.0, places=4)
        self.assertAlmostEqual(risk_engine.risk_parity_return_pct(-8.5, 8.5, 1.0), -1.0, places=4)
        self.assertAlmostEqual(risk_engine.risk_parity_return_pct(3.0, 2.0, 1.0), 1.5, places=4)

        def fake_signal(i, train, all_rows):
            if i == 10:
                return {"entry": 100.0, "stop": 91.5, "risk_pct": 8.5}
            return None

        def fake_outcome(i, signal, all_rows):
            ret = -8.5
            rp = risk_engine.risk_parity_return_pct(ret, signal["risk_pct"], 1.0)
            return {
                "outcome": "LOSS",
                "ret_pct": ret,
                "risk_pct": signal["risk_pct"],
                "r_multiple": risk_engine.r_multiple(ret, signal["risk_pct"]),
                "risk_parity_ret_pct": rp,
            }

        rows = [[k * 3600000, 100, 101, 99, 100, 100] for k in range(30)]
        rep = walk_forward.evaluate_windows(rows, fake_signal, fake_outcome, train_bars=10, test_bars=15, step_bars=15, min_train_bars=10)
        self.assertAlmostEqual(rep["summary"]["max_drawdown_pct"], 8.5, places=2)
        self.assertAlmostEqual(rep["summary"]["risk_parity_max_drawdown_pct"], 1.0, places=2)
        self.assertAlmostEqual(rep["summary"]["r_expectancy"], -1.0, places=4)

    def test_orderbook_liquidity_guard(self):
        cfg = {"orderbook_max_spread_pct": 0.20, "default_position_notional_usdt": 300.0, "orderbook_min_depth_mult": 1.0}
        with patch.object(scanner, "http_json", return_value={"bids": [["100.0", "5.0"]], "asks": [["100.1", "5.0"]]}):
            ok, reason, meta = scanner._check_orderbook_liquidity("SOL", cfg)
            self.assertTrue(ok)
            self.assertEqual(reason, "ok")
            self.assertLess(meta["spread_pct"], 0.20)
        with patch.object(scanner, "http_json", return_value={"bids": [["100.0", "5.0"]], "asks": [["100.5", "5.0"]]}):
            ok, reason, _ = scanner._check_orderbook_liquidity("SOL", cfg)
            self.assertFalse(ok)
            self.assertEqual(reason, "orderbook_spread")
        with patch.object(scanner, "http_json", return_value={"bids": [["100.0", "5.0"]], "asks": [["100.1", "1.0"]]}):
            ok, reason, _ = scanner._check_orderbook_liquidity("SOL", cfg)
            self.assertFalse(ok)
            self.assertEqual(reason, "orderbook_thin_depth")

    def test_1h_weak_htf_rsi_gate(self):
        rows_1h = []
        base_ms = 1730000000000
        for idx in range(95):
            px = 120.0 - idx * 0.2 if idx < 88 else 102.0 + (idx - 88) * 0.3
            o = px - 0.1
            c = px + 0.35 if idx == 94 else px
            h = max(o, c) + 0.05
            l = min(o, c) - 0.05
            v = 2500.0 if idx >= 93 else 1000.0
            rows_1h.append([base_ms + idx * 3600000, o, h, l, c, v, 0, v * c, 10, v * 0.65])
        trend_rows = [[base_ms + k * 14400000, 100, 101, 95, 96 - k * 0.05, 1000] for k in range(80)]
        # Mocked _evaluate_absorption_bounce + weak 4h RSI (< 42) must reject 1h signal
        audit = scanner.SignalAudit()
        with patch.object(signals, "_fetch_klines", return_value=rows_1h + [rows_1h[-1]]), \
             patch.object(signals, "_trend_filter", return_value={"state": "MIXED", "score": 3, "tf": "4h", "rsi": 35.0}), \
             patch.object(signals, "_evaluate_absorption_bounce", return_value={"entry_price": 104.0, "entry_quality": 80.0, "entry_trigger": "ABSORPTION_BOUNCE", "liquidity_sweep_confirmed": False, "reclaim_confirmed": True, "bos_confirmed": False, "retest_confirmed": True, "confirmation_candle": True, "bos_level": None, "sweep_level": None, "retest_level": 104.0, "retest_distance_pct": 0.0, "extension_pct": 0.0, "confirmation_body": 0.8}), \
             patch.object(signals, "detect_price_trap", return_value=(False, "ok")):
            out = signals.intraday_signal("SOL", interval="1h", cfg={"min_trend_rsi_1h": 42.0, "signal_require_cvd": False}, audit=audit)
        self.assertIsNone(out)
        self.assertEqual(audit.snapshot().get("weak_htf_rsi"), 1)
        # Also verify backtest._signal_at respects min_trend_rsi_1h
        self.assertIsNone(backtest._signal_at(rows_1h, len(rows_1h) - 1, "1h", trend_rows=trend_rows, min_trend_rsi_1h=42.0))

    def test_weekly_scorecard_and_formatter(self):
        from datetime import datetime, timezone
        now_dt = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            jpath = os.path.join(tmp, "journal.jsonl")
            hpath = os.path.join(tmp, "history.jsonl")
            wpath = os.path.join(tmp, "wf.json")
            with open(jpath, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"event": "close", "outcome": "WIN", "realized_pnl_pct": 1.8, "realized_pnl_usdt": 5.4, "tp1_hit": True, "tp2_hit": True, "tp3_hit": False, "ts": "2026-12-16T10:00:00+00:00"}) + "\n")
                fh.write(json.dumps({"event": "close", "outcome": "LOSS", "realized_pnl_pct": -2.0, "realized_pnl_usdt": -6.0, "tp1_hit": False, "tp2_hit": False, "tp3_hit": False, "ts": "2026-12-16T12:00:00+00:00"}) + "\n")
            with open(hpath, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"kind": "outcome", "outcome": "WIN", "outcome_source": "live"}) + "\n")
            with open(wpath, "w", encoding="utf-8") as fh:
                json.dump({"interval_summary": {"15m": {"wins": 32, "closed": 38}}, "combined_signals_per_week": 12.0, "results": []}, fh)
            card = outcome_attribution.build_weekly_scorecard(days=7, journal_path=jpath, history_path=hpath, wf_path=wpath, cfg={"ml_min_samples": 100}, now=now_dt)
            self.assertEqual(card["live"]["closed"], 2)
            self.assertEqual(card["live"]["win_pct"], 50.0)
            self.assertEqual(card["ml_readiness"]["live_labeled_samples"], 1)
            msg = outcome_attribution.format_scorecard_message(card)
            self.assertIn("WEEKLY SCORECARD", msg)
            self.assertIn("COLLECTING (1 / 100", msg)

    def test_dynamic_5tp_scaling_ceilings_and_3tp_backcompat(self):
        # 1d high-vol bull breakout scales much higher (up to <= +200%) than 15m sideways (<= +15%)
        dyn_1d = signals.compute_dynamic_5tp(
            100.0, 15.0, "1d", strategy_name="SQUEEZE_BREAKOUT", trend_state="BULL_EXPANSION", cfg={"tp_cap_1d_pct": 200.0}
        )
        dyn_15m = signals.compute_dynamic_5tp(
            100.0, 2.0, "15m", strategy_name="ABSORPTION_BOUNCE", trend_state="MIXED", cfg={"tp_cap_15m_pct": 15.0}
        )
        self.assertLessEqual(dyn_1d["t5"], 300.0)
        self.assertGreater(dyn_1d["t5"], dyn_1d["t3"])
        self.assertLessEqual(dyn_15m["t5"], 115.0)
        self.assertLess(dyn_15m["t5"], dyn_1d["t5"])
        self.assertTrue(dyn_15m["t1"] < dyn_15m["t2"] < dyn_15m["t3"] <= dyn_15m["t4"] <= dyn_15m["t5"])

        # Backwards compatible 3-TP partial exit still works without tp4/tp5 keys
        pos3 = {"entry": 100.0, "sl": 97.0, "tp1": 102.0, "tp2": 104.0, "tp3": 106.0}
        out3 = partial_tp.apply_partial_exit(pos3, "tp3", 106.0, cfg={"tp1_allocation_pct": 50, "tp2_allocation_pct": 30, "tp3_allocation_pct": 20})
        self.assertEqual(out3["remaining_fraction"], 0.0)

    def test_5tp_barbell_climax_trail_and_profit_protected_no_expiry(self):
        cfg5 = {
            "tp1_allocation_pct": 40, "tp2_allocation_pct": 25, "tp3_allocation_pct": 15,
            "tp4_allocation_pct": 10, "tp5_allocation_pct": 10,
            "move_sl_to_breakeven": True, "breakeven_buffer_pct": 0.35,
            "trailing_stop_enabled": True, "trailing_after_tp2": False, "trailing_after_tp3": True,
            "runner_trail_atr_mult": 2.5, "climax_trail_atr_mult": 1.0, "profit_protected_no_expiry": True,
        }
        pos5 = {
            "position_id": "p5", "coin": "SUI", "interval": "1h", "status": "open",
            "entry": 100.0, "entry_ts": "2020-01-01T00:00:00+00:00",
            "sl": 97.0, "tp1": 102.0, "tp2": 105.0, "tp3": 108.0, "tp4": 115.0, "tp5": 125.0,
            "atr": 2.0, "tp1_hit": False, "tp2_hit": False, "tp3_hit": False, "tp4_hit": False, "tp5_hit": False,
            "notification_enabled": True, "notification_version": 2,
        }
        with patch.object(position_status.store, "position_event"), patch.object(position_status.trade_journal, "record"):
            position_status._apply_tp(pos5, "tp1", 102.0, cfg=cfg5)
            self.assertAlmostEqual(pos5["remaining_fraction"], 0.60, places=4)
            # Not expired even if old once tp1_hit=True and profit_protected_no_expiry=True
            saved = []
            with patch.object(position_status.position_state, "migrate_positions", return_value=0), \
                 patch.object(position_status.positions, "load", return_value=[pos5]), \
                 patch.object(position_status.positions, "save", side_effect=saved.append), \
                 patch.object(position_status.positions, "_public_price", return_value=103.0), \
                 patch.object(position_status, "_load_notifications", return_value={}):
                position_status.run_cycle("tok", "cid", cfg5)
            self.assertEqual(saved[0][0]["status"], "open")

            position_status._apply_tp(pos5, "tp2", 105.0, cfg=cfg5)
            position_status._apply_tp(pos5, "tp3", 108.0, cfg=cfg5)
        self.assertAlmostEqual(pos5["remaining_fraction"], 0.20, places=4)
        # Wide 2.5x ATR trail at 112 -> sl = 112 - 5 = 107.0
        self.assertTrue(partial_tp.ratchet_trailing_stop(pos5, 112.0, cfg=cfg5, vol_x=1.2, upper_wick=0.1))
        self.assertAlmostEqual(pos5["sl"], 107.0, places=4)
        # Blow-off climax exhaustion tightens to 1.0x ATR -> 112 - 2 = 110.0
        self.assertTrue(partial_tp.ratchet_trailing_stop(pos5, 112.0, cfg=cfg5, vol_x=4.5, upper_wick=0.55))
        self.assertAlmostEqual(pos5["sl"], 110.0, places=4)

    def test_orderbook_ask_wall_veto_obi_telegram_5tp_and_ml_features(self):
        cfg = {
            "orderbook_depth_limit": 20, "orderbook_max_spread_pct": 0.20,
            "default_position_notional_usdt": 300.0, "orderbook_min_depth_mult": 1.0,
            "orderbook_max_ask_wall_ratio": 3.0, "orderbook_wall_window_pct": 0.8,
        }
        # Heavy ask wall within +0.8% must be rejected
        wall_book = {
            "bids": [["100.0", "5.0"]],
            "asks": [["100.1", "5.0"], ["100.4", "20.0"]],
        }
        with patch.object(scanner, "http_json", return_value=wall_book):
            ok, reason, meta = scanner._check_orderbook_liquidity("SOL", cfg)
            self.assertFalse(ok)
            self.assertEqual(reason, "orderbook_ask_wall")
            self.assertGreaterEqual(meta["ask_wall_ratio"], 3.0)

        # Positive bid support OBI >= 0.20 passes with positive obi_1pct
        bid_book = {
            "bids": [["100.0", "15.0"], ["99.6", "10.0"]],
            "asks": [["100.1", "5.0"], ["100.5", "2.0"]],
        }
        with patch.object(scanner, "http_json", return_value=bid_book):
            ok, reason, meta = scanner._check_orderbook_liquidity("SOL", cfg)
            self.assertTrue(ok)
            self.assertEqual(reason, "ok")
            self.assertGreaterEqual(meta["obi_1pct"], 0.20)

        # 5-TP concise Telegram card
        msg_5tp = "\n".join(scanner._signal_message({
            "coin": "SUI", "interval": "1d", "trend_4h": "BULLISH", "trend_tf": "1d",
            "market_regime": "BULLISH", "entry": 1.0, "stop": 0.92,
            "t1": 1.08, "t2": 1.18, "t3": 1.35, "t4": 1.65, "t5": 2.20,
        }))
        self.assertIn("TP4:", msg_5tp)
        self.assertIn("TP5:", msg_5tp)
        self.assertNotIn("Score", msg_5tp)

        # ML feature vector includes 4 new features
        for col in ("rs_btc_6bar", "vol_compression", "taker_buy_ratio", "obi_1pct"):
            self.assertIn(col, ml_classifier.FEATURE_COLUMNS)
        clf = ml_classifier.MLClassifier()
        vec = clf.extract_features({
            "price": 100.0, "rs_btc_6bar": 0.04, "vol_compression": 0.72,
            "taker_buy_ratio": 0.61, "obi_1pct": 0.35,
        })
        self.assertEqual(vec.shape[1], len(ml_classifier.FEATURE_COLUMNS))


if __name__ == "__main__":
    unittest.main()
