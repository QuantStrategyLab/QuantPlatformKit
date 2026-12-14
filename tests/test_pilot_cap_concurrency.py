from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from threading import Barrier
from unittest.mock import Mock

import pytest

from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from pilot_reservation_support import (
    NOW, ORDER, SELL, approval, guard, marker_write, port, prepare, reconcile, reviewed, snapshot,
)
from test_pilot_turnover_reservations import report


def test_two_instances_compete_for_one_remaining_order(tmp_path):
    config = approval(max_daily_turnover_usd="100")
    guard(tmp_path, initialize=True, config=config)
    barrier = Barrier(2)

    class Race(FilePilotCapStateStore):
        writes = 0

        def compare_and_set(self, document, version):
            self.writes += 1
            if self.writes == 1:
                barrier.wait(timeout=5)
            return super().compare_and_set(document, version)

    def reserve(intent, order):
        store = Race(tmp_path / "cap")
        risk = guard(tmp_path, intent=intent, config=config, store=store)
        try:
            risk.reserve_order(order, facts=snapshot())
            return ("reserved", store.writes)
        except PilotCapRejected as exc:
            return (exc.reasons[0], store.writes)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, ("a", "c"), (ORDER, SELL)))
    # An observation still in flight now blocks the other caller (fail closed), so
    # the loser may see its turnover limit, the open marker or a CAS conflict.
    won = [name for name, _ in results if name == "reserved"]
    lost = {name for name, _ in results if name != "reserved"}
    assert len(won) <= 1 and lost <= {"PILOT_DAILY_TURNOVER_LIMIT", "PILOT_OBSERVATION_UNRECORDED", "STATE_CONFLICT"}
    state = guard(tmp_path, config=config).read_state()
    assert len(state.pending) == len(won)
    if not won and not state.pending_observations:
        # Both callers were refused transiently; a later independent request succeeds.
        assert guard(tmp_path, intent="e", config=config).reserve_order(ORDER, facts=snapshot())
    assert "STATE_CONFLICT" in lost or not state.pending_observations


@pytest.mark.parametrize("order", [ORDER, SELL])
@pytest.mark.parametrize("failure", ["load", "conflict", "before", "after", "ambiguous"])
def test_storage_failure_never_reaches_grant_or_delegate(tmp_path, order, failure):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    delegate = Mock()
    save = store.compare_and_set

    def write(document, version):
        if marker_write(document):
            return save(document, version)
        if failure == "conflict":
            return False
        if failure == "ambiguous":
            return None
        if failure == "after":
            save(document, version)
        raise OSError("unavailable")

    store.compare_and_set = Mock(side_effect=write)
    if failure == "load":
        store.load = Mock(side_effect=OSError("unavailable"))
    with pytest.raises(PilotCapRejected):
        port(risk, delegate).submit_order(order)
    if failure == "conflict":
        writes = [json.loads(json.loads(call.args[0])["body"]) for call in store.compare_and_set.call_args_list]
        assert len(writes) == 7
        assert writes[0]["pending_observations"] and writes[1]["pending"]
        assert all(not doc["pending"] for doc in writes[2:])
        assert all(not doc["pending"] and doc["review_required"] for doc in writes[4:])
    assert not risk.session.read_state()["attempts"]
    delegate.submit_order.assert_not_called()
    restarted = guard(tmp_path).read_state()
    assert restarted.review_required and len(restarted.pending) == int(failure == "after")


def test_response_lost_after_reservation_retains_occupancy_and_blocks_replay(tmp_path):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    save = store.compare_and_set

    def lost(document, version):
        if marker_write(document):
            return save(document, version)
        store.compare_and_set = save
        assert save(document, version)
        raise TimeoutError()

    store.compare_and_set = lost
    with pytest.raises(PilotCapRejected, match="UNCERTAIN"):
        risk.reserve_order(ORDER, facts=snapshot())
    restarted = guard(tmp_path, intent="d")
    assert len(restarted.read_state().pending) == 1
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        restarted.reserve_order(SELL, facts=snapshot())


def test_stale_after_slow_cas_cannot_issue_grant(tmp_path):
    now = [NOW]
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, now=lambda: now[0], initialize=True)
    save = store.compare_and_set

    def slow(document, version):
        if marker_write(document):
            return save(document, version)
        now[0] += timedelta(seconds=31)
        return save(document, version)

    store.compare_and_set = slow
    with pytest.raises(PilotCapRejected, match="STALE"):
        port(risk, Mock()).submit_order(ORDER)
    assert risk.read_state().pending and not risk.session.read_state()["attempts"]


