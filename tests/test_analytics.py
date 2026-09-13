import unittest
from datetime import datetime, timedelta, timezone

from analytics import (
    backtest_daily_usage,
    forecast_availability,
    predictive_alert_due,
    select_forecast_window,
)


class ForecastAvailabilityTests(unittest.TestCase):
    @staticmethod
    def series(days=8, rate=2.0, start=100.0, recharge_at=None, spike_at=None):
        base = datetime(2026, 9, 1, tzinfo=timezone.utc)
        value = start
        rows = []
        total_hours = days * 24
        for hour in range(total_hours + 1):
            if hour:
                value -= rate / 24.0
            if recharge_at is not None and hour == recharge_at:
                value += 40.0
            if spike_at is not None and hour == spike_at:
                value -= 12.0
            rows.append(
                {
                    "ts": (base + timedelta(hours=hour)).isoformat(),
                    "electricity": round(value, 6),
                }
            )
        return rows

    def test_steady_usage_is_recovered(self):
        result = forecast_availability(self.series(days=8, rate=2.0))
        self.assertAlmostEqual(result["rate_kwh_per_day"], 2.0, delta=0.08)
        self.assertEqual(result["confidence"], "high")
        self.assertGreater(result["days_left"], 35)

    def test_recharge_jump_does_not_reduce_consumption_estimate(self):
        result = forecast_availability(
            self.series(days=10, rate=2.0, recharge_at=24 * 5)
        )
        self.assertAlmostEqual(result["rate_kwh_per_day"], 2.0, delta=0.12)
        self.assertGreaterEqual(result["diagnostics"]["recharge_segments"], 1)

    def test_single_abnormal_drop_is_robustly_clipped(self):
        result = forecast_availability(
            self.series(days=10, rate=1.5, spike_at=24 * 4 + 10)
        )
        self.assertLess(result["rate_kwh_per_day"], 2.5)
        self.assertGreaterEqual(result["diagnostics"]["clipped_days"], 1)

    def test_sparse_history_returns_low_confidence_not_false_precision(self):
        base = datetime(2026, 9, 1, tzinfo=timezone.utc)
        rows = [
            {"ts": base.isoformat(), "electricity": 20.0},
            {"ts": (base + timedelta(hours=6)).isoformat(), "electricity": 19.4},
        ]
        result = forecast_availability(rows)
        self.assertEqual(result["confidence"], "low")
        self.assertIsNotNone(result["rate_kwh_per_day"])
        self.assertIsNotNone(result["days_left"])

    def test_single_sample_has_no_forecast(self):
        result = forecast_availability(
            [{"ts": "2026-09-01T00:00:00+00:00", "electricity": 20}]
        )
        self.assertIsNone(result["rate_kwh_per_day"])
        self.assertIsNone(result["days_left"])

    def test_backtest_calibrates_recency_weight_from_walk_forward_error(self):
        rows = self.series(days=10, rate=2.0)
        backtest = backtest_daily_usage(rows)
        self.assertGreaterEqual(backtest["evaluated_days"], 3)
        self.assertAlmostEqual(backtest["mae"], 0.0, delta=0.08)
        # Identical steady-rate candidates tie, so the stable 5-day default wins.
        self.assertEqual(backtest["best_half_life_days"], 5.0)

        result = forecast_availability(rows)
        self.assertEqual(result["selected_half_life_days"], 5.0)
        self.assertEqual(result["model"], "robust_daily_v3_adaptive")
        self.assertGreaterEqual(result["backtest"]["evaluated_days"], 3)
        self.assertIsNotNone(result["selected_window_days"])

    def test_target_value_forecast_measures_time_to_threshold_not_zero(self):
        rows = self.series(days=4, rate=2.0, start=100.0)
        result = forecast_availability(rows, target_value=20.0)
        # Current value is about 92 after four days: (92 - 20) / 2 = 36 days.
        self.assertAlmostEqual(result["days_left"], 36.0, delta=0.3)
        self.assertEqual(result["target_value"], 20.0)

    def test_predictive_alert_requires_usable_confidence_and_lead_window(self):
        self.assertTrue(
            predictive_alert_due(
                {"confidence": "medium", "days_left": 2.5},
                lead_days=3,
            )
        )
        self.assertFalse(
            predictive_alert_due(
                {"confidence": "low", "days_left": 2.0},
                lead_days=3,
            )
        )
        self.assertFalse(
            predictive_alert_due(
                {"confidence": "high", "days_left": 4.0},
                lead_days=3,
            )
        )
        self.assertFalse(
            predictive_alert_due(
                {"confidence": "high", "days_left": 0.0},
                lead_days=3,
            )
        )

    def test_adaptive_window_rejects_old_regime_that_distorts_recent_usage(self):
        base = datetime(2026, 7, 1, tzinfo=timezone.utc)
        value = 400.0
        rows = []
        for hour in range(40 * 24):
            if hour:
                value -= 0.6 / 24.0
            if hour % 3 == 0:
                rows.append(
                    {
                        "ts": (base + timedelta(hours=hour)).isoformat(),
                        "electricity": value,
                    }
                )

        recent_base = base + timedelta(days=40)
        for hour in range(20 * 24 + 1):
            if hour:
                value -= 6.0 / 24.0
            rows.append(
                {
                    "ts": (recent_base + timedelta(hours=hour)).isoformat(),
                    "electricity": value,
                }
            )

        result = forecast_availability(rows)
        self.assertLessEqual(result["selected_window_days"], 21)
        self.assertAlmostEqual(result["rate_kwh_per_day"], 6.0, delta=0.8)
        self.assertGreaterEqual(
            result["window_selection"]["selected_coverage_ratio"], 0.9
        )
        self.assertGreaterEqual(
            result["window_selection"]["selected_valid_days"], 7
        )

    def test_adaptive_window_prefers_dense_recent_data_over_sparse_long_history(self):
        base = datetime(2026, 8, 1, tzinfo=timezone.utc)
        rows = []
        value = 200.0
        for day in range(20):
            rows.append(
                {
                    "ts": (base + timedelta(days=day)).isoformat(),
                    "electricity": value,
                }
            )
            value -= 1.0

        recent_base = base + timedelta(days=20)
        for hour in range(14 * 24 + 1):
            if hour:
                value -= 3.0 / 24.0
            rows.append(
                {
                    "ts": (recent_base + timedelta(hours=hour)).isoformat(),
                    "electricity": value,
                }
            )

        selected_rows, selection = select_forecast_window(rows)
        self.assertLessEqual(selection["selected_window_days"], 14)
        self.assertGreaterEqual(selection["selected_coverage_ratio"], 0.9)
        self.assertGreaterEqual(selection["selected_valid_days"], 7)
        self.assertLess(len(selected_rows), len(rows))


if __name__ == "__main__":
    unittest.main()
