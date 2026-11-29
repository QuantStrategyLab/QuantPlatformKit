from dataclasses import replace
from datetime import date, datetime

import pytest

from quant_platform_kit.risk.bayesian_confidence_monitor import (
    ACTION_HOLD_CONFIG,
    ACTION_PAUSE_CONTRIBUTIONS,
    ACTION_REVIEW_REDUCE_WEIGHT,
    ACTION_SUSPEND_BUCKET,
    STATUS_GREEN,
    STATUS_RED,
    STATUS_YELLOW,
    BayesianMonitorConfig,
    QuarterlyBucketObservation,
    evaluate_bucket_bayesian_confidence,
    evaluate_source_posterior,
)


def test_source_separation_never_pools_shadow_paper_live() -> None:
    obs = [
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 3, 31), 0.04, False),
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 6, 30), 0.03, False),
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 9, 30), 0.05, False),
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 12, 31), 0.04, False),
        QuarterlyBucketObservation("BUCKET_B", "LIVE", date(2027, 3, 31), -0.05, True),
        QuarterlyBucketObservation("BUCKET_B", "LIVE", date(2027, 6, 30), -0.04, True),
        QuarterlyBucketObservation("BUCKET_B", "LIVE", date(2027, 9, 30), -0.06, True),
        QuarterlyBucketObservation("BUCKET_B", "LIVE", date(2027, 12, 31), -0.05, True),
    ]
    report = evaluate_bucket_bayesian_confidence("BUCKET_B", obs)
    assert report.primary_source == "LIVE"
    assert report.latest_period_end == date(2027, 12, 31)
    assert report.by_source["SHADOW"].status == STATUS_GREEN
    assert report.by_source["LIVE"].status == STATUS_RED
    assert report.overall_status == STATUS_RED
    assert report.recommended_action == ACTION_SUSPEND_BUCKET
    assert report.parameter_mutation_allowed is False
    assert report.auto_execution_allowed is False
    with pytest.raises(ValueError, match="init=False"):
        replace(report, parameter_mutation_allowed=True)  # type: ignore[misc]


def test_insufficient_live_sample_does_not_mask_paper_red_alert() -> None:
    obs = [
        QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 3, 31), -0.05, True),
        QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 6, 30), -0.05, True),
        QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 9, 30), -0.05, True),
        QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 12, 31), -0.05, True),
        QuarterlyBucketObservation("BUCKET_B", "LIVE", date(2027, 3, 31), 0.01, False),
    ]
    report = evaluate_bucket_bayesian_confidence("BUCKET_B", obs)
    assert report.primary_source == "LIVE"
    assert report.by_source["LIVE"].sufficient_samples is False
    assert report.by_source["PAPER"].status == STATUS_RED
    assert report.overall_status == STATUS_RED
    assert report.recommended_action == ACTION_SUSPEND_BUCKET


def test_inactive_channels_and_arithmetic_excess_below_minus_one() -> None:
    inactive_obs = [
        QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 3, 31), -1.10, True, is_active_channel=False),
        QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 6, 30), -0.10, True, is_active_channel=False),
    ]
    report = evaluate_bucket_bayesian_confidence("BUCKET_B", inactive_obs)
    assert report.primary_source is None
    assert report.latest_period_end is None
    assert report.by_source["PAPER"].sample_count == 0
    assert report.by_source["PAPER"].ignored_inactive_count == 2
    assert report.overall_status == STATUS_GREEN
    assert report.recommended_action == ACTION_HOLD_CONFIG


def test_yellow_red_and_early_breach_requires_actual_breaches() -> None:
    yellow_obs = [
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 3, 31), -0.025, False),
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 6, 30), -0.020, False),
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 9, 30), -0.025, False),
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 12, 31), -0.020, False),
    ]
    y_rep = evaluate_source_posterior("BUCKET_B", "SHADOW", yellow_obs)
    assert y_rep.status == STATUS_YELLOW
    assert y_rep.recommended_action == ACTION_REVIEW_REDUCE_WEIGHT

    red_obs = [
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 3, 31), -0.05, False),
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 6, 30), -0.05, False),
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 9, 30), -0.05, False),
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", date(2026, 12, 31), -0.05, False),
    ]
    r_rep = evaluate_source_posterior("BUCKET_B", "SHADOW", red_obs)
    assert r_rep.status == STATUS_RED
    assert r_rep.recommended_action == ACTION_PAUSE_CONTRIBUTIONS

    # Pessimistic prior with ZERO actual breaches must NOT fire early warning
    pessimistic_cfg = BayesianMonitorConfig(prior_breach_alpha=8.0, prior_breach_beta=1.0, min_quarters_for_action=4)
    zero_breach = [
        QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 3, 31), 0.0, False),
        QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 6, 30), 0.0, False),
    ]
    zb_rep = evaluate_source_posterior("BUCKET_B", "PAPER", zero_breach, config=pessimistic_cfg)
    assert zb_rep.status == STATUS_GREEN

    # 2 actual drawdown breaches fire early YELLOW (never RED before min_quarters)
    two_breach = [
        QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 3, 31), 0.0, True),
        QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 6, 30), 0.0, True),
    ]
    tb_rep = evaluate_source_posterior("BUCKET_B", "PAPER", two_breach, config=pessimistic_cfg)
    assert tb_rep.status == STATUS_YELLOW
    assert "EARLY_DRAWDOWN_BREACH_WARNING" in tb_rep.reason_codes


def test_bayesian_monitor_rejects_same_quarter_and_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="datetime.date"):
        QuarterlyBucketObservation("BUCKET_B", "SHADOW", datetime(2026, 3, 31), 0.01, False)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="duplicate calendar quarter"):
        evaluate_source_posterior(
            "BUCKET_B",
            "PAPER",
            [
                QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 1, 1), -0.05, True),
                QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 1, 2), -0.05, True),
            ],
        )
    with pytest.raises(ValueError, match="within"):
        BayesianMonitorConfig(prior_breach_alpha=1e308, prior_breach_beta=1e308)
    with pytest.raises(ValueError, match="BayesianMonitorConfig"):
        evaluate_source_posterior("BUCKET_B", "SHADOW", [], config=False)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="not a string"):
        evaluate_bucket_bayesian_confidence("BUCKET_B", "")  # type: ignore[arg-type]
