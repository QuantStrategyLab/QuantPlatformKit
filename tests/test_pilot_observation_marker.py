"""Single-document observation markers: every rejection case submits nothing."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import json
from unittest.mock import Mock

import pytest

from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from test_pilot_turnover_reservations import report
from pilot_reservation_support import (
    LATER, NOW, ORDER, SELL, guard, marker_write, port, prepare, recovery, reviewed, snapshot,
)

BLOCKED = "PILOT_OBSERVATION_UNRECORDED"
REVIEW = "PILOT_RECONCILIATION_REQUIRED"


def _submit(risk, facts=None):
    """Run one order through the strict port; return (delegate, raised reasons)."""
    delegate = _ok_delegate()
    read = (lambda order: facts) if facts is not None else (lambda order: snapshot())
    try:
        port(risk, delegate, read).submit_order(ORDER)
    except Exception as exc:  # the port raises PilotCapRejected or SessionGuardRejected
        return delegate, getattr(exc, "reasons", None) or (str(exc),)
    return delegate, ()


def _lose_results(tmp_path, monkeypatch, *, now=NOW, nav=940, facts=None, call="observe", proof=None):
    """Store the marker, then fail the result CAS and the backup journal."""
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, now=now, store=store)
    save = store.compare_and_set

    def write(document, version):
        if marker_write(document):
            return save(document, version)
        raise OSError("result write unavailable")

    monkeypatch.setattr(store, "compare_and_set", write)
    monkeypatch.setattr(type(risk.session), "_append", Mock(side_effect=OSError()))
    facts = facts or snapshot(now, nav=nav)
    with pytest.raises(PilotCapRejected):
        if call == "observe":
            risk.observe_pilot_risk(facts=facts)
        else:
            risk.recover(facts=facts, recovery=proof)
    monkeypatch.undo()
    return risk


def _day_roll(tmp_path, *, now=LATER, nav=1000, start=1000, **changes):
    """Verified next-day recovery as the existing evidence rules require it."""
    facts = snapshot(now, nav=nav, start=start)
    guard(tmp_path, now=now).recover(facts=facts, recovery=recovery(previous_close_nav_usd=D(start)))
    other = guard(tmp_path, now=now + timedelta(seconds=1))
    proof = reviewed(other, previous_close_nav_usd=D(start), **changes)
    return other, other.recover(facts=facts, recovery=proof)


@pytest.mark.parametrize("nav,cumulative", [(976, False), (940, True)])
@pytest.mark.parametrize("who", ["same_guard", "new_process"])
def test_original_b1_failed_result_cas_then_nav_recovery_same_day(tmp_path, monkeypatch, nav, cumulative, who):
    guard(tmp_path, initialize=True)
    risk = _lose_results(tmp_path, monkeypatch, nav=nav)
    later = NOW + timedelta(seconds=10)
    other = risk if who == "same_guard" else guard(tmp_path, now=later, intent="c")
    state = other.read_state()
    assert len(state.pending_observations) == 1 and not state.daily_latched_at
    # NAV recovers the same day; neither the clean observation nor the order may pass.
    clean = snapshot(NOW if who == "same_guard" else later)
    assert BLOCKED in guard(tmp_path, now=later, intent="d").observe_pilot_risk(facts=snapshot(later)).reasons
    delegate, reasons = _submit(other, clean)
    assert BLOCKED in reasons or REVIEW in reasons
    delegate.submit_order.assert_not_called()
    assert not other.session.read_state()["attempts"]


def test_nested_same_thread_bind_cannot_clear_outer_marker(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    item, grant = (risk.reserve_order(ORDER, facts=snapshot()), None)
    grant = risk.session.reserve(ORDER, new_risk=True)
    save = store.compare_and_set
    nested = []

    def write(document, version):
        if marker_write(document):
            return save(document, version)
        try:
            risk.bind_submission(reservation_id=item.reservation_id, grant=grant)
        except PilotCapRejected as exc:
            nested.append(exc.reasons)
        raise SystemExit

    monkeypatch.setattr(store, "compare_and_set", write)
    with pytest.raises(SystemExit):
        risk.observe_pilot_risk(facts=snapshot(nav=940))
    monkeypatch.undo()
    assert nested and len(risk.read_state().pending_observations) == 1
    delegate = _ok_delegate()

    def submit():
        risk.require_bound(reservation_id=item.reservation_id, grant=grant, facts=snapshot())
        return delegate.submit_order(ORDER)

    with pytest.raises(PilotCapRejected):
        risk.session.dispatch(grant, ORDER, submit)
    delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("nav", [976, 940])
def test_plain_next_day_observation_has_no_verified_day_and_only_records_a_stop(tmp_path, nav):
    guard(tmp_path, initialize=True)
    risk = guard(tmp_path, now=LATER)
    assert risk.observe_pilot_risk(facts=snapshot(LATER, nav=nav, start=1000)).reasons
    state = guard(tmp_path, now=LATER).read_state()
    assert not state.pending_observations and state.review_required and state.trade_date == NOW.date()
    delegate, reasons = _submit(guard(tmp_path, now=LATER, intent="e"), snapshot(LATER, start=1000))
    assert reasons
    delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("nav", [976, 940])
@pytest.mark.parametrize("evidence", ["none", "later_opening"])
def test_next_day_date_without_day_open_evidence_neither_advances_nor_clears(tmp_path, monkeypatch, nav, evidence):
    """Review blocker 1: same observation time, only trade_date moved one day ahead."""
    guard(tmp_path, initialize=True)
    _lose_results(tmp_path, monkeypatch, nav=nav)
    now = NOW + timedelta(seconds=10)
    facts = snapshot(now, start=1000)
    facts = replace(facts, exposure=replace(facts.exposure, trade_date=LATER.date()),
                    loss=replace(facts.loss, first_day=False))
    risk = guard(tmp_path, now=now, intent="c")
    risk.record_observation_gap()
    changes = dict(day_opened_on=None, day_opened_at=None) if evidence == "none" else {}
    other = guard(tmp_path, now=now + timedelta(seconds=1), intent="c")
    proof = reviewed(other, previous_close_nav_usd=D(1000), **changes)
    result = other.recover(facts=facts, recovery=proof)
    assert result.reasons
    state = guard(tmp_path, now=now).read_state()
    assert state.trade_date == NOW.date() and len(state.pending_observations) == 1
    for read in (facts, snapshot(now, start=1000)):
        delegate, reasons = _submit(guard(tmp_path, now=now, intent="d"), read)
        assert reasons
        delegate.submit_order.assert_not_called()


def test_failed_recovery_leaves_marker_dated_to_target_day(tmp_path, monkeypatch):
    """z28 round 1/2: the recovery itself fails; a retry the same day must stay blocked."""
    guard(tmp_path, initialize=True)
    first = guard(tmp_path, now=LATER)
    first.recover(facts=snapshot(LATER), recovery=recovery(previous_close_nav_usd=D(1000)))
    other = guard(tmp_path, now=LATER + timedelta(seconds=1))
    proof = reviewed(other, previous_close_nav_usd=D(1000))
    risk = _lose_results(tmp_path, monkeypatch, now=LATER + timedelta(seconds=1),
                         facts=snapshot(LATER + timedelta(seconds=1), nav=940, start=1000),
                         call="recover", proof=proof)
    state = risk.read_state()
    assert state.trade_date == NOW.date()
    assert [m.trade_date for m in state.pending_observations] == [LATER.date()]
    retry = guard(tmp_path, now=LATER + timedelta(seconds=2))
    again = retry.recover(facts=snapshot(LATER + timedelta(seconds=2), start=1000), recovery=proof)
    assert BLOCKED in again.reasons
    delegate, reasons = _submit(retry, snapshot(LATER + timedelta(seconds=2), start=1000))
    assert reasons
    delegate.submit_order.assert_not_called()


def test_verified_next_day_recovery_clears_stale_marker_and_trading_resumes(tmp_path, monkeypatch):
    guard(tmp_path, initialize=True)
    _lose_results(tmp_path, monkeypatch, nav=940)
    assert guard(tmp_path).read_state().pending_observations
    other, result = _day_roll(tmp_path)
    assert not result.reasons and not result.state.pending_observations
    now = LATER + timedelta(seconds=2)
    risk = guard(tmp_path, now=now, intent="f")
    facts = snapshot(now, start=1000)
    delegate = _ok_delegate()
    port(risk, delegate, lambda order: facts).submit_order(ORDER)
    delegate.submit_order.assert_called_once()


def test_next_day_without_verified_evidence_keeps_stale_marker(tmp_path, monkeypatch):
    guard(tmp_path, initialize=True)
    _lose_results(tmp_path, monkeypatch, nav=940)
    facts = snapshot(LATER, start=1000)
    wrong = guard(tmp_path, now=LATER)
    for proof in (recovery(), recovery(previous_close_nav_usd=D(999), gap_reconciled=True)):
        assert BLOCKED in wrong.recover(facts=facts, recovery=proof).reasons or REVIEW in wrong.recover(
            facts=facts, recovery=proof).reasons
    state = guard(tmp_path, now=LATER).read_state()
    assert state.trade_date == NOW.date() and state.pending_observations
    delegate, reasons = _submit(guard(tmp_path, now=LATER, intent="1"), facts)
    assert reasons
    delegate.submit_order.assert_not_called()


def test_unverified_future_date_is_rejected_and_never_advances_state(tmp_path):
    guard(tmp_path, initialize=True)
    far = (NOW + timedelta(days=5)).date()
    facts = snapshot(LATER, start=1000)
    facts = replace(facts, exposure=replace(facts.exposure, trade_date=far))
    risk = guard(tmp_path, now=LATER)
    risk.recover(facts=facts, recovery=recovery(previous_close_nav_usd=D(1000)))
    other = guard(tmp_path, now=LATER + timedelta(seconds=1))
    result = other.recover(facts=facts, recovery=reviewed(other, previous_close_nav_usd=D(1000)))
    assert result.reasons
    state = guard(tmp_path, now=LATER).read_state()
    assert state.trade_date == NOW.date() and not state.pending_observations and not state.blocked_days


def test_operation_that_cannot_verify_its_day_creates_no_marker(tmp_path):
    guard(tmp_path, initialize=True)
    past = snapshot(NOW - timedelta(days=1), nav=1000)
    risk = guard(tmp_path, now=NOW - timedelta(days=1))
    assert risk.observe_pilot_risk(facts=past).reasons
    assert not guard(tmp_path).read_state().pending_observations


def test_cap_folds_old_markers_into_a_whole_day_block(tmp_path, monkeypatch):
    guard(tmp_path, initialize=True)
    for _ in range(9):
        _lose_results(tmp_path, monkeypatch, nav=940)
    state = guard(tmp_path).read_state()
    assert len(state.pending_observations) == 1 and state.blocked_days == (NOW.date(),)
    # Observations still work and report the block; nothing is admitted.
    assert BLOCKED in guard(tmp_path, intent="2").observe_pilot_risk(facts=snapshot()).reasons
    delegate, reasons = _submit(guard(tmp_path, intent="3"))
    assert reasons
    delegate.submit_order.assert_not_called()
    other, result = _day_roll(tmp_path)
    assert not result.reasons and not result.state.blocked_days and not result.state.pending_observations


def test_concurrent_lock_between_final_read_and_cas_fails_the_final_check(tmp_path, monkeypatch):
    """z28 round 2, finding 1: a lock persisted after the final read must stop the broker call."""
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    item, grant = prepare(risk)
    save = store.compare_and_set
    raced = []

    def write(document, version):
        if marker_write(document) or raced:
            return save(document, version)
        raced.append(True)
        observer = guard(tmp_path, intent="c")
        assert observer.observe_pilot_risk(facts=snapshot(nav=940)).state.max_loss_latched_at
        return save(document, version)

    monkeypatch.setattr(store, "compare_and_set", write)
    delegate = Mock()

    def submit():
        risk.require_bound(reservation_id=item.reservation_id, grant=grant, facts=snapshot())
        return delegate.submit_order(ORDER)

    with pytest.raises(PilotCapRejected):
        risk.session.dispatch(grant, ORDER, submit)
    assert raced
    delegate.submit_order.assert_not_called()


def test_other_observation_in_flight_blocks_admission_until_it_finishes(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    observer = guard(tmp_path, store=store, initialize=True)
    save = store.compare_and_set
    seen = []

    def write(document, version):
        if not marker_write(document) and not seen:
            delegate, reasons = _submit(guard(tmp_path, intent="c"))
            seen.append((reasons, delegate))
        return save(document, version)

    monkeypatch.setattr(store, "compare_and_set", write)
    assert not observer.observe_pilot_risk(facts=snapshot()).reasons
    monkeypatch.undo()
    (reasons, delegate), = seen
    assert BLOCKED in reasons
    delegate.submit_order.assert_not_called()
    _, reasons = _submit(guard(tmp_path, intent="d"))
    assert not reasons


def _ok_delegate():
    delegate = Mock()
    delegate.submit_order.return_value = report("rejected")
    return delegate


def _before_broker_call(tmp_path, call):
    """Store calls one full successful submission makes before it reaches the delegate."""
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    store.compare_and_set, store.load = Mock(wraps=store.compare_and_set), Mock(wraps=store.load)
    delegate = _ok_delegate()
    seen = []
    delegate.submit_order.side_effect = lambda order: (seen.append(getattr(store, call).call_count),
                                                       report("rejected"))[1]
    port(risk, delegate).submit_order(ORDER)
    return seen[0]


@pytest.mark.parametrize("call", ["compare_and_set", "load"])
@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("failure", ["raise", "conflict"])
def test_storage_failure_at_every_admission_step_never_submits(tmp_path_factory, call, persistent, failure):
    steps = _before_broker_call(tmp_path_factory.mktemp("count"), call)
    assert steps >= 5
    recovered = 0
    for step in range(1, steps + 1):
        path = tmp_path_factory.mktemp(f"{call}-{step}")
        store = FilePilotCapStateStore(path / "cap")
        risk = guard(path, store=store, initialize=True)
        real = getattr(store, call)
        calls = []

        def broken(*args, real=real, calls=calls, step=step):
            calls.append(1)
            if len(calls) == step or (persistent and len(calls) > step):
                if failure == "conflict" and call == "compare_and_set":
                    return False
                raise OSError("unavailable")
            return real(*args)

        setattr(store, call, broken)
        delegate = _ok_delegate()
        try:
            port(risk, delegate).submit_order(ORDER)
        except Exception:  # noqa: S110 - rejection is what is being proved
            pass
        setattr(store, call, real)
        # Any storage fault or CAS conflict during an admission request denies it.
        delegate.submit_order.assert_not_called()
        state = guard(path, intent="c").read_state()
        if not persistent and not state.pending and not state.review_required:
            # Nothing was left behind: a later independent request goes through.
            later = _ok_delegate()
            port(guard(path, intent="c"), later).submit_order(ORDER)
            later.submit_order.assert_called_once()
            recovered += 1
    assert recovered >= 1 or persistent or failure == "raise" or call == "load"


def test_state_lost_with_initialized_object_rejects_initialize(tmp_path):
    """z28 round 1, finding 1: a missing state is never read as a never-initialized account."""
    guard(tmp_path, initialize=True).reserve_order(ORDER, facts=snapshot())
    (tmp_path / "cap").unlink()
    with pytest.raises(PilotCapRejected, match="PILOT_INITIALIZATION_REVIEW_REQUIRED"):
        guard(tmp_path).initialize(approval_id="approval-a", facts=snapshot())
    assert not (tmp_path / "cap").exists()


def test_first_initialization_with_failed_state_write_cannot_be_repeated(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store)
    monkeypatch.setattr(store, "compare_and_set", Mock(side_effect=OSError()))
    monkeypatch.setattr(type(risk.session), "_append", Mock(side_effect=OSError()))
    with pytest.raises(PilotCapRejected):
        risk.initialize(approval_id="approval-a", facts=snapshot(nav=940))
    monkeypatch.undo()
    with pytest.raises(PilotCapRejected, match="PILOT_INITIALIZATION_REVIEW_REQUIRED"):
        guard(tmp_path).initialize(approval_id="approval-a", facts=snapshot())


def test_fresh_namespace_initializes_and_a_second_namespace_is_independent(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir(), second.mkdir()
    assert not guard(first).initialize(approval_id="approval-a", facts=snapshot()).reasons
    assert not guard(second).initialize(approval_id="approval-a", facts=snapshot()).reasons


def test_pure_evidence_anomaly_creates_incomplete_state_that_admits_nothing(tmp_path):
    risk = guard(tmp_path)
    with pytest.raises(PilotCapRejected, match=REVIEW):
        risk.initialize(approval_id="approval-a", facts=snapshot(day_net_flow_usd=None))
    state = guard(tmp_path).read_state()
    assert state.init_incomplete and state.loss_evidence_stopped_at == NOW
    delegate, reasons = _submit(guard(tmp_path, intent="c"), snapshot(day_net_flow_usd=None))
    assert reasons
    delegate.submit_order.assert_not_called()
    # A clean observation recomputes the incomplete state without human input.
    other = guard(tmp_path, intent="d")
    assert not other.observe_pilot_risk(facts=snapshot()).reasons
    assert not other.read_state().init_incomplete
    # Re-initialization of a completed account is refused.
    with pytest.raises(PilotCapRejected):
        guard(tmp_path).initialize(approval_id="approval-a", facts=snapshot())


def test_incomplete_initialization_can_be_continued_by_initialize(tmp_path):
    with pytest.raises(PilotCapRejected, match=REVIEW):
        guard(tmp_path).initialize(approval_id="approval-a", facts=snapshot(day_net_flow_usd=None))
    created = guard(tmp_path, now=NOW + timedelta(seconds=1)).initialize(
        approval_id="approval-a", facts=snapshot(NOW + timedelta(seconds=1)))
    # Continuing keeps the evidence stop; the next clean observation recomputes it.
    assert created.state.loss_evidence_stopped_at == NOW and created.state.init_incomplete
    other = guard(tmp_path, now=NOW + timedelta(seconds=1))
    assert not other.observe_pilot_risk(facts=snapshot(NOW + timedelta(seconds=1))).reasons
    assert not other.read_state().init_incomplete


def test_marker_cas_failure_still_records_provable_loss_in_the_journal(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    monkeypatch.setattr(store, "compare_and_set", Mock(side_effect=OSError()))
    with pytest.raises(PilotCapRejected):
        risk.observe_pilot_risk(facts=snapshot(nav=940))
    monkeypatch.undo()
    state = guard(tmp_path, intent="c").read_state()
    assert state.max_loss_latched_at == NOW and state.daily_latched_at == NOW and state.review_required


def test_marker_cas_with_lost_response_rejects_and_the_next_read_decides(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    save = store.compare_and_set

    def lost(document, version):
        monkeypatch.setattr(store, "compare_and_set", save)
        assert save(document, version)
        raise TimeoutError()

    monkeypatch.setattr(store, "compare_and_set", lost)
    with pytest.raises(PilotCapRejected):
        risk.observe_pilot_risk(facts=snapshot())
    # Whatever the failed attempt left behind, the next process sees it and admits nothing new.
    other = guard(tmp_path, intent="c")
    delegate, reasons = _submit(other)
    assert reasons
    delegate.submit_order.assert_not_called()


def test_backup_journal_stop_never_clears_a_marker(tmp_path, monkeypatch):
    guard(tmp_path, initialize=True)
    _lose_results(tmp_path, monkeypatch, nav=940)
    other = guard(tmp_path, intent="c")
    other.record_observation_gap()
    assert other.read_state().pending_observations


def test_failed_bind_closes_the_grant_and_next_day_recovery_releases_the_reservation(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    save = store.compare_and_set
    writes = []

    def write(document, version):
        body = json.loads(json.loads(document)["body"])
        if body["pending"] and body["pending"][0]["attempt_id"] and not writes:
            writes.append(1)
            raise OSError("bind unavailable")
        return save(document, version)

    monkeypatch.setattr(store, "compare_and_set", write)
    delegate = _ok_delegate()
    with pytest.raises(PilotCapRejected):
        port(risk, delegate).submit_order(ORDER)
    monkeypatch.undo()
    delegate.submit_order.assert_not_called()
    attempt, = risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL" and attempt["observation"]["status"] == "Rejected"
    item, = guard(tmp_path, intent="c").read_state().pending
    assert item.attempt_id is None
    # The unbound reservation is settled by the existing abandoned-reservation evidence.
    facts = snapshot(LATER, start=1000)
    guard(tmp_path, now=LATER).recover(facts=facts, recovery=recovery(previous_close_nav_usd=D(1000)))
    other = guard(tmp_path, now=LATER + timedelta(seconds=1))
    proof = reviewed(other, previous_close_nav_usd=D(1000), unsubmitted_reservation_ids=(item.reservation_id,))
    result = other.recover(facts=facts, recovery=proof)
    assert not result.reasons and not result.state.pending


def test_uncertain_prepared_after_failed_bind_stays_protected(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    save = store.compare_and_set

    def write(document, version):
        body = json.loads(json.loads(document)["body"])
        if body["pending"] and body["pending"][0]["attempt_id"]:
            monkeypatch.setattr(type(risk.session), "_append", Mock(side_effect=OSError()))
            raise OSError("bind unavailable")
        return save(document, version)

    monkeypatch.setattr(store, "compare_and_set", write)
    with pytest.raises(PilotCapRejected):
        port(risk, _ok_delegate()).submit_order(ORDER)
    monkeypatch.undo()
    attempt, = guard(tmp_path, intent="c").session.read_state()["attempts"].values()
    assert attempt["certainty"] == "PREPARED"
    item, = guard(tmp_path, intent="c").read_state().pending
    facts = snapshot(LATER, start=1000)
    guard(tmp_path, now=LATER).recover(facts=facts, recovery=recovery(previous_close_nav_usd=D(1000)))
    other = guard(tmp_path, now=LATER + timedelta(seconds=1))
    proof = reviewed(other, previous_close_nav_usd=D(1000), unsubmitted_reservation_ids=(item.reservation_id,))
    assert other.recover(facts=facts, recovery=proof).reasons
    assert other.read_state().pending
