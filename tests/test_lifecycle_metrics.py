"""Tests for strategy_lifecycle.performance_metrics — rolling window calculations."""

from __future__ import annotations

import unittest
from datetime import date

import numpy as np
import pandas as pd

from quant_platform_kit.strategy_lifecycle.performance_metrics import (
    compute_window_metrics,
    compute_windows,
    normalize_return_matrix,
    normalize_return_series,
    DEFAULT_WINDOWS,
)


class PerformanceMetricsTest(unittest.TestCase):
    def setUp(self):
        np.random.seed(42)
        self.dates = pd.date_range("2025-01-01", periods=252, freq="B")
        self.returns = pd.Series(np.random.normal(0.0008, 0.015, 252), index=self.dates)

    def test_normalize_return_series(self) -> None:
        s = normalize_return_series(self.returns)
        self.assertGreater(len(s), 0)
        # Index should be datetime
        self.assertTrue(pd.api.types.is_datetime64_any_dtype(s.index))

    def test_daily_return_normalization_rejects_duplicate_dates(self) -> None:
        for dates in (
            ["2026-09-08", "2026-09-08"],
            ["2026-09-08T09:00:00", "2026-09-08T16:00:00"],
            ["2026-09-08T09:00:00+08:00", "2026-09-08T16:00:00+08:00"],
        ):
            for values in ([0.01, 0.01], [0.01, -0.02]):
                series = pd.Series(values, index=pd.to_datetime(dates))
                with self.subTest(dates=dates, values=values):
                    for operation in (
                        lambda: normalize_return_series(series),
                        lambda: normalize_return_matrix(series.to_frame("strategy")),
                        lambda: normalize_return_matrix(pd.DataFrame({"as_of": dates, "strategy": values})),
                        lambda: compute_window_metrics(series, window_days=1),
                    ):
                        with self.assertRaisesRegex(ValueError, "^daily return dates must be unique$"):
                            operation()

    def test_duplicate_benchmark_dates_are_rejected_before_comparison(self) -> None:
        returns = pd.Series([0.01, -0.02], index=self.dates[:2])
        benchmark = pd.Series([0.01, 0.01], index=[self.dates[0], self.dates[0]])
        with self.assertRaisesRegex(ValueError, "^daily return dates must be unique$"):
            compute_window_metrics(returns, benchmark_returns=benchmark)

    def test_invalid_return_values_are_rejected(self) -> None:
        for value, message in ((np.nan, "NaN"), (np.inf, "infinite"), (-1.01, "below -100%")):
            with self.subTest(value=value):
                series = pd.Series([0.01, value], index=self.dates[:2])
                with self.assertRaisesRegex(ValueError, message):
                    normalize_return_series(series)

    def test_leading_warmup_nans_are_preserved_not_zero_filled(self) -> None:
        series = pd.Series(
            [np.nan, np.nan, 0.01, -0.02],
            index=self.dates[:4],
        )
        cleaned = normalize_return_series(series)
        self.assertEqual(list(cleaned.to_numpy()), [0.01, -0.02])
        self.assertEqual(cleaned.index[0], self.dates[2])
        wp = compute_window_metrics(series)
        self.assertEqual(wp.observation_count, 2)
        self.assertAlmostEqual(wp.total_return, 1.01 * 0.98 - 1.0)

    def test_mid_series_nan_is_incomplete(self) -> None:
        series = pd.Series([0.01, np.nan, -0.02], index=self.dates[:3])
        with self.assertRaisesRegex(ValueError, "NaN|incomplete"):
            normalize_return_series(series)

    def test_illegal_dates_are_rejected(self) -> None:
        series = pd.Series([0.01, -0.02], index=["not-a-date", "2026-01-02"])
        with self.assertRaisesRegex(ValueError, "invalid"):
            normalize_return_series(series)

    def test_bankruptcy_return_is_terminal_not_ordinary_cagr(self) -> None:
        series = pd.Series([0.01, -1.0], index=self.dates[:2])
        with self.assertRaisesRegex(ValueError, "bankruptcy|terminal"):
            normalize_return_series(series)
        with self.assertRaisesRegex(ValueError, "bankruptcy|terminal"):
            compute_window_metrics(series)
        frame = pd.DataFrame({"as_of": self.dates[:2], "strategy": [0.01, -1.0]})
        with self.assertRaisesRegex(ValueError, "bankruptcy|terminal"):
            normalize_return_matrix(frame)

    def test_matrix_rejects_mid_nan_and_allows_leading_warmup(self) -> None:
        warmup = pd.DataFrame(
            {
                "as_of": self.dates[:4],
                "strategy": [np.nan, np.nan, 0.01, -0.02],
            }
        )
        cleaned = normalize_return_matrix(warmup)
        self.assertEqual(len(cleaned), 2)
        self.assertAlmostEqual(float(cleaned["strategy"].iloc[0]), 0.01)
        mid = pd.DataFrame(
            {
                "as_of": self.dates[:3],
                "strategy": [0.01, np.nan, -0.02],
            }
        )
        with self.assertRaisesRegex(ValueError, "NaN|incomplete|invalid"):
            normalize_return_matrix(mid)

    def test_matrix_allows_per_strategy_staggered_leading_warmup(self) -> None:
        """Each strategy may start later; leading NaNs are warm-up, never zero-filled."""
        staggered = pd.DataFrame(
            {
                "as_of": self.dates[:5],
                "alpha": [np.nan, 0.01, -0.02, 0.03, -0.01],
                "beta": [np.nan, np.nan, np.nan, 0.02, -0.03],
            }
        )
        cleaned = normalize_return_matrix(staggered)
        # Shared all-NaN first row stripped; beta's own leading NaNs remain.
        self.assertEqual(len(cleaned), 4)
        self.assertTrue(np.isnan(cleaned["beta"].iloc[0]))
        self.assertTrue(np.isnan(cleaned["beta"].iloc[1]))
        self.assertAlmostEqual(float(cleaned["alpha"].iloc[0]), 0.01)
        self.assertAlmostEqual(float(cleaned["beta"].iloc[2]), 0.02)
        # Must not silently replace warm-up gaps with zeros.
        self.assertFalse(bool((cleaned["beta"].iloc[:2] == 0.0).any()))

        after_start_nan = pd.DataFrame(
            {
                "as_of": self.dates[:4],
                "alpha": [0.01, -0.02, 0.03, -0.01],
                "beta": [np.nan, 0.02, np.nan, -0.03],
            }
        )
        with self.assertRaisesRegex(ValueError, "NaN|incomplete|invalid"):
            normalize_return_matrix(after_start_nan)

        for bad, message in (
            (np.inf, "infinite|NaN"),
            (-1.1, "below -100%"),
            (-1.0, "bankruptcy|terminal"),
        ):
            with self.subTest(bad=bad):
                frame = pd.DataFrame(
                    {
                        "as_of": self.dates[:3],
                        "alpha": [0.01, -0.02, 0.03],
                        "beta": [np.nan, 0.02, bad],
                    }
                )
                with self.assertRaisesRegex(ValueError, message):
                    normalize_return_matrix(frame)

    def test_compute_window_metrics_basic(self) -> None:
        r = self.returns
        wp = compute_window_metrics(r, window_days=126, window_label="test_6m")
        self.assertGreater(wp.observation_count, 0)
        self.assertEqual(wp.window_name, "test_6m")
        self.assertFalse(np.isnan(wp.sharpe_ratio))
        self.assertFalse(np.isnan(wp.cagr))
        self.assertIsNotNone(wp.start_date)
        self.assertIsNotNone(wp.end_date)

    def test_compute_window_metrics_empty(self) -> None:
        wp = compute_window_metrics(pd.Series(dtype=float), window_days=63, window_label="empty")
        self.assertEqual(wp.observation_count, 0)
        self.assertTrue(np.isnan(wp.sharpe_ratio))

    def test_compute_window_metrics_with_benchmark(self) -> None:
        r = self.returns
        bench = pd.Series(np.random.normal(0.0005, 0.012, 252), index=self.dates)
        wp = compute_window_metrics(r, benchmark_returns=bench, benchmark_symbol="SPY", window_days=126)
        self.assertEqual(wp.benchmark_symbol, "SPY")
        self.assertIsNotNone(wp.benchmark_return)
        self.assertIsNotNone(wp.excess_cagr)
        self.assertIsNotNone(wp.information_ratio)

    def test_non_negative_sharpe(self) -> None:
        r = pd.Series(np.random.normal(0.001, 0.02, 252), index=self.dates)
        wp = compute_window_metrics(r, window_days=252, window_label="full")
        self.assertGreater(wp.sharpe_ratio, -2.0)  # basic sanity

    def test_max_drawdown_non_positive(self) -> None:
        r = pd.Series(np.random.normal(0.001, 0.015, 252), index=self.dates)
        wp = compute_window_metrics(r, window_days=252, window_label="full")
        self.assertLessEqual(wp.max_drawdown, 0)  # DD should be <= 0

    def test_compute_windows_returns_all_windows(self) -> None:
        r = pd.Series(np.random.normal(0.001, 0.015, 300), index=pd.date_range("2025-01-01", periods=300, freq="B"))
        windows = compute_windows(r)
        for w in DEFAULT_WINDOWS:
            self.assertIn(w, windows)
        self.assertEqual(windows[252].window_name, "trailing_1y")

    def test_compute_windows_with_benchmark(self) -> None:
        r = pd.Series(np.random.normal(0.001, 0.015, 252), index=self.dates)
        bench = pd.Series(np.random.normal(0.0005, 0.012, 252), index=self.dates)
        windows = compute_windows(r, benchmark_returns=bench, benchmark_symbol="SPY")
        for w in DEFAULT_WINDOWS:
            self.assertIn(w, windows)
        wp = windows[252]
        self.assertEqual(wp.benchmark_symbol, "SPY")

    def test_win_rate_between_0_and_1(self) -> None:
        r = pd.Series(np.random.normal(0.001, 0.02, 252), index=self.dates)
        wp = compute_window_metrics(r, window_days=252)
        self.assertGreaterEqual(wp.win_rate, 0.0)
        self.assertLessEqual(wp.win_rate, 1.0)

    def test_volatility_positive(self) -> None:
        r = pd.Series(np.random.normal(0.001, 0.015, 252), index=self.dates)
        wp = compute_window_metrics(r, window_days=252)
        self.assertGreater(wp.volatility, 0.0)

    def test_drawdown_includes_initial_capital_for_strategy_and_benchmark(self) -> None:
        for values, expected in (([-0.2, 0.1], -0.2), ([-0.2, -0.1], -0.28), ([0.1, -0.2], -0.2), ([0.1, 0.2], 0.0)):
            with self.subTest(values=values):
                returns = pd.Series(values, index=self.dates[:2])
                wp = compute_window_metrics(returns, benchmark_returns=returns)
                self.assertAlmostEqual(wp.max_drawdown, expected)
                self.assertAlmostEqual(wp.benchmark_max_drawdown, expected)
                self.assertEqual(wp.observation_count, 2)
                self.assertEqual(wp.start_date, self.dates[0].date())
                self.assertAlmostEqual(wp.total_return, (1 + values[0]) * (1 + values[1]) - 1)
                if expected < 0:
                    self.assertAlmostEqual(wp.calmar_ratio, wp.cagr / abs(expected))

    def test_window_slice_rebases_initial_capital_without_extra_observation(self) -> None:
        returns = pd.Series([0.5, -0.2, -0.1], index=self.dates[:3])
        direct = compute_window_metrics(returns, benchmark_returns=returns, window_days=2)
        rolling = compute_windows(returns, benchmark_returns=returns, windows=(2,))[2]
        for wp in (direct, rolling):
            self.assertAlmostEqual(wp.max_drawdown, -0.28)
            self.assertAlmostEqual(wp.benchmark_max_drawdown, -0.28)
            self.assertAlmostEqual(wp.total_return, -0.28)
            self.assertEqual(wp.observation_count, 2)
            self.assertEqual(wp.start_date, self.dates[1].date())
            self.assertEqual(wp.end_date, self.dates[2].date())

    def test_sortino_uses_full_sample_rms_shortfall_and_daily_mar(self) -> None:
        cases = (
            ([0.02, -0.01, 0.02, -0.01], 0.0, 0.005 / np.sqrt(0.0002 / 4) * np.sqrt(252)),
            ([-0.01, -0.01, -0.01], 0.0, -np.sqrt(252)),
            # All returns are positive, but one falls below the daily MAR of .002.
            ([0.001, 0.003, 0.004], 0.504, (0.002 / 3) / np.sqrt(0.000001 / 3) * np.sqrt(252)),
        )
        for values, risk_free_rate, expected in cases:
            with self.subTest(values=values, risk_free_rate=risk_free_rate):
                wp = compute_window_metrics(
                    pd.Series(values, index=self.dates[:len(values)]), risk_free_rate=risk_free_rate,
                )
                self.assertAlmostEqual(wp.sortino_ratio, expected)

    def test_zero_downside_and_empty_inputs_remain_undefined(self) -> None:
        for values in ([0.01, 0.02], [0.0, 0.0], []):
            with self.subTest(values=values):
                returns = pd.Series(values, index=self.dates[:len(values)], dtype=float)
                wp = compute_window_metrics(returns, benchmark_returns=returns)
                self.assertTrue(np.isnan(wp.sortino_ratio))
                if not values:
                    self.assertTrue(np.isnan(wp.max_drawdown))
                    self.assertIsNone(wp.benchmark_return)
                    self.assertIsNone(wp.alpha)

    def test_identical_strategy_and_benchmark_have_zero_daily_alpha(self) -> None:
        returns = pd.Series([0.01, 0.02, 0.03], index=self.dates[:3])
        for risk_free_rate in (0.0, 0.252):
            with self.subTest(risk_free_rate=risk_free_rate):
                wp = compute_window_metrics(returns, benchmark_returns=returns, risk_free_rate=risk_free_rate)
                self.assertAlmostEqual(wp.alpha, 0.0, places=12)
                self.assertAlmostEqual(wp.excess_cagr, 0.0)
                self.assertTrue(np.isnan(wp.information_ratio))

    def test_jensen_alpha_keeps_daily_units_and_non_unit_beta(self) -> None:
        benchmark = pd.Series([-0.01, 0.01, 0.03], index=self.dates[:3])
        # Strategy = 2 * benchmark + .003; daily Rf=.001, so alpha=.003+.001=.004.
        wp = compute_window_metrics(2 * benchmark + 0.003, benchmark_returns=benchmark, risk_free_rate=0.252)
        self.assertAlmostEqual(wp.alpha, 0.004, places=12)

    def test_benchmark_comparisons_use_only_common_dates(self) -> None:
        returns = pd.Series([0.5, 0.002, -0.4, 0.005], index=self.dates[:4])
        benchmark = pd.Series([0.001, 0.002, 0.8], index=self.dates[[1, 3, 4]])
        wp = compute_window_metrics(returns, benchmark_returns=benchmark, risk_free_rate=0.0252)
        # Aligned active returns [.001, .003]: mean=.002, population std=.001.
        self.assertAlmostEqual(wp.information_ratio, 2 * np.sqrt(252))
        # Aligned slope=3, intercept=-.001; daily Rf=.0001 => alpha=-.0008.
        self.assertAlmostEqual(wp.alpha, -0.0008, places=12)
        self.assertAlmostEqual(wp.benchmark_return, 1.001 * 1.002 - 1)
        self.assertAlmostEqual(wp.benchmark_cagr, (1.001 * 1.002) ** 126 - 1)
        self.assertAlmostEqual(wp.excess_cagr, (1.002 * 1.005) ** 126 - (1.001 * 1.002) ** 126)
        self.assertEqual(wp.observation_count, 4)
        self.assertAlmostEqual(wp.total_return, 1.5 * 1.002 * 0.6 * 1.005 - 1)

    def test_constant_benchmark_does_not_identify_beta_or_alpha(self) -> None:
        for constant in (0.0, 0.1):
            with self.subTest(constant=constant):
                returns = pd.Series([0.01, 0.02, 0.03], index=self.dates[:3])
                benchmark = pd.Series(constant, index=self.dates[:3])
                wp = compute_window_metrics(returns, benchmark_returns=benchmark)
                self.assertIsNone(wp.alpha)
                self.assertIsNotNone(wp.benchmark_return)
                self.assertTrue(np.isfinite(wp.information_ratio))

    def test_constant_returns_and_active_returns_have_zero_variance(self) -> None:
        returns = pd.Series([0.1, 0.1, 0.1], index=self.dates[:3])
        wp = compute_window_metrics(returns, benchmark_returns=returns * 0.0)
        self.assertEqual(wp.volatility, 0.0)
        self.assertTrue(np.isnan(wp.sharpe_ratio))
        self.assertTrue(np.isnan(wp.information_ratio))

    def test_absent_overlap_and_single_observation_are_not_regressions(self) -> None:
        returns = pd.Series([-0.2], index=self.dates[:1])
        for benchmark in (pd.Series(dtype=float), pd.Series([0.1], index=self.dates[1:2])):
            wp = compute_window_metrics(returns, benchmark_returns=benchmark)
            self.assertIsNone(wp.benchmark_return)
            self.assertIsNone(wp.excess_cagr)
            self.assertIsNone(wp.information_ratio)
            self.assertIsNone(wp.alpha)
        wp = compute_window_metrics(returns, benchmark_returns=returns)
        self.assertIsNone(wp.alpha)
        self.assertTrue(np.isnan(wp.information_ratio))
        self.assertAlmostEqual(wp.max_drawdown, -0.2)
        self.assertAlmostEqual(wp.benchmark_max_drawdown, -0.2)

    def test_default_annualization_remains_252_for_existing_callers(self) -> None:
        dates = pd.date_range("2026-01-02", periods=126, freq="D")
        # Equal daily returns compounding to +10% over 126 observations.
        daily = (1.10 ** (1.0 / 126.0)) - 1.0
        returns = pd.Series(daily, index=dates)
        wp = compute_window_metrics(returns)
        self.assertEqual(wp.periods_per_year, 252.0)
        self.assertAlmostEqual(wp.total_return, 0.10, places=10)
        self.assertAlmostEqual(wp.cagr, 0.21, places=8)

    def test_natural_day_annualization_basis_365_25(self) -> None:
        dates = pd.date_range("2026-01-02", periods=126, freq="D")
        values = np.full(126, 0.0008)
        values[::2] = 0.0005
        values[-1] = (1.10 / float(np.prod(1.0 + values[:-1]))) - 1.0
        returns = pd.Series(values, index=dates)
        expected = float(1.10 ** (365.25 / 126.0) - 1.0)
        direct = compute_window_metrics(
            returns,
            periods_per_year=365.25,
            calendar_id="CRYPTO_NATURAL_DAY",
            window_label="natural_day_direct",
        )
        via_windows = compute_windows(
            returns,
            windows=(126,),
            periods_per_year=365.25,
            calendar_id="CRYPTO_NATURAL_DAY",
        )[126]
        self.assertEqual(direct.calendar_id, "CRYPTO_NATURAL_DAY")
        self.assertEqual(direct.periods_per_year, 365.25)
        self.assertAlmostEqual(direct.total_return, 0.10, places=10)
        self.assertAlmostEqual(direct.cagr, expected, places=8)
        self.assertAlmostEqual(expected, 0.3182249, places=7)
        self.assertEqual(direct.observation_count, via_windows.observation_count)
        self.assertAlmostEqual(direct.cagr, via_windows.cagr, places=12)
        self.assertAlmostEqual(direct.volatility, via_windows.volatility, places=12)
        self.assertFalse(np.isnan(direct.sharpe_ratio))
        self.assertAlmostEqual(direct.sharpe_ratio, via_windows.sharpe_ratio, places=12)

    def test_invalid_periods_per_year_is_rejected(self) -> None:
        returns = pd.Series([0.01], index=pd.to_datetime(["2026-01-02"]))
        with self.assertRaisesRegex(ValueError, "periods_per_year must be one of"):
            compute_window_metrics(returns, periods_per_year=360.0)

    def test_compare_with_backtest_requires_matching_periods_per_year(self) -> None:
        from quant_platform_kit.strategy_lifecycle.contracts import BacktestResult, WindowPerformance
        from quant_platform_kit.strategy_lifecycle.performance_metrics import (
            annualization_basis_is_comparable,
            compare_with_backtest,
        )

        actual = WindowPerformance(
            window_name="w",
            window_days=20,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 1, 20),
            observation_count=20,
            total_return=0.1,
            cagr=0.2,
            volatility=0.1,
            sharpe_ratio=1.0,
            sortino_ratio=1.0,
            calmar_ratio=1.0,
            max_drawdown=-0.05,
            win_rate=0.5,
            periods_per_year=365.25,
            calendar_id="CRYPTO_NATURAL_DAY",
        )
        legacy = BacktestResult(
            strategy_profile="p",
            domain="historical",
            param_set_id="baseline",
            params={},
            sharpe_ratio=1.5,
            periods_per_year=None,
        )
        mismatched = BacktestResult(
            strategy_profile="p",
            domain="historical",
            param_set_id="baseline",
            params={},
            sharpe_ratio=1.5,
            periods_per_year=252.0,
        )
        matched = BacktestResult(
            strategy_profile="p",
            domain="historical",
            param_set_id="baseline",
            params={},
            sharpe_ratio=0.5,
            periods_per_year=365.25,
        )
        self.assertFalse(annualization_basis_is_comparable(actual, legacy))
        self.assertEqual(compare_with_backtest(actual, legacy), {})
        self.assertFalse(annualization_basis_is_comparable(actual, mismatched))
        self.assertEqual(compare_with_backtest(actual, mismatched), {})
        self.assertTrue(annualization_basis_is_comparable(actual, matched))
        self.assertIn("sharpe_deviation", compare_with_backtest(actual, matched))


if __name__ == "__main__":
    unittest.main()
