from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from quant_platform_kit.common import _execution_state_session
from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.common.pilot_reservations import PilotFill, PilotUnknownResolution
from pilot_reservation_support import (
    NOW, ORDER, SELL, approval, guard, marker_write, port, prepare, reconcile, snapshot,
)
from test_execution_state import _account_session, _JournalObjects, _JournalStore
from test_pilot_turnover_reservations import report


def cloud_session(objects):
    assert ORDER.account_id is not None
    return _account_session(_JournalStore(objects), account=ORDER.account_id, broker="broker-x")


def test_preflight_has_no_prepared_side_effect_and_dispatch_rechecks(tmp_path):
    risk = guard(tmp_path, initialize=True)
    risk.session.require_writer_authority()
    assert risk.session.read_state()["generation"] == 0
    risk.session.require_writer_authority()
    assert not risk.session.read_state()["attempts"]


def test_cloud_restart_can_only_read_and_cannot_claim_or_reserve(tmp_path, monkeypatch):
    objects = _JournalObjects()
    original = cloud_session(objects)
    risk = guard(tmp_path, session=original, initialize=True)
    original.require_writer_authority()
    assert len(objects.data) == 1
    before = objects.data.copy()
    monkeypatch.setattr(_execution_state_session, "_ACCOUNT_WRITER_TOKEN", "new-process")
    restarted = guard(tmp_path, session=cloud_session(objects))
    assert restarted.read_state() == risk.read_state()
    delegate = Mock()
    with pytest.raises(PilotCapRejected):
        port(restarted, delegate).submit_order(ORDER)
    with pytest.raises(AccountSubmissionError):
        restarted.session.require_writer_authority()
    assert objects.data == before
    assert not restarted.session.read_state()["attempts"]
    assert not restarted.read_state().pending
    delegate.submit_order.assert_not_called()


def test_ambiguous_writer_creation_never_retries_with_new_grant(monkeypatch):
    objects = _JournalObjects()
    monkeypatch.setattr(objects, "lose_kind", "WRITER_OWNERSHIP")
    session = cloud_session(objects)
    with pytest.raises(AccountSubmissionError):
        session.require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        session.reserve(ORDER)
    assert not session.read_state()["attempts"]


def test_writer_identity_lost_after_preflight_blocks_dispatch():
    objects = _JournalObjects()
    session = cloud_session(objects)
    session.require_writer_authority()
    grant = session.reserve(ORDER, new_risk=True)
    objects.fail_read = True
    with pytest.raises((AccountSubmissionError, OSError)):
        session.dispatch(grant, ORDER, lambda: pytest.fail("unauthorized"))


def timeout_evidence(risk, status="Filled", quantity=2):
    delegate = Mock()
    delegate.submit_order.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        port(risk, delegate).submit_order(ORDER)
    item, = risk.read_state().pending
    assert item.attempt_id and risk.read_state().review_required
    evidence = PilotUnknownResolution(
        risk.session.account_id, item.attempt_id, "order-a", status, D(quantity), D(quantity * 49), item.attempt_id,
    )
    fills = tuple(PilotFill(f"exec-{i}", item.order.order_key, D(1), D(49)) for i in range(quantity))
    return evidence, fills


@pytest.mark.parametrize("status,quantity", [
    ("Filled", 2), ("Cancelled", 0), ("ApiCancelled", 1), ("Rejected", 0),
])
def test_unknown_restarts_waits_for_link_and_settles_once(tmp_path, status, quantity):
    config = approval(max_daily_turnover_usd="150")
    risk = guard(tmp_path, config=config, initialize=True)
    evidence, fills = timeout_evidence(risk, status, quantity)
    assert risk.observe_pilot_risk(facts=snapshot()).reasons
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        risk.reserve_order(SELL, facts=snapshot())
    other = guard(tmp_path, intent="c", config=config)
    facts = snapshot(fills=fills + fills)
    result = other.observe_pilot_risk(facts=facts, resolution=evidence)
    assert not result.reasons and not result.state.pending
    assert result.state.fills == fills and result.state.filled_turnover_usd == quantity * 49
    journal = other.session.read_state()
    attempt = journal["attempts"][evidence.attempt_id]
    assert attempt["certainty"] == "TERMINAL" and attempt["observation"]["status"] == status
    assert attempt["filled_quantity"] == quantity
    restarted = guard(tmp_path, intent="c", config=config)
    assert restarted.observe_pilot_risk(facts=facts, resolution=evidence) == result
    assert restarted.session.read_state() == journal
    with pytest.raises(AccountSubmissionError, match="same intent"):
        risk.session.reserve(ORDER, new_risk=True)
    if quantity == 2:
        with pytest.raises(PilotCapRejected, match="TURNOVER"):
            restarted.reserve_order(SELL, facts=facts)
    else:
        assert restarted.reserve_order(SELL, facts=facts)


