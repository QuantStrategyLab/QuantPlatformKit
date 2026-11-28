from __future__ import annotations

import pytest

from quant_platform_kit.risk import (
    TIER_1,
    TIER_2,
    TIER_3,
    TIER_BELOW,
    BucketLadderConfig,
    classify_capital_tier,
    compute_merged_whole_share_orders,
    evaluate_bucket_allocation,
    modeled_ibkr_tiered_fee,
)


def test_classify_capital_tier_uses_strict_half_open_boundaries() -> None:
    cfg = BucketLadderConfig()
    assert classify_capital_tier(0.0, cfg) == TIER_BELOW
    assert classify_capital_tier(1_499.99, cfg) == TIER_BELOW
    assert classify_capital_tier(1_500.0, cfg) == TIER_1
    assert classify_capital_tier(14_999.99, cfg) == TIER_1
    assert classify_capital_tier(15_000.0, cfg) == TIER_2
    assert classify_capital_tier(49_999.99, cfg) == TIER_2
    assert classify_capital_tier(50_000.0, cfg) == TIER_3


def test_bucket_allocation_default_70_30_0_and_bucket_d_hard_50k_floor() -> None:
    plan_t1 = evaluate_bucket_allocation(investable_nav_usd=1_500.0)
    assert plan_t1.capital_tier == TIER_1
    assert plan_t1.bucket_weights == {"A": 0.7, "B": 0.3, "C": 0.0, "D": 0.0}
    assert plan_t1.bucket_budgets_usd == pytest.approx({"A": 1_050.0, "B": 450.0, "C": 0.0, "D": 0.0})
    assert plan_t1.bucket_d_single_stock_max_usd == pytest.approx(30.0)
    assert plan_t1.broker_routes == {"A": "ibkr", "B": "ibkr", "C": "read_only", "D": "ibkr"}
    assert plan_t1.bucket_d_eligible is False
    assert plan_t1.bucket_d_active is False

    # Custom tier3_min_usd=20k must NOT bypass the hard $50k Bucket D floor
    cfg_low = BucketLadderConfig(tier3_min_usd=20_000.0, bucket_d_weight=0.10)
    blocked = evaluate_bucket_allocation(investable_nav_usd=49_999.99, bucket_d_approved=True, config=cfg_low)
    assert blocked.capital_tier == TIER_3
    assert blocked.bucket_d_eligible is False
    assert blocked.bucket_d_active is False
    assert blocked.bucket_weights["D"] == 0.0

    allowed = evaluate_bucket_allocation(investable_nav_usd=50_000.0, bucket_d_approved=True, config=cfg_low)
    assert allowed.bucket_d_eligible is True
    assert allowed.bucket_d_active is True
    assert allowed.bucket_weights == {"A": 0.6, "B": 0.3, "C": 0.0, "D": 0.1}
    assert allowed.bucket_d_single_stock_max_usd == pytest.approx(1_000.0)


def test_bucket_allocation_multi_broker_and_tier_regression() -> None:
    cfg_multi = BucketLadderConfig(
        bucket_b_weight=0.35,
        bucket_d_weight=0.10,
        broker_routes={"A": "ibkr", "B": "schwab", "D": "ibkr"},
    )
    plan_t2 = evaluate_bucket_allocation(
        investable_nav_usd=20_000.0,
        bucket_d_approved=False,
        prior_tier=TIER_1,
        config=cfg_multi,
    )
    assert plan_t2.capital_tier == TIER_2
    assert plan_t2.broker_routes["B"] == "schwab"
    assert "TIER2_ELIGIBLE_OPTIONAL_MULTI_BROKER_SPLIT_REVIEW" in plan_t2.owner_decision_prompts

    plan_t3_unapproved = evaluate_bucket_allocation(investable_nav_usd=60_000.0, bucket_d_approved=False, config=cfg_multi)
    assert plan_t3_unapproved.bucket_d_active is False
    assert plan_t3_unapproved.bucket_d_reason == "AWAITING_OWNER_APPROVAL_AND_12M_OOS"
    assert "TIER3_ELIGIBLE_BUCKET_D_FORWARD_EVALUATION_REVIEW" in plan_t3_unapproved.owner_decision_prompts

    regressed = evaluate_bucket_allocation(investable_nav_usd=14_500.0, prior_tier=TIER_2)
    assert regressed.expansion_paused is True
    assert "TIER_REGRESSED_EXPANSION_PAUSED_HOLD_EXISTING" in regressed.owner_decision_prompts


