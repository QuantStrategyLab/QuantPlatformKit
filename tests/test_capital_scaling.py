"""OD-12 rules.  Coefficients and curves are synthetic."""

from __future__ import annotations

import math
from array import array

import numpy as np
import pytest

from quant_platform_kit.risk.capital_scaling import (
    BUCKET_D_MIN_NAV_USD,
    TIER2_MIN_NAV_USD,
    CapitalScalingConfig,
    CapitalScalingState,
    RiskAction,
    RiskCurve,
    advance_capital_scaling,
    bucket_d_allowed,
    bucket_d_recheck_due,
    nav_s_from_mean,
    nav_s_from_net_deposits,
    p80_drawdown,
    review_gate,
)

CONFIG = CapitalScalingConfig(dd_budget=0.30, nav_ref=15_000, k=0.10, f_min=0.60)


def blocks(worst, other=None):
    """252d carries ``worst``; the other blocks stay at or below it."""
    other = other or [value / 2 for value in worst]
    return {63: other, 126: other, 252: worst}


def linear(top=0.40):
    return RiskCurve(blocks([top * i / 20 for i in range(1, 21)]))


def flat(value):
    return RiskCurve(blocks([value] * 20))


def step(state=None, *, nav_s=15_000, index=1.0, rebalance=True, curve=None, config=CONFIG, owner=False, peak=None, peak_nav_s=None):
    return advance_capital_scaling(
        state,
        config=config,
        curve=curve or linear(),
        nav_s=nav_s,
        twr_index=index,
        rebalance=rebalance,
        owner_confirmed=owner,
        initial_peak_index=(peak or index) if state is None else None,
        initial_peak_nav_s=(peak_nav_s or nav_s) if state is None else None,
    )


# --- budget and NAV_s -----------------------------------------------------------


@pytest.mark.parametrize(
    ("nav_s", "expected"),
    [(1, 0.30), (15_000, 0.30), (30_000, 0.27), (60_000, 0.24), (120_000, 0.21), (240_000, 0.18), (1e9, 0.18)],
)
def test_dd_eff_design_table_and_clamps(nav_s, expected):
    assert CONFIG.dd_eff(nav_s) == pytest.approx(expected)


def test_dd_eff_never_rises_with_nav_or_exceeds_the_budget():
    values = [CONFIG.dd_eff(nav) for nav in range(1_000, 400_000, 1_000)]
    assert values == sorted(values, reverse=True) and max(values) <= 0.30


@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, True, None])
def test_invalid_nav_s_raises(bad):
    with pytest.raises(ValueError):
        step(nav_s=bad)


def test_case_9_net_deposits_ignore_market_moves():
    flows = [50_000.0, 10_000.0, -5_000.0]
    assert nav_s_from_net_deposits(flows) == 55_000.0
    assert nav_s_from_mean([40_000.0] * 62 + [103_000.0]) == pytest.approx(41_000.0)
    for bad in ([], [0.0], [100.0, -100.0]):
        with pytest.raises(ValueError):
            nav_s_from_net_deposits(bad)
    with pytest.raises(ValueError):
        nav_s_from_mean([1.0] * 62)
    # A pure price move changes the ledger NAV, not the net-deposit NAV_s.
    start = step(nav_s=nav_s_from_net_deposits(flows))
    moved = step(start.state, nav_s=nav_s_from_net_deposits(flows), index=1.2)
    assert (start.state.peak_index, moved.state.peak_index) == (1.0, 1.2)
    assert moved.nav_s == start.nav_s and moved.dd_eff_current == start.dd_eff_current
    cards = [d.card_amounts(55_000.0 * d.state.peak_index)["nav_x_dd_act"] for d in (start, moved)]
    assert cards[1] == pytest.approx(cards[0] * 1.2)


# --- curve and grid ---------------------------------------------------------------


def test_case_7_signed_drawdowns_become_magnitudes_first():
    assert p80_drawdown([-0.40] * 5) == pytest.approx(0.40)
    assert flat(p80_drawdown([-0.40] * 5)).select(0.30) is None
    with pytest.raises(ValueError):
        flat(-0.40)