@pytest.mark.parametrize("change", [
    {"account_id": "other"}, {"attempt_id": "other"}, {"order_ref": None}, {"order_ref": "other"},
    {"broker_order_id": ""}, {"status": ""}, {"status": "Submitted"}, {"status": "Rejected"},
    {"status": "Cancelled"}, {"filled_quantity": D(1)}, {"filled_notional_usd": D(97)},
])
def test_unknown_needs_unique_link_and_matching_terminal_totals(tmp_path, change):
    risk = guard(tmp_path, initialize=True)
    evidence, fills = timeout_evidence(risk)
    pending = risk.read_state().pending
    result = risk.observe_pilot_risk(facts=snapshot(fills=fills), resolution=replace(evidence, **change))
    assert result.reasons and result.state.pending == pending and result.state.review_required
    assert risk.session.read_state()["attempts"][evidence.attempt_id]["certainty"] == "UNKNOWN"
    assert not guard(tmp_path).observe_pilot_risk(facts=snapshot(fills=fills), resolution=evidence).reasons


@pytest.mark.parametrize("amount", [48, 50])
def test_unknown_corrects_only_disputed_amount_after_restart(tmp_path, amount):
    risk = guard(tmp_path, initialize=True)
    evidence, fills = timeout_evidence(risk)
    disputed = (fills[0], replace(fills[1], notional_usd=D(amount)))
    result = risk.observe_pilot_risk(facts=snapshot(fills=disputed), resolution=evidence)
    assert result.reasons and result.state.pending and not result.state.fills
    assert result.state.provisional_fills == disputed and result.state.filled_turnover_usd >= 49 + amount
    restarted = guard(tmp_path)
    assert restarted.read_state() == result.state
    assert restarted.session.read_state()["attempts"][evidence.attempt_id]["certainty"] == "UNKNOWN"
    result = restarted.observe_pilot_risk(facts=snapshot(fills=fills), resolution=evidence)
    assert not result.reasons and not result.state.pending and not result.state.provisional_fills
    assert result.state.fills == fills and result.state.filled_turnover_usd == 98
    assert restarted.session.read_state()["attempts"][evidence.attempt_id]["certainty"] == "TERMINAL"


def test_unknown_correction_requires_original_executions_and_terminal(tmp_path):
    risk = guard(tmp_path, initialize=True)
    evidence, fills = timeout_evidence(risk)
    first, second = fills
    disputed = (first, replace(second, notional_usd=D(50)))
    risk.observe_pilot_risk(facts=snapshot(fills=disputed))
    restarted = guard(tmp_path)
    for candidate, proof in (
        (fills, None),
        ((first, replace(second, execution_id="other")), evidence),
        ((replace(first, quantity=D(2), notional_usd=D(98)),), evidence),
    ):
        result = restarted.observe_pilot_risk(facts=snapshot(fills=candidate), resolution=proof)
        assert result.reasons and result.state.pending and not result.state.fills
        assert result.state.filled_turnover_usd == 99
    assert not restarted.observe_pilot_risk(facts=snapshot(fills=fills), resolution=evidence).reasons
    assert restarted.observe_pilot_risk(facts=snapshot(fills=disputed)).reasons
    assert guard(tmp_path).read_state().fills == fills