def test_merged_whole_share_orders_cross_sleeve_merge_sell_then_buy_and_guards() -> None:
    # Modeled fee matches policy_v0_sizing: 1% cap applies after $0.35 min
    assert modeled_ibkr_tiered_fee(1, 10.0) == pytest.approx(0.10)
    assert modeled_ibkr_tiered_fee(10, 1_000.0) == pytest.approx(0.35)
    assert modeled_ibkr_tiered_fee(200, 20_000.0) == pytest.approx(0.70)

    # Cross-sleeve duplicate QQQ ($260 + $260 = $520 >= 1 share @ $500) merges before flooring;
    # Sell 2 SPY (@ $100) then buy 1 QQQ (@ $500) -> exact cash accounting check!
    plan = compute_merged_whole_share_orders(
        target_dollar_allocations=[("QQQ", 260.0), ("QQQ", 260.0), ("SPY", 0.0)],
        total_available_nav_usd=520.0,
        prices_usd={"QQQ": 500.0, "SPY": 100.0},
        current_shares={"SPY": 2},
        slippage_bps=0.0,
    )
    # Initial cash = 520 - 200 = 320; sell 2 SPY -> +200 - 0.35 = 519.65; buy 1 QQQ -> -500 - 0.35 = 19.30
    assert plan.target_shares == {"QQQ": 1, "SPY": 0}
    assert plan.delta_shares == {"QQQ": 1, "SPY": -2}
    assert plan.estimated_fees_usd == pytest.approx(0.70)
    assert plan.idle_cash_usd == pytest.approx(19.30)


def test_merged_whole_share_orders_halts_passive_breach_exit_slippage_and_decimal_precision() -> None:
    # 1) Passive breach blocks adds when target > held, but allows explicit full exit (target=0)
    exit_plan = compute_merged_whole_share_orders(
        target_dollar_allocations={"CAPX": 0.0, "HALT": 0.0},
        total_available_nav_usd=1_700.0,
        prices_usd={"CAPX": 100.0, "HALT": 100.0},
        current_shares={"CAPX": 12, "HALT": 5},
        halted_symbols=("HALT",),
        single_symbol_max_usd={"CAPX": 1_000.0},
        slippage_bps=0.0,
    )
    assert exit_plan.target_shares["CAPX"] == 0
    assert exit_plan.target_shares["HALT"] == 5
    assert exit_plan.halted_retained_symbols == ("HALT",)
    assert exit_plan.passive_breach_blocked_adds == ("CAPX",)

    # 2) Buy slippage does NOT trigger spurious sell of already-held 1 share @ $100 when target == $100
    hold_plan = compute_merged_whole_share_orders(
        target_dollar_allocations={"SPY": 100.0},
        total_available_nav_usd=100.0,
        prices_usd={"SPY": 100.0},
        current_shares={"SPY": 1},
        slippage_bps=10.0,
    )
    assert hold_plan.target_shares["SPY"] == 1
    assert hold_plan.delta_shares == {}

    # 3) Exact Decimal flooring: $0.30 / $0.10 == 3 shares (not 2 due to float dust)
    dec_plan = compute_merged_whole_share_orders(
        target_dollar_allocations={"TINY": 0.30},
        total_available_nav_usd=1.00,
        prices_usd={"TINY": 0.10},
        slippage_bps=0.0,
    )
    assert dec_plan.target_shares["TINY"] == 3
    assert dec_plan.idle_cash_usd >= 0.0


def test_bucket_ladder_rejects_invalid_inputs_and_bare_halted_string() -> None:
    with pytest.raises(ValueError, match="tier1_min_usd < tier2_min_usd < tier3_min_usd"):
        BucketLadderConfig(tier1_min_usd=20_000.0, tier2_min_usd=15_000.0)
    with pytest.raises(ValueError, match="bucket_b_weight"):
        BucketLadderConfig(bucket_b_weight=0.50)
    with pytest.raises(ValueError, match="bucket_d_weight"):
        BucketLadderConfig(bucket_d_weight=0.25)
    with pytest.raises(ValueError, match="not a bare string"):
        compute_merged_whole_share_orders(
            target_dollar_allocations={"HALT": 0.0},
            total_available_nav_usd=100.0,
            prices_usd={"HALT": 100.0},
            current_shares={"HALT": 1},
            halted_symbols="HALT",
        )
    with pytest.raises(ValueError, match="duplicate normalized symbol"):
        compute_merged_whole_share_orders(
            target_dollar_allocations={"HALT": 0.0},
            total_available_nav_usd=100.0,
            prices_usd={"HALT": 100.0},
            current_shares={"halt": 1, "HALT": 0},
        )


def test_zero_share_diagnostics_derived_after_affordability() -> None:
    plan = compute_merged_whole_share_orders(
        target_dollar_allocations={"SPY": 100.0},
        total_available_nav_usd=100.0,
        prices_usd={"SPY": 100.0},
        slippage_bps=0.0,
    )
    assert plan.target_shares["SPY"] == 0
    assert plan.idle_cash_usd == pytest.approx(100.0)
    assert plan.zero_share_target_symbols == ("SPY",)
