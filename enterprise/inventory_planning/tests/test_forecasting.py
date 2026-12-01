# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Unit tests for the pure forecasting maths.

These exercise the deterministic core in isolation — no ORM, no fixtures — so a
regression in the arithmetic is caught immediately and unambiguously.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory_planning -k "test_forecasting"
"""

from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.inventory_planning.models.forecasting import (
    effective_method,
    exponential_smoothing,
    forecast_bias,
    generate_forecast,
    holt_winters_additive,
    forecast_error,
    moving_average,
    weighted_moving_average,
)


class TestForecastingMaths(TestCase):
    async def test_moving_average_uses_last_n(self):
        self.assertAlmostEqual(moving_average([10, 20, 30], 3), 20.0)
        self.assertAlmostEqual(moving_average([10, 20, 30], 2), 25.0)
        # Window larger than history just averages everything available.
        self.assertAlmostEqual(moving_average([10, 20, 30], 9), 20.0)
        self.assertAlmostEqual(moving_average([], 3), 0.0)

    async def test_weighted_moving_average_weights_recent(self):
        # (10*1 + 20*2 + 30*3) / (1+2+3) = 140/6
        self.assertAlmostEqual(weighted_moving_average([10, 20, 30], 3), 140 / 6)
        # A rising series: WMA must exceed the plain MA (recent weighted higher).
        self.assertGreater(
            weighted_moving_average([10, 20, 30], 3),
            moving_average([10, 20, 30], 3),
        )

    async def test_exponential_smoothing_level(self):
        # Start at history[0]=10, then 0.5*20 + 0.5*10 = 15.
        self.assertAlmostEqual(exponential_smoothing([10, 20], 0.5), 15.0)
        # alpha clamped into [0,1]; a flat series smooths to its constant.
        self.assertAlmostEqual(exponential_smoothing([7, 7, 7, 7], 0.3), 7.0)

    async def test_holt_winters_recovers_seasonality(self):
        # Additive seasonal series around a level of 100, no trend.
        pattern = [120, 90, 105, 85]  # season_length 4
        history = pattern * 4  # 16 points = 4 full seasons
        forecast = holt_winters_additive(history, 4, 0.5, 0.0, 0.5, 4)
        self.assertEqual(len(forecast), 4)
        # Seasonal ordering must be preserved: the high season outranks the low.
        self.assertGreater(forecast[0], forecast[1])  # 120-slot > 90-slot
        self.assertGreater(forecast[2], forecast[3])  # 105-slot > 85-slot
        # And the average should sit near the true level.
        self.assertTrue(abs(sum(forecast) / 4 - 100.0) <= 10.0)

    async def test_effective_method_fallbacks(self):
        # Too little history -> Moving Average regardless of request.
        self.assertEqual(effective_method("Holt-Winters", 2, 12, 4), "Moving Average")
        # Holt-Winters with < 2 seasons -> Exponential Smoothing.
        self.assertEqual(effective_method("Holt-Winters", 10, 12, 4), "Exponential Smoothing")
        # Enough history -> honoured.
        self.assertEqual(effective_method("Holt-Winters", 30, 12, 4), "Holt-Winters")
        self.assertEqual(effective_method("Moving Average", 30, 12, 4), "Moving Average")

    async def test_generate_forecast_length_and_fallback(self):
        # Short history forces the Moving-Average fallback -> flat horizon.
        out = generate_forecast("Holt-Winters", [10, 20], 3, ma_window=2, min_history=4)
        self.assertEqual(out, [15.0, 15.0, 15.0])

    async def test_generate_forecast_empty_history(self):
        self.assertEqual(generate_forecast("Moving Average", [], 3), [0.0, 0.0, 0.0])
        self.assertEqual(generate_forecast("Moving Average", [10], 0), [])

    async def test_generate_forecast_clamps_negative(self):
        # A steep decline can drive a Holt-Winters projection negative; demand
        # cannot be negative, so it must clamp at zero.
        declining = [100, 80, 60, 40, 20, 0, 0, 0]
        out = generate_forecast(
            "Holt-Winters",
            declining,
            6,
            season_length=2,
            min_history=2,
            alpha=0.5,
            beta=0.5,
            gamma=0.0,
        )
        self.assertTrue(all(v >= 0.0 for v in out))

    async def test_accuracy_metrics(self):
        # Total miss over total actual: (10 + 10) / 200 -> 10%.
        self.assertAlmostEqual(forecast_error([100, 100], [90, 110]), 10.0)
        # A period that sold nothing still counts (#175): (0 + 300) / 100 -> 300%, where
        # averaging each period's own percentage skipped it and reported 0%.
        self.assertAlmostEqual(forecast_error([100, 0], [100, 300]), 300.0)
        # One quiet period no longer swamps the rest: (35 + 0) / 107 -> ~32.7%, not ~250%.
        self.assertAlmostEqual(forecast_error([7, 100], [42, 100]), 35 / 107 * 100)
        # Nothing sold at all: any forecast is an entire miss; none to score -> None.
        self.assertEqual(forecast_error([0, 0], [5, 5]), 100.0)
        self.assertEqual(forecast_error([0], [0]), 0.0)
        self.assertIsNone(forecast_error([], []))
        # Bias = mean(forecast - actual).
        self.assertAlmostEqual(forecast_bias([100, 100], [110, 110]), 10.0)
        self.assertAlmostEqual(forecast_bias([100, 100], [90, 110]), 0.0)
