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
import partial_tp
import position_status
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
        # Bar 1: hits TP1 (high=102.5, low=99.5, close=102.0) -> 55% locked at +2%, BE SL -> 100.35
        # Bar 2: drops to BE SL (low=100.2, high=102.0, close=100.3) -> exits remaining 45% at 100.35 -> WIN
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


if __name__ == "__main__":
    unittest.main()
