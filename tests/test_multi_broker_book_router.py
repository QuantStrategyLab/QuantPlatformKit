from __future__ import annotations
import pytest
from quant_platform_kit.risk import bucket_capital_ladder as ladder
from quant_platform_kit.risk import multi_broker_book_router as router
TIER_1, TIER_2, TIER_3, TIER_BELOW = ladder.TIER_1, ladder.TIER_2, ladder.TIER_3, ladder.TIER_BELOW
@pytest.mark.parametrize(("nav", "prior", "review", "expected"), [
    (1_499.99, None, False, TIER_BELOW), (1_500.0, None, False, TIER_1),
    (14_999.99, TIER_1, True, TIER_1), (15_000.0, TIER_1, True, TIER_2),
    (15_500.0, TIER_1, True, TIER_2), (14_000.0, TIER_2, True, TIER_2),
    (13_500.0, TIER_2, True, TIER_2), (13_499.99, TIER_2, True, TIER_1),
    (50_000.0, TIER_2, True, TIER_3), (46_000.0, TIER_3, True, TIER_3),
    (45_000.0, TIER_3, True, TIER_3), (44_999.99, TIER_3, True, TIER_2),
    (13_000.0, TIER_2, False, TIER_2), (13_000.0, None, False, TIER_1),
])
def test_hysteresis_bands_and_non_review_preservation(nav, prior, review, expected) -> None:
    decision = router.resolve_tier_with_hysteresis(nav, prior, review)
    assert decision.tier == expected
    assert decision.exit_ratio == pytest.approx(0.90)
def test_hysteresis_custom_config_and_fail_closed_inputs() -> None:
    cfg = ladder.BucketLadderConfig(tier1_min_usd=1_000.0, tier2_min_usd=10_000.0, tier3_min_usd=30_000.0)
    assert router.resolve_tier_with_hysteresis(8_500.0, TIER_2, True, cfg, 0.80).tier == TIER_2
    assert router.resolve_tier_with_hysteresis(7_999.99, TIER_2, True, cfg, 0.80).tier == TIER_1
    assert router.resolve_tier_with_hysteresis(24_500.0, TIER_3, True, cfg, 0.80).tier == TIER_3
    assert router.resolve_tier_with_hysteresis(23_999.99, TIER_3, True, cfg, 0.80).tier == TIER_2
    for args in ((20_000.0, "TIER9", True), (float("nan"), TIER_1, True), (20_000.0, TIER_1, "yes")):
        with pytest.raises(ValueError):
            router.resolve_tier_with_hysteresis(*args)
    with pytest.raises(ValueError, match="exit_ratio"):
        router.resolve_tier_with_hysteresis(20_000.0, TIER_1, True, exit_ratio=1.1)
def test_router_defaults_single_broker_live_off_and_tier1_split_denial() -> None:
    default = router.route_multi_broker_book(
        3_000.0, {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}}, prices_usd={"QLD": 100.0, "SCHD": 50.0})
    assert default.tier == TIER_1 and default.bucket_routes == {"A": "ibkr", "B": "ibkr", "D": "ibkr"}
    assert list(default.venue_plans) == ["ibkr"] and default.live_switches_off is True
    assert default.bucket_weights == {"A": 0.7, "B": 0.3, "C": 0.0, "D": 0.0} and default.bucket_d_active is False
    cfg = ladder.BucketLadderConfig(broker_routes={"A": "ibkr", "B": "schwab", "D": "ibkr"})
    denied = router.route_multi_broker_book(
        3_000.0, {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}}, {"QLD": 100.0, "SCHD": 50.0},
        {"ibkr": 2_100.0, "schwab": 900.0}, physical_split_enabled=True, tier=TIER_1, config=cfg)
    assert denied.physical_split_enabled is True and denied.physical_split_allowed is False
    assert denied.reason_code == router.SPLIT_REASON_TIER_TOO_LOW and list(denied.venue_plans) == ["ibkr"]
