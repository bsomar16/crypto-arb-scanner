import json
import os
import unittest


CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config.json")


class ConfigIntegrityTests(unittest.TestCase):
    def test_config_json_has_no_duplicate_keys(self):
        duplicates = []

        def reject_duplicates(pairs):
            obj = {}
            for key, value in pairs:
                if key in obj:
                    duplicates.append(key)
                obj[key] = value
            return obj

        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.loads(fh.read(), object_pairs_hook=reject_duplicates)

        self.assertEqual(duplicates, [], f"Duplicate keys found in config.json: {duplicates}")
        self.assertIsInstance(cfg, dict)

    def test_fail_closed_spot_only_safety_flags(self):
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)

        self.assertFalse(cfg.get("execution_live_enabled"))
        self.assertFalse(cfg.get("execution_allow_market_orders"))
        self.assertFalse(cfg.get("execution_allow_withdrawals"))
        self.assertFalse(cfg.get("shadow_trading_enabled"))
        self.assertLessEqual(float(cfg.get("max_stop_pct", 0.0)), 0.045)
        self.assertLessEqual(float(cfg.get("stoploss_pct", 0.0)), 0.045)
        self.assertLessEqual(float(cfg.get("swing_4h_max_stop_pct", 0.0)), 0.08)
        self.assertLessEqual(float(cfg.get("swing_1d_max_stop_pct", 0.0)), 0.12)
        self.assertIn("4h", cfg.get("buy_intervals", []))
        self.assertIn("1d", cfg.get("buy_intervals", []))
        self.assertEqual(cfg.get("sl_trigger_mode"), "instant")
        self.assertEqual(cfg.get("tp1_allocation_pct"), 50)
        self.assertEqual(
            float(cfg.get("tp1_allocation_pct", 0))
            + float(cfg.get("tp2_allocation_pct", 0))
            + float(cfg.get("tp3_allocation_pct", 0)),
            100.0,
        )
        self.assertTrue(cfg.get("orderbook_guard_enabled"))
        self.assertLessEqual(float(cfg.get("orderbook_max_spread_pct", 1.0)), 0.25)
        self.assertGreaterEqual(float(cfg.get("min_trend_rsi_1h", 0.0)), 40.0)

    def test_single_telegram_buy_emitter_invariant(self):
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)

        self.assertFalse(cfg.get("sls_standalone_signals_enabled"))
        self.assertFalse(cfg.get("smart_money_telegram_enabled"))


if __name__ == "__main__":
    unittest.main()
