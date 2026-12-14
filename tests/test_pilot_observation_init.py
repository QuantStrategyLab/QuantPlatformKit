"""Initialization protection, continued initialization and journal-read faults for the marker design."""

import json
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from pilot_reservation_support import (
    LATER, NOW, ORDER, guard, marker_write, port, recovery, reviewed, snapshot,
)
from quant_platform_kit.risk.pilot_live_cap import open_document, seal_document
from test_pilot_observation_marker import REVIEW, _day_roll, _lose_results, _ok_delegate, _submit
from test_pilot_turnover_reservations import report


def test_guard_refuses_construction_without_initialization_protection(tmp_path):
    from quant_platform_kit.common.pilot_reservations import PilotReservationGuard

    built = guard(tmp_path)
    args = dict(session=built.session, limits=built._limits, load_record=built._load_record,
                state_store=built._store, max_observation_gap=timedelta(minutes=2))
    with pytest.raises(TypeError):
        PilotReservationGuard(**args)
    with pytest.raises(ValueError):
        PilotReservationGuard(**args, initialized_store=None)


def _anomalous_first_initialization(tmp_path):
    with pytest.raises(PilotCapRejected, match=REVIEW):
        guard(tmp_path).initialize(approval_id="approval-a", facts=snapshot(day_net_flow_usd=None))
    assert guard(tmp_path).read_state().init_incomplete


def _continue_and_check_blocked(tmp_path, check):
    later = NOW + timedelta(seconds=30)
    created = guard(tmp_path, now=later).initialize(approval_id="approval-a", facts=snapshot(later))
    check(created.state)
    other = guard(tmp_path, now=later, intent="c")
    other.observe_pilot_risk(facts=snapshot(later))
    check(other.read_state())
    delegate, reasons = _submit(guard(tmp_path, now=later, intent="d"), snapshot(later))
    assert reasons
    delegate.submit_order.assert_not_called()


def test_continued_initialization_keeps_an_open_marker(tmp_path, monkeypatch):
    _anomalous_first_initialization(tmp_path)
    _lose_results(tmp_path, monkeypatch, nav=940)
    _continue_and_check_blocked(tmp_path, lambda state: _expect(len(state.pending_observations) == 1))


def test_continued_initialization_keeps_persisted_loss_locks(tmp_path):
    _anomalous_first_initialization(tmp_path)
    assert guard(tmp_path).observe_pilot_risk(facts=snapshot(nav=940)).state.max_loss_latched_at
    _continue_and_check_blocked(
        tmp_path, lambda state: _expect(state.max_loss_latched_at and state.daily_latched_at))


def test_continued_initialization_keeps_an_independent_observation_gap(tmp_path):
    _anomalous_first_initialization(tmp_path)
    guard(tmp_path).record_observation_gap()
    _continue_and_check_blocked(tmp_path, lambda state: _expect(state.last_gap_at is not None))


def _expect(condition):
    assert condition