def test_router_physical_split_is_cash_bounded_without_leakage() -> None:
    cfg = ladder.BucketLadderConfig(broker_routes={"A": "ibkr", "B": "schwab", "D": "ibkr"})
    plan = router.route_multi_broker_book(
        15_500.0, {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}}, {"QLD": 100.0, "SCHD": 50.0},
        {"ibkr": 11_000.0, "schwab": 1_000.0}, {"ibkr": {"QLD": 10}, "schwab": {"SCHD": 20}},
        physical_split_enabled=True, tier=TIER_2, config=cfg)
    ibkr, schwab = plan.venue_plans["ibkr"], plan.venue_plans["schwab"]
    assert plan.physical_split_allowed is True and plan.reason_code == router.SPLIT_REASON_ALLOWED
    assert plan.bucket_routes["B"] == "schwab" and plan.cross_venue_symbol_overlap == ()
    assert set(ibkr.plan.target_shares) == {"QLD"} and set(schwab.plan.target_shares) == {"SCHD"}
    for book in (ibkr, schwab):
        assert 0.0 <= book.plan.idle_cash_usd <= book.settled_cash_usd + 1e-6
        assert book.plan.estimated_fees_usd >= 0.0
    assert schwab.plan.delta_shares["SCHD"] < (4_650.0 // 50.0)
def test_router_rejects_cross_venue_leakage_missing_cash_and_bad_bucket() -> None:
    cfg = ladder.BucketLadderConfig(broker_routes={"A": "ibkr", "B": "schwab", "D": "ibkr"})
    with pytest.raises(ValueError, match="multiple venues"):
        router.route_multi_broker_book(20_000.0, {"A": {"QQQ": 1.0}, "B": {"QQQ": 1.0}},
                                       prices_usd={"QQQ": 100.0}, physical_split_enabled=True,
                                       tier=TIER_2, config=cfg)
    with pytest.raises(ValueError, match="missing venue_settled_cash_usd"):
        router.route_multi_broker_book(20_000.0, {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}},
                                       prices_usd={"QLD": 100.0, "SCHD": 50.0},
                                       venue_settled_cash_usd={"ibkr": 14_000.0},
                                       physical_split_enabled=True, tier=TIER_2, config=cfg)
    with pytest.raises(ValueError, match="unsupported bucket"):
        router.route_multi_broker_book(20_000.0, {"C": {"SPY": 1.0}}, prices_usd={"SPY": 100.0})
    with pytest.raises(ValueError, match="weights sum"):
        router.route_multi_broker_book(20_000.0, {"A": {"QLD": 1.0, "SCHD": 1.0}}, {"QLD": 100.0, "SCHD": 50.0})
@pytest.mark.parametrize(("tier", "nav", "symbol", "owner", "forward", "a_w", "b_w", "dd", "enabled", "reason"), [
    (TIER_3, 60_000.0, "DBMF", True, True, 0.63, 0.27, 0.30, False, router.BUCKET_D_REASON_DISABLED),
    (TIER_3, 60_000.0, "RSST", True, True, 0.63, 0.27, 0.30, True, router.BUCKET_D_REASON_SYMBOL),
    (TIER_3, 60_000.0, "NVDA", True, True, 0.63, 0.27, 0.30, True, router.BUCKET_D_REASON_SYMBOL),
    (TIER_2, 60_000.0, "DBMF", True, True, 0.63, 0.27, 0.30, True, router.BUCKET_D_REASON_TIER),
    (TIER_3, 49_999.99, "DBMF", True, True, 0.63, 0.27, 0.30, True, router.BUCKET_D_REASON_NAV),
    (TIER_3, 60_000.0, "DBMF", False, True, 0.63, 0.27, 0.30, True, router.BUCKET_D_REASON_OWNER),
    (TIER_3, 60_000.0, "DBMF", True, False, 0.63, 0.27, 0.30, True, router.BUCKET_D_REASON_FORWARD),
    (TIER_3, 60_000.0, "DBMF", True, True, 0.70, 0.30, 0.30, True, router.BUCKET_D_REASON_COMBINED),
    (TIER_3, 60_000.0, "DBMF", True, True, 0.63, 0.27, 0.0, True, router.BUCKET_D_REASON_DD),
    (TIER_3, 60_000.0, "DBMF", True, True, 0.63, 0.27, 0.30, "false", router.BUCKET_D_REASON_DISABLED),
    (TIER_3, 60_000.0, "DBMF", True, True, 0.63, 0.27, -0.1, True, router.BUCKET_D_REASON_DD),
])
def test_bucket_d_gate_refusals_are_inactive_with_closed_reasons(
        tier, nav, symbol, owner, forward, a_w, b_w, dd, enabled, reason) -> None:
    decision = router.evaluate_bucket_d_cta_gate(
        tier, nav, symbol, 0.10, owner, forward, a_w, b_w, dd, enabled)
    assert decision.active is False and decision.weight == 0.0 and decision.reason_code == reason
