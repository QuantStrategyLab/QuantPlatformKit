"""Synthetic dual approval, irreversibility and reduction rights."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import json

import pytest

from quant_platform_kit.common.pilot_reservations import PilotCapRejected
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError, evaluate_symbol_exposure
from quant_platform_kit.risk.pilot_live_cap import PilotCapError, parse_pilot_cap_record
from quant_platform_kit.risk.whole_share import deviation_pp
from pilot_reservation_support import guard, snapshot, ORDER, SELL, recovery, LATER
from test_pilot_execution_limits import CAP_RAW, NOW, document, parse


def schedule(**changes):
    raw = json.loads(CAP_RAW)
    raw["steps"].append(dict(step=2, max_capital="900", max_loss="40"))
    raw.update(automatic="monthly-step-down-cash-reduce-after-expiry.v1", combined_max_loss="90.00",
               valid_until="2027-12-07T00:00:00Z")
    return json.dumps(raw | changes)


def approval(raw=None, **overrides):
    raw = raw or schedule()
    cap = parse_pilot_cap_record(raw)
    first = document() | dict(books=["full", "simplified"], cap_record_digest=cap.digest,
                              valid_until=cap.valid_until.isoformat(), signed_at=cap.signed_at.isoformat())
    second = first | dict(risk_tier="CAPITAL_PRESERVATION", lambda_ref=.35, current_step=2,
                          max_daily_loss_usd="15", books=["full"]) | overrides
    return raw, parse(first | dict(lower_limits=second), cap_record=cap, now=max(NOW, cap.signed_at))


def test_measure_and_approval():
    assert deviation_pp(100, {"A": 1}, {"A": 95}) == 10
    assert deviation_pp(100, {"A": 1}, {"A": D("94.9999")}) > 10
    assert deviation_pp(100, {"A": D(".7")}, {"A": 10}) == 0
    for bad in (dict(max_positions=3), dict(risk_tier="BALANCED_COMPOUNDING", lambda_ref=.65),
                dict(max_daily_loss_usd="21"), dict(books=["other"]), dict(current_step=1)):
        with pytest.raises(PilotLimitError):
            approval(**bad)
    leap = dict(signed_at="2028-02-29T16:00:00Z", valid_until="2029-02-28T16:00:00Z")
    approval(schedule(**leap))
    for bad in (leap | dict(valid_until="2029-02-28T16:00:01Z"), dict(current_step=2), dict(combined_max_loss="89")):
        with pytest.raises(PilotCapError):
            approval(schedule(**bad))


def test_signed_floor_and_costs(tmp_path):
    risk = guard(tmp_path, config=approval(), initialize=True)
    assert not risk.observe_pilot_risk(facts=snapshot(nav=951)).state.max_loss_latched_at
    first = risk.observe_pilot_risk(facts=snapshot(nav=950)).state
    assert first.daily_latched_at and first.max_loss_latched_at and first.history["floor"] == "-90"
    assert risk.observe_pilot_risk(facts=snapshot()).state.history == first.history
    with pytest.raises(PilotCapRejected):
        risk.reserve_order(ORDER, facts=snapshot())
    assert not risk.observe_pilot_risk(facts=snapshot(nav=911, new_costs_usd=D(1))).state.history["ended"]
    assert risk.observe_pilot_risk(facts=snapshot(nav=910)).state.history["ended"]
    assert guard(tmp_path, config=approval()).read_state().history["ended"]


def test_overshoot_and_expiry(tmp_path):
    raw, limits = approval()
    risk = guard(tmp_path, config=(raw, limits), initialize=True)
    assert risk.observe_pilot_risk(facts=snapshot(nav=900)).state.history["ended"]
    now = limits.cap_record.valid_until
    exposure = replace(snapshot(now).exposure, holdings={"QLD": D(30)})
    for order, allowed in ((SELL, True), (ORDER, False), (replace(SELL, quantity=31), False)):
        decision = evaluate_symbol_exposure(order=order, facts=exposure, pending=(), limits=limits, now=now)
        assert decision.allowed is allowed


def test_roll_breach(tmp_path):
    now = NOW
    risk = guard(tmp_path, config=approval(), initialize=True, now=lambda: now)
    risk._gap = timedelta(days=2)
    now = LATER
    result = risk.recover(facts=snapshot(now, nav=950, start=950), recovery=recovery(
        previous_close_nav_usd=D(950), daily_loss_recovery=risk._limits.daily_loss_recovery))
    assert result.state.history["breach"]["day"] == NOW.date().isoformat()
    assert result.state.trade_date == now.date()


def test_rebound_and_renewal_preserve_the_lower_step(tmp_path):
    now = NOW
    raw, first = approval()
    risk = guard(tmp_path, config=(raw, first), initialize=True, now=lambda: now)
    risk._gap = timedelta(days=40)
    breach = risk.observe_pilot_risk(facts=snapshot(nav=945)).state
    now = NOW.replace(year=2027, month=1, day=4)
    opened = now - timedelta(minutes=20)
    proof = recovery(previous_close_nav_usd=D(980), day_opened_on=now.date(), day_opened_at=opened,
                     daily_loss_recovery=first.daily_loss_recovery)
    state = risk.recover(facts=snapshot(now, nav=980, start=980), recovery=proof).state
    assert not state.daily_latched_at and state.max_loss_latched_at
    args = dict(day=now.date(), prior_session=NOW.date(), opened=opened, cutoff=now + timedelta(hours=1))
    for forged in (dict(prior_session=NOW.date() - timedelta(days=2)), dict(opened=opened - timedelta(hours=1)),
                   dict(cutoff=now)):
        with pytest.raises(PilotCapRejected):
            risk.monthly_open(**(args | forged))
    lower = risk.monthly_open(**args)
    assert lower.history["step"] == 2 and lower.history["breach"] == breach.history["breach"]
    assert not lower.max_loss_latched_at
    assert risk.active_limits(lower) == first.lower_limits
    with pytest.raises(PilotCapRejected):
        risk.monthly_open(**args)
    renewal = schedule(signed_at=now.isoformat(), valid_until="2028-01-04T00:00:00Z",
                       replaces=first.cap_record.digest)
    risk = guard(tmp_path, config=approval(renewal), now=now)
    assert risk.renew_cap(predecessor_json=raw).history == lower.history
    near = snapshot(now, nav=911, start=980, new_costs_usd=D(1))
    decision = risk.observe_pilot_risk(facts=near)
    assert "PILOT_MAX_LOSS_LIMIT" in decision.reasons and not decision.state.history["ended"]
    assert risk.observe_pilot_risk(facts=snapshot(now, nav=910, start=980)).state.history["ended"]


def test_positive_floor_on_drawdown_from_gains(tmp_path):
    from quant_platform_kit.common._pilot_loss_basis import _LossBasis
    from quant_platform_kit.common._pilot_schedule import observe

    _, terms = approval()
    risk = guard(tmp_path, config=approval(), initialize=True)
    state = risk.read_state()
    for nav in (2000, 1400, 1360):
        basis = _LossBasis.from_facts(snapshot(nav=nav))[0]
        state = observe(state, terms, basis, NOW.date(), NOW, close=True)
        state = replace(state, day_start_nav_usd=D(nav))
        if nav == 1400:
            assert state.history["floor"] == "360" and not state.history["ended"]
    assert state.history["ended"]


def test_actual_reservation_after_expiry_sees_only_remaining_shares(tmp_path):
    now = NOW
    config = approval(schedule(valid_until=(now + timedelta(seconds=30)).isoformat()))
    risk = guard(tmp_path, config=config, initialize=True, now=lambda: now)
    now += timedelta(seconds=30)
    sample = snapshot(now)
    facts = replace(sample, exposure=replace(sample.exposure, holdings={"QLD": D(2)}))
    with pytest.raises(PilotCapRejected):
        risk.reserve_order(ORDER, facts=facts)
    first = risk.reserve_order(SELL, facts=facts)
    assert first.order.side == "sell"
    with pytest.raises(PilotCapRejected):
        risk.reserve_order(replace(SELL, quantity=2), facts=facts)
    assert risk.read_state().pending == (first,)


def test_late_loss_counts_at_observation_even_after_rebound(tmp_path):
    now = NOW
    risk = guard(tmp_path, config=approval(), initialize=True, now=lambda: now)
    now += timedelta(seconds=31)
    decision = risk.observe_pilot_risk(facts=snapshot(nav=900))
    assert decision.reasons and decision.state.history["ended"]
    assert decision.state.max_loss_latched_at == decision.state.daily_latched_at == NOW
    assert risk.observe_pilot_risk(facts=snapshot(now)).state.history["ended"]


def test_lower_daily_loss_latched_atomically_even_after_opening_rebound(tmp_path):
    now = NOW
    risk = guard(tmp_path, config=approval(), initialize=True, now=lambda: now)
    risk._gap = timedelta(days=40)
    risk.observe_pilot_risk(facts=snapshot(nav=950))
    now = NOW.replace(year=2027, month=1, day=4)
    opened = now - timedelta(minutes=20)
    proof = recovery(previous_close_nav_usd=D(950), day_opened_on=now.date(), day_opened_at=opened,
                     daily_loss_recovery=risk._limits.daily_loss_recovery)
    risk.recover(facts=snapshot(now, nav=950, start=950), recovery=proof)
    risk.observe_pilot_risk(facts=snapshot(now, nav=934, start=950))
    risk.observe_pilot_risk(facts=snapshot(now, nav=950, start=950))
    risk.monthly_open(day=now.date(), prior_session=NOW.date(), opened=opened, cutoff=now + timedelta(hours=1))
    assert risk.read_state().daily_latched_at == now