def test_p80_matches_numpy():
    paths = [-0.11, -0.52, -0.07, -0.33, -0.29, -0.44, -0.18]
    assert p80_drawdown(paths) == pytest.approx(np.percentile(np.abs(paths), 80))


def test_grid_and_block_lengths_cannot_be_redefined():
    values = [0.1] * 20
    for bad in (None, {63: values}, {**blocks(values), 21: values}, blocks(values[:19]), blocks(values + [0.1])):
        with pytest.raises(ValueError):
            RiskCurve(bad)
    with pytest.raises(ValueError):
        flat(math.nan)
    keyed = {i / 20: 0.40 for i in range(1, 21)}
    with pytest.raises(ValueError):
        RiskCurve({63: keyed, 126: keyed, 252: keyed})
    with pytest.raises(TypeError):
        del flat(0.1).p80_by_block[252]
    for budget in (math.inf, math.nan, True, 0, 1.1):
        with pytest.raises(ValueError):
            linear().select(budget)


def test_envelope_is_the_worst_block_and_monotone():
    worst = [0.10, 0.30] + [0.12] * 18
    curve = RiskCurve({63: [0.05] * 20, 126: worst, 252: [0.11] * 20})
    assert [curve.envelope(i) for i in (1, 2, 20)] == [0.11, 0.30, 0.30]
    assert curve.select(0.20) == 1


def test_selected_lambda_satisfies_the_budget_and_stays_on_the_grid():
    curve = linear()
    for budget in (0.03, 0.15, 0.1999, 0.27, 0.9):
        index = curve.select(budget)
        assert curve.envelope(index) <= budget
        assert index == 20 or curve.envelope(index + 1) > budget


def test_case_3_reference_point_equals_the_calibrated_lambda():
    for budget in (0.15, 0.295, 0.30, 0.50):
        config = CapitalScalingConfig(budget, 15_000, 0.10, 0.60)
        for nav_s in (1_000, 15_000):
            assert step(nav_s=nav_s, config=config).state.lambda_index == linear().select(budget)


def test_case_10_two_ledgers_of_one_tier_can_differ():
    assert step(nav_s=15_000).lambda_eff > step(nav_s=60_000).lambda_eff


# --- lambda updates ----------------------------------------------------------------


def test_lambda_moves_only_at_a_rebalance_and_by_single_grid_steps():
    first = step(curve=flat(0.10))
    curve = RiskCurve(blocks([0.10] * 19 + [0.35]))
    assert step(first.state, curve=curve, rebalance=False).lambda_eff == 1.0
    assert step(first.state, curve=curve).lambda_eff == 0.95
    with pytest.raises(ValueError):
        step(rebalance=False)


def test_lambda_never_rises_in_a_drawdown():
    low = step(nav_s=60_000)
    assert step(low.state, nav_s=15_000, index=0.91).state.lambda_index == low.state.lambda_index
    assert step(low.state, nav_s=15_000, index=0.99).state.lambda_index > low.state.lambda_index
    falling = step(nav_s=15_000)
    assert step(falling.state, nav_s=60_000, index=0.91).state.lambda_index < falling.state.lambda_index


def test_budget_tightened_between_rebalances_stops_new_money():
    decision = step(step().state, nav_s=60_000, rebalance=False)
    assert decision.lambda_eff == 0.75 and not decision.new_money_to_risk
    assert step(decision.state, nav_s=60_000).new_money_to_risk


def test_first_session_keeps_an_existing_drawdown():
    assert step(index=0.65, peak=1.0).action is RiskAction.NO_NEW_RISK
    for peak in (None, 0.5):
        with pytest.raises(ValueError):
            advance_capital_scaling(
                None, config=CONFIG, curve=linear(), nav_s=1, twr_index=1.0, rebalance=True, initial_peak_index=peak, initial_peak_nav_s=1
            )