def test_single_journal_read_failure_in_recovery_keeps_the_marker(tmp_path, monkeypatch):
    """Review blocker 4: a one-shot journal read error must not skip the marker."""
    guard(tmp_path, initialize=True)
    session_type = type(guard(tmp_path).session)
    real = session_type.read_state
    at = LATER + timedelta(seconds=1)
    guard(tmp_path, now=LATER).recover(facts=snapshot(LATER, start=1000),
                                       recovery=recovery(previous_close_nav_usd=D(1000)))
    proof = reviewed(guard(tmp_path, now=at), previous_close_nav_usd=D(1000))
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, now=at, store=store)
    save = store.compare_and_set
    calls = []

    def once(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("journal read failed once")
        return real(self, *args, **kwargs)

    def write(document, version):
        if marker_write(document):
            return save(document, version)
        raise SystemExit  # the process dies before the result is stored

    monkeypatch.setattr(session_type, "read_state", once)
    monkeypatch.setattr(store, "compare_and_set", write)
    with pytest.raises((SystemExit, PilotCapRejected)):
        risk.recover(facts=snapshot(at, nav=940, start=1000), recovery=proof)
    monkeypatch.undo()
    assert len(guard(tmp_path, now=at).read_state().pending_observations) == 1
    retry_at = LATER + timedelta(seconds=2)
    guard(tmp_path, now=retry_at, intent="c").recover(facts=snapshot(retry_at, start=1000), recovery=proof)
    delegate, reasons = _submit(guard(tmp_path, now=retry_at, intent="d"), snapshot(retry_at, start=1000))
    assert reasons
    delegate.submit_order.assert_not_called()


def _read_phases(path):
    """Journal reads made before the reserve step and before the final broker call."""
    risk = guard(path, initialize=True)
    kind, real = type(risk.session), type(risk.session).read_state
    marks, reads = {}, []

    def counting(self, *args, **kwargs):
        reads.append(1)
        return real(self, *args, **kwargs)

    real_reserve, real_final = kind.reserve, type(risk).require_bound
    kind.read_state = counting
    kind.reserve = lambda self, *a, **k: (marks.setdefault("reserve", len(reads)), real_reserve(self, *a, **k))[1]
    type(risk).require_bound = lambda self, **k: (marks.setdefault("final", len(reads)), real_final(self, **k))[1]
    delegate = _ok_delegate()
    delegate.submit_order.side_effect = lambda order: (marks.setdefault("broker", len(reads)), report("rejected"))[1]
    try:
        port(risk, delegate).submit_order(ORDER)
    finally:
        kind.read_state, kind.reserve, type(risk).require_bound = real, real_reserve, real_final
    return marks


@pytest.mark.parametrize("phase", ["reserve", "final"])
def test_single_journal_read_failure_never_submits(tmp_path_factory, monkeypatch, phase):
    marks = _read_phases(tmp_path_factory.mktemp("count"))
    steps = range(1, marks["reserve"] + 1) if phase == "reserve" else range(marks["final"] + 1, marks["broker"] + 1)
    assert len(steps) >= 1
    for step in steps:
        path = tmp_path_factory.mktemp(f"{phase}-{step}")
        risk = guard(path, initialize=True)
        kind = type(risk.session)
        real, calls = kind.read_state, []

        def flaky(self, *args, real=real, calls=calls, step=step, **kwargs):
            calls.append(1)
            if len(calls) == step:
                raise OSError("journal read failed once")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(kind, "read_state", flaky)
        delegate = _ok_delegate()
        try:
            port(risk, delegate).submit_order(ORDER)
        except Exception:  # noqa: S110 - rejection is what is being proved
            pass
        monkeypatch.undo()
        delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("lost_marker", [False, True])
def test_continuing_initialization_next_day_does_not_block_the_verified_recovery(tmp_path, monkeypatch, lost_marker):
    """Review round 2, finding 1: the watermark must not run past the real day open."""
    _anomalous_first_initialization(tmp_path)
    if lost_marker:
        _lose_results(tmp_path, monkeypatch, nav=940)
    after_open = LATER + timedelta(seconds=10)
    kept = guard(tmp_path, now=after_open).initialize(approval_id="approval-a", facts=snapshot(after_open, start=1000))
    assert kept.state.trade_date == NOW.date() and kept.state.watermark == NOW
    at = LATER + timedelta(seconds=20)
    _, result = _day_roll(tmp_path, now=at)
    assert not result.reasons and result.state.trade_date == LATER.date()
    assert not result.state.pending_observations
    later = at + timedelta(seconds=5)
    delegate = _ok_delegate()
    port(guard(tmp_path, now=later, intent="d"), delegate, lambda order: snapshot(later, start=1000)).submit_order(ORDER)
    delegate.submit_order.assert_called_once()


def test_continuing_initialization_refuses_state_of_another_account(tmp_path):
    """Review round 2, finding 2: never write risk state that is bound to a different account."""
    _anomalous_first_initialization(tmp_path)
    store = FilePilotCapStateStore(tmp_path / "cap")
    text, _ = store.load()
    body = open_document(text, set(json.loads(json.loads(text)["body"])))
    body["account_key"] = "opaque-other"
    _, version = store.load()
    assert store.compare_and_set(seal_document(body), version)
    before = store.load()
    delegate, _ = _submit(guard(tmp_path, intent="c"), snapshot(nav=940))
    with pytest.raises(PilotCapRejected, match="ACCOUNT_MISMATCH"):
        guard(tmp_path, intent="c").initialize(approval_id="approval-a", facts=snapshot(nav=940))
    assert store.load() == before
    delegate.submit_order.assert_not_called()


def test_failed_initial_loss_write_blocks_clean_reinitialization(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store)
    monkeypatch.setattr(store, "compare_and_set", lambda *args: False)
    with pytest.raises(PilotCapRejected, match=REVIEW):
        risk.initialize(approval_id="approval-a", facts=snapshot(nav=950))
    # The create-only "initialized" object now outlives the lost state write, so
    # reinitialization needs review instead of re-importing the journal stop.
    with pytest.raises(PilotCapRejected, match="PILOT_INITIALIZATION_REVIEW_REQUIRED"):
        guard(tmp_path).initialize(approval_id="approval-a", facts=snapshot())
    stop, = [item for item in guard(tmp_path).session.read_state()["pilot_stops"] if item[3] or item[4]]
    assert stop[3:] == (True, True, (D(50), D(50)))