def test_confirmed_fill_update_failure_keeps_reservation(tmp_path):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    item, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("Filled", 2))
    from quant_platform_kit.common.pilot_reservations import PilotFill
    from decimal import Decimal
    fill = PilotFill("fill", item.order.order_key, Decimal(2), Decimal(100))
    store.compare_and_set = Mock(side_effect=OSError("unavailable"))
    with pytest.raises(PilotCapRejected, match="UNCERTAIN"):
        reconcile(risk, snapshot(fills=(fill,)))
    other = guard(tmp_path, intent="c")
    assert other.read_state().pending
    with pytest.raises(PilotCapRejected):
        other.reserve_order(SELL, facts=snapshot(fills=(fill,)))


def test_cas_conflict_does_not_lose_locks_when_snapshot_expires(tmp_path):
    clock = [NOW]
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, now=lambda: clock[0], initialize=True)
    save = store.compare_and_set

    def conflict(document, version):
        if marker_write(document):
            return save(document, version)
        store.compare_and_set = save
        clock[0] += timedelta(seconds=31)
        return False

    store.compare_and_set = conflict
    with pytest.raises(PilotCapRejected) as exc:
        risk.reserve_order(SELL, facts=snapshot(nav=950))
    assert exc.value.reasons[:2] == ("MAX_LOSS_REACHED", "PILOT_DAILY_LOSS_LATCHED")
    state = risk.read_state()
    assert state.max_loss_latched_at and state.daily_latched_at and not state.pending


@pytest.mark.parametrize("permanent", [False, True])
def test_exhausted_loss_cas_blocks_other_instance_after_rebound(tmp_path, permanent):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    save = store.compare_and_set

    def conflict(document, version):
        if permanent or store.compare_and_set.call_count <= 3:
            current, latest = store.load()
            assert save(current, latest)
        return save(document, version)

    store.compare_and_set = Mock(side_effect=conflict)
    with pytest.raises(PilotCapRejected, match="STATE_CONFLICT"):
        risk.observe_pilot_risk(facts=snapshot(nav=950))
    other = guard(tmp_path, intent="c")
    state = other.read_state()
    assert state.max_loss_latched_at == state.daily_latched_at == NOW
    assert state.review_required and not state.pending
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match="MAX_LOSS_REACHED"):
        port(other, delegate).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


def test_quote_expires_during_reservation_cas(tmp_path):
    clock = [NOW]
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, now=lambda: clock[0], initialize=True)
    save = store.compare_and_set

    def slow(document, version):
        if marker_write(document):
            return save(document, version)
        clock[0] += timedelta(seconds=6)
        return save(document, version)

    store.compare_and_set = slow
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match="QUOTE"):
        port(risk, delegate).submit_order(ORDER)
    assert risk.read_state().pending and not risk.session.read_state()["attempts"]
    delegate.submit_order.assert_not_called()


def test_journal_stop_is_imported_once_and_requires_explicit_recovery(tmp_path):
    from pilot_reservation_support import recovery

    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    store.compare_and_set = Mock(return_value=False)
    risk.record_observation_gap()
    other = guard(tmp_path, intent="c")
    assert other.read_state().review_required
    assert other.recover(facts=snapshot(), recovery=recovery()).state.review_required
    other = guard(tmp_path, now=NOW + timedelta(seconds=1))
    assert not other.recover(facts=snapshot(), recovery=reviewed(other)).reasons
    assert guard(tmp_path).reserve_order(ORDER, facts=snapshot())
    risk.record_observation_gap()
    assert guard(tmp_path).read_state().review_required


def test_unconfirmed_cap_and_journal_writes_refuse_with_review(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    store.compare_and_set = Mock(return_value=False)
    monkeypatch.setattr(type(risk.session), "_append", Mock(side_effect=OSError()))
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match="UNCERTAIN.*RECONCILIATION"):
        port(risk, delegate, lambda order: snapshot(nav=950)).submit_order(ORDER)
    delegate.submit_order.assert_not_called()
    assert not risk.session.read_state()["attempts"]


@pytest.mark.parametrize("change", [
    {"max_daily_turnover_usd": "300"}, {"max_order_notional_usd": "200"},
    {"max_positions": 3}, {"max_position_usd_by_symbol": {"QLD": "400", "QQQ": "300"}},
    {"nominal_caps": {"QLD": 0.4, "QQQ": 0.3}}, {"total_effective_exposure_cap": 2},
])
def test_same_approval_cannot_expand_shared_limits(tmp_path, change):
    base = {"max_daily_turnover_usd": "100"}
    risk = guard(tmp_path, initialize=True, config=approval(**base))
    item = risk.reserve_order(ORDER, facts=snapshot())
    other = guard(tmp_path, intent="c", config=approval(**(base | change)))
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match="APPROVAL_INVALID"):
        port(other, delegate).submit_order(SELL)
    delegate.submit_order.assert_not_called()
    assert risk.read_state().pending == (item,)