def test_bucket_d_gate_bounds_and_approved_activation() -> None:
    assert router.ALLOWED_BUCKET_D_CTA_SYMBOLS == frozenset({"DBMF", "KMLM"})
    for weight in (0.0, 0.21):
        assert router.evaluate_bucket_d_cta_gate(
            TIER_3, 60_000.0, "DBMF", weight, True, True, 0.63, 0.27, 0.30).reason_code == router.BUCKET_D_REASON_WEIGHT
    decision = router.evaluate_bucket_d_cta_gate(TIER_3, 60_000.0, "dbmf", 0.05, True, True, 0.63, 0.27, 0.30)
    assert decision.active is True and decision.symbol == "DBMF" and decision.weight == pytest.approx(0.05)
    assert decision.budget_usd == pytest.approx(3_000.0) and decision.combined_weight == pytest.approx(0.95) and decision.reason_code == router.BUCKET_D_REASON_ACTIVE
    assert router.evaluate_bucket_d_cta_gate(TIER_3, 60_000.0, "KMLM", 0.20, True, True, effective_dd_budget=0.30).active
def test_book_upgrade_drill_is_deterministic_and_all_four_scenarios_pass() -> None:
    first, second = router.run_book_upgrade_drill(), router.run_book_upgrade_drill()
    assert first.all_passed is True and [s.name for s in first.scenarios] == [
        "tier1_small_capital_growth", "tier2_hysteresis_physical_split",
        "tier3_bucket_d_refusals", "tier3_bucket_d_approved"]
    by_name = first.by_name
    assert by_name["tier2_hysteresis_physical_split"].details == second["tier2_hysteresis_physical_split"].details
    tier1, tier2 = by_name["tier1_small_capital_growth"].details, by_name["tier2_hysteresis_physical_split"].details
    assert tier1["tier"] == TIER_1 and tier1["physical_split_allowed"] is False
    assert (tier2["entry_tier"], tier2["hold_tier"], tier2["exit_tier"]) == (TIER_2, TIER_2, TIER_1)
    refusals, approved = by_name["tier3_bucket_d_refusals"].details, by_name["tier3_bucket_d_approved"].details
    assert refusals["exit_tier"] == TIER_2 and refusals["rsst_reason"] == router.BUCKET_D_REASON_SYMBOL
    assert approved["dbmf_weight"] == pytest.approx(0.05) and approved["kmlm_weight"] == pytest.approx(0.05)
    assert approved["combined_weight"] <= 1.0 + 1e-9

