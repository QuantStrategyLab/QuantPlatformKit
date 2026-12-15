"""An order submitted under a loss lock must still settle and release; a lock never makes it riskier."""

from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from quant_platform_kit.common.models import ExecutionReport
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_reservations import PilotFill, PilotOrderEvidence
from pilot_reservation_support import ORDER, SELL, guard, port, prepare, reconcile, snapshot
from test_pilot_sell_after_loss_lock import DAILY, MAX, _locked
from test_pilot_turnover_reservations import report
from test_pilot_working_settlement_restart import _proof

SELL2 = replace(SELL, quantity=2)


def _sold(status, filled=0):
    return ExecutionReport("QLD", "sell", 2, status, filled, 50 if filled else None, "order-a")


def _submit_sell(risk):
    item, grant = prepare(risk, SELL2)
    risk.session.dispatch(grant, SELL2, lambda: _sold("Submitted"))
    return item, grant


def _settle(risk, item, facts, *, strict=False):
    item = next(p for p in risk.read_state().pending if p.reservation_id == item.reservation_id)
    risk.reconcile_submission(
        reservation_id=item.reservation_id, facts=facts, strict=strict,
        outcome=PilotOrderEvidence(item.attempt_id, "order-a", item.order.order_key),
    )


@pytest.fixture(params=["daily", "cumulative"])
def locked(request, tmp_path):
    return _locked(tmp_path, request.param)


@pytest.mark.parametrize("strict", [False, True])
def test_lock_day_sell_fills_and_settles_and_is_released(locked, strict):
    item, grant = _submit_sell(locked)
    _settle(locked, item, snapshot(working=(item.order,)), strict=strict)
    locked.session.record_observation(grant, _sold("Filled", 2))
    fill = PilotFill("fill-1", item.order.order_key, D(2), D(100))
    _settle(locked, item, snapshot(fills=(fill,), sellable=0), strict=strict)
    state = locked.read_state()
    assert not state.pending
    assert state.filled_turnover_usd == 100
    assert state.daily_latched_at and bool(state.max_loss_latched_at) == (MAX in _lock_reasons(locked))


def _lock_reasons(risk):
    state = risk.read_state()
    return (MAX,) * bool(state.max_loss_latched_at) + (DAILY,) * bool(state.daily_latched_at)


@pytest.mark.parametrize("strict", [False, True])
def test_lock_day_sell_that_was_cancelled_is_released(locked, strict):
    item, grant = _submit_sell(locked)
    locked.session.record_observation(grant, _sold("Cancelled"))
    _settle(locked, item, snapshot(), strict=strict)
    assert not locked.read_state().pending


@pytest.mark.parametrize("path", ["reconcile", "resolve"])
def test_strict_cancel_keeps_reservation_at_projected_daily_loss_limit(tmp_path, path):
    risk = guard(tmp_path, initialize=True)
    _, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("Submitted"))
    risk.hold_pilot_observation(facts=snapshot(nav=940))
    assert set(_lock_reasons(risk)) == {DAILY, MAX}
    [item] = risk.read_state().pending
    facts = snapshot(nav=981, pending_costs_usd=D(1))
    if path == "reconcile":
        risk.session.record_observation(grant, report("Cancelled"))
        with pytest.raises(PilotCapRejected, match="PILOT_DAILY_LOSS_LIMIT"):
            _settle(risk, item, facts, strict=True)
    else:
        proof = _proof(risk, item, "Cancelled", 0, 0)
        with pytest.raises(PilotCapRejected, match="PILOT_DAILY_LOSS_LIMIT"):
            risk.observe_pilot_risk(facts=facts, resolution=proof, strict=True)
    assert risk.read_state().pending == (item,)


def test_strict_cancel_keeps_both_reservations_when_another_submission_is_unknown(tmp_path):
    first = guard(tmp_path, initialize=True)
    item, grant = prepare(first)
    first.session.dispatch(grant, ORDER, lambda: report("Submitted"))
    working = snapshot(working=(item.order,))
    reconcile(first, working)

    second = guard(tmp_path, intent="b")
    delegate = Mock()
    delegate.submit_order.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        port(second, delegate, lambda order: working).submit_order(ORDER)
    pending = first.read_state().pending
    a, b = pending
    journal = first.session.read_state()
    assert journal["attempts"][a.attempt_id]["certainty"] == "KNOWN_PENDING"
    assert journal["attempts"][b.attempt_id]["certainty"] == "UNKNOWN"

    proof = _proof(first, a, "Cancelled", 0, 0)
    with pytest.raises(PilotCapRejected, match="PILOT_RECONCILIATION_REQUIRED"):
        first.observe_pilot_risk(facts=snapshot(nav=940), resolution=proof, strict=True)
    assert first.read_state().pending == pending
    assert first.session.read_state() == journal


def test_settlement_is_refused_under_an_evidence_stop(locked):
    item, grant = _submit_sell(locked)
    locked.session.record_observation(grant, _sold("Cancelled"))
    with pytest.raises(PilotCapRejected) as refused:
        _settle(locked, item, snapshot(reconciled=False), strict=True)
    assert "PILOT_LOSS_EVIDENCE_STOP" in refused.value.reasons
    assert [p.reservation_id for p in locked.read_state().pending] == [item.reservation_id]


def test_settlement_is_refused_while_a_review_gap_is_open(locked):
    item, grant = _submit_sell(locked)
    locked.session.record_observation(grant, _sold("Cancelled"))
    locked.record_observation_gap()
    with pytest.raises(PilotCapRejected):
        _settle(locked, item, snapshot(), strict=True)
    assert locked.read_state().pending


def test_a_buy_still_cannot_be_granted_after_settling_under_the_lock(locked):
    item, grant = _submit_sell(locked)
    locked.session.record_observation(grant, _sold("Cancelled"))
    _settle(locked, item, snapshot(), strict=True)
    with pytest.raises(PilotCapRejected):
        locked.reserve_order(ORDER, facts=snapshot())
    assert not locked.read_state().pending
