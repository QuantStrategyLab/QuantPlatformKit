"""Tests for quant_platform_kit.position_sizing."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import unittest

from quant_platform_kit.position_sizing import (
    UNIT_BET_LOSS_RISK_SHARE,
    UNIT_CAPITAL_EXPOSURE,
    CapitalExposureKellyResult,
    ConstrainedKellyResult,
    KellyResult,
    constrained_kelly_recommendation,
    estimate_kelly,
    research_capital_exposure_kelly,
    risk_budgeted_target_weight,
    risk_budgeted_target_weights,
    validate_reduce_only_normalization,
)


class PositionSizingTests(unittest.TestCase):
    def test_all_wins(self) -> None:
        result = estimate_kelly([0.10, 0.05, 0.08])

        self.assertEqual(result.win_rate, 1.0)
        self.assertAlmostEqual(result.avg_win, (0.10 + 0.05 + 0.08) / 3)
        self.assertEqual(result.avg_loss, 0.0)
        self.assertEqual(result.kelly_fraction, 1.0)
        self.assertEqual(result.half_kelly, 0.5)
        self.assertEqual(result.max_position_pct, 0.10)

    def test_all_losses(self) -> None:
        result = estimate_kelly([-0.10, -0.05, -0.08])

        self.assertEqual(result.win_rate, 0.0)
        self.assertEqual(result.avg_win, 0.0)
        self.assertAlmostEqual(result.avg_loss, (0.10 + 0.05 + 0.08) / 3)
        self.assertEqual(result.kelly_fraction, 0.0)
        self.assertEqual(result.half_kelly, 0.0)
        self.assertEqual(result.max_position_pct, 0.0)

    def test_break_even(self) -> None:
        result = estimate_kelly([0.10, -0.10])

        self.assertEqual(result.win_rate, 0.5)
        self.assertAlmostEqual(result.avg_win, 0.10)
        self.assertAlmostEqual(result.avg_loss, 0.10)
        self.assertAlmostEqual(result.kelly_fraction, 0.0)
        self.assertAlmostEqual(result.half_kelly, 0.0)
        self.assertAlmostEqual(result.max_position_pct, 0.0)

    def test_positive_edge(self) -> None:
        result = estimate_kelly([0.20, 0.20, -0.10])

        self.assertAlmostEqual(result.win_rate, 2 / 3)
        self.assertAlmostEqual(result.avg_win, 0.20)
        self.assertAlmostEqual(result.avg_loss, 0.10)
        self.assertAlmostEqual(result.kelly_fraction, 0.5)
        self.assertAlmostEqual(result.half_kelly, 0.25)
        self.assertAlmostEqual(result.max_position_pct, 0.10)

    def test_empty_returns(self) -> None:
        result = estimate_kelly([])

        self.assertEqual(
            result,
            KellyResult(
                win_rate=0.0,
                avg_win=0.0,
                avg_loss=0.0,
                kelly_fraction=0.0,
                half_kelly=0.0,
                max_position_pct=0.0,
            ),
        )

    def test_zero_returns_are_neutral(self) -> None:
        result = estimate_kelly([0.0, 0.0])

        self.assertEqual(result.win_rate, 0.0)
        self.assertEqual(result.avg_win, 0.0)
        self.assertEqual(result.avg_loss, 0.0)
        self.assertEqual(result.kelly_fraction, 0.0)

    def test_single_win(self) -> None:
        result = estimate_kelly([0.05])

        self.assertEqual(result.win_rate, 1.0)
        self.assertEqual(result.kelly_fraction, 1.0)
        self.assertEqual(result.max_position_pct, 0.10)

    def test_single_loss(self) -> None:
        result = estimate_kelly([-0.05])

        self.assertEqual(result.win_rate, 0.0)
        self.assertEqual(result.kelly_fraction, 0.0)

    def test_half_kelly_below_cap(self) -> None:
        result = estimate_kelly([0.04, 0.04, -0.02])

        self.assertAlmostEqual(result.kelly_fraction, 0.5)
        self.assertAlmostEqual(result.half_kelly, 0.25)
        self.assertAlmostEqual(result.max_position_pct, 0.10)

    def test_negative_edge_clamped_to_zero(self) -> None:
        result = estimate_kelly([0.05, -0.20, -0.20])

        self.assertGreater(result.avg_loss, result.avg_win)
        self.assertEqual(result.kelly_fraction, 0.0)
        self.assertEqual(result.half_kelly, 0.0)
        self.assertEqual(result.max_position_pct, 0.0)

    def test_constrained_kelly_parks_small_sample(self) -> None:
        result = constrained_kelly_recommendation(
            [0.05, -0.02], risk_budget_cap=0.04, observed_max_drawdown=0.01,
        )
        self.assertEqual(result.status, "PARKED")
        self.assertEqual(result.reason_codes, ("insufficient_samples",))
        self.assertEqual(result.recommended_position_pct, 0.0)

    def test_constrained_kelly_parks_excessive_drawdown(self) -> None:
        result = constrained_kelly_recommendation(
            [0.05, -0.02] * 20,
            risk_budget_cap=0.04,
            observed_max_drawdown=0.30,
        )
        self.assertEqual(result.status, "PARKED")
        self.assertEqual(result.reason_codes, ("drawdown_limit_exceeded",))

    def test_constrained_kelly_is_fractional_and_budget_bounded(self) -> None:
        result = constrained_kelly_recommendation(
            [0.20] * 20 + [-0.10] * 20,
            risk_budget_cap=0.03,
            position_cap=0.10,
            fractional_kelly=0.25,
            observed_max_drawdown=0.10,
        )
        self.assertEqual(result.status, "KELLY_READY")
        self.assertAlmostEqual(result.raw_kelly_fraction, 0.25)
        self.assertAlmostEqual(result.fractional_kelly_fraction, 0.0625)
        self.assertAlmostEqual(result.recommended_position_pct, 0.03)

    def test_constrained_kelly_requires_both_sides_and_drawdown(self) -> None:
        for kwargs, reason in (
            ({"observed_max_drawdown": None}, "missing_drawdown"),
            ({"observed_max_drawdown": 0.01}, "insufficient_win_loss_observations"),
        ):
            with self.subTest(reason=reason):
                returns = [0.01] * 40 if reason.startswith("insufficient") else [0.01, -0.01] * 20
                result = constrained_kelly_recommendation(
                    returns, risk_budget_cap=0.03, **kwargs,
                )
                self.assertEqual(result.status, "PARKED")
                self.assertEqual(result.reason_codes, (reason,))

    def test_mixed_zero_return_does_not_change_kelly_risk_share(self) -> None:
        baseline = estimate_kelly([0.20, -0.10])
        with_zero = estimate_kelly([0.20, -0.10, 0.0])

        self.assertAlmostEqual(baseline.kelly_fraction, 0.25)
        self.assertAlmostEqual(with_zero.kelly_fraction, baseline.kelly_fraction)
        self.assertAlmostEqual(with_zero.win_rate, baseline.win_rate)
        self.assertAlmostEqual(with_zero.avg_win, baseline.avg_win)
        self.assertAlmostEqual(with_zero.avg_loss, baseline.avg_loss)

    def test_positive_edge_risk_share_is_half_not_capital_exposure(self) -> None:
        result = estimate_kelly([0.20, 0.20, -0.10])

        self.assertAlmostEqual(result.kelly_fraction, 0.5)
        self.assertEqual(result.unit, UNIT_BET_LOSS_RISK_SHARE)
        self.assertTrue(result.contract_version.startswith("kelly.bet_loss_risk_share."))
        # Legacy field keeps risk-share semantics; it is not capital exposure.
        self.assertAlmostEqual(result.max_position_pct, 0.10)
        self.assertLess(result.max_position_pct, 1.0)

    def test_estimate_kelly_fail_closed_on_non_finite_bool_or_bad_type(self) -> None:
        for returns in (
            [0.1, float("nan")],
            [0.1, float("inf")],
            [0.1, True],
            [0.1, "0.2"],  # type: ignore[list-item]
            "not-a-list",  # type: ignore[arg-type]
        ):
            with self.subTest(returns=returns):
                result = estimate_kelly(returns)  # type: ignore[arg-type]
                self.assertEqual(result.kelly_fraction, 0.0)
                self.assertEqual(result.half_kelly, 0.0)
                self.assertEqual(result.max_position_pct, 0.0)

    def test_estimate_kelly_rejects_unrepresentable_integers_and_stable_means(self) -> None:
        rejected = estimate_kelly([10**1000, -0.1])
        self.assertEqual(rejected.kelly_fraction, 0.0)

        finite = estimate_kelly([1.7e308, 1.7e308, -1.7e308])
        self.assertTrue(all(
            value == value and abs(value) != float("inf")
            for value in (finite.avg_win, finite.avg_loss, finite.kelly_fraction)
        ))

    def test_constrained_kelly_illegal_drawdown_parks_without_raising(self) -> None:
        returns = [0.05, -0.02] * 20
        for drawdown in ("bad", object(), True, float("nan"), float("inf")):
            with self.subTest(drawdown=drawdown):
                result = constrained_kelly_recommendation(
                    returns,
                    risk_budget_cap=0.04,
                    observed_max_drawdown=drawdown,  # type: ignore[arg-type]
                )
                self.assertIsInstance(result, ConstrainedKellyResult)
                self.assertEqual(result.status, "PARKED")
                self.assertEqual(result.recommended_position_pct, 0.0)
                self.assertTrue(result.reason_codes)

    def test_research_capital_exposure_converts_risk_share_with_explicit_loss_fraction(
        self,
    ) -> None:
        result = research_capital_exposure_kelly(
            [0.20, 0.20, -0.10] * 10,
            loss_fraction_per_unit=0.10,
            risk_budget_cap=0.10,
            position_cap=0.10,
            fractional_kelly=0.5,
            observed_max_drawdown=0.10,
        )

        self.assertEqual(result.status, "KELLY_READY")
        self.assertEqual(result.unit, UNIT_CAPITAL_EXPOSURE)
        self.assertTrue(result.contract_version.startswith("kelly.capital_exposure."))
        self.assertAlmostEqual(result.bet_loss_risk_share, 0.5)
        self.assertAlmostEqual(result.theoretical_capital_exposure, 5.0)
        self.assertAlmostEqual(result.fractional_capital_exposure, 2.5)
        self.assertAlmostEqual(result.recommended_capital_exposure, 0.10)

    def test_research_capital_exposure_zero_mix_and_half_do_not_renormalize(
        self,
    ) -> None:
        baseline = research_capital_exposure_kelly(
            [0.20, 0.20, -0.10] * 10,
            loss_fraction_per_unit=0.10,
            risk_budget_cap=1.0,
            position_cap=1.0,
            fractional_kelly=0.5,
            observed_max_drawdown=0.10,
        )
        with_zero = research_capital_exposure_kelly(
            [0.20, 0.20, -0.10] * 10 + [0.0],
            loss_fraction_per_unit=0.10,
            risk_budget_cap=1.0,
            position_cap=1.0,
            fractional_kelly=0.5,
            observed_max_drawdown=0.10,
        )

        self.assertAlmostEqual(baseline.theoretical_capital_exposure, 5.0)
        self.assertAlmostEqual(
            with_zero.theoretical_capital_exposure,
            baseline.theoretical_capital_exposure,
        )
        # Half scales the same theoretical solution once; cash residual is implicit.
        self.assertAlmostEqual(baseline.fractional_capital_exposure, 2.5)
        self.assertLess(baseline.fractional_capital_exposure, baseline.theoretical_capital_exposure)
        self.assertNotAlmostEqual(baseline.fractional_capital_exposure, 1.0)

    def test_research_capital_exposure_parks_without_trusted_loss_fraction(self) -> None:
        for loss_fraction in (None, 0.0, -0.1, float("nan"), True, "0.1"):
            with self.subTest(loss_fraction=loss_fraction):
                result = research_capital_exposure_kelly(
                    [0.20, 0.20, -0.10] * 10,
                    loss_fraction_per_unit=loss_fraction,  # type: ignore[arg-type]
                    risk_budget_cap=0.10,
                    position_cap=0.10,
                    fractional_kelly=0.5,
                    observed_max_drawdown=0.10,
                )
                self.assertEqual(result.status, "PARKED")
                self.assertEqual(result.recommended_capital_exposure, 0.0)
                self.assertIn("missing_or_invalid_loss_fraction_per_unit", result.reason_codes)

    def test_research_capital_exposure_rejects_full_kelly(self) -> None:
        result = research_capital_exposure_kelly(
            [0.20, 0.20, -0.10] * 10,
            loss_fraction_per_unit=0.10,
            risk_budget_cap=0.10,
            fractional_kelly=1.0,
            observed_max_drawdown=0.10,
        )
        self.assertEqual(result.status, "PARKED")
        self.assertIn("full_kelly_not_allowed", result.reason_codes)

    def test_research_capital_exposure_preserves_sample_and_drawdown_gates(self) -> None:
        small_sample = research_capital_exposure_kelly(
            [0.20, 0.20, -0.10],
            loss_fraction_per_unit=0.10,
            risk_budget_cap=0.10,
            observed_max_drawdown=0.10,
        )
        missing_drawdown = research_capital_exposure_kelly(
            [0.20, 0.20, -0.10] * 10,
            loss_fraction_per_unit=0.10,
            risk_budget_cap=0.10,
        )
        excessive_drawdown = research_capital_exposure_kelly(
            [0.20, 0.20, -0.10] * 10,
            loss_fraction_per_unit=0.10,
            risk_budget_cap=0.10,
            observed_max_drawdown=0.30,
        )
        for result, reason in (
            (small_sample, "insufficient_samples"),
            (missing_drawdown, "missing_drawdown"),
            (excessive_drawdown, "drawdown_limit_exceeded"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(result.status, "PARKED")
                self.assertEqual(result.recommended_capital_exposure, 0.0)
                self.assertIn(reason, result.reason_codes)

    def test_research_capital_exposure_parks_on_exposure_overflow_and_leverage_cap(self) -> None:
        common = {
            "returns": [0.20, 0.20, -0.10] * 10,
            "loss_fraction_per_unit": 1e-309,
            "risk_budget_cap": 1.0,
            "position_cap": 1.0,
            "observed_max_drawdown": 0.10,
        }
        overflow = research_capital_exposure_kelly(**common)
        leveraged_cap = research_capital_exposure_kelly(
            **(common | {"loss_fraction_per_unit": 0.10, "risk_budget_cap": 1.01})
        )
        self.assertEqual(overflow.status, "PARKED")
        self.assertEqual(overflow.recommended_capital_exposure, 0.0)
        self.assertIn("non_finite_or_non_positive_exposure", overflow.reason_codes)
        self.assertEqual(leveraged_cap.status, "PARKED")
        self.assertIn("invalid_constraints", leveraged_cap.reason_codes)


class RiskBudgetedTargetWeightTests(unittest.TestCase):
    def _approved_inputs(self, **overrides: object) -> dict[str, object]:
        return {
            "risk_mandate_id": "bootstrap_small_account_v2",
            "account_equity": 2_000.0,
            "risk_fraction": 0.01,
            "stop_loss_distance": 0.05,
            "drawdown_scalar": 1.0,
            "available_account_exposure": 0.50,
            "product_leverage_factor": 1,
            "inputs_fresh": True,
            **overrides,
        }

    def test_approved_mandate_matches_one_percent_five_percent_stop_example(
        self,
    ) -> None:
        self.assertAlmostEqual(
            risk_budgeted_target_weight(**self._approved_inputs()), 0.20
        )

    def test_approved_mandate_applies_product_and_effective_exposure_caps(self) -> None:
        self.assertAlmostEqual(
            risk_budgeted_target_weight(
                **self._approved_inputs(product_leverage_factor=2),
            ),
            0.20,
        )
        self.assertEqual(
            risk_budgeted_target_weight(
                **self._approved_inputs(product_leverage_factor=3),
            ),
            0.15,
        )

    def test_approved_mandate_clamps_to_available_single_account_exposure(self) -> None:
        self.assertEqual(
            risk_budgeted_target_weight(
                **self._approved_inputs(available_account_exposure=0.10),
            ),
            0.10,
        )

    def test_without_approved_mandate_cannot_use_leverage_or_exceed_ten_percent(
        self,
    ) -> None:
        inputs = self._approved_inputs(risk_mandate_id=None)
        self.assertEqual(risk_budgeted_target_weight(**inputs), 0.10)
        self.assertEqual(
            risk_budgeted_target_weight(**{**inputs, "product_leverage_factor": 2}),
            0.0,
        )

    def test_invalid_stale_or_over_budget_inputs_fail_closed(self) -> None:
        invalid_cases = (
            {"risk_fraction": 0.0100001},
            {"product_leverage_factor": 4},
            {"drawdown_scalar": 1.01},
            {"available_account_exposure": 0.51},
            {"account_equity": float("nan")},
            {"stop_loss_distance": float("inf")},
            {"inputs_fresh": False},
        )
        for overrides in invalid_cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(
                    risk_budgeted_target_weight(**self._approved_inputs(**overrides)),
                    0.0,
                )


class TqqqEtfOnlyResearchSizingTests(unittest.TestCase):
    _MANDATE_ID = "tqqq_etf_only_research_v1"

    def _inputs(self, **overrides: object) -> dict[str, object]:
        return {
            "risk_mandate_id": self._MANDATE_ID,
            "product_symbol": "TQQQ",
            "account_equity": 100_000.0,
            "risk_fraction": 0.01,
            "stop_loss_distance": 0.05,
            "drawdown_scalar": 1.0,
            "available_account_exposure": 0.50,
            "product_leverage_factor": 3,
            "inputs_fresh": True,
            **overrides,
        }

    def test_tqqq_uses_one_percent_budget_five_percent_stop_and_fifteen_percent_cap(
        self,
    ) -> None:
        self.assertEqual(risk_budgeted_target_weight(**self._inputs()), 0.15)
        self.assertAlmostEqual(
            risk_budgeted_target_weight(**self._inputs(drawdown_scalar=0.50)),
            0.10,
        )
        self.assertEqual(
            risk_budgeted_target_weight(**self._inputs(drawdown_scalar=0.0)),
            0.0,
        )

    def test_only_exact_tqqq_and_boxx_product_contracts_are_sized(self) -> None:
        self.assertAlmostEqual(
            risk_budgeted_target_weight(
                **self._inputs(product_symbol="BOXX", product_leverage_factor=1)
            ),
            0.20,
        )
        invalid_cases = (
            {"product_symbol": "QQQ", "product_leverage_factor": 1},
            {"product_symbol": "TQQQ", "product_leverage_factor": 1},
            {"product_symbol": "BOXX", "product_leverage_factor": 3},
            {"stop_loss_distance": 0.06},
            {"risk_fraction": 0.010001},
            {"drawdown_scalar": 0.75},
        )
        for overrides in invalid_cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(
                    risk_budgeted_target_weight(**self._inputs(**overrides)),
                    0.0,
                )


class RiskBudgetedTargetWeightsTests(unittest.TestCase):
    def _approved_inputs(self, **overrides: object) -> dict[str, object]:
        return {
            "raw_target_weights": {"SOXL": 0.70, "SOXX": 0.30},
            "risk_mandate_id": "soxl_p3_research_v1",
            "risk_fraction": 0.01,
            "stop_loss_distances": {"SOXL": 0.05, "SOXX": 0.05},
            "drawdown_scalar": 1.0,
            "available_effective_exposure": 0.50,
            "product_leverage_factors": {"SOXL": 3, "SOXX": 1},
            "inputs_fresh": True,
            **overrides,
        }

    def test_sizes_multi_asset_vector_proportionally_under_all_caps(self) -> None:
        result = risk_budgeted_target_weights(**self._approved_inputs())

        self.assertEqual(set(result), {"SOXL", "SOXX"})
        self.assertAlmostEqual(result["SOXL"], 0.14)
        self.assertAlmostEqual(result["SOXX"], 0.06)
        self.assertAlmostEqual(result["SOXL"] / result["SOXX"], 7 / 3)
        self.assertLessEqual(result["SOXL"], 0.15)
        self.assertLessEqual(result["SOXL"] * 3 + result["SOXX"], 0.50)
        self.assertLessEqual(
            result["SOXL"] * 0.05 + result["SOXX"] * 0.05,
            0.01,
        )

    def test_drawdown_scalar_reduces_aggregate_loss_budget(self) -> None:
        result = risk_budgeted_target_weights(
            **self._approved_inputs(drawdown_scalar=0.50),
        )

        self.assertAlmostEqual(result["SOXL"], 0.07)
        self.assertAlmostEqual(result["SOXX"], 0.03)

    def test_invalid_or_stale_multi_asset_inputs_fail_closed(self) -> None:
        invalid_cases = (
            {"risk_mandate_id": None},
            {"risk_mandate_id": "bootstrap_small_account_v2"},
            {"inputs_fresh": False},
            {"risk_fraction": 0.0100001},
            {"drawdown_scalar": float("nan")},
            {"available_effective_exposure": 0.500001},
            {"product_leverage_factors": {"SOXL": 4, "SOXX": 1}},
            {"product_leverage_factors": {"SOXL": 3}},
            {"stop_loss_distances": {"SOXL": 0.05}},
            {"raw_target_weights": {"SOXL": float("inf"), "SOXX": 0.30}},
            {"raw_target_weights": {"SOXL": -0.10, "SOXX": 0.30}},
        )
        for overrides in invalid_cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(
                    risk_budgeted_target_weights(
                        **self._approved_inputs(**overrides),
                    ),
                    {},
                )


class ReduceOnlyNormalizationTests(unittest.TestCase):
    def test_one_hundred_percent_boxx_can_normalize_to_compliant_boxx_cash(self) -> None:
        self.assertTrue(
            validate_reduce_only_normalization(
                origin_weights={"BOXX": 1.0},
                target_weights={"BOXX": 0.50},
                product_leverage_factors={"BOXX": 1},
                effective_exposure_cap=0.50,
                observed_effective_exposure=1.0,
            )
        )

    def test_cash_only_normalization_rejects_any_residual_position(self) -> None:
        inputs = {
            "origin_weights": {"TQQQ": 0.20},
            "product_leverage_factors": {"TQQQ": 3},
            "effective_exposure_cap": 0.50,
            "observed_effective_exposure": 0.60,
            "cash_only": True,
        }
        self.assertTrue(
            validate_reduce_only_normalization(target_weights={}, **inputs)
        )
        self.assertFalse(
            validate_reduce_only_normalization(
                target_weights={"TQQQ": 0.10},
                **inputs,
            )
        )

    def test_normalization_rejects_new_exposure_non_reduction_or_bad_origin(self) -> None:
        invalid_cases = (
            ({"BOXX": 0.40, "SOXX": 0.10}, {"BOXX": 1, "SOXX": 1}, 1.0),
            ({"BOXX": 1.0}, {"BOXX": 1}, 1.0),
            ({"BOXX": 0.60}, {"BOXX": 1}, 1.0),
            ({"BOXX": 0.50}, {"BOXX": 1}, 0.90),
            ({"BOXX": float("nan")}, {"BOXX": 1}, 1.0),
        )
        for target_weights, factors, observed in invalid_cases:
            with self.subTest(
                target_weights=target_weights,
                factors=factors,
                observed=observed,
            ):
                self.assertFalse(
                    validate_reduce_only_normalization(
                        origin_weights={"BOXX": 1.0},
                        target_weights=target_weights,
                        product_leverage_factors=factors,
                        effective_exposure_cap=0.50,
                        observed_effective_exposure=observed,
                    )
                )


class MutationHardeningTests(unittest.TestCase):
    """Exact-value and boundary tests that pin sizing arithmetic and fail-closed edges."""

    @staticmethod
    def _returns(wins: int, losses: int) -> list[float]:
        return [0.02] * wins + [-0.01] * losses

    def test_constants_and_result_defaults(self) -> None:
        self.assertEqual(UNIT_BET_LOSS_RISK_SHARE, "bet_loss_risk_share")
        self.assertEqual(UNIT_CAPITAL_EXPOSURE, "capital_exposure")
        kelly = estimate_kelly([0.1, -0.05])
        self.assertEqual(kelly.contract_version, "kelly.bet_loss_risk_share.v1")
        self.assertEqual(kelly.unit, "bet_loss_risk_share")
        constrained = constrained_kelly_recommendation([], risk_budget_cap=0.05)
        self.assertEqual(constrained.contract_version, "kelly.bet_loss_risk_share.v1")
        self.assertEqual(constrained.unit, "bet_loss_risk_share")
        exposure = research_capital_exposure_kelly(
            [], loss_fraction_per_unit=0.5, risk_budget_cap=0.5
        )
        self.assertEqual(exposure.contract_version, "kelly.capital_exposure.v1")
        self.assertEqual(exposure.unit, "capital_exposure")

    def test_results_are_frozen(self) -> None:
        results = (
            estimate_kelly([0.1, -0.05]),
            constrained_kelly_recommendation([], risk_budget_cap=0.05),
            research_capital_exposure_kelly(
                [], loss_fraction_per_unit=0.5, risk_budget_cap=0.5
            ),
        )
        for result in results:
            with self.subTest(type=type(result).__name__):
                with self.assertRaises(FrozenInstanceError):
                    result.win_rate = 1.0  # type: ignore[attr-defined]

    def test_estimate_kelly_exact_values(self) -> None:
        # wins avg 0.3, loss avg 0.1, p=0.75 -> 0.75 - 0.25 * (0.1/0.3)
        result = estimate_kelly([0.3, 0.3, 0.3, -0.1])
        self.assertAlmostEqual(result.kelly_fraction, 0.75 - 0.25 / 3.0)
        # High edge is capped at 1.0 and half-kelly at the 10% legacy cap.
        capped = estimate_kelly([1000.0, 1000.0, 1000.0, -0.001])
        self.assertLessEqual(capped.kelly_fraction, 1.0)
        self.assertEqual(capped.max_position_pct, 0.10)
        # Only wins: kelly equals win rate (1.0), never above 1.0.
        self.assertEqual(estimate_kelly([0.5]).kelly_fraction, 1.0)

    def test_estimate_kelly_stable_mean_all_zero_scale(self) -> None:
        from quant_platform_kit.position_sizing import _stable_mean

        self.assertEqual(_stable_mean([0.0, 0.0]), 0.0)
        self.assertEqual(_stable_mean([2.0, 4.0]), 3.0)
        self.assertEqual(_stable_mean([-2.0, -4.0]), -3.0)

    def test_estimate_kelly_negative_raw_fraction_clamps_to_zero_not_negative(self) -> None:
        result = estimate_kelly([0.01, -0.5, -0.5])
        self.assertEqual(result.kelly_fraction, 0.0)

    # --- constrained_kelly_recommendation -------------------------------

    def _ready_kwargs(self, **overrides: object) -> dict[str, object]:
        return {
            "risk_budget_cap": 0.50,
            "position_cap": 0.50,
            "fractional_kelly": 0.5,
            "min_samples": 30,
            "observed_max_drawdown": 0.10,
            "max_drawdown_limit": 0.25,
            **overrides,
        }

    def test_constrained_default_min_samples_is_thirty(self) -> None:
        returns = self._returns(20, 10)
        ready = constrained_kelly_recommendation(
            returns, risk_budget_cap=0.5, position_cap=0.5, observed_max_drawdown=0.1
        )
        self.assertEqual(ready.status, "KELLY_READY")
        self.assertEqual(ready.sample_count, 30)
        short = constrained_kelly_recommendation(
            self._returns(20, 9),
            risk_budget_cap=0.5,
            position_cap=0.5,
            observed_max_drawdown=0.1,
        )
        self.assertEqual(short.reason_codes, ("insufficient_samples",))
        self.assertEqual((short.sample_count, short.win_count, short.loss_count), (29, 20, 9))

    def test_constrained_min_samples_lower_bound(self) -> None:
        returns = [0.02, -0.01]
        for bad in (1, 0, -1, True, 2.0):
            with self.subTest(min_samples=bad):
                result = constrained_kelly_recommendation(
                    returns,
                    risk_budget_cap=0.5,
                    position_cap=0.5,
                    min_samples=bad,  # type: ignore[arg-type]
                    observed_max_drawdown=0.1,
                )
                self.assertEqual(result.reason_codes, ("invalid_constraints",))
                self.assertEqual((result.sample_count, result.win_count, result.loss_count), (2, 1, 1))
        ok = constrained_kelly_recommendation(
            returns,
            risk_budget_cap=0.5,
            position_cap=0.5,
            min_samples=2,
            observed_max_drawdown=0.1,
        )
        self.assertEqual(ok.status, "KELLY_READY")

    def test_constrained_invalid_returns_reason_and_counts(self) -> None:
        result = constrained_kelly_recommendation("nope", risk_budget_cap=0.5)  # type: ignore[arg-type]
        self.assertEqual(result.reason_codes, ("invalid_returns",))
        self.assertEqual(result.sample_count, 0)
        result = constrained_kelly_recommendation([0.1, float("nan")], risk_budget_cap=0.5)
        self.assertEqual(result.reason_codes, ("invalid_returns",))
        self.assertEqual(result.sample_count, 2)

    def test_constrained_parked_defaults_are_zero(self) -> None:
        for result in (
            constrained_kelly_recommendation([], risk_budget_cap=0.5),
            constrained_kelly_recommendation("x", risk_budget_cap=0.5),  # type: ignore[arg-type]
        ):
            self.assertEqual(result.status, "PARKED")
            self.assertEqual(
                (result.sample_count, result.win_count, result.loss_count), (0, 0, 0)
            )
            self.assertEqual(result.raw_kelly_fraction, 0.0)
            self.assertEqual(result.fractional_kelly_fraction, 0.0)
            self.assertEqual(result.recommended_position_pct, 0.0)

    def test_constrained_win_loss_counts_ignore_zero_returns(self) -> None:
        returns = [0.0] * 10 + self._returns(12, 8)
        result = constrained_kelly_recommendation(returns, **self._ready_kwargs())
        self.assertEqual(result.status, "KELLY_READY")
        self.assertEqual((result.sample_count, result.win_count, result.loss_count), (30, 12, 8))
        # Missing-side branch also reports exact counts and ignores zeros.
        only_wins = constrained_kelly_recommendation(
            [0.0] * 10 + [0.01] * 20, **self._ready_kwargs()
        )
        self.assertEqual(only_wins.reason_codes, ("insufficient_win_loss_observations",))
        self.assertEqual((only_wins.win_count, only_wins.loss_count), (20, 0))
        only_losses = constrained_kelly_recommendation(
            [0.0] * 10 + [-0.01] * 20, **self._ready_kwargs()
        )
        self.assertEqual((only_losses.win_count, only_losses.loss_count), (0, 20))

    def test_constrained_constraint_boundaries(self) -> None:
        returns = self._returns(20, 10)
        invalid = (
            {"risk_budget_cap": 0.0},
            {"risk_budget_cap": -0.1},
            {"position_cap": 0.0},
            {"fractional_kelly": 0.0},
            {"fractional_kelly": 1.0},
            {"fractional_kelly": 1.5},
            {"max_drawdown_limit": 0.0},
            {"max_drawdown_limit": 1.5},
            {"risk_budget_cap": float("nan")},
        )
        for override in invalid:
            with self.subTest(override=override):
                result = constrained_kelly_recommendation(
                    returns, **self._ready_kwargs(**override)
                )
                self.assertEqual(result.reason_codes, ("invalid_constraints",))
                self.assertEqual(
                    (result.sample_count, result.win_count, result.loss_count), (30, 20, 10)
                )
        # Exactly 1.0 drawdown limit and a tiny positive fractional are legal.
        legal = constrained_kelly_recommendation(
            returns, **self._ready_kwargs(max_drawdown_limit=1.0, observed_max_drawdown=1.0)
        )
        self.assertEqual(legal.status, "KELLY_READY")

    def test_constrained_fractional_and_caps_pick_the_right_bound(self) -> None:
        returns = self._returns(20, 10)
        base = estimate_kelly(returns).kelly_fraction
        self.assertGreater(base, 0.25)
        # Fractional binds.
        result = constrained_kelly_recommendation(returns, **self._ready_kwargs())
        self.assertAlmostEqual(result.raw_kelly_fraction, base)
        self.assertAlmostEqual(result.fractional_kelly_fraction, base * 0.5)
        self.assertAlmostEqual(result.recommended_position_pct, base * 0.5)
        # Position cap binds (not fractional_kelly, not risk budget).
        result = constrained_kelly_recommendation(
            returns, **self._ready_kwargs(position_cap=0.05, risk_budget_cap=0.40)
        )
        self.assertEqual(result.recommended_position_pct, 0.05)
        # Risk budget binds.
        result = constrained_kelly_recommendation(
            returns, **self._ready_kwargs(position_cap=0.40, risk_budget_cap=0.03)
        )
        self.assertEqual(result.recommended_position_pct, 0.03)

    def test_constrained_default_position_cap_is_ten_percent(self) -> None:
        result = constrained_kelly_recommendation(
            self._returns(20, 10),
            risk_budget_cap=0.9,
            observed_max_drawdown=0.1,
        )
        self.assertEqual(result.recommended_position_pct, 0.10)

    def test_constrained_default_fractional_is_quarter(self) -> None:
        returns = self._returns(20, 10)
        result = constrained_kelly_recommendation(
            returns, risk_budget_cap=0.9, position_cap=0.9, observed_max_drawdown=0.1
        )
        self.assertAlmostEqual(
            result.fractional_kelly_fraction, estimate_kelly(returns).kelly_fraction * 0.25
        )

    def test_constrained_default_drawdown_limit_is_quarter(self) -> None:
        returns = self._returns(20, 10)
        at_limit = constrained_kelly_recommendation(
            returns, risk_budget_cap=0.5, position_cap=0.5, observed_max_drawdown=0.25
        )
        self.assertEqual(at_limit.status, "KELLY_READY")
        over = constrained_kelly_recommendation(
            returns, risk_budget_cap=0.5, position_cap=0.5, observed_max_drawdown=0.26
        )
        self.assertEqual(over.reason_codes, ("drawdown_limit_exceeded",))

    def test_constrained_drawdown_boundaries(self) -> None:
        returns = self._returns(20, 10)
        zero = constrained_kelly_recommendation(
            returns, **self._ready_kwargs(observed_max_drawdown=0.0)
        )
        self.assertEqual(zero.status, "KELLY_READY")
        negative = constrained_kelly_recommendation(
            returns, **self._ready_kwargs(observed_max_drawdown=-0.01)
        )
        self.assertEqual(negative.reason_codes, ("invalid_drawdown",))
        self.assertEqual((negative.sample_count, negative.win_count, negative.loss_count), (30, 20, 10))
        at_limit = constrained_kelly_recommendation(
            returns, **self._ready_kwargs(observed_max_drawdown=0.25)
        )
        self.assertEqual(at_limit.status, "KELLY_READY")
        over = constrained_kelly_recommendation(
            returns, **self._ready_kwargs(observed_max_drawdown=0.2501)
        )
        self.assertEqual(over.reason_codes, ("drawdown_limit_exceeded",))

    def test_constrained_non_positive_edge_parks_with_counts(self) -> None:
        returns = self._returns(10, 20)
        result = constrained_kelly_recommendation(returns, **self._ready_kwargs())
        self.assertEqual(result.status, "PARKED")
        self.assertEqual(result.reason_codes, ("non_positive_edge",))
        self.assertEqual((result.sample_count, result.win_count, result.loss_count), (30, 10, 20))
        self.assertEqual(result.recommended_position_pct, 0.0)

    def test_constrained_ready_result_has_no_reason_codes(self) -> None:
        result = constrained_kelly_recommendation(
            self._returns(20, 10), **self._ready_kwargs()
        )
        self.assertEqual(result.reason_codes, ())
        self.assertEqual(result.contract_version, "kelly.bet_loss_risk_share.v1")

    # --- research_capital_exposure_kelly ---------------------------------

    def _exposure(self, returns: object = None, **overrides: object):
        kwargs: dict[str, object] = {
            "loss_fraction_per_unit": 0.5,
            "risk_budget_cap": 1.0,
            "position_cap": 1.0,
            "fractional_kelly": 0.5,
            "observed_max_drawdown": 0.10,
            **overrides,
        }
        return research_capital_exposure_kelly(
            self._returns(20, 10) if returns is None else returns, **kwargs  # type: ignore[arg-type]
        )

    def test_exposure_default_position_cap_and_fraction(self) -> None:
        returns = self._returns(20, 10)
        result = research_capital_exposure_kelly(
            returns,
            loss_fraction_per_unit=0.1,
            risk_budget_cap=1.0,
            observed_max_drawdown=0.1,
        )
        # default position_cap=0.10 binds
        self.assertEqual(result.recommended_capital_exposure, 0.10)
        risk_share = estimate_kelly(returns).kelly_fraction
        # default fractional_kelly=0.5 applied once
        self.assertAlmostEqual(result.fractional_capital_exposure, risk_share * 0.5 / 0.1)
        self.assertAlmostEqual(result.theoretical_capital_exposure, risk_share / 0.1)

    def test_exposure_invalid_returns_and_counts(self) -> None:
        result = self._exposure("bad")
        self.assertEqual(result.reason_codes, ("invalid_returns",))
        self.assertEqual(result.sample_count, 0)
        result = self._exposure([0.1, float("inf")])
        self.assertEqual(result.reason_codes, ("invalid_returns",))
        self.assertEqual(result.sample_count, 2)
        self.assertEqual(result.loss_fraction_per_unit, 0.0)
        self.assertEqual(result.bet_loss_risk_share, 0.0)
        self.assertEqual(result.theoretical_capital_exposure, 0.0)
        self.assertEqual(result.fractional_capital_exposure, 0.0)
        self.assertEqual(result.recommended_capital_exposure, 0.0)

    def test_exposure_counts_in_early_parked_results(self) -> None:
        returns = self._returns(20, 10)
        for overrides, code in (
            ({"loss_fraction_per_unit": None}, "missing_or_invalid_loss_fraction_per_unit"),
            ({"loss_fraction_per_unit": 0.0}, "missing_or_invalid_loss_fraction_per_unit"),
            ({"loss_fraction_per_unit": 1.0001}, "missing_or_invalid_loss_fraction_per_unit"),
            ({"risk_budget_cap": float("nan")}, "invalid_constraints"),
            ({"risk_budget_cap": 0.0}, "invalid_constraints"),
            ({"position_cap": 0.0}, "invalid_constraints"),
            ({"risk_budget_cap": 1.01}, "invalid_constraints"),
            ({"position_cap": 1.01}, "invalid_constraints"),
            ({"fractional_kelly": 0.0}, "invalid_constraints"),
            ({"fractional_kelly": 1.0}, "full_kelly_not_allowed"),
        ):
            with self.subTest(overrides=overrides):
                result = self._exposure(returns, **overrides)
                self.assertEqual(result.status, "PARKED")
                self.assertEqual(result.reason_codes, (code,))
                self.assertEqual(
                    (result.sample_count, result.win_count, result.loss_count), (30, 20, 10)
                )
                self.assertEqual(result.recommended_capital_exposure, 0.0)
                self.assertEqual(result.bet_loss_risk_share, 0.0)

    def test_exposure_loss_fraction_one_is_legal_and_recorded_on_park(self) -> None:
        ready = self._exposure(loss_fraction_per_unit=1.0)
        self.assertEqual(ready.status, "KELLY_READY")
        self.assertEqual(ready.loss_fraction_per_unit, 1.0)
        parked = self._exposure(loss_fraction_per_unit=0.25, fractional_kelly=1.0)
        self.assertEqual(parked.loss_fraction_per_unit, 0.25)
        parked = self._exposure(loss_fraction_per_unit=0.25, risk_budget_cap=0.0)
        self.assertEqual(parked.loss_fraction_per_unit, 0.25)
        gate = self._exposure(loss_fraction_per_unit=0.25, observed_max_drawdown=None)
        self.assertEqual(gate.reason_codes, ("missing_drawdown",))
        self.assertEqual(gate.loss_fraction_per_unit, 0.25)
        self.assertEqual((gate.sample_count, gate.win_count, gate.loss_count), (30, 20, 10))

    def test_exposure_cap_boundaries_of_one_are_legal(self) -> None:
        result = self._exposure(risk_budget_cap=1.0, position_cap=1.0)
        self.assertEqual(result.status, "KELLY_READY")

    def test_exposure_inner_gate_uses_full_unit_caps_and_quarter_drawdown(self) -> None:
        # Outer caps are tiny; the inner constrained call must not clip the
        # fractional exposure, and the 0.25 drawdown limit applies.
        returns = self._returns(20, 10)
        risk_share = estimate_kelly(returns).kelly_fraction
        result = self._exposure(
            returns, loss_fraction_per_unit=1.0, risk_budget_cap=1.0, position_cap=1.0
        )
        self.assertAlmostEqual(result.recommended_capital_exposure, risk_share * 0.5)
        self.assertAlmostEqual(result.bet_loss_risk_share, risk_share)
        self.assertEqual(result.contract_version, "kelly.capital_exposure.v1")
        at = self._exposure(returns, observed_max_drawdown=0.25)
        self.assertEqual(at.status, "KELLY_READY")
        over = self._exposure(returns, observed_max_drawdown=0.2501)
        self.assertEqual(over.reason_codes, ("drawdown_limit_exceeded",))
        short = self._exposure(self._returns(20, 9))
        self.assertEqual(short.reason_codes, ("insufficient_samples",))
        self.assertEqual((short.sample_count, short.win_count, short.loss_count), (29, 20, 9))
        self.assertEqual(short.loss_fraction_per_unit, 0.5)

    def test_exposure_zero_returns_not_counted_as_wins_or_losses(self) -> None:
        returns = [0.0] * 5 + self._returns(20, 10)
        result = self._exposure(returns)
        self.assertEqual((result.sample_count, result.win_count, result.loss_count), (35, 20, 10))
        # Counts on an early park also exclude zero returns.
        parked = self._exposure(returns, loss_fraction_per_unit=None)
        self.assertEqual((parked.sample_count, parked.win_count, parked.loss_count), (35, 20, 10))
        # Return of exactly 1.0 still counts as a win.
        ones = self._exposure([1.0] * 20 + [-0.5] * 10, loss_fraction_per_unit=None)
        self.assertEqual((ones.win_count, ones.loss_count), (20, 10))

    def test_exposure_non_positive_edge_surfaces_inner_reason(self) -> None:
        result = self._exposure(self._returns(10, 20))
        self.assertEqual(result.reason_codes, ("non_positive_edge",))
        self.assertEqual((result.sample_count, result.win_count, result.loss_count), (30, 10, 20))
        self.assertEqual(result.loss_fraction_per_unit, 0.5)

    def test_exposure_fractional_exposure_min_of_caps(self) -> None:
        returns = self._returns(20, 10)
        risk_share = estimate_kelly(returns).kelly_fraction
        theoretical = risk_share / 0.5
        self.assertAlmostEqual(self._exposure(returns).fractional_capital_exposure, theoretical * 0.5)
        by_risk = self._exposure(returns, risk_budget_cap=0.12, position_cap=0.9)
        self.assertEqual(by_risk.recommended_capital_exposure, 0.12)
        by_pos = self._exposure(returns, risk_budget_cap=0.9, position_cap=0.07)
        self.assertEqual(by_pos.recommended_capital_exposure, 0.07)
        self.assertEqual(by_pos.status, "KELLY_READY")
        self.assertEqual(by_pos.reason_codes, ())


class MutationHardeningTargetWeightTests(unittest.TestCase):
    """Boundary/exact-value tests for the single- and multi-asset sizing helpers."""

    def _single(self, **overrides: object) -> float:
        kwargs: dict[str, object] = {
            "risk_mandate_id": "bootstrap_small_account_v2",
            "account_equity": 2_000.0,
            "risk_fraction": 0.01,
            "stop_loss_distance": 0.05,
            "drawdown_scalar": 1.0,
            "available_account_exposure": 0.50,
            "product_leverage_factor": 1,
            "inputs_fresh": True,
            **overrides,
        }
        return risk_budgeted_target_weight(**kwargs)  # type: ignore[arg-type]

    def test_single_asset_boundaries(self) -> None:
        self.assertAlmostEqual(self._single(account_equity=0.0), 0.0)
        self.assertAlmostEqual(self._single(account_equity=-1.0), 0.0)
        self.assertAlmostEqual(self._single(account_equity=0.5), 0.2)
        self.assertAlmostEqual(self._single(account_equity=1.0), 0.2)
        self.assertAlmostEqual(self._single(risk_fraction=0.0), 0.0)
        self.assertAlmostEqual(self._single(risk_fraction=0.0101), 0.0)
        self.assertAlmostEqual(self._single(stop_loss_distance=0.0), 0.0)
        self.assertAlmostEqual(self._single(stop_loss_distance=1.0), 0.01)
        self.assertAlmostEqual(self._single(stop_loss_distance=1.5), 0.0)
        self.assertAlmostEqual(self._single(stop_loss_distance=2.0), 0.0)
        self.assertAlmostEqual(self._single(drawdown_scalar=0.0), 0.0)
        self.assertAlmostEqual(self._single(drawdown_scalar=-0.1), 0.0)
        self.assertAlmostEqual(self._single(drawdown_scalar=1.5), 0.0)
        self.assertAlmostEqual(self._single(drawdown_scalar=0.5), 0.1)
        self.assertAlmostEqual(self._single(available_account_exposure=0.0), 0.0)
        self.assertAlmostEqual(self._single(available_account_exposure=-0.1), 0.0)
        self.assertAlmostEqual(self._single(available_account_exposure=0.50), 0.2)
        self.assertAlmostEqual(self._single(available_account_exposure=0.51), 0.0)
        self.assertAlmostEqual(self._single(available_account_exposure=0.1), 0.1)

    def test_single_asset_non_numeric_inputs_fail_closed(self) -> None:
        for name in (
            "account_equity",
            "risk_fraction",
            "stop_loss_distance",
            "drawdown_scalar",
            "available_account_exposure",
        ):
            for bad in (True, "1", None):
                with self.subTest(name=name, bad=bad):
                    self.assertAlmostEqual(self._single(**{name: bad}), 0.0)
        self.assertAlmostEqual(self._single(product_leverage_factor=True), 0.0)
        self.assertAlmostEqual(self._single(product_leverage_factor=1.0), 0.0)

    def test_single_asset_bool_input_is_rejected_even_when_numeric_otherwise(self) -> None:
        # True == 1 would be an otherwise valid stop distance / equity.
        self.assertAlmostEqual(self._single(stop_loss_distance=True), 0.0)
        self.assertAlmostEqual(self._single(account_equity=True), 0.0)

    def test_single_asset_unknown_leverage_and_mandate(self) -> None:
        self.assertAlmostEqual(self._single(product_leverage_factor=4), 0.0)
        self.assertAlmostEqual(self._single(product_leverage_factor=0), 0.0)
        self.assertAlmostEqual(self._single(risk_mandate_id="unknown_mandate"), 0.0)
        self.assertAlmostEqual(self._single(risk_mandate_id=None, product_leverage_factor=2), 0.0)

    def test_single_asset_effective_cap_divides_by_leverage(self) -> None:
        # 3x: nominal 0.15, effective 0.50/3=0.1666 -> nominal binds.
        self.assertAlmostEqual(self._single(product_leverage_factor=3), 0.15)
        # 2x: nominal 0.25, effective 0.25 -> 0.20 risk weight binds.
        self.assertAlmostEqual(self._single(product_leverage_factor=2), 0.2)
        # Effective/leverage binds for 3x with a loose nominal cap is not
        # reachable; verify exact 1x capped by nominal 0.50 vs risk weight 1.0.
        self.assertEqual(
            self._single(stop_loss_distance=0.01, available_account_exposure=0.5), 0.5
        )

    def test_legacy_no_mandate_returns_exact_ten_percent_cap(self) -> None:
        self.assertEqual(
            self._single(risk_mandate_id=None, stop_loss_distance=0.01), 0.10
        )
        self.assertAlmostEqual(self._single(risk_mandate_id=None), 0.10)

    def test_tqqq_mandate_exact_values(self) -> None:
        tqqq = {
            "risk_mandate_id": "tqqq_etf_only_research_v1",
            "product_symbol": "TQQQ",
            "product_leverage_factor": 3,
        }
        self.assertAlmostEqual(self._single(**tqqq), 0.15)
        self.assertAlmostEqual(self._single(**tqqq, drawdown_scalar=0.5), 0.10)
        self.assertAlmostEqual(self._single(**tqqq, drawdown_scalar=0.0), 0.0)
        # Off-grid drawdown scalars are rejected, not clamped.
        self.assertAlmostEqual(self._single(**tqqq, drawdown_scalar=0.75), 0.0)
        self.assertAlmostEqual(self._single(**tqqq, risk_fraction=0.005), 0.0)
        self.assertAlmostEqual(self._single(**tqqq, stop_loss_distance=0.04), 0.0)
        # Missing / unknown symbol or mismatched factor.
        self.assertAlmostEqual(self._single(**{**tqqq, "product_symbol": None}), 0.0)
        self.assertAlmostEqual(self._single(**{**tqqq, "product_symbol": ""}), 0.0)
        self.assertAlmostEqual(self._single(**{**tqqq, "product_symbol": "XXXX"}), 0.0)
        self.assertAlmostEqual(self._single(**{**tqqq, "product_leverage_factor": 1}), 0.0)

    def test_boxx_mandate_uses_boxx_nominal_cap_and_effective_cap(self) -> None:
        boxx = {
            "risk_mandate_id": "tqqq_etf_only_research_v1",
            "product_symbol": "BOXX",
            "product_leverage_factor": 1,
        }
        # risk weight 0.01/0.05 = 0.2 binds below the 0.50 nominal cap.
        self.assertAlmostEqual(self._single(**boxx), 0.2)
        # Exposure is the binding cap when tight.
        self.assertAlmostEqual(self._single(**boxx, available_account_exposure=0.1), 0.1)

    # --- multi-asset ------------------------------------------------------

    def _multi(self, **overrides: object) -> dict[str, float]:
        kwargs: dict[str, object] = {
            "raw_target_weights": {"SOXL": 0.10, "SOXX": 0.10},
            "risk_mandate_id": "soxl_p3_research_v1",
            "risk_fraction": 0.01,
            "stop_loss_distances": {"SOXL": 0.01, "SOXX": 0.01},
            "drawdown_scalar": 1.0,
            "available_effective_exposure": 0.50,
            "product_leverage_factors": {"SOXL": 3, "SOXX": 1},
            "inputs_fresh": True,
            **overrides,
        }
        return risk_budgeted_target_weights(**kwargs)  # type: ignore[arg-type]

    def test_multi_asset_never_scales_up_and_exact_scales(self) -> None:
        # loss 0.01 -> budget scale 1.0; effective 0.4 -> exposure scale 1.25;
        # nominal caps 0.15/0.50 -> 1.5 / 5.0; all >= 1 so scale is exactly 1.0.
        self.assertEqual(self._multi(), {"SOXL": 0.10, "SOXX": 0.10})
        # Tiny weights: scale must stay 1.0, never inflate toward the budget.
        small = self._multi(raw_target_weights={"SOXL": 0.01, "SOXX": 0.01})
        self.assertEqual(small, {"SOXL": 0.01, "SOXX": 0.01})

    def test_multi_asset_exposure_scale_uses_multiplication_by_factor(self) -> None:
        # effective = 0.2*3 + 0.2*1 = 0.8 ; avail 0.4 -> scale 0.5 (budget loose).
        result = self._multi(
            raw_target_weights={"SOXL": 0.10, "SOXX": 0.30},
            available_effective_exposure=0.30,
            stop_loss_distances={"SOXL": 0.01, "SOXX": 0.01},
        )
        # effective = 0.3 + 0.3 = 0.6 ; scale 0.5 (exposure) vs budget
        # 0.01/(0.004)=2.5 vs nominal 0.15/0.10=1.5 -> scale 0.5.
        self.assertAlmostEqual(result["SOXL"], 0.05)
        self.assertAlmostEqual(result["SOXX"], 0.15)

    def test_multi_asset_budget_scale_exact(self) -> None:
        # modeled loss = 0.5*0.1 + 0.5*0.1 = 0.1 -> scale 0.01/0.1 = 0.1
        result = self._multi(
            raw_target_weights={"SOXL": 0.05, "SOXX": 0.45},
            stop_loss_distances={"SOXL": 0.10, "SOXX": 0.10},
            available_effective_exposure=0.5,
        )
        self.assertAlmostEqual(result["SOXL"], 0.05 * 0.01 / 0.05)
        self.assertAlmostEqual(result["SOXX"], 0.45 * 0.01 / 0.05)

    def test_multi_asset_nominal_cap_scale_exact(self) -> None:
        # Single active 0.30 3x weight: nominal cap 0.15 -> scale 0.5;
        # loss 0.30*0.01=0.003 ok; effective 0.9 vs 0.5 -> 0.5555 -> nominal binds? 0.5 < 0.5555
        result = self._multi(
            raw_target_weights={"SOXL": 0.30, "SOXX": 0.0},
            stop_loss_distances={"SOXL": 0.01, "SOXX": 0.01},
        )
        self.assertEqual(result, {"SOXL": 0.15})

    def test_multi_asset_zero_weight_symbols_are_dropped(self) -> None:
        self.assertEqual(self._multi(raw_target_weights={"SOXL": 0.10, "SOXX": 0.0}), {"SOXL": 0.10})
        self.assertEqual(self._multi(raw_target_weights={"SOXL": 0.0, "SOXX": 0.0}), {})

    def test_multi_asset_validation_boundaries(self) -> None:
        self.assertEqual(self._multi(raw_target_weights={}), {})
        self.assertEqual(self._multi(raw_target_weights={"SOXL": -0.1, "SOXX": 0.1}), {})
        self.assertEqual(self._multi(raw_target_weights={"": 0.1, "SOXX": 0.1}), {})
        self.assertEqual(self._multi(raw_target_weights={1: 0.1, "SOXX": 0.1}), {})
        self.assertEqual(self._multi(raw_target_weights={"SOXL ": 0.1, "SOXX": 0.1}), {})
        self.assertEqual(self._multi(raw_target_weights={"SOXL": True, "SOXX": 0.1}), {})
        self.assertEqual(self._multi(raw_target_weights="SOXL"), {})
        # a symbol-only failure (valid weight) and weight-only failure
        self.assertEqual(
            self._multi(
                raw_target_weights={"": 0.1},
                stop_loss_distances={"": 0.05},
                product_leverage_factors={"": 1},
            ),
            {},
        )
        for name in ("risk_fraction", "drawdown_scalar", "available_effective_exposure"):
            for bad in (True, "0.1", None):
                with self.subTest(name=name, bad=bad):
                    self.assertEqual(self._multi(**{name: bad}), {})
        self.assertEqual(self._multi(risk_fraction=0.0), {})
        self.assertEqual(self._multi(risk_fraction=0.0101), {})
        self.assertEqual(self._multi(drawdown_scalar=0.0), {})
        self.assertEqual(self._multi(drawdown_scalar=1.5), {})
        self.assertEqual(self._multi(drawdown_scalar=1.0000001), {})
        self.assertEqual(self._multi(available_effective_exposure=0.0), {})
        self.assertEqual(self._multi(available_effective_exposure=0.51), {})
        self.assertEqual(self._multi(risk_mandate_id="bootstrap_small_account_v2"), {})
        self.assertEqual(self._multi(risk_mandate_id=" x"), {})
        self.assertEqual(self._multi(risk_mandate_id=""), {})
        self.assertEqual(self._multi(inputs_fresh=False), {})
        self.assertEqual(self._multi(stop_loss_distances={"SOXL": 0.05}), {})
        self.assertEqual(self._multi(product_leverage_factors={"SOXL": 3}), {})
        self.assertEqual(self._multi(stop_loss_distances=[0.05]), {})
        self.assertEqual(self._multi(product_leverage_factors=[3]), {})

    def test_multi_asset_stop_distance_and_factor_validation(self) -> None:
        for bad_stop in (0.0, -0.1, 1.5, 2.0, True, "0.05", float("nan")):
            with self.subTest(stop=bad_stop):
                self.assertEqual(self._multi(stop_loss_distances={"SOXL": bad_stop, "SOXX": 0.05}), {})
        # Stop distance of exactly 1.0 is legal.
        legal = self._multi(stop_loss_distances={"SOXL": 1.0, "SOXX": 0.05})
        self.assertGreater(legal["SOXL"], 0.0)
        # True would be an int factor equal to 1 but must be rejected.
        self.assertEqual(self._multi(product_leverage_factors={"SOXL": 3, "SOXX": True}), {})
        self.assertEqual(self._multi(product_leverage_factors={"SOXL": 3, "SOXX": 1.0}), {})
        self.assertEqual(self._multi(product_leverage_factors={"SOXL": 3, "SOXX": 4}), {})

    def test_multi_asset_zero_weight_with_zero_modeled_loss_is_empty(self) -> None:
        self.assertEqual(
            self._multi(raw_target_weights={"SOXL": 0.0}, stop_loss_distances={"SOXL": 0.05},
                        product_leverage_factors={"SOXL": 3}),
            {},
        )

    # --- reduce-only normalization ---------------------------------------

    def _reduce(self, **overrides: object) -> bool:
        kwargs: dict[str, object] = {
            "origin_weights": {"TQQQ": 0.20},
            "target_weights": {"TQQQ": 0.10},
            "product_leverage_factors": {"TQQQ": 3},
            "effective_exposure_cap": 0.50,
            "observed_effective_exposure": 0.60,
            **overrides,
        }
        return validate_reduce_only_normalization(**kwargs)  # type: ignore[arg-type]

    def test_reduce_only_baseline_and_input_validation(self) -> None:
        # origin_eff 0.60 > cap 0.50; target_eff 0.30 <= cap.
        self.assertTrue(self._reduce())
        self.assertFalse(self._reduce(origin_weights={}))
        self.assertFalse(self._reduce(origin_weights={"TQQQ": 0.0}, target_weights={}))
        self.assertFalse(self._reduce(origin_weights={"TQQQ": 0.20, "": 0.1},
                                      product_leverage_factors={"TQQQ": 3, "": 1}))
        self.assertFalse(self._reduce(origin_weights={"TQQQ": -0.2}))
        self.assertFalse(self._reduce(target_weights={"TQQQ": -0.1}))
        self.assertFalse(self._reduce(product_leverage_factors="TQQQ"))
        self.assertFalse(self._reduce(effective_exposure_cap=True))
        self.assertFalse(self._reduce(effective_exposure_cap="0.5"))
        self.assertFalse(self._reduce(observed_effective_exposure=True))
        self.assertFalse(self._reduce(observed_effective_exposure="0.6"))
        self.assertFalse(self._reduce(cash_only=1))
        self.assertFalse(self._reduce(cash_only=None))

    def test_reduce_only_factor_symbols_must_cover_origin_and_target(self) -> None:
        self.assertFalse(
            self._reduce(
                origin_weights={"TQQQ": 0.20, "BOXX": 0.10},
                target_weights={"TQQQ": 0.10},
                product_leverage_factors={"TQQQ": 3},
                observed_effective_exposure=0.70,
            )
        )
        self.assertFalse(
            self._reduce(
                target_weights={"TQQQ": 0.10, "BOXX": 0.0},
                product_leverage_factors={"TQQQ": 3},
            )
        )
        # Unused factor symbols are fine.
        self.assertTrue(self._reduce(product_leverage_factors={"TQQQ": 3, "BOXX": 1}))

    def test_reduce_only_cap_and_observed_boundaries(self) -> None:
        self.assertFalse(self._reduce(effective_exposure_cap=-0.01))
        self.assertFalse(self._reduce(effective_exposure_cap=0.5001))
        self.assertFalse(self._reduce(effective_exposure_cap=float("nan")))
        self.assertFalse(self._reduce(observed_effective_exposure=-0.6))
        self.assertFalse(self._reduce(observed_effective_exposure=float("inf")))
        # cap == 0.0 is legal (full liquidation requirement).
        self.assertTrue(
            self._reduce(effective_exposure_cap=0.0, target_weights={}, cash_only=True)
        )
        # observed == 0.0 with matching empty-ish origin must not validate.
        self.assertFalse(
            self._reduce(origin_weights={"TQQQ": 0.0}, target_weights={}, observed_effective_exposure=0.0)
        )

    def test_reduce_only_factor_validation(self) -> None:
        for bad in (True, 1.0, 4, 0):
            with self.subTest(factor=bad):
                self.assertFalse(
                    self._reduce(
                        origin_weights={"BOXX": 1.0},
                        target_weights={"BOXX": 0.5},
                        product_leverage_factors={"BOXX": bad, "TQQQ": 3},
                        effective_exposure_cap=0.50,
                        observed_effective_exposure=1.0,
                    )
                )

    def test_reduce_only_active_set_semantics(self) -> None:
        # Zero-weight origin symbols are not "active": a target may not add them.
        self.assertTrue(
            self._reduce(
                origin_weights={"TQQQ": 0.20, "BOXX": 0.0},
                target_weights={"TQQQ": 0.10, "BOXX": 0.0},
                product_leverage_factors={"TQQQ": 3, "BOXX": 1},
                observed_effective_exposure=0.60,
            )
        )
        self.assertFalse(
            self._reduce(
                origin_weights={"TQQQ": 0.20, "BOXX": 0.0},
                target_weights={"TQQQ": 0.10, "BOXX": 0.05},
                product_leverage_factors={"TQQQ": 3, "BOXX": 1},
                observed_effective_exposure=0.60,
            )
        )
        # cash_only with only zero-weight target entries is fine (inactive).
        self.assertTrue(
            self._reduce(target_weights={"TQQQ": 0.0}, cash_only=True)
        )

    def test_reduce_only_weight_increase_tolerance(self) -> None:
        # Increase above origin beyond 1e-9 rejected; equal weights fail on
        # reduction; within-tolerance bump on a second symbol is accepted.
        self.assertFalse(
            self._reduce(
                origin_weights={"TQQQ": 0.20, "BOXX": 0.10},
                target_weights={"TQQQ": 0.10, "BOXX": 0.10 + 1e-8},
                product_leverage_factors={"TQQQ": 3, "BOXX": 1},
                observed_effective_exposure=0.70,
            )
        )
        self.assertTrue(
            self._reduce(
                origin_weights={"TQQQ": 0.20, "BOXX": 0.10},
                target_weights={"TQQQ": 0.10, "BOXX": 0.10 + 5e-10},
                product_leverage_factors={"TQQQ": 3, "BOXX": 1},
                observed_effective_exposure=0.70,
            )
        )
        # Exactly equal weights do not trip the increase check but fail the
        # required effective reduction.
        self.assertFalse(self._reduce(target_weights={"TQQQ": 0.20}))

    def test_reduce_only_nominal_cap_and_effective_math(self) -> None:
        # 2x factor: nominal cap 0.25; target 0.26 rejected.
        self.assertFalse(
            self._reduce(
                origin_weights={"SOXL": 0.30},
                target_weights={"SOXL": 0.26},
                product_leverage_factors={"SOXL": 2},
                observed_effective_exposure=0.60,
            )
        )
        # Target exactly on nominal cap is accepted when effective <= cap.
        self.assertTrue(
            self._reduce(
                origin_weights={"SOXL": 0.40},
                target_weights={"SOXL": 0.25},
                product_leverage_factors={"SOXL": 2},
                observed_effective_exposure=0.80,
            )
        )
        # target_effective uses multiplication: 0.15 * 3 = 0.45 <= 0.5 passes,
        # while division (0.05) would also pass; use a failing case instead.
        self.assertFalse(
            self._reduce(
                origin_weights={"TQQQ": 0.25},
                target_weights={"TQQQ": 0.1700},
                observed_effective_exposure=0.75,
            )
        )
        # Nominal cap tolerance: 0.15 + 5e-10 passes, 0.15 + 1e-8 fails.
        self.assertTrue(
            self._reduce(
                origin_weights={"TQQQ": 0.30},
                target_weights={"TQQQ": 0.15 + 5e-10},
                observed_effective_exposure=0.90,
                effective_exposure_cap=0.4500001,
            )
        )
        self.assertFalse(
            self._reduce(
                origin_weights={"TQQQ": 0.30},
                target_weights={"TQQQ": 0.15 + 1e-8},
                observed_effective_exposure=0.90,
                effective_exposure_cap=0.50,
            )
        )

    def test_reduce_only_effective_tolerances(self) -> None:
        # observed must match origin effective within 1e-9.
        self.assertTrue(self._reduce(observed_effective_exposure=0.60 + 5e-10))
        self.assertFalse(self._reduce(observed_effective_exposure=0.60 + 1.5e-9))
        self.assertFalse(self._reduce(observed_effective_exposure=0.60 - 1.5e-9))
        # origin must exceed the cap by more than 1e-9.
        self.assertFalse(
            self._reduce(effective_exposure_cap=0.60, observed_effective_exposure=0.60)
        )
        self.assertFalse(
            self._reduce(effective_exposure_cap=0.60 - 5e-10, observed_effective_exposure=0.60)
        )
        boxx = {
            "origin_weights": {"BOXX": 1.0},
            "product_leverage_factors": {"BOXX": 1},
            "effective_exposure_cap": 0.40,
            "observed_effective_exposure": 1.0,
        }
        self.assertTrue(self._reduce(target_weights={"BOXX": 0.40 + 5e-10}, **boxx))
        # 1.5e-9 over the cap is outside the 1e-9 tolerance.
        self.assertFalse(self._reduce(target_weights={"BOXX": 0.40 + 1.5e-9}, **boxx))
        # target must be strictly below origin effective by more than 1e-9.
        self.assertFalse(self._reduce(target_weights={"TQQQ": 0.20 - 1e-10}))
        self.assertFalse(self._reduce(target_weights={"TQQQ": 0.20 - 5e-10}))


if __name__ == "__main__":
    unittest.main()