def test_router_bucket_d_and_cash_regressions() -> None:
    common = dict(prices_usd={"DBMF": 100.0}, venue_settled_cash_usd={"ibkr": 60_000.0}, bucket_d_approved=True,
                  bucket_d_forward_observation_passed=True, bucket_d_effective_dd_budget=0.30,
                  config=ladder.BucketLadderConfig(bucket_d_weight=0.10))
    tier2 = router.route_multi_broker_book(60_000.0, {"D": {"DBMF": 1.0}}, tier=TIER_2, **common)
    rsst = router.route_multi_broker_book(60_000.0, {"D": {"RSST": 1.0}}, **common)
    assert tier2.venue_plans["ibkr"].plan.target_shares == {"DBMF": 0}
    assert rsst.venue_plans["ibkr"].plan.target_shares == {"RSST": 0} and not rsst.venue_plans["ibkr"].plan.delta_shares
    zero = router.route_multi_broker_book(20_000.0, {"A": {"QLD": 1.0}}, {"QLD": 100.0}, tier=TIER_2)
    assert not zero.venue_plans["ibkr"].plan.delta_shares and zero.venue_plans["ibkr"].settled_cash_usd == 0.0
    trade = router.route_multi_broker_book(20_000.0, {"A": {"X": 0.5, "Y": 0.5}}, {"X": 100.0, "Y": 100.0},
                                           {"ibkr": 0.0}, {"ibkr": {"X": 140}}, tier=TIER_2).venue_plans["ibkr"]
    assert trade.plan.delta_shares == {"X": -70} and trade.plan.target_shares["Y"] == 0
    assert trade.plan.estimated_fees_usd > 0.0 and 0.0 <= trade.plan.idle_cash_usd <= 1e-6
    kept = router.route_multi_broker_book(20_000.0, {"A": {"Y": 1.0}}, {"Y": 19.99}, {"schwab": 500.0, "ibkr": 0.0},
                                           {"ibkr": {"Y": 5}}, tier=TIER_2, single_broker_venue="schwab").venue_plans["ibkr"]
    assert kept.plan.target_shares == {"Y": 5} and kept.plan.delta_shares == {} and kept.target_dollar_allocations["Y"] == pytest.approx(99.95)
    exit_ = router.route_multi_broker_book(20_000.0, {"A": {"X": 0.0, "Y": 1.0}}, {"X": 100.0, "Y": 100.0},
                                            {"ibkr": 0.0}, {"ibkr": {"X": 140}}, tier=TIER_2).venue_plans["ibkr"]
    assert exit_.plan.delta_shares == {"X": -140} and exit_.plan.target_shares["Y"] == 0
    ad = router.route_multi_broker_book(20_000.0, {"A": {"X": 1.0}, "D": {"X": 1.0}}, {"X": 100.0}, {"ibkr": 14_000.0}, {"ibkr": {"X": 5}}, tier=TIER_2).venue_plans["ibkr"]
    da = router.route_multi_broker_book(20_000.0, {"D": {"X": 1.0}, "A": {"X": 1.0}}, {"X": 100.0}, {"ibkr": 14_000.0}, {"ibkr": {"X": 5}}, tier=TIER_2).venue_plans["ibkr"]
    assert ad.plan.delta_shares == da.plan.delta_shares == {"X": 134}
    assert router.route_multi_broker_book(2_000.0, {"A": {"X": 0.35}}, {"X": 98.0}, {"ibkr": 0.0}, {"ibkr": {"X": 5}}, tier=TIER_1).venue_plans["ibkr"].plan.delta_shares == {}
    buy = router.route_multi_broker_book(143.5, {"A": {"X": 1.0}}, {"X": 50.05}, {"ibkr": 50.40}, {"ibkr": {"X": 1}}, tier=TIER_BELOW, slippage_bps=0.0).venue_plans["ibkr"]
    assert buy.plan.delta_shares == {"X": 1}
    for bad, pat in (
        (({"A": {"X": 1.0}, "a": {"Y": 1.0}}, {"X": 100.0, "Y": 100.0}, None, None), "duplicate normalized bucket"),
        (({"A": {"X": 0.8, "x": 0.8}}, {"X": 100.0}, None, None), "duplicate normalized symbol"),
        (({"A": {"Y": 1.0}}, {"Y": 100.0}, None, {"ibkr": {"X": 5}}), "missing price"),
        (({"A": {"QLD": 1.0}}, {"QLD": 100.0, "X": 100.0}, {"ibkr": 14_000.0}, {"schwab": {"X": 5}}), "missing venue_settled_cash_usd"),
        (({}, {}, None, {"ibkr": {"X": 5, "x": 0}}), "duplicate normalized symbol"),
        (({}, {"X": 100.0}, None, {"ibkr": {"X": 5}, "IBKR": {}}), "duplicate normalized venue"),
    ):
        with pytest.raises(ValueError, match=pat):
            router.route_multi_broker_book(20_000.0, *bad, tier=TIER_2)
    eq = router.route_multi_broker_book(3_000.0, {"A": {"X": 0.3333333333333333}}, {"X": 99.99999999999999}, {"ibkr": 0.0}, {"ibkr": {"X": 7}}, tier=TIER_1).venue_plans["ibkr"]
    assert eq.plan.delta_shares == {}
    edge = router.route_multi_broker_book(2_000.0, {"A": {"X": 0.025, "Y": 0.04}}, {"X": 33.333333333333336, "Y": 50.05}, {"ibkr": 50.40}, {"ibkr": {"X": 1}}, tier=TIER_1, slippage_bps=0.0).venue_plans["ibkr"]
    assert edge.plan.delta_shares == {"Y": 1}
    with pytest.raises(ValueError, match="exceeds classified tier"):
        router.route_multi_broker_book(3_000.0, {"A": {"QLD": 1.0}}, {"QLD": 100.0}, tier=TIER_2)
    hyst = router.resolve_tier_with_hysteresis(14_000.0, TIER_2, True)
    held_split = router.route_multi_broker_book(14_000.0, {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}}, {"QLD": 100.0, "SCHD": 50.0}, {"ibkr": 10_000.0, "schwab": 5_000.0}, physical_split_enabled=True, hysteresis_decision=hyst, config=ladder.BucketLadderConfig(broker_routes={"A": "ibkr", "B": "schwab", "D": "ibkr"}))
    assert held_split.capital_tier == TIER_2 and held_split.physical_split_allowed is True
    netted = router.route_multi_broker_book(60_000.0, {"A": {"QLD": 1.0}}, {"QLD": 100.0}, {"schwab": 42_000.0, "ibkr": 0.0}, {"ibkr": {"QLD": 100}}, physical_split_enabled=True, tier=TIER_2, config=ladder.BucketLadderConfig(broker_routes={"A": "schwab", "B": "ibkr", "D": "ibkr"}))
    assert netted.venue_plans["schwab"].target_dollar_allocations["QLD"] == pytest.approx(32_000.0)
    d_cfg = ladder.BucketLadderConfig(broker_routes={"A": "ibkr", "B": "ibkr", "D": "schwab"})
    no_d = router.route_multi_broker_book(60_000.0, {"A": {"QLD": 1.0}, "D": {"DBMF": 1.0}}, {"QLD": 100.0, "DBMF": 25.0}, {"ibkr": 40_000.0}, physical_split_enabled=True, config=d_cfg)
    assert no_d.physical_split_allowed is False and list(no_d.venue_plans) == ["ibkr"]
    with pytest.raises(ValueError, match="requested_weight"):
        router.evaluate_bucket_d_cta_gate(TIER_3, 60_000.0, "DBMF", "0.10", True, True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="duplicate normalized venue"):
        router.route_multi_broker_book(20_000.0, {"A": {"QLD": 1.0}}, {"QLD": 100.0}, {"ibkr": 1.0, "IBKR": 2.0})
    with pytest.raises(ValueError, match="missing price"):
        router.route_multi_broker_book(20_000.0, {"A": {"QQQ": 1.0}}, {})


