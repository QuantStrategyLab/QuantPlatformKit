from dataclasses import replace
from datetime import date

import pytest

from quant_platform_kit.risk.bucket_capital_ladder import TIER_1, TIER_2, TIER_3, BucketLadderConfig
from quant_platform_kit.risk.multi_tier_shadow_ledger import (
    DEFAULT_SHADOW_TIERS,
    ShadowRebalanceStep,
    ShadowTierSpec,
    run_multi_tier_shadow_ledger,
)


def test_default_three_tiers_run_simultaneously_with_contributions_and_benchmarks() -> None:
    steps = [
        ShadowRebalanceStep(
            session_date=date(2026, 12, 1),
            prices_usd={"VTI": 280.0, "QLD": 100.0, "SGOV": 100.0, "SPY": 590.0, "QQQ": 500.0},
            bucket_a_weights={"VTI": 1.0},
            bucket_b_weights={"QLD": 1.0},
            apply_monthly_contribution=False,
        ),
        ShadowRebalanceStep(
            session_date=date(2027, 1, 4),
            prices_usd={"VTI": 294.0, "QLD": 110.0, "SGOV": 100.4, "SPY": 605.0, "QQQ": 520.0},
            bucket_a_weights={"VTI": 1.0},
            bucket_b_weights={"QLD": 1.0},
            apply_monthly_contribution=True,
        ),
        ShadowRebalanceStep(
            session_date=date(2027, 2, 1),
            prices_usd={"VTI": 300.0, "QLD": 95.0, "SGOV": 100.8, "SPY": 610.0, "QQQ": 505.0},
            bucket_a_weights={"VTI": 1.0},
            bucket_b_weights={"SGOV": 1.0},
            apply_monthly_contribution=True,
        ),
    ]
    report = run_multi_tier_shadow_ledger(
        iter(steps),
        tiers=iter(DEFAULT_SHADOW_TIERS),
        slippage_bps=10.0,
        benchmark_symbols=("SPY", "QQQ"),
    )
    assert report.read_only_shadow is True
    assert report.step_count == 3
    with pytest.raises(ValueError, match="init=False"):
        replace(report, read_only_shadow=False)  # type: ignore[misc]

    t1 = report.tiers["TIER1_1500"]
    t2 = report.tiers["TIER2_15000"]
    t3 = report.tiers["TIER3_50000"]
    assert t1.total_contributions_usd == pytest.approx(2_100.0)
    assert t2.total_contributions_usd == pytest.approx(15_600.0)
    assert t3.total_contributions_usd == pytest.approx(50_600.0)
    assert t1.final_capital_tier == TIER_1
    assert t2.final_capital_tier == TIER_2
    assert t3.final_capital_tier == TIER_3
    assert t3.mean_idle_cash_ratio < t1.mean_idle_cash_ratio
    assert t1.benchmark_comparison is not None
    assert "SPY" in t1.benchmark_comparison.benchmarks


def test_bucket_d_cap_holds_with_zero_and_positive_ab_overlap() -> None:
    # Zero weight in Bucket A for NVDA must NOT disable Bucket D 2% cap ($1,000 -> 10 shares)
    zero_overlap = ShadowRebalanceStep(
        session_date=date(2027, 1, 4),
        prices_usd={"VTI": 250.0, "QLD": 100.0, "NVDA": 100.0},
        bucket_a_weights={"VTI": 1.0, "NVDA": 0.0},
        bucket_b_weights={"QLD": 1.0},
        bucket_d_weights={"NVDA": 1.0},
        bucket_d_forward_oos_passed=True,
        bucket_d_owner_approved=True,
    )
    rep_zero = run_multi_tier_shadow_ledger(
        [zero_overlap],
        ladder_config=BucketLadderConfig(bucket_d_weight=0.10),
        slippage_bps=0.0,
    )
    assert "NVDA" not in rep_zero.tiers["TIER1_1500"].ending_holdings
    assert rep_zero.tiers["TIER3_50000"].ending_holdings["NVDA"] == 10

    # Positive weight overlap: Bucket A (60% * 10% = $3,000) + capped Bucket D ($1,000) = $4,000 -> 40 shares
    pos_overlap = ShadowRebalanceStep(
        session_date=date(2027, 1, 4),
        prices_usd={"VTI": 250.0, "QLD": 100.0, "NVDA": 100.0},
        bucket_a_weights={"VTI": 0.9, "NVDA": 0.1},
        bucket_b_weights={"QLD": 1.0},
        bucket_d_weights={"NVDA": 1.0},
        bucket_d_forward_oos_passed=True,
        bucket_d_owner_approved=True,
    )
    rep_pos = run_multi_tier_shadow_ledger(
        [pos_overlap],
        ladder_config=BucketLadderConfig(bucket_d_weight=0.10),
        slippage_bps=0.0,
    )
    assert rep_pos.tiers["TIER3_50000"].ending_holdings["NVDA"] == 40


def test_expansion_paused_and_fuse_halted_block_new_buys() -> None:
    paused_step = ShadowRebalanceStep(
        session_date=date(2027, 1, 4),
        prices_usd={"VTI": 100.0},
        bucket_a_weights={"VTI": 1.0},
        bucket_b_weights={},
        expansion_paused=True,
    )
    rep_paused = run_multi_tier_shadow_ledger([paused_step], tiers=(ShadowTierSpec("T", 50_000.0),), slippage_bps=0.0)
    assert rep_paused.tiers["T"].ending_holdings == {}

    halted_step = ShadowRebalanceStep(
        session_date=date(2027, 1, 4),
        prices_usd={"VTI": 100.0},
        bucket_a_weights={"VTI": 1.0},
        bucket_b_weights={},
        fuse_halted=True,
    )
    rep_halted = run_multi_tier_shadow_ledger([halted_step], tiers=(ShadowTierSpec("T", 50_000.0),), slippage_bps=0.0)
    assert rep_halted.tiers["T"].rebalance_count == 0
    assert rep_halted.step_count == 1


def test_shadow_ledger_rejects_invalid_inputs() -> None:
    s1 = ShadowRebalanceStep(
        session_date=date(2027, 1, 4),
        prices_usd={"VTI": 250.0},
        bucket_a_weights={"VTI": 1.0},
        bucket_b_weights={},
        apply_monthly_contribution=True,
    )
    s2 = ShadowRebalanceStep(
        session_date=date(2027, 1, 15),
        prices_usd={"VTI": 250.0},
        bucket_a_weights={"VTI": 1.0},
        bucket_b_weights={},
        apply_monthly_contribution=True,
    )
    with pytest.raises(ValueError, match="duplicate monthly contribution"):
        run_multi_tier_shadow_ledger([s1, s2])
    with pytest.raises(ValueError, match="missing benchmark price"):
        run_multi_tier_shadow_ledger([s1], benchmark_symbols=("SPY",))
    with pytest.raises(ValueError, match="slippage_bps must be < 5000"):
        run_multi_tier_shadow_ledger([replace(s1, fuse_halted=True)], slippage_bps=5000.0)
    with pytest.raises(ValueError, match="BucketLadderConfig"):
        run_multi_tier_shadow_ledger([s1], ladder_config={})  # type: ignore[arg-type]