def test_unknown_cannot_reprice_a_previously_confirmed_partial_fill(tmp_path):
    risk = guard(tmp_path, initialize=True)
    item, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("PartiallyFilled", 1, price=49))
    first = PilotFill("first", item.order.order_key, D(1), D(49))
    working = replace(item.order, quantity=D(1), notional_bound=D(50))
    reconcile(risk, snapshot(fills=(first,), working=(working,)))
    risk.session.record_observation(grant, report("Unknown", 1, price=49))
    evidence = PilotUnknownResolution(risk.session.account_id, grant.attempt_id, "order-a", "Filled", D(2), D(98))
    second = replace(first, execution_id="second")
    repriced = (replace(first, notional_usd=D(48)), replace(second, notional_usd=D(50)))
    result = risk.observe_pilot_risk(facts=snapshot(fills=repriced), resolution=evidence)
    assert result.reasons and result.state.pending and result.state.fills == (first,)
    result = guard(tmp_path).observe_pilot_risk(facts=snapshot(fills=(first, second)), resolution=evidence)
    assert not result.reasons and result.state.fills == (first, second)


@pytest.mark.parametrize("failure", ["missing", "conflict", "working", "unmatched", "coverage", "total"])
def test_unknown_incomplete_or_disputed_executions_stay_reserved(tmp_path, failure):
    risk = guard(tmp_path, initialize=True)
    evidence, fills = timeout_evidence(risk)
    item, = risk.read_state().pending
    first, second = fills
    facts = snapshot(fills=fills)
    if failure == "missing":
        facts = snapshot(fills=(first,))
    elif failure == "conflict":
        facts = snapshot(fills=(*fills, replace(first, notional_usd=D(50))))
    elif failure == "working":
        facts = snapshot(fills=fills, working=(item.order,))
    elif failure == "unmatched":
        facts = snapshot(fills=(first, replace(second, order_key="other")))
    elif failure == "coverage":
        facts = replace(facts, exposure=replace(facts.exposure, reconciled=False))
    else:
        facts = replace(facts, exposure=replace(facts.exposure, filled_turnover_usd=D(99)))
    assert risk.observe_pilot_risk(facts=facts, resolution=evidence).reasons
    restarted = guard(tmp_path)
    assert restarted.read_state().pending == (item,)
    with pytest.raises(AccountSubmissionError, match="UNKNOWN"):
        restarted.session.reserve(SELL, new_risk=True)
    assert not restarted.observe_pilot_risk(facts=snapshot(fills=fills), resolution=evidence).reasons


def test_incomplete_receipt_requires_original_id_and_monotonic_fills(tmp_path):
    risk = guard(tmp_path, initialize=True)
    item, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("Unknown", 1))
    evidence = PilotUnknownResolution(risk.session.account_id, grant.attempt_id, "order-a", "Cancelled", D(1), D(50))
    facts = snapshot(fills=(PilotFill("exec-a", item.order.order_key, D(1), D(50)),))
    with pytest.raises(AccountSubmissionError, match="UNKNOWN"):
        risk.session.record_observation(grant, report("Cancelled", 1))
    assert risk.observe_pilot_risk(facts=facts, resolution=replace(evidence, broker_order_id="other")).reasons
    assert risk.observe_pilot_risk(facts=snapshot(), resolution=replace(
        evidence, filled_quantity=D(0), filled_notional_usd=D(0))).reasons
    assert not risk.observe_pilot_risk(facts=facts, resolution=evidence).reasons


def test_additional_fills_cannot_reduce_an_incomplete_receipts_gross(tmp_path):
    risk = guard(tmp_path, initialize=True)
    item, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("Unknown", 1))
    evidence = PilotUnknownResolution(risk.session.account_id, grant.attempt_id, "order-a", "Filled", D(2), D(49))
    facts = snapshot(fills=(PilotFill("exec-a", item.order.order_key, D(2), D(49)),))
    assert risk.observe_pilot_risk(facts=facts, resolution=evidence).state.pending
    assert risk.session.read_state()["attempts"][grant.attempt_id]["certainty"] == "UNKNOWN"


def test_unknown_cannot_reuse_another_attempts_broker_id(tmp_path):
    risk = guard(tmp_path, initialize=True)
    _, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("Cancelled"))
    reconcile(risk, snapshot())
    other = guard(tmp_path, intent="c")
    evidence, _ = timeout_evidence(other, "Cancelled", 0)
    assert other.observe_pilot_risk(facts=snapshot(), resolution=evidence).reasons
    assert other.session.read_state()["attempts"][evidence.attempt_id]["certainty"] == "UNKNOWN"


