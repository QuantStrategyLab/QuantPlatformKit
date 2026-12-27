"""Restart the file-backed guard between a confirmed cancellation and its release."""

from dataclasses import replace
from decimal import Decimal as D
import json
import multiprocessing
import os

import pytest

from quant_platform_kit.common.pilot_reservations import PilotCapRejected, PilotFill
from pilot_reservation_support import ORDER, guard, snapshot
from test_pilot_working_settlement_restart import _proof, _restart, _working

REVIEW = "PILOT_RECONCILIATION_REQUIRED"
CRASH = 73


def _release(document):
    # Marker and turnover writes retain the reservation. Only the release removes it.
    return not json.loads(json.loads(document)["body"])["pending"]


def _exit_before_release(tmp_path, config, facts, proof):
    risk = _restart(tmp_path, config)
    save = risk._store.compare_and_set

    def interrupt(document, version):
        if _release(document):
            os._exit(CRASH)
        return save(document, version)

    risk._store.compare_and_set = interrupt
    risk.observe_pilot_risk(facts=facts, resolution=proof, strict=True)


def _crashed_cancel(tmp_path, config, item, fills):
    before = guard(tmp_path, config=config)
    held, = before.read_state().pending
    generation = before.session.read_state()["generation"]
    filled = sum(fill.quantity for fill in fills)
    facts = snapshot(fills=fills)
    proof = _proof(before, item, "Cancelled", filled, 49 * filled)

    child = multiprocessing.get_context("fork").Process(
        target=_exit_before_release, args=(tmp_path, config, facts, proof))
    child.start()
    child.join(15)
    if child.is_alive():
        child.kill()
        child.join()
        pytest.fail("Settlement never reached the release write")
    assert child.exitcode == CRASH

    restarted = guard(tmp_path, intent="d", config=config)
    journal = restarted.session.read_state()
    assert journal["generation"] == generation + 1
    assert journal["attempts"].keys() == {item.attempt_id}
    attempt = journal["attempts"][item.attempt_id]
    assert attempt["certainty"] == "TERMINAL"
    saved = attempt["pilot_resolution"]
    assert saved["status"] == "Cancelled" and saved["broker_order_id"] == proof.broker_order_id
    assert saved["filled_quantity"] == filled and D(saved["filled_notional_usd"]) == 49 * filled
    state = restarted.read_state()
    assert state.pending == (held,) and state.review_required
    assert state.filled_turnover_usd == 49 * filled
    return restarted, facts, proof, journal


@pytest.mark.parametrize("filled", [0, 1])
def test_crash_holds_turnover_until_matching_cancel_replays_once(tmp_path, filled):
    config, item, fills = _working(tmp_path, filled)
    risk, facts, proof, journal = _crashed_cancel(tmp_path, config, item, fills)
    held = risk.read_state().pending
    # The new $100 order fits the $150 turnover limit only after release.
    with pytest.raises(PilotCapRejected, match=REVIEW):
        risk.reserve_order(ORDER, facts=facts)
    assert risk.read_state().pending == held

    result = risk.observe_pilot_risk(facts=facts, resolution=proof, strict=True)
    assert not result.reasons and not result.state.pending and not result.state.review_required
    assert result.state.fills == facts.fills and not result.state.provisional_fills
    assert result.state.filled_turnover_usd == 49 * filled
    assert risk.observe_pilot_risk(facts=facts, resolution=proof, strict=True) == result
    assert risk.read_state() == result.state
    assert risk.session.read_state() == journal
    new = risk.reserve_order(ORDER, facts=facts)
    assert risk.read_state().pending == (new,)


@pytest.mark.parametrize("filled,change", [
    pytest.param(0, {"status": "Rejected"}, id="status"),
    pytest.param(1, {"filled_quantity": D(2)}, id="quantity"),
    pytest.param(1, {"filled_notional_usd": D(48)}, id="notional"),
    pytest.param(1, {"broker_order_id": "order-b"}, id="broker-order"),
])
def test_conflicting_cancel_after_crash_keeps_reservation_for_review(tmp_path, filled, change):
    config, item, fills = _working(tmp_path, filled)
    risk, facts, proof, journal = _crashed_cancel(tmp_path, config, item, fills)
    held = risk.read_state()
    result = risk.observe_pilot_risk(facts=facts, resolution=replace(proof, **change))
    assert REVIEW in result.reasons and result.state.review_required
    assert risk.read_state() == result.state == held
    assert risk.session.read_state() == journal


def _fail_release_once(monkeypatch, risk, fault):
    save = risk._store.compare_and_set

    def fail_release(document, version):
        if not _release(document):
            return save(document, version)
        monkeypatch.setattr(risk._store, "compare_and_set", save)
        if fault == "conflict":
            return False
        if fault == "lost-write":
            return True  # False acknowledgement must fail readback.
        if fault == "timeout-after":
            assert save(document, version)
        raise TimeoutError()

    monkeypatch.setattr(risk._store, "compare_and_set", fail_release)


@pytest.mark.parametrize("fault", ["conflict", "lost-write", "timeout-before", "timeout-after"])
def test_release_write_failure_after_crash_retries_without_double_counting(tmp_path, monkeypatch, fault):
    config, item, _ = _working(tmp_path)
    # This execution first becomes visible with the cancellation.
    fills = (PilotFill("late", item.order.order_key, D(1), D(49)),)
    risk, facts, proof, journal = _crashed_cancel(tmp_path, config, item, fills)
    held = risk.read_state()
    assert held.provisional_fills == fills and not held.fills
    _fail_release_once(monkeypatch, risk, fault)
    reason = "STATE_CONFLICT" if fault == "conflict" else "PILOT_RESERVATION_UNCERTAIN"
    with pytest.raises(PilotCapRejected, match=reason) as refused:
        risk.observe_pilot_risk(facts=facts, resolution=proof)
    assert REVIEW in refused.value.reasons

    restarted = guard(tmp_path, intent="e", config=config)
    state = restarted.read_state()
    assert state.review_required and state.filled_turnover_usd == 49
    assert state.pending == (() if fault == "timeout-after" else held.pending)
    assert state.fills == (fills if fault == "timeout-after" else ())
    assert state.provisional_fills == (() if fault == "timeout-after" else fills)
    # Reconciliation can finish the release, but cannot clear the storage failure's review.
    result = restarted.observe_pilot_risk(facts=facts, resolution=proof)
    assert REVIEW in result.reasons and result.state.review_required
    assert not result.state.pending and not result.state.provisional_fills
    assert result.state.fills == facts.fills and result.state.filled_turnover_usd == 49
    assert restarted.read_state() == result.state
    with pytest.raises(PilotCapRejected, match=REVIEW):
        restarted.reserve_order(ORDER, facts=facts)
    assert restarted.session.read_state() == journal
