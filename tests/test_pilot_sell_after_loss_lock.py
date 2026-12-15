"""A loss lock stops new risk (buys). A plain reducing sell within sellable stays allowed."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotFill
from pilot_reservation_support import ORDER, SELL, guard, port, snapshot
from test_pilot_loss_limits import EVIDENCE, _second_day
from test_pilot_turnover_reservations import report

DAILY = "PILOT_DAILY_LOSS_LATCHED"
MAX = "MAX_LOSS_REACHED"


def _locked(tmp_path, kind):
    risk = guard(tmp_path, initialize=True)
    # nav 980 breaches only the daily limit; nav 950 also reaches the cumulative limit.
    reasons = risk.observe_pilot_risk(facts=snapshot(nav=980 if kind == "daily" else 950)).reasons
    assert reasons == ((DAILY,) if kind == "daily" else (MAX, DAILY))
    return risk


@pytest.fixture(params=["daily", "cumulative"])
def locked(request, tmp_path):
    return _locked(tmp_path, request.param)


def test_sell_allowed_after_either_loss_lock_end_to_end(locked):
    delegate = Mock()
    delegate.submit_order.return_value = report("Submitted")
    port(locked, delegate, read=lambda order: snapshot()).submit_order(replace(SELL, quantity=1))
    assert delegate.submit_order.call_count == 1


def test_buy_rejected_after_either_loss_lock(locked):
    delegate = Mock()
    with pytest.raises(PilotCapRejected):
        locked.reserve_order(ORDER, facts=snapshot())
    with pytest.raises(PilotCapRejected):
        port(locked, delegate).submit_order(ORDER)
    delegate.submit_order.assert_not_called()
    assert not locked.read_state().pending


@pytest.mark.parametrize("quantity,sellable", [(3, 2), (2, 1), (1, 0)])
def test_sell_above_sellable_rejected_including_working_sells(locked, quantity, sellable):
    # Reported sellable is net of working sells, so 0 or 1 left means working sells consume it.
    with pytest.raises(PilotCapRejected):
        locked.reserve_order(replace(SELL, quantity=quantity), facts=snapshot(sellable=sellable))
    assert not locked.read_state().pending


def test_short_and_flip_rejected_after_lock(locked):
    base = snapshot(sellable=5)
    flip = replace(SELL, quantity=3)  # holds 2
    with pytest.raises(PilotCapRejected):
        locked.reserve_order(flip, facts=base)
    flat = replace(base, exposure=replace(base.exposure, holdings={}))
    with pytest.raises(PilotCapRejected):
        locked.reserve_order(SELL, facts=flat)
    short = replace(base, exposure=replace(base.exposure, holdings={"QLD": D(-1)}))
    with pytest.raises(PilotCapRejected):
        locked.reserve_order(replace(SELL, quantity=1), facts=short)
    assert not locked.read_state().pending


def test_two_sells_in_a_row_cannot_oversell(locked):
    assert locked.reserve_order(replace(SELL, quantity=2), facts=snapshot())
    with pytest.raises(PilotCapRejected):
        locked.reserve_order(replace(SELL, quantity=1), facts=snapshot())
    assert len(locked.read_state().pending) == 1


def test_sell_rejected_after_evidence_stop_even_when_locked(locked):
    with pytest.raises(PilotCapRejected) as exc:
        locked.reserve_order(SELL, facts=snapshot(reconciled=False))
    assert "PILOT_LOSS_EVIDENCE_STOP" in exc.value.reasons
    assert not locked.read_state().pending


def test_projected_loss_limit_and_other_guards_still_block_a_locked_sell(locked):
    for order, facts in (
        (SELL, snapshot(new_costs_usd=D(100))),
        (replace(SELL, symbol="OTHER"), snapshot()),
        (replace(SELL, quantity=1, limit_price=1000), snapshot()),
    ):
        with pytest.raises(PilotCapRejected):
            locked.reserve_order(order, facts=facts)
    assert not locked.read_state().pending


def test_unknown_state_honors_max_loss_limit_and_still_records_fills(tmp_path):
    risk = guard(tmp_path, initialize=True)
    delegate = Mock()
    delegate.submit_order.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        port(risk, delegate).submit_order(ORDER)
    restarted = guard(tmp_path, intent="c")
    item, = restarted.read_state().pending
    fill = PilotFill("f", item.order.order_key, D(2), D(100))
    result = restarted.observe_pilot_risk(facts=snapshot(fills=(fill,), new_costs_usd=D(60)))
    assert "PILOT_MAX_LOSS_LIMIT" in result.reasons
    assert result.state.provisional_fills == (fill,) and result.state.pending == (item,)
    with pytest.raises(PilotCapRejected):
        restarted.reserve_order(ORDER, facts=snapshot())


def test_locked_sell_is_reproved_against_fresh_facts_at_dispatch(locked):
    item = locked.reserve_order(replace(SELL, quantity=2), facts=snapshot())
    grant = locked.session.reserve(replace(SELL, quantity=2), new_risk=True)
    locked.bind_submission(reservation_id=item.reservation_id, grant=grant)
    with pytest.raises(PilotCapRejected):
        locked.require_bound(reservation_id=item.reservation_id, grant=grant, facts=snapshot(sellable=1))
    locked.require_bound(reservation_id=item.reservation_id, grant=grant, facts=snapshot())


def test_non_lock_rejection_keeps_its_original_reasons_without_order_invalid(tmp_path):
    risk = guard(tmp_path, initialize=True)
    order = replace(ORDER, metadata={"weight": D("0.10")})
    with pytest.raises(PilotCapRejected) as exc:
        risk.reserve_order(order, facts=snapshot())
    assert "ORDER_INVALID" not in exc.value.reasons
    assert exc.value.reasons == ("PILOT_RECONCILIATION_REQUIRED", "PILOT_FACTS_INCOMPLETE")


def test_trusted_snapshot_clears_evidence_stop_when_only_projected_max_loss_remains(tmp_path):
    risk, now = _second_day(tmp_path, D(960))
    bad = snapshot(now, start=960, nav=960, pnl=-40, day_net_flow_usd=None)
    assert EVIDENCE in risk.observe_pilot_risk(facts=bad).reasons
    later = now + timedelta(seconds=1)
    other = guard(tmp_path, now=later)
    clean = snapshot(later, start=960, nav=951, pnl=-49, new_costs_usd=D(1))
    result = other.observe_pilot_risk(facts=clean)
    assert "PILOT_MAX_LOSS_LIMIT" in result.reasons and EVIDENCE not in result.reasons
    state = other.read_state()
    assert state.loss_evidence_stopped_at is None and not state.review_required


@pytest.mark.parametrize("pnl", [-49, -50, -51])
def test_sell_after_both_loss_locks_replaces_the_old_sells_rejected_rule(tmp_path, pnl):
    # Replaces the old assertion in test_pilot_loss_limits.py that a SELL is rejected after the locks.
    risk = guard(tmp_path, initialize=True)
    facts = snapshot(nav=950 if pnl != -51 else 951, pnl=pnl, new_costs_usd=None)
    with pytest.raises(PilotCapRejected):
        risk.reserve_order(replace(SELL, symbol="OTHER"), facts=facts)
    restarted = guard(tmp_path)
    with pytest.raises(PilotCapRejected, match=MAX):
        restarted.reserve_order(ORDER, facts=snapshot())
    if pnl == -50:  # an observation gap (review stop) is also set: both sides stay rejected
        with pytest.raises(PilotCapRejected, match=MAX):
            restarted.reserve_order(SELL, facts=snapshot())
    else:
        assert restarted.reserve_order(SELL, facts=snapshot()).order.side == "sell"
