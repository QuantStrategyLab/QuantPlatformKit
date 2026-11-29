from dataclasses import replace
from datetime import date
import json

import pytest

from quant_platform_kit.risk.bayesian_confidence_monitor import (
    QuarterlyBucketObservation,
    evaluate_bucket_bayesian_confidence,
)
from quant_platform_kit.risk.bucket_capital_ladder import (
    TIER_1,
    TIER_2,
    BucketLadderConfig,
    evaluate_bucket_allocation,
)
from quant_platform_kit.risk.execution_cost_drift import (
    ExecutionCostDriftConfig,
    FillCostObservation,
    evaluate_execution_cost_drift,
)
from quant_platform_kit.risk.sentinel_decision_cards import (
    CARD_SEVERITY_CRITICAL,
    CARD_SEVERITY_INFO,
    CARD_SEVERITY_WARNING,
    CARD_TYPE_BAYESIAN_DECAY,
    CARD_TYPE_BUCKET_D_REVIEW,
    CARD_TYPE_COST_DRIFT,
    CARD_TYPE_FUSE_OR_ISOLATION,
    CARD_TYPE_TIER_CROSSING,
    OwnerDecisionCard,
    build_sentinel_decision_cards,
)


def test_healthy_upgrade_emits_tier_and_bucket_d_cards_and_strict_json() -> None:
    alloc = evaluate_bucket_allocation(investable_nav_usd=55_000.0, bucket_d_approved=False)
    bayes_red = evaluate_bucket_bayesian_confidence(
        "BUCKET_B",
        [
            QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 3, 31), -0.05, True),
            QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 6, 30), -0.05, True),
            QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 9, 30), -0.05, True),
            QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2026, 12, 31), -0.05, True),
        ],
    )
    bundle = build_sentinel_decision_cards(
        as_of_date=date(2026, 12, 31),
        current_allocation=alloc,
        previous_tier=TIER_2,
        bayesian_reports=(bayes_red,),
        bucket_d_forward_oos_months=12,
        bucket_d_forward_oos_passed=True,
    )
    assert bundle.read_only_sentinel is True
    assert bundle.auto_execute_allowed is False
    assert bundle.highest_severity == CARD_SEVERITY_CRITICAL
    assert bundle.pending_signoff_count == 3
    assert [c.card_type for c in bundle.cards] == [
        CARD_TYPE_BAYESIAN_DECAY,
        CARD_TYPE_BUCKET_D_REVIEW,
        CARD_TYPE_TIER_CROSSING,
    ]
    payload = json.dumps(bundle.to_dict(), allow_nan=False)
    assert '"auto_execute": false' in payload
    with pytest.raises(ValueError, match="init=False"):
        replace(bundle, auto_execute_allowed=True)  # type: ignore[misc]


def test_cost_drift_and_isolation_suppress_expansion_and_sanitize_reasons() -> None:
    alloc = evaluate_bucket_allocation(investable_nav_usd=55_000.0, bucket_d_approved=False)
    drift = evaluate_execution_cost_drift(
        [
            FillCostObservation(date(2026, 12, d), "QLD", "BUY", 10.0, 100.0, 100.30, 0.35, 0.35)
            for d in range(1, 6)
        ],
        config=ExecutionCostDriftConfig(max_median_slippage_bps=15.0, min_sample_count=5),
    )
    bundle = build_sentinel_decision_cards(
        as_of_date=date(2026, 12, 31),
        current_allocation=alloc,
        previous_tier=TIER_2,
        cost_drift_report=drift,
        bucket_d_forward_oos_months=12,
        bucket_d_forward_oos_passed=True,
        isolation_healthy=False,
        isolation_reason="private-host.internal.example",
    )
    assert [c.card_type for c in bundle.cards] == [CARD_TYPE_FUSE_OR_ISOLATION, CARD_TYPE_COST_DRIFT]
    assert bundle.cards[0].evidence["reasons"] == "ISOLATION_UNHEALTHY"


def test_bucket_d_hard_50k_floor_respected_even_with_custom_tier3_min() -> None:
    alloc = evaluate_bucket_allocation(
        investable_nav_usd=30_000.0,
        config=BucketLadderConfig(tier3_min_usd=25_000.0),
    )
    assert alloc.bucket_d_eligible is False
    bundle = build_sentinel_decision_cards(
        as_of_date=date(2026, 12, 31),
        current_allocation=alloc,
        previous_tier=TIER_1,
        bucket_d_forward_oos_months=12,
        bucket_d_forward_oos_passed=True,
    )
    assert [c.card_type for c in bundle.cards] == [CARD_TYPE_TIER_CROSSING]


def test_rejects_future_reports_duplicate_buckets_and_non_scalar_evidence() -> None:
    alloc = evaluate_bucket_allocation(investable_nav_usd=1_500.0)
    bayes = evaluate_bucket_bayesian_confidence(
        "BUCKET_B",
        [QuarterlyBucketObservation("BUCKET_B", "PAPER", date(2027, 3, 31), -0.05, True)],
    )
    with pytest.raises(ValueError, match="after as_of_date"):
        build_sentinel_decision_cards(
            as_of_date=date(2026, 12, 31),
            current_allocation=alloc,
            bayesian_reports=(bayes,),
        )
    with pytest.raises(ValueError, match="duplicate bayesian report"):
        build_sentinel_decision_cards(
            as_of_date=date(2027, 3, 31),
            current_allocation=alloc,
            bayesian_reports=(bayes, bayes),
        )
    with pytest.raises(ValueError, match="JSON-safe scalar"):
        OwnerDecisionCard(
            card_id="bad",
            card_type=CARD_TYPE_TIER_CROSSING,
            severity=CARD_SEVERITY_WARNING,
            title="Bad",
            summary="Bad",
            recommended_action="NOOP",
            evidence={"bad": []},  # type: ignore[dict-item]
        )
    with pytest.raises(ValueError, match="finite float"):
        OwnerDecisionCard(
            card_id="bad-nan",
            card_type=CARD_TYPE_TIER_CROSSING,
            severity=CARD_SEVERITY_INFO,
            title="Bad",
            summary="Bad",
            recommended_action="NOOP",
            evidence={"x": float("nan")},
        )