def test_hysteresis_tampering_sell_proceeds_bucket_d_active_and_cross_venue_excess():
    # 1. Forged hysteresis_decision asserting higher resolved_tier without prior_tier support fails closed.
    forged = router.TierHysteresisDecision(
        investable_nav_usd=3_000.0,
        prior_tier=None,
        raw_tier=TIER_1,
        resolved_tier=TIER_3,
        is_quarterly_review=True,
        changed=True,
        tier2_eligible=True,
        tier3_eligible=True,
        exit_ratio=0.9,
        reason_code="forged",
    )
    with pytest.raises(ValueError, match="conflicts with capital tier hysteresis"):
        router.route_multi_broker_book(3_000.0, {"A": {"QLD": 1.0}}, {"QLD": 100.0}, hysteresis_decision=forged)

    held = router.resolve_tier_with_hysteresis(14_000.0, TIER_2, True)
    with pytest.raises(ValueError, match="conflicts with hysteresis_decision.prior_tier"):
        router.route_multi_broker_book(
            14_000.0, {"A": {"QLD": 1.0}}, {"QLD": 100.0}, prior_tier=TIER_1, hysteresis_decision=held
        )

    # 1b. Forged small exit_ratio cannot authorize Tier 3 at $3,000 NAV; _number error messages match bounds.
    with pytest.raises(ValueError, match="exit_ratio must be in"):
        router.resolve_tier_with_hysteresis(3_000.0, TIER_3, True, exit_ratio=0.001)
    forged_ratio = router.TierHysteresisDecision(
        investable_nav_usd=3_000.0,
        prior_tier=TIER_3,
        raw_tier=TIER_1,
        resolved_tier=TIER_3,
        is_quarterly_review=True,
        changed=False,
        tier2_eligible=True,
        tier3_eligible=True,
        exit_ratio=0.001,
        reason_code=router.TIER_REASON_HELD,
    )
    with pytest.raises(ValueError, match="exit_ratio conflicts with policy"):
        router.route_multi_broker_book(
            3_000.0, {"A": {"QLD": 1.0}}, {"QLD": 100.0}, prior_tier=TIER_3, hysteresis_decision=forged_ratio
        )
    with pytest.raises(ValueError, match="must be a finite positive number"):
        router._number(0.0, "ratio", allow_zero=False)
    with pytest.raises(ValueError, match="must be a finite number"):
        router._number(float("nan"), "delta", allow_negative=True)

    # 1c. Reconciled allocation matches resolved_tier under low-NAV tier clamping and hysteresis hold; ratio < 0.80 rejected.
    with pytest.raises(ValueError, match="exit_ratio must be in"):
        router.resolve_tier_with_hysteresis(10_000.0, TIER_2, True, exit_ratio=0.50)
    clamped = router.route_multi_broker_book(
        100_000.0,
        {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}, "D": {"DBMF": 1.0}},
        {"QLD": 100.0, "SCHD": 50.0, "DBMF": 25.0},
        {"ibkr": 100_000.0},
        tier=TIER_2,
        bucket_d_approved=True,
        bucket_d_forward_observation_passed=True,
        bucket_d_effective_dd_budget=0.20,
        config=ladder.BucketLadderConfig(bucket_d_weight=0.10, broker_routes={"A": "ibkr", "B": "ibkr", "D": "ibkr"}),
    )
    assert clamped.tier == TIER_2 and clamped.bucket_allocation.capital_tier == TIER_2
    assert clamped.bucket_allocation.bucket_d_eligible is False and clamped.bucket_allocation.bucket_weights["D"] == 0.0
    held_plan = router.route_multi_broker_book(
        14_000.0,
        {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}},
        {"QLD": 100.0, "SCHD": 50.0},
        {"ibkr": 14_000.0},
        prior_tier=TIER_2,
        hysteresis_decision=held,
    )
    assert held_plan.tier == TIER_2 and held_plan.bucket_allocation.capital_tier == TIER_2

    # 1d. Gated-off Bucket D and zero-target symbols liquidate holdings held on other venues too.
    cross_exit = router.route_multi_broker_book(
        100_000.0,
        {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}, "D": {"DBMF": 1.0}},
        {"QLD": 100.0, "SCHD": 50.0, "DBMF": 25.0},
        {"ibkr": 0.0},
        {"ibkr": {"DBMF": 200}},
        bucket_d_approved=False,
        physical_split_enabled=True,
        config=ladder.BucketLadderConfig(bucket_d_weight=0.10, broker_routes={"A": "ibkr", "B": "ibkr", "D": "schwab"}),
    )
    assert cross_exit.bucket_d_active is False
    assert cross_exit.venue_plans["ibkr"].plan.delta_shares["DBMF"] == -200
    assert cross_exit.venue_plans["ibkr"].plan.target_shares["DBMF"] == 0

    # 2. Sell-only rebalance keeps settled idle_cash_usd separate while reporting unsettled sale proceeds & projected total cash.
    sell_only = router.route_multi_broker_book(
        10_000.0,
        {"A": {"QLD": 0.0}},
        {"QLD": 100.0},
        {"ibkr": 0.0},
        {"ibkr": {"QLD": 50}},
        tier=TIER_1,
        slippage_bps=0.0,
    ).venue_plans["ibkr"]
    assert sell_only.plan.delta_shares == {"QLD": -50}
    assert sell_only.plan.idle_cash_usd == 0.0
    assert sell_only.unsettled_sell_proceeds_usd == pytest.approx(5_000.0 - sell_only.plan.estimated_fees_usd)
    assert sell_only.projected_total_cash_usd == pytest.approx(5_000.0 - sell_only.plan.estimated_fees_usd)
    assert sell_only.projected_total_cash_ratio == pytest.approx(1.0)

    # 3. Pre-gate Bucket D weights are masked when CTA gate rejects Bucket D (e.g. forward_obs=False).
    gated_off = router.route_multi_broker_book(
        100_000.0,
        {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}, "D": {"DBMF": 0.5, "KMLM": 0.5}},
        {"QLD": 100.0, "SCHD": 50.0, "DBMF": 25.0, "KMLM": 25.0},
        {"ibkr": 100_000.0},
        bucket_d_approved=True,
        bucket_d_forward_observation_passed=False,
        bucket_d_effective_dd_budget=0.20,
        config=ladder.BucketLadderConfig(bucket_d_weight=0.10, broker_routes={"A": "ibkr", "B": "ibkr", "D": "ibkr"}),
    )
    assert gated_off.bucket_d_active is False
    assert gated_off.bucket_weights["D"] == 0.0
    assert gated_off.venue_plans["ibkr"].plan.target_shares["DBMF"] == 0

    # 4. Cross-venue excess holding (> target) trims the holding venue down to target instead of leaving overexposure.
    over_cfg = ladder.BucketLadderConfig(broker_routes={"A": "schwab", "B": "ibkr", "D": "ibkr"})
    trimmed = router.route_multi_broker_book(
        20_000.0,
        {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}},
        {"QLD": 100.0, "SCHD": 50.0},
        {"schwab": 0.0, "ibkr": 0.0},
        {"ibkr": {"QLD": 200}},
        physical_split_enabled=True,
        tier=TIER_2,
        slippage_bps=0.0,
        config=over_cfg,
    )
    assert trimmed.venue_plans["ibkr"].plan.delta_shares["QLD"] == -60
    assert trimmed.venue_plans["ibkr"].plan.target_shares["QLD"] == 140
    assert "QLD" not in trimmed.venue_plans.get("schwab", trimmed.venue_plans["ibkr"]).plan.target_shares if "schwab" in trimmed.venue_plans else True

    # 5. Active Bucket D end-to-end Tier-3 routing with DBMF + KMLM emits real D target shares, fees, and idle cash.
    active_d = router.route_multi_broker_book(
        100_000.0,
        {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}, "D": {"DBMF": 0.5, "KMLM": 0.5}},
        {"QLD": 100.0, "SCHD": 50.0, "DBMF": 25.0, "KMLM": 25.0},
        {"ibkr": 100_000.0},
        bucket_d_approved=True,
        bucket_d_forward_observation_passed=True,
        bucket_d_effective_dd_budget=0.20,
        bucket_d_enabled=True,
        slippage_bps=0.0,
        config=ladder.BucketLadderConfig(bucket_d_weight=0.10, broker_routes={"A": "ibkr", "B": "ibkr", "D": "ibkr"}),
    )
    assert active_d.bucket_d_active is True
    assert active_d.bucket_weights["D"] == pytest.approx(0.10)
    plan_ibkr = active_d.venue_plans["ibkr"].plan
    assert plan_ibkr.target_shares["DBMF"] == 200
    assert 198 <= plan_ibkr.target_shares["KMLM"] <= 200
    assert plan_ibkr.estimated_fees_usd > 0.0
    assert 0.0 <= plan_ibkr.idle_cash_usd < 100.0