@pytest.mark.parametrize("filled", [0, 1])
def test_two_working_orders_becoming_unknown_keep_independent_holds(tmp_path, filled):
    first = guard(tmp_path, initialize=True)
    item, grant = prepare(first)
    first.session.dispatch(grant, ORDER, lambda: report("Submitted"))
    working = snapshot(working=(item.order,))
    reconcile(first, working)
    second = guard(tmp_path, intent="c")
    other = second.reserve_order(ORDER, facts=working)
    another = second.session.reserve(ORDER, new_risk=True)
    second.bind_submission(reservation_id=other.reservation_id, grant=another)
    second.session.dispatch(another, ORDER, lambda: report("Unknown", broker="order-b"))
    first.session.record_observation(grant, report("Unknown"))
    proof = PilotUnknownResolution(second.session.account_id, another.attempt_id, "order-b", "Cancelled", D(0), D(0))
    disputed = (PilotFill("first", item.order.order_key, D(1), D(50)),) if filled else ()
    result = second.observe_pilot_risk(facts=snapshot(fills=disputed), resolution=proof)
    assert result.reasons and [p.attempt_id for p in result.state.pending] == [grant.attempt_id]
    assert result.state.provisional_fills == disputed and not result.state.fills
    with pytest.raises(AccountSubmissionError, match="UNKNOWN"):
        second.session.reserve(SELL, new_risk=True)
    corrected = tuple(replace(f, notional_usd=D(49)) for f in disputed)
    result = first.observe_pilot_risk(facts=snapshot(fills=corrected), resolution=replace(
        proof, attempt_id=grant.attempt_id, broker_order_id="order-a",
        filled_quantity=D(filled), filled_notional_usd=D(49 * filled)))
    assert not result.reasons and not result.state.pending
    assert result.state.fills == corrected and not result.state.provisional_fills


@pytest.mark.parametrize("nav", [1000, 980, 950])
def test_unknown_requires_clean_loss_recalculation_and_preserves_locks(tmp_path, nav):
    risk = guard(tmp_path, initialize=True)
    evidence, fills = timeout_evidence(risk)
    bad = risk.observe_pilot_risk(facts=snapshot(fills=fills, pnl=1), resolution=evidence)
    assert bad.state.pending and bad.state.loss_evidence_stopped_at
    assert risk.session.read_state()["attempts"][evidence.attempt_id]["certainty"] == "UNKNOWN"
    result = guard(tmp_path).observe_pilot_risk(facts=snapshot(fills=fills, nav=nav), resolution=evidence)
    assert not result.state.pending and not result.state.loss_evidence_stopped_at
    assert bool(result.state.daily_latched_at) == (nav <= 980)
    assert bool(result.state.max_loss_latched_at) == (nav <= 950)
    assert bool(result.reasons) == (nav <= 980)
    assert bool(risk.observe_pilot_risk(facts=snapshot(fills=fills)).reasons) == (nav <= 980)


def test_unknown_does_not_clear_independent_gap(tmp_path):
    risk = guard(tmp_path, initialize=True)
    evidence, fills = timeout_evidence(risk)
    risk.record_observation_gap()
    result = risk.observe_pilot_risk(facts=snapshot(fills=fills), resolution=evidence)
    assert not result.state.pending and result.reasons and result.state.last_gap_at


@pytest.mark.parametrize("status", [None, "Submitted"])
def test_unknown_unconfirmed_loss_write_while_waiting_survives_restart(tmp_path, monkeypatch, status):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    evidence, fills = timeout_evidence(risk)
    proof = replace(evidence, status=status) if status else None
    save = store.compare_and_set

    def drop_first_write(document, version):
        if marker_write(document):
            return save(document, version)
        monkeypatch.setattr(store, "compare_and_set", save)
        return True

    monkeypatch.setattr(store, "compare_and_set", drop_first_write)
    with pytest.raises(PilotCapRejected, match="UNCERTAIN"):
        risk.observe_pilot_risk(facts=snapshot(nav=950), resolution=proof)
    later = NOW + timedelta(seconds=30)
    restarted = guard(tmp_path, now=later, intent="c")
    state = restarted.read_state()
    assert state.pending and state.daily_latched_at == state.max_loss_latched_at == NOW
    recovered = snapshot(later, fills=fills)
    result = restarted.observe_pilot_risk(facts=recovered, resolution=evidence)
    assert not result.state.pending
    assert {"PILOT_DAILY_LOSS_LATCHED", "MAX_LOSS_REACHED"} <= set(result.reasons)
    with pytest.raises(PilotCapRejected, match="MAX_LOSS_REACHED"):
        restarted.reserve_order(SELL, facts=recovered)