def test_first_session_keeps_the_budget_locked_at_the_peak():
    peak = step(nav_s=60_000)
    continuous = step(peak.state, nav_s=15_000, index=0.83)
    restarted = step(nav_s=15_000, index=0.83, peak=1.0, peak_nav_s=60_000)
    assert restarted.state.dd_lock == continuous.state.dd_lock == pytest.approx(0.24)
    assert restarted.action is continuous.action is RiskAction.PAUSE_NEW_MONEY
    with pytest.raises(ValueError):
        advance_capital_scaling(
            None, config=CONFIG, curve=linear(), nav_s=1, twr_index=1.0, rebalance=True, initial_peak_index=1.0
        )


def test_any_float_sequence_is_accepted_as_a_block():
    values = array("d", [0.10] * 20)
    assert RiskCurve({63: values, 126: values, 252: values}).select(0.30) == 20


@pytest.mark.parametrize("value", ["false", 1, None])
def test_owner_flags_must_be_real_booleans(value):
    held = step(step().state, index=0.65)
    with pytest.raises(ValueError):
        step(held.state, owner=value)
    with pytest.raises(ValueError):
        bucket_d_allowed(
            True, weight=0.05, combined_p80_by_block=blocks([0.1] * 20), decision=step(), owner_reviewed=value
        )


# --- action table ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("index", "action"),
    [
        (0.901, RiskAction.NORMAL),
        (0.90, RiskAction.YELLOW),
        (0.80, RiskAction.PAUSE_NEW_MONEY),
        (0.70, RiskAction.NO_NEW_RISK),
    ],
)
def test_action_table_boundaries(index, action):
    decision = step(step().state, index=index)
    assert decision.action is action
    assert decision.new_money_to_risk is (action in (RiskAction.NORMAL, RiskAction.YELLOW))
    assert (decision.lambda_eff is None) is (action is RiskAction.NO_NEW_RISK)


def test_case_1_ratchet_resets_only_at_a_new_high():
    state = step(nav_s=15_000).state
    tight = step(state, nav_s=30_000, index=0.99)
    assert tight.state.dd_act == pytest.approx(0.27)
    nav_29 = 15_000 * 2 ** (1 / 3)  # dd_eff = 0.29
    loose = step(tight.state, nav_s=nav_29, index=1.0)
    assert loose.dd_eff_current == pytest.approx(0.29)
    assert (loose.state.dd_lock, loose.state.dd_act) == (pytest.approx(0.30), pytest.approx(0.27))
    high = step(loose.state, nav_s=nav_29, index=1.01)
    assert (high.state.dd_lock, high.state.dd_act) == (pytest.approx(0.29), pytest.approx(0.29))


def test_lower_nav_s_does_not_widen_the_locked_budget():
    state = step(nav_s=60_000).state
    assert step(state, nav_s=15_000, index=0.95).state.dd_act == pytest.approx(0.24)


def test_breach_and_infeasible_grid_hold_until_the_owner_confirms():
    breached = step(step().state, index=0.65)
    infeasible = step(step().state, curve=flat(0.31))
    for held in (breached, infeasible):
        assert held.action is RiskAction.NO_NEW_RISK and held.lambda_eff is None
        recovered = step(held.state, index=1.0)
        assert recovered.action is RiskAction.NO_NEW_RISK
        assert step(recovered.state, index=1.0, owner=True).action is RiskAction.NORMAL
    assert step(breached.state, index=0.65, owner=True).action is RiskAction.NO_NEW_RISK


def test_case_2_infeasible_from_the_start_returns_no_lambda():
    decision = step(curve=flat(0.31))
    assert decision.state.lambda_index is None and decision.lambda_eff is None
    later = step(decision.state, curve=flat(0.10))
    assert later.action is RiskAction.NO_NEW_RISK
    assert step(later.state, curve=flat(0.10), owner=True).lambda_eff == 1.0


def test_hold_is_checked_daily_not_only_at_rebalances():
    assert step(step().state, curve=flat(0.31), rebalance=False).action is RiskAction.NO_NEW_RISK


@pytest.mark.parametrize(
    "fields",
    [(0, 0.3, 0.3, 1, False), (1, 0.3, 0.31, 1, False), (1, 0.3, 0.3, 21, False), (1, 0.3, 0.3, None, False), (1, 0.3, 0.3, 1, 0)],
)
def test_invalid_state_is_rejected(fields):
    with pytest.raises(ValueError):
        CapitalScalingState(*fields)