@pytest.mark.parametrize("journal", [False, True])
def test_gap_proof_cannot_clear_later_stop(tmp_path, journal):
    store = FilePilotCapStateStore(tmp_path / "cap")
    clock = [NOW]
    risk = guard(tmp_path, now=lambda: clock[0], store=store, initialize=True)
    if journal:
        store.compare_and_set = Mock(return_value=False)
    risk.record_observation_gap()
    clock[0] += timedelta(seconds=1)
    other = guard(tmp_path, now=lambda: clock[0])
    proof = reviewed(other)
    assert not other.recover(facts=snapshot(), recovery=proof).reasons
    clock[0] += timedelta(seconds=60)
    risk.record_observation_gap()
    decision = other.recover(facts=snapshot(clock[0]), recovery=proof)
    assert decision.state.review_required


def test_recovery_cas_cannot_clear_concurrent_stop(tmp_path):
    store = FilePilotCapStateStore(tmp_path / "cap")
    guard(tmp_path, initialize=True).record_observation_gap()
    risk = guard(tmp_path, store=store, now=NOW + timedelta(seconds=1))
    save = store.compare_and_set

    def race(document, version):
        if marker_write(document):
            return save(document, version)
        store.compare_and_set = save
        guard(tmp_path).record_observation_gap()
        return save(document, version)

    store.compare_and_set = race
    with pytest.raises(PilotCapRejected, match="STATE_CONFLICT"):
        risk.recover(facts=snapshot(), recovery=reviewed(risk))
    assert guard(tmp_path).read_state().review_required


@pytest.mark.parametrize("stage", ["reservation", "binding"])
def test_single_cas_conflict_refuses_even_with_spare_capacity(tmp_path, stage):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    save = store.compare_and_set

    def race(document, version):
        if marker_write(document):
            return save(document, version)
        if stage == "reservation" or json.loads(json.loads(document)["body"])["pending"][0]["attempt_id"]:
            store.compare_and_set = save
            guard(tmp_path, intent="c").observe_pilot_risk(facts=snapshot())
        return save(document, version)

    store.compare_and_set = race
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match="STATE_CONFLICT"):
        port(risk, delegate).submit_order(ORDER)
    delegate.submit_order.assert_not_called()
    assert bool(risk.read_state().pending) == (stage == "binding")


def test_competing_approvals_cannot_reserve_against_same_day_twice(tmp_path):
    base = approval(max_daily_turnover_usd="100")
    owner = guard(tmp_path, initialize=True, config=base)
    store = FilePilotCapStateStore(tmp_path / "cap")
    other = guard(tmp_path, store=store, intent="c", config=approval(max_daily_turnover_usd="300"))
    save = store.compare_and_set

    def race(document, version):
        if marker_write(document):
            return save(document, version)
        store.compare_and_set = save
        # The in-flight observation of `other` now blocks the owner's reservation.
        with pytest.raises(PilotCapRejected, match="OBSERVATION_UNRECORDED"):
            owner.reserve_order(ORDER, facts=snapshot())
        return save(document, version)

    store.compare_and_set = race
    with pytest.raises(PilotCapRejected, match="STATE_CONFLICT"):
        other.reserve_order(SELL, facts=snapshot())
    assert not owner.read_state().pending
    # Later independent requests: the owner reserves, the larger approval is refused.
    item = owner.reserve_order(ORDER, facts=snapshot())
    with pytest.raises(PilotCapRejected, match="APPROVAL_INVALID"):
        guard(tmp_path, intent="e", config=approval(max_daily_turnover_usd="300")).reserve_order(
            SELL, facts=snapshot())
    assert item.order.side == "buy" and item.order.notional_bound == 100
    assert owner.read_state().pending == (item,)


@pytest.mark.parametrize("change", ["same_time", "future", "version", "sequence"])
def test_gap_proof_requires_review_time_and_both_stop_versions(tmp_path, change):
    from dataclasses import replace

    guard(tmp_path, initialize=True).record_observation_gap()
    later = NOW + timedelta(seconds=1)
    risk = guard(tmp_path, now=later)
    proof = reviewed(risk)
    if change == "same_time":
        proof = replace(proof, reviewed_at=NOW)
    elif change == "future":
        proof = replace(proof, reviewed_at=later + timedelta(seconds=1))
    elif change == "version":
        guard(tmp_path).record_observation_gap()
    else:
        proof = replace(proof, previous_stop_sequence=1)
    assert risk.recover(facts=snapshot(), recovery=proof).state.review_required
    assert guard(tmp_path).read_state().review_required


def test_journal_stop_during_recovery_is_visible_before_return(tmp_path):
    guard(tmp_path, initialize=True).record_observation_gap()
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, now=NOW + timedelta(seconds=1))
    save = store.compare_and_set

    def race(document, version):
        fallback = FilePilotCapStateStore(tmp_path / "cap")
        fallback.compare_and_set = Mock(return_value=False)
        guard(tmp_path, store=fallback).record_observation_gap()
        return save(document, version)

    store.compare_and_set = race
    assert risk.recover(facts=snapshot(), recovery=reviewed(risk)).state.review_required
    assert guard(tmp_path).read_state().review_required