def test_continuous_observation_of_nonterminal_order_is_not_a_gap(tmp_path):
    evidence, fills = timeout_evidence(guard(tmp_path, initialize=True))
    for minute in range(1, 4):
        now = NOW + timedelta(minutes=minute)
        result = guard(tmp_path, now=now).observe_pilot_risk(
            facts=snapshot(now, fills=fills[:1]), resolution=replace(evidence, status="Submitted"))
        assert result.reasons and result.state.pending
    later = NOW + timedelta(minutes=4)
    risk = guard(tmp_path, now=later)
    cancelled = replace(evidence, status="Cancelled", filled_quantity=D(0), filled_notional_usd=D(0))
    assert risk.observe_pilot_risk(facts=snapshot(later), resolution=cancelled).state.pending
    assert not risk.observe_pilot_risk(facts=snapshot(later, fills=fills), resolution=evidence).reasons


def test_cloud_restart_cannot_take_over_unknown_resolution(tmp_path, monkeypatch):
    objects = _JournalObjects()
    original = guard(tmp_path, session=cloud_session(objects), initialize=True)
    evidence, fills = timeout_evidence(original)
    before = objects.data.copy()
    monkeypatch.setattr(_execution_state_session, "_ACCOUNT_WRITER_TOKEN", "new-process")
    restarted = guard(tmp_path, session=cloud_session(objects))
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        restarted.observe_pilot_risk(facts=snapshot(fills=fills), resolution=evidence)
    assert objects.data == before and restarted.read_state().pending


def test_restart_after_terminal_append_finishes_release_without_second_event(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    evidence, fills = timeout_evidence(risk)
    save = store.compare_and_set

    def interrupt(document, version):
        if risk.session.read_state()["attempts"][evidence.attempt_id]["certainty"] == "TERMINAL":
            raise SystemExit()
        return save(document, version)

    monkeypatch.setattr(store, "compare_and_set", interrupt)
    with pytest.raises(SystemExit):
        risk.observe_pilot_risk(facts=snapshot(fills=fills), resolution=evidence)
    other = guard(tmp_path)
    journal = other.session.read_state()
    assert other.read_state().pending and other.read_state().review_required
    assert other.read_state().filled_turnover_usd == 98
    assert other.observe_pilot_risk(facts=snapshot(fills=fills)).reasons
    result = other.observe_pilot_risk(facts=snapshot(fills=fills),
                                     resolution=replace(evidence, filled_notional_usd=D("98.00")))
    assert not result.reasons and not result.state.pending and result.state.filled_turnover_usd == 98
    assert other.session.read_state() == journal


@pytest.mark.parametrize("failure", [
    "conflict", "before", "unconfirmed", "journal", "release", "lost", "unconfirmed_release",
])
def test_unknown_storage_failure_stops_across_restart(tmp_path, monkeypatch, failure):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    evidence, fills = timeout_evidence(risk)
    save = store.compare_and_set
    writes = 0

    def write(document, version):
        nonlocal writes
        if marker_write(document):
            return save(document, version)
        writes += 1
        if writes == 1:
            if failure == "conflict":
                return False
            if failure == "before":
                raise OSError()
            if failure == "unconfirmed":
                return True
        if writes == 2 and failure == "unconfirmed_release":
            return True
        if writes == 2 and failure in ("release", "lost"):
            if failure == "lost":
                assert save(document, version)
            raise TimeoutError()
        return save(document, version)

    monkeypatch.setattr(store, "compare_and_set", write)
    if failure == "journal":
        monkeypatch.setattr(type(risk.session), "_append", Mock(side_effect=OSError()))
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        risk.observe_pilot_risk(facts=snapshot(fills=fills, nav=980), resolution=evidence)
    restarted = guard(tmp_path, intent="c")
    state = restarted.read_state()
    assert state.review_required and state.daily_latched_at
    assert bool(state.pending) == (failure != "lost")
    if failure not in ("release", "lost", "unconfirmed_release"):
        assert restarted.session.read_state()["attempts"][evidence.attempt_id]["certainty"] == "UNKNOWN"
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        restarted.reserve_order(SELL, facts=snapshot(fills=fills))