# --- gates, bucket D, decision card --------------------------------------------------


@pytest.mark.parametrize("threshold", [TIER2_MIN_NAV_USD, BUCKET_D_MIN_NAV_USD])
def test_case_4_gates_use_current_nav_with_exit_hysteresis(threshold):
    def gate(active, nav, quarterly=True):
        return review_gate(active, quarterly_review=quarterly, investable_nav=nav, threshold=threshold)

    assert gate(False, threshold)
    assert not gate(False, threshold - 0.01)
    assert gate(True, threshold * 0.9)
    assert not gate(True, threshold * 0.9 - 0.01)
    # Between quarterly reviews nothing changes.
    assert not gate(False, threshold * 2, quarterly=False)
    assert gate(True, 1.0, quarterly=False)


def test_case_5_bucket_d_is_refused_on_combined_risk():
    decision = step()
    assert bucket_d_allowed(False, weight=0.05, combined_p80_by_block=blocks([0.30] * 20), decision=decision)
    assert not bucket_d_allowed(False, weight=0.05, combined_p80_by_block=blocks([0.31] * 20), decision=decision)
    for weight in (0.04, 0.21, math.nan):
        assert not bucket_d_allowed(False, weight=weight, combined_p80_by_block=blocks([0.1] * 20), decision=decision)


@pytest.mark.parametrize("curve", [None, {}, {63: [0.1] * 20}, blocks([math.nan] * 20), blocks([None] * 20, [None] * 20)])
def test_case_6_missing_results_freeze_bucket_d(curve):
    assert not bucket_d_allowed(False, weight=0.05, combined_p80_by_block=curve, decision=step())


def test_case_6_freeze_needs_a_passing_recheck_and_owner_review():
    good = dict(weight=0.05, combined_p80_by_block=blocks([0.25] * 20))
    tighter = step(step().state, nav_s=60_000)
    assert not bucket_d_allowed(False, decision=tighter, **good)
    assert not bucket_d_allowed(True, decision=step(), **good)
    assert bucket_d_allowed(True, decision=step(), owner_reviewed=True, **good)
    assert not bucket_d_allowed(True, decision=tighter, owner_reviewed=True, **good)
    held = step(step().state, index=0.65)
    assert not bucket_d_allowed(False, decision=held, **good)


def test_case_6_recheck_depends_on_lambda_alone():
    # The combined curve passes at a low lambda and fails at a higher one.
    combined = blocks([0.10] * 10 + [0.40] * 10)
    high = step(curve=flat(0.10))
    low = step(curve=RiskCurve(blocks([0.10] * 10 + [0.90] * 10)))
    assert high.dd_eff_current == low.dd_eff_current
    assert bucket_d_allowed(False, weight=0.05, combined_p80_by_block=combined, decision=low)
    assert not bucket_d_allowed(False, weight=0.05, combined_p80_by_block=combined, decision=high)


def test_case_6_recheck_is_due_on_every_trigger():
    base = step()
    quiet = dict(d_changed=False, quarterly_review=False)
    assert not bucket_d_recheck_due(base, step(base.state, index=0.99), **quiet)
    assert bucket_d_recheck_due(base, base, d_changed=True, quarterly_review=False)
    assert bucket_d_recheck_due(base, base, d_changed=False, quarterly_review=True)
    budget_only = step(base.state, nav_s=30_000, rebalance=False)
    assert budget_only.lambda_eff == base.lambda_eff and bucket_d_recheck_due(base, budget_only, **quiet)
    lambda_only = step(base.state, curve=flat(0.10))
    assert lambda_only.dd_eff_current == base.dd_eff_current and bucket_d_recheck_due(base, lambda_only, **quiet)


def test_case_8_card_shows_both_amounts():
    locked = step(nav_s=60_000)
    decision = step(locked.state, nav_s=30_000, index=0.99)
    assert decision.state.dd_lock == pytest.approx(0.24)
    amounts = decision.card_amounts(50_000)
    assert amounts["nav_x_dd_eff_current"] == pytest.approx(13_500)
    assert amounts["nav_x_dd_act"] == pytest.approx(12_000)
