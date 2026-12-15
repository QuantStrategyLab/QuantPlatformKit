"""A restarted process settles an existing working attempt without its original grant."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from quant_platform_kit.common.pilot_reservations import PilotCapRejected, PilotFill, PilotUnknownResolution
from pilot_reservation_support import ORDER, SELL, approval, guard, prepare, reconcile, snapshot
from test_pilot_turnover_reservations import report


def _working(tmp_path, filled=0):
    """Return a persisted working attempt, the facts it was last reconciled with, and its fills."""
    config = approval(max_daily_turnover_usd="150")
    risk = guard(tmp_path, config=config, initialize=True)
    _, grant = prepare(risk)
    item, = risk.read_state().pending
    if not filled:
        risk.session.dispatch(grant, ORDER, lambda: report("Submitted"))
        reconcile(risk, snapshot(working=(item.order,)))
        return config, item, ()
    risk.session.dispatch(grant, ORDER, lambda: report("PartiallyFilled", filled, price=49))
    fills = (PilotFill("first", item.order.order_key, D(1), D(49)),)
    remaining = replace(item.order, quantity=D(2 - filled), notional_bound=D(50))
    reconcile(risk, snapshot(fills=fills, working=(remaining,)))
    return config, item, fills


def _proof(restarted, item, status, quantity, gross):
    attempt_id = item.attempt_id
    return PilotUnknownResolution(
        restarted.session.account_id, attempt_id, "order-a", status, D(quantity), D(gross), attempt_id,
    )


def _restart(tmp_path, config):
    restarted = guard(tmp_path, intent="c", config=config)
    assert not restarted.session._issued
    return restarted


def _journal(restarted, item):
    return restarted.session.read_state()["attempts"][item.attempt_id]


@pytest.mark.parametrize("status,quantity,gross", [("Cancelled", 0, 0), ("Rejected", 0, 0)])
def test_restart_settles_unfilled_cancel_and_releases_reservation(tmp_path, status, quantity, gross):
    config, item, _ = _working(tmp_path)
    restarted = _restart(tmp_path, config)
    result = restarted.observe_pilot_risk(
        facts=snapshot(), resolution=_proof(restarted, item, status, quantity, gross))
    assert not result.reasons and not result.state.pending and not result.state.review_required
    assert _journal(restarted, item)["certainty"] == "TERMINAL"
    assert len(restarted.session.read_state()["attempts"]) == 1 and not restarted.session._issued
    assert restarted.reserve_order(SELL, facts=snapshot())


def test_restart_settles_partial_fill_then_cancel_and_releases_only_remainder(tmp_path):
    config, item, fills = _working(tmp_path, filled=1)
    restarted = _restart(tmp_path, config)
    result = restarted.observe_pilot_risk(
        facts=snapshot(fills=fills), resolution=_proof(restarted, item, "Cancelled", 1, 49))
    assert not result.reasons and not result.state.pending
    assert result.state.fills == fills and result.state.filled_turnover_usd == 49
    attempt = _journal(restarted, item)
    assert attempt["certainty"] == "TERMINAL" and attempt["filled_quantity"] == 1
    assert restarted.observe_pilot_risk(
        facts=snapshot(fills=fills), resolution=_proof(restarted, item, "Cancelled", 1, 49)) == result


def test_restart_settles_complete_fill_after_unobserved_progress(tmp_path):
    config, item, _ = _working(tmp_path)
    fills = tuple(PilotFill(f"exec-{i}", item.order.order_key, D(1), D(49)) for i in range(2))
    restarted = _restart(tmp_path, config)
    result = restarted.observe_pilot_risk(
        facts=snapshot(fills=fills), resolution=_proof(restarted, item, "Filled", 2, 98))
    assert not result.reasons and not result.state.pending
    assert result.state.fills == fills and result.state.filled_turnover_usd == 98
    assert _journal(restarted, item)["certainty"] == "TERMINAL"


def test_restart_without_proof_keeps_full_reservation_and_grants_nothing(tmp_path):
    config, item, _ = _working(tmp_path)
    restarted = _restart(tmp_path, config)
    pending = restarted.read_state().pending
    # Facts that outrun the journal fail closed: no release, no grant.
    assert restarted.observe_pilot_risk(facts=snapshot()).reasons
    assert restarted.read_state().pending == pending
    assert _journal(restarted, item)["certainty"] == "KNOWN_PENDING"
    assert len(restarted.session.read_state()["attempts"]) == 1 and not restarted.session._issued


@pytest.mark.parametrize("change", [
    {"account_id": "other"}, {"attempt_id": "other"}, {"broker_order_id": "other"}, {"order_ref": "other"},
    {"order_ref": None}, {"order_ref": None, "broker_order_id": ""}, {"status": "Filled"}, {"status": "Submitted"},
    {"filled_quantity": D(0), "filled_notional_usd": D(0)},
    {"filled_quantity": D(2), "filled_notional_usd": D(98)}, {"filled_notional_usd": D(48)},
])
def test_restart_conflicting_proof_keeps_reservation_and_a_later_valid_proof_settles(tmp_path, change):
    config, item, fills = _working(tmp_path, filled=1)
    restarted = _restart(tmp_path, config)
    pending = restarted.read_state().pending
    facts = snapshot(fills=fills)
    result = restarted.observe_pilot_risk(
        facts=facts, resolution=replace(_proof(restarted, item, "Cancelled", 1, 49), **change))
    assert result.reasons and result.state.pending == pending
    assert _journal(restarted, item)["certainty"] == "KNOWN_PENDING"
    assert _journal(restarted, item)["filled_quantity"] == 1
    if change.get("attempt_id"):
        # A proof for an unknown attempt is an observation gap that needs a normal review.
        assert result.state.review_required
        return
    # A rejected proof must not wedge the attempt: the same attempt still settles on valid proof.
    final = guard(tmp_path, intent="d", config=config).observe_pilot_risk(
        facts=facts, resolution=_proof(restarted, item, "Cancelled", 1, 49))
    assert not final.reasons and not final.state.pending
    assert final.state.fills == fills


def test_restart_terminal_proof_needs_the_complete_execution_set(tmp_path):
    config, item, fills = _working(tmp_path, filled=1)
    restarted = _restart(tmp_path, config)
    # The proof claims two shares, but only the first fill is visible.
    result = restarted.observe_pilot_risk(
        facts=snapshot(fills=fills), resolution=_proof(restarted, item, "Cancelled", 2, 98))
    assert result.reasons and result.state.pending
    assert _journal(restarted, item)["certainty"] == "KNOWN_PENDING"


def test_observation_only_latches_losses_and_never_settles_or_releases(tmp_path):
    config, item, fills = _working(tmp_path, filled=1)
    restarted = _restart(tmp_path, config)
    pending = restarted.read_state().pending
    # Fills the journal has not seen and a 60 loss: the observation records the loss locks only.
    ahead = fills + (PilotFill("second", item.order.order_key, D(1), D(49)),)
    result = restarted.hold_pilot_observation(facts=snapshot(fills=ahead, nav=940, pnl=-60))
    assert "PILOT_OBSERVATION_ONLY" in result.reasons and not result.state.review_required
    assert result.state.daily_latched_at and result.state.max_loss_latched_at
    assert result.state.pending == pending and result.state.fills == fills
    attempt = _journal(restarted, item)
    assert attempt["certainty"] == "KNOWN_PENDING" and attempt["filled_quantity"] == 1
    # The locks survive a recovered NAV and a later valid terminal proof.
    final = guard(tmp_path, intent="d", config=config).observe_pilot_risk(
        facts=snapshot(fills=ahead), resolution=_proof(restarted, item, "Filled", 2, 98))
    assert final.state.daily_latched_at and final.state.max_loss_latched_at


def test_repeated_observation_only_cycles_past_the_gap_trigger_no_review(tmp_path):
    config, item, fills = _working(tmp_path, filled=1)
    start = snapshot().account.observed_at
    clock = [start]
    restarted = guard(tmp_path, intent="c", config=config, now=lambda: clock[0])
    for step in range(1, 6):
        clock[0] = start + timedelta(seconds=45 * step)
        result = restarted.hold_pilot_observation(facts=snapshot(clock[0], fills=fills, since=start))
        assert not result.state.review_required and result.state.watermark == clock[0]
    assert restarted.read_state().pending and _journal(restarted, item)["certainty"] == "KNOWN_PENDING"
    # Without any observation the same span is a real gap and still stops (existing protection).
    clock[0] += timedelta(minutes=10)
    gap = restarted.hold_pilot_observation(facts=snapshot(clock[0], fills=fills, since=start))
    assert gap.state.review_required


def test_hold_observation_has_no_way_to_carry_a_proof_and_never_settles(tmp_path):
    import inspect

    from quant_platform_kit.common.pilot_reservations import PilotReservationGuard

    assert list(inspect.signature(PilotReservationGuard.hold_pilot_observation).parameters) == ["self", "facts"]
    config, item, _ = _working(tmp_path)
    restarted = _restart(tmp_path, config)
    with pytest.raises(TypeError):
        restarted.hold_pilot_observation(facts=snapshot(), resolution=_proof(restarted, item, "Cancelled", 0, 0))
    restarted.hold_pilot_observation(facts=snapshot())
    assert restarted.read_state().pending and _journal(restarted, item)["certainty"] == "KNOWN_PENDING"


def test_strict_settlement_of_an_existing_attempt_proceeds_under_a_loss_lock_but_stays_locked(tmp_path):
    # A loss lock stops new risk only; settling an already submitted order adds none.
    config, item, _ = _working(tmp_path)
    restarted = _restart(tmp_path, config)
    other = guard(tmp_path, intent="d", config=config)
    other.hold_pilot_observation(facts=snapshot(nav=940, pnl=-60))
    restarted.observe_pilot_risk(
        facts=snapshot(nav=940, pnl=-60), resolution=_proof(restarted, item, "Cancelled", 0, 0), strict=True)
    state = restarted.read_state()
    assert not state.pending and state.daily_latched_at and state.max_loss_latched_at


@pytest.mark.parametrize("lock", ["gap"])
def test_strict_settlement_refuses_a_state_that_gained_a_lock_after_the_caller_checked(tmp_path, lock):
    config, item, _ = _working(tmp_path)
    restarted = _restart(tmp_path, config)
    pending = restarted.read_state().pending
    # Another observer persists a lock after the caller's own check and before its settlement.
    other = guard(tmp_path, intent="d", config=config)
    if lock == "loss":
        other.hold_pilot_observation(facts=snapshot(nav=940, pnl=-60))
    else:
        other.record_observation_gap()
    with pytest.raises(PilotCapRejected, match="PILOT_SETTLEMENT_BLOCKED"):
        restarted.observe_pilot_risk(
            facts=snapshot(), resolution=_proof(restarted, item, "Cancelled", 0, 0), strict=True)
    assert restarted.read_state().pending == pending
    assert _journal(restarted, item)["certainty"] == "KNOWN_PENDING"


def _fallback_stop(tmp_path, config):
    """A concurrent Guard whose cap-store write fails: its stop reaches only the execution journal."""
    from unittest.mock import Mock

    from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore

    store = FilePilotCapStateStore(tmp_path / "cap")
    store.compare_and_set = Mock(return_value=False)
    return guard(tmp_path, intent="e", config=config, store=store)


@pytest.mark.parametrize("stop", ["gap", "loss"])
def test_a_journal_only_stop_blocks_a_strict_settlement(tmp_path, stop):
    config, item, _ = _working(tmp_path)
    restarted = _restart(tmp_path, config)
    pending = restarted.read_state().pending
    other = _fallback_stop(tmp_path, config)
    if stop == "gap":
        other.record_observation_gap()
    else:
        with pytest.raises(PilotCapRejected):
            other.hold_pilot_observation(facts=snapshot(nav=940, pnl=-60))
    with pytest.raises(PilotCapRejected, match="PILOT_SETTLEMENT_BLOCKED"):
        restarted.observe_pilot_risk(
            facts=snapshot(), resolution=_proof(restarted, item, "Cancelled", 0, 0), strict=True)
    assert restarted.read_state().pending == pending
    assert _journal(restarted, item)["certainty"] == "KNOWN_PENDING"


def test_a_journal_only_stop_cannot_land_between_the_strict_check_and_the_release(tmp_path):
    import threading

    config, item, _ = _working(tmp_path)
    restarted = _restart(tmp_path, config)
    other = _fallback_stop(tmp_path, config)
    inside, go, results = threading.Event(), threading.Event(), {}
    cas = restarted._store.compare_and_set

    def paused(document, version):
        inside.set()
        assert go.wait(5)
        return cas(document, version)

    restarted._store.compare_and_set = paused
    settle = threading.Thread(target=lambda: results.update(settle=restarted.observe_pilot_risk(
        facts=snapshot(), resolution=_proof(restarted, item, "Cancelled", 0, 0), strict=True)))
    settle.start()
    assert inside.wait(5)
    stop = threading.Thread(target=other.record_observation_gap)
    stop.start()
    stop.join(0.5)
    # The stop needs the account mutexes the strict settlement holds, so it waits instead of interleaving.
    assert stop.is_alive()
    go.set()
    settle.join(5)
    stop.join(5)
    assert not results["settle"].state.pending and not stop.is_alive()
    assert guard(tmp_path, intent="f", config=config).read_state().review_required
