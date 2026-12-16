from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import json
from unittest.mock import Mock

import pytest

from quant_platform_kit.common.execution_state import AccountSubmissionError
from quant_platform_kit.common.models import ExecutionReport
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.common.pilot_reservations import PilotFill
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardRejected
from quant_platform_kit.risk.pilot_live_cap import seal_document
from pilot_reservation_support import (
    LATER, NOW, ORDER, SELL, approval, guard, port, prepare, reconcile, recovery, reviewed, snapshot,
)
from test_pilot_execution_limits import CAP_RAW, document, parse, quote


def report(status, filled=0, broker="order-a", price=50):
    return ExecutionReport("QLD", "buy", 2, status, filled, price if filled else None, broker)


def test_create_only_no_migration_or_reset(tmp_path):
    risk = guard(tmp_path)
    with pytest.raises(PilotCapRejected, match="STATE_INVALID"):
        risk.reserve_order(ORDER, facts=snapshot())
    with pytest.raises(PilotCapRejected):
        risk.initialize(approval_id="different", facts=snapshot())
    guard(tmp_path, initialize=True)
    with pytest.raises(PilotCapRejected):
        risk.initialize(approval_id="approval-a", facts=snapshot())
    store = FilePilotCapStateStore(tmp_path / "cap")
    body = json.loads(json.loads(store.load()[0])["body"])
    for bad in ("bad", seal_document(body | {"schema_version": "pilot-live-cap-account.v1"}),
                seal_document(body | {"schema_version": "pilot-live-cap-account.v2"}),
                seal_document(body | {"guard": "bad"}), seal_document(body | {"pending": {}}),
                seal_document({k: v for k, v in body.items() if k != "daily_latched_at"})):
        assert store.compare_and_set(bad, store.load()[1])
        with pytest.raises(PilotCapRejected, match="STATE_INVALID"):
            risk.reserve_order(ORDER, facts=snapshot())
        assert store.load()[0] == bad


def test_v3_round_trip_preserves_substitutions_contracts_and_pending_order(tmp_path):
    data = document(("QLD", "QQQM"), substitutions={"QQQ": "QQQM"})
    data["execution_universe"]["QQQM"]["con_id"] = 9007199254740993
    risk = guard(tmp_path, initialize=True, config=(CAP_RAW, parse(data)))
    facts = snapshot()
    quotes = {"QLD": quote(), "QQQM": quote("QQQM")}
    facts = replace(facts, exposure=replace(facts.exposure, quotes=quotes))
    item = risk.reserve_order(replace(ORDER, symbol="QQQM"), facts=facts)
    saved, _ = FilePilotCapStateStore(tmp_path / "cap").load()
    state = guard(tmp_path, config=(CAP_RAW, parse(data))).read_state()
    assert state.schema_version == "pilot-live-cap-account.v3"
    assert state.pending == (item,)
    for key in ("substitution_table", "substitution_digest", "execution_universe"):
        assert state.execution_limits[key] == data[key]
    assert state._dump() == saved


@pytest.mark.parametrize("change", [{"con_id": 99}, {"primary_exchange": "OTHER"}])
def test_changed_contract_under_same_approval_cannot_reserve(tmp_path, change):
    risk = guard(tmp_path, initialize=True)
    universe = document()["execution_universe"]
    universe["QLD"].update(change)
    restarted = guard(tmp_path, config=approval(execution_universe=universe))
    with pytest.raises(PilotCapRejected, match="PILOT_APPROVAL_INVALID"):
        restarted.reserve_order(ORDER, facts=snapshot())
    assert risk.read_state().pending == ()


def test_crash_before_grant_never_times_out_or_rolls_over(tmp_path):
    risk = guard(tmp_path, initialize=True)
    item = risk.reserve_order(ORDER, facts=snapshot())
    assert not risk.session.read_state()["attempts"]
    later = NOW + timedelta(seconds=90)
    restarted = guard(tmp_path, now=later)
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        restarted.reserve_order(ORDER, facts=snapshot(later))
    assert restarted.read_state().pending == (item,)
    new_day = guard(tmp_path, now=LATER)
    refusal = new_day.recover(facts=snapshot(LATER), recovery=recovery(
        gap_reconciled=True, previous_close_nav_usd=D(1000)))
    assert refusal.reasons and refusal.state.pending == (item,)
    assert refusal.state.trade_date == NOW.date()


@pytest.mark.parametrize("bind", [True, False])
def test_prepared_crash_blocks_other_intent_and_cannot_be_settled(tmp_path, bind):
    risk = guard(tmp_path, initialize=True)
    item = risk.reserve_order(ORDER, facts=snapshot())
    grant = risk.session.reserve(ORDER, new_risk=True)
    if bind:
        risk.bind_submission(reservation_id=item.reservation_id, grant=grant)
    other = guard(tmp_path, intent="c")
    with pytest.raises(PilotCapRejected):
        reconcile(other, snapshot(), None)
    with pytest.raises(PilotCapRejected):
        other.reserve_order(SELL, facts=snapshot())
    assert other.read_state().pending[0].attempt_id == (grant.attempt_id if bind else None)
    with pytest.raises(AccountSubmissionError):
        other.session.dispatch(grant, ORDER, lambda: pytest.fail("replayed"))


def test_only_matching_original_grant_can_bind(tmp_path):
    risk = guard(tmp_path, initialize=True)
    item = risk.reserve_order(ORDER, facts=snapshot())
    wrong = risk.session.reserve(SELL, new_risk=True)
    with pytest.raises(PilotCapRejected):
        risk.bind_submission(reservation_id=item.reservation_id, grant=wrong)
    assert risk.read_state().pending == (item,)


def test_unknown_after_broker_call_cannot_release_even_with_fill(tmp_path):
    risk = guard(tmp_path, initialize=True)
    delegate = Mock()
    delegate.submit_order.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        port(risk, delegate).submit_order(ORDER)
    restarted = guard(tmp_path, intent="c")
    item, = restarted.read_state().pending
    assert restarted.session.read_state()["attempts"][item.attempt_id]["certainty"] == "UNKNOWN"
    fill = PilotFill("f", item.order.order_key, D(2), D(100))
    with pytest.raises(PilotCapRejected):
        reconcile(restarted, snapshot(fills=(fill,)))
    with pytest.raises(PilotCapRejected):
        port(restarted, delegate).submit_order(ORDER)
    assert delegate.submit_order.call_count == 1
    assert restarted.read_state().pending == (item,)


def test_definitive_pre_place_rejection_allows_explicit_release_only(tmp_path):
    risk = guard(tmp_path, initialize=True)
    delegate = Mock()
    delegate.submit_order.side_effect = SessionGuardRejected("closed")
    with pytest.raises(SessionGuardRejected):
        port(risk, delegate).submit_order(ORDER)
    assert risk.read_state().pending
    reconcile(risk, snapshot(), None)
    assert risk.read_state().pending == ()
    with pytest.raises(PilotCapRejected):
        port(risk, delegate).submit_order(ORDER)
    assert delegate.submit_order.call_count == 1


def test_partial_fill_restart_dedup_working_cancel_and_complete_coverage(tmp_path):
    config = approval(max_daily_turnover_usd="149")
    risk = guard(tmp_path, initialize=True, config=config)
    item, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("PartiallyFilled", 1, price=49))
    fill = PilotFill("fill-a", item.order.order_key, D(1), D(49))
    working = replace(item.order, quantity=D(1), notional_bound=D(50))
    partial = snapshot(working=(working,), fills=(fill, fill), deployed=950)
    reconcile(risk, partial)
    reconcile(risk, partial)
    other = guard(tmp_path, intent="c", config=config)
    state = other.read_state()
    assert state.filled_turnover_usd == 49 and len(state.fills) == 1 and state.pending[0].working == working
    with pytest.raises(PilotCapRejected, match="TURNOVER"):
        other.reserve_order(SELL, facts=partial)
    delegate = Mock()
    port(other, delegate).cancel_order("order-a")
    delegate.cancel_order.assert_called_once()
    assert not other.read_state().review_required
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        reconcile(risk, partial, "wrong")
    assert other.read_state().review_required
    with pytest.raises(PilotCapRejected):
        reconcile(other, snapshot(fills=(fill,)))
    risk.session.record_observation(grant, report("Cancelled", 1, price=49))
    with pytest.raises(PilotCapRejected):
        reconcile(other, snapshot())
    assert other.read_state().pending
    complete = snapshot(fills=(fill,))
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        reconcile(other, complete)
    assert not other.read_state().pending and other.read_state().review_required
    with pytest.raises(PilotCapRejected):
        other.reserve_order(SELL, facts=snapshot())
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        other.reserve_order(SELL, facts=complete)
    other = guard(tmp_path, intent="c", config=config, now=NOW + timedelta(seconds=1))
    assert not other.recover(facts=complete, recovery=reviewed(other)).reasons
    assert other.reserve_order(SELL, facts=complete).order.notional_bound == 100


def test_working_buy_counted_once_for_cap_turnover_and_position(tmp_path):
    risk = guard(tmp_path, initialize=True)
    item, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("Submitted"))
    facts = snapshot(working=(item.order,), deployed=900)
    reconcile(risk, facts)
    assert guard(tmp_path, intent="c").reserve_order(ORDER, facts=facts)


def test_confirmed_fill_not_released_until_complete_then_no_replay(tmp_path):
    risk = guard(tmp_path, initialize=True)
    delegate = Mock()
    delegate.submit_order.return_value = report("Filled", 2)
    port(risk, delegate).submit_order(ORDER)
    other = guard(tmp_path)
    item, = other.read_state().pending
    with pytest.raises(PilotCapRejected):
        reconcile(other, snapshot())
    fill = PilotFill("fill-a", item.order.order_key, D(2), D(100))
    complete = snapshot(fills=(fill,))
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        reconcile(other, complete)
    assert not other.read_state().pending and other.read_state().filled_turnover_usd == 100
    other = guard(tmp_path, now=NOW + timedelta(seconds=1))
    assert not other.recover(facts=complete, recovery=reviewed(other)).reasons
    with pytest.raises(PilotCapRejected):
        port(other, delegate, lambda order: complete).submit_order(ORDER)
    assert delegate.submit_order.call_count == 1


def test_uncovered_orders_consume_cap_and_sellable_across_cycles(tmp_path):
    risk = guard(tmp_path, initialize=True)
    risk.reserve_order(ORDER, facts=snapshot(deployed=900))
    other = guard(tmp_path, intent="c")
    with pytest.raises(PilotCapRejected, match="CAPITAL_EXCEEDED"):
        other.reserve_order(ORDER, facts=snapshot(deployed=900))
    other.reserve_order(SELL, facts=snapshot())
    with pytest.raises(PilotCapRejected, match="POSITION_LIMIT"):
        guard(tmp_path, intent="d").reserve_order(SELL, facts=snapshot())
    assert len(other.read_state().pending) == 2


def test_port_requires_facts_and_matching_delegate(tmp_path):
    risk = guard(tmp_path, initialize=True)
    with pytest.raises(ValueError):
        port(risk, Mock(), None)
    with pytest.raises(PilotCapRejected):
        risk.reserve_order(SELL, facts=snapshot(sellable=1))
    with pytest.raises(PilotCapRejected):
        risk.reserve_order(replace(ORDER, account_id="other"), facts=snapshot())
    assert not risk.read_state().pending


def test_recovery_of_abandoned_pre_grant_reservation_requires_exact_proof(tmp_path):
    risk = guard(tmp_path, initialize=True)
    item = risk.reserve_order(ORDER, facts=snapshot())
    for ids in ((), ("different",)):
        assert risk.recover(facts=snapshot(), recovery=recovery(unsubmitted_reservation_ids=ids)).state.pending
    assert risk.read_state().review_required
    risk = guard(tmp_path, now=NOW + timedelta(seconds=1))
    proof = reviewed(risk, unsubmitted_reservation_ids=(item.reservation_id,))
    assert not risk.recover(facts=snapshot(), recovery=proof).state.pending
    risk.reserve_order(SELL, facts=snapshot())
    risk.session.reserve(SELL, new_risk=True)
    other, = risk.read_state().pending
    proof = recovery(unsubmitted_reservation_ids=(other.reservation_id,))
    assert risk.recover(facts=snapshot(), recovery=proof).state.pending == (other,)


def test_multiple_orders_cancel_together_can_settle_individually(tmp_path):
    from quant_platform_kit.common.pilot_reservations import PilotOrderEvidence

    first = guard(tmp_path, initialize=True)
    item, grant = prepare(first)
    first.session.dispatch(grant, ORDER, lambda: report("Submitted"))
    working = snapshot(working=(item.order,))
    reconcile(first, working)
    second = guard(tmp_path, intent="c")
    other = second.reserve_order(ORDER, facts=working)
    another = second.session.reserve(ORDER, new_risk=True)
    second.bind_submission(reservation_id=other.reservation_id, grant=another)
    second.session.dispatch(another, ORDER, lambda: report("Submitted", broker="order-b"))
    proof = PilotOrderEvidence(another.attempt_id, "order-b", other.order.order_key)
    second.reconcile_submission(reservation_id=other.reservation_id, outcome=proof,
                                facts=snapshot(working=(item.order, other.order)))
    first.session.record_observation(grant, report("Cancelled"))
    second.session.record_observation(another, report("Cancelled", broker="order-b"))
    second.reconcile_submission(reservation_id=other.reservation_id, outcome=proof, facts=snapshot())
    assert len(first.read_state().pending) == 1
    reconcile(first, snapshot())
    assert not first.read_state().pending


def test_loss_between_binding_and_dispatch_is_a_terminal_non_submission(tmp_path, monkeypatch):
    risk = guard(tmp_path, initialize=True)
    bind = risk.bind_submission

    def bind_then_stop(**kwargs):
        bind(**kwargs)
        guard(tmp_path).observe_pilot_risk(facts=snapshot(nav=980))

    monkeypatch.setattr(risk, "bind_submission", bind_then_stop)
    delegate = Mock()
    with pytest.raises(SessionGuardRejected, match="DAILY_LOSS_LATCHED"):
        port(risk, delegate).submit_order(ORDER)
    delegate.submit_order.assert_not_called()
    attempt, = risk.session.read_state()["attempts"].values()
    assert attempt["certainty"] == "TERMINAL" and not attempt["observation"]["broker_order_id"]


def test_loader_outage_persists_review_before_next_snapshot(tmp_path):
    risk = guard(tmp_path, initialize=True)
    with pytest.raises(PilotCapRejected, match="FACTS_INCOMPLETE"):
        port(risk, Mock(), Mock(side_effect=TimeoutError())).submit_order(ORDER)
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        guard(tmp_path).reserve_order(SELL, facts=snapshot())


def test_working_and_fill_whole_numbers_round_trip_as_decimals(tmp_path):
    risk = guard(tmp_path, initialize=True)
    item, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("PartiallyFilled", 1))
    fill = PilotFill("fill-a", item.order.order_key, 1, 50)
    working = replace(item.order, quantity=1, limit_price=50, notional_bound=50)
    reconcile(risk, snapshot(fills=(fill,), working=(working,)))
    state = guard(tmp_path).read_state()
    assert state.pending[0].working == working and state.fills == (fill,)
    assert isinstance(state.fills[0].quantity, D)


def test_unlinked_working_journal_order_blocks_empty_snapshot(tmp_path):
    risk = guard(tmp_path, initialize=True)
    grant = risk.session.reserve(ORDER, new_risk=True)
    risk.session.dispatch(grant, ORDER, lambda: report("Submitted"))
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        guard(tmp_path, intent="c").reserve_order(SELL, facts=snapshot())
    assert not risk.read_state().pending


@pytest.mark.parametrize("settled", [False, True])
@pytest.mark.parametrize("reconciled", [False, True])
def test_unlinked_or_extra_terminal_fill_retains_turnover_and_stops(tmp_path, settled, reconciled):
    risk = guard(tmp_path, initialize=True)
    key = "foreign"
    fills = ()
    if settled:
        item, grant = prepare(risk)
        risk.session.dispatch(grant, ORDER, lambda: report("Filled", 2))
        key = item.order.order_key
        fills = (PilotFill("first", key, D(2), D(100)),)
        reconcile(risk, snapshot(fills=fills))
    facts = snapshot(fills=(*fills, PilotFill("extra", key, D(1), D(50))))
    facts = replace(facts, exposure=replace(facts.exposure, reconciled=reconciled))
    decision = risk.observe_pilot_risk(facts=facts)
    assert "PILOT_RECONCILIATION_REQUIRED" in decision.reasons
    other = guard(tmp_path, intent="c")
    state = other.read_state()
    assert state.review_required and state.filled_turnover_usd == (150 if settled else 50)
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        port(other, delegate, lambda order: facts).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


def test_newer_shared_observation_blocks_reserved_snapshot(tmp_path, monkeypatch):
    later = NOW + timedelta(seconds=2)
    risk = guard(tmp_path, initialize=True)
    reserve = risk.reserve_order

    def reserve_then_observe(*args, **kwargs):
        item = reserve(*args, **kwargs)
        other = guard(tmp_path, now=later)
        assert not other.observe_pilot_risk(facts=snapshot(later, deployed=990)).reasons
        return item

    monkeypatch.setattr(risk, "reserve_order", reserve_then_observe)
    delegate = Mock()
    with pytest.raises(SessionGuardRejected, match="STALE"):
        port(risk, delegate).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


def test_quote_expires_after_binding_before_dispatch(tmp_path, monkeypatch):
    clock = [NOW]
    risk = guard(tmp_path, now=lambda: clock[0], initialize=True)
    bind = risk.bind_submission

    def bind_then_delay(**kwargs):
        bind(**kwargs)
        clock[0] += timedelta(seconds=6)

    monkeypatch.setattr(risk, "bind_submission", bind_then_delay)
    delegate = Mock()
    with pytest.raises(SessionGuardRejected, match="QUOTE"):
        port(risk, delegate).submit_order(ORDER)
    delegate.submit_order.assert_not_called()
    assert risk.read_state().pending


@pytest.mark.parametrize("amount", [99, 101])
def test_equal_quantity_conflicting_money_retains_higher_total(tmp_path, amount):
    config = approval(max_daily_turnover_usd="199")
    risk = guard(tmp_path, initialize=True, config=config)
    item, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("Filled", 2))
    fill = PilotFill("fill", item.order.order_key, D(2), D(amount))
    facts = snapshot(fills=(fill,))
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        reconcile(risk, facts)
    other = guard(tmp_path, intent="c", config=config)
    state = other.read_state()
    assert state.review_required and state.pending and state.filled_turnover_usd == max(100, amount)
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        port(other, delegate, lambda order: facts).submit_order(SELL)
    delegate.submit_order.assert_not_called()


def test_conflicting_fill_and_snapshot_total_retain_gross_until_settlement(tmp_path):
    config = approval(max_daily_turnover_usd="199")
    risk = guard(tmp_path, initialize=True, config=config)
    item, grant = prepare(risk, SELL)
    risk.session.dispatch(grant, SELL, lambda: replace(report("Filled", 2), side="sell"))
    pending = risk.read_state().pending
    fill = PilotFill("fill", item.order.order_key, D(2), D(101))
    facts = snapshot(fills=(fill, fill))
    facts = replace(facts, exposure=replace(facts.exposure, filled_turnover_usd=D(100)))
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        reconcile(risk, facts)
    other = guard(tmp_path, intent="c", config=config, now=NOW + timedelta(seconds=1))
    state = other.read_state()
    assert state.filled_turnover_usd == 101 and state.fills == (fill,)
    assert state.review_required and state.pending == pending
    delegate = Mock()
    corrected = snapshot(fills=(replace(fill, notional_usd=D(100)),))
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        port(other, delegate, lambda order: corrected).submit_order(ORDER)
    delegate.submit_order.assert_not_called()
    assert other.read_state().filled_turnover_usd == 101 and other.read_state().pending == pending
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        reconcile(other, corrected)
    state = other.read_state()
    assert state.filled_turnover_usd == 100 and not state.pending and state.review_required
    later = guard(tmp_path, config=config, now=NOW + timedelta(seconds=2))
    assert not later.recover(facts=corrected, recovery=reviewed(later)).reasons


def test_sell_reservation_rejects_missing_ask(tmp_path):
    risk = guard(tmp_path, initialize=True)
    facts = snapshot()
    quote = replace(facts.exposure.quotes["QLD"], ask=None)
    facts = replace(facts, execution_price_upper_bound=None, exposure=replace(facts.exposure, quotes={"QLD": quote}))
    with pytest.raises(PilotCapRejected, match="PILOT_QUOTE_INVALID"):
        risk.reserve_order(SELL, facts=facts)
    assert not guard(tmp_path).read_state().pending


@pytest.mark.parametrize("change,reason", [
    (None, "PILOT_QUOTE_INVALID"),
    ({"bid": None}, "PILOT_QUOTE_INVALID"),
    ({"ask": None}, "PILOT_QUOTE_INVALID"),
    ({"source": "unapproved"}, "PILOT_QUOTE_INVALID"),
    ({"ask": D("50.01")}, "PILOT_RECONCILIATION_REQUIRED"),
])
def test_bound_sell_rechecks_quote_and_reserved_amount_before_dispatch(tmp_path, change, reason):
    risk = guard(tmp_path, initialize=True)
    facts = snapshot()
    quote = facts.exposure.quotes["QLD"]
    item, grant = prepare(risk, SELL)
    quotes = {} if change is None else {"QLD": replace(quote, **change)}
    invalid = replace(facts, exposure=replace(facts.exposure, quotes=quotes))
    delegate = Mock()
    delegate.submit_order.return_value = replace(report("Submitted"), side="sell")

    def submit():
        risk.require_bound(reservation_id=item.reservation_id, grant=grant, facts=invalid)
        return delegate.submit_order(SELL)

    with pytest.raises(PilotCapRejected, match=reason):
        risk.session.dispatch(grant, SELL, submit)
    delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("sellable", [1, 2])
def test_sell_with_valid_ask_requires_sellable_shares(tmp_path, sellable):
    risk = guard(tmp_path, initialize=True)
    facts = snapshot(sellable=sellable)
    quote = replace(facts.exposure.quotes["QLD"], ask=D("49.99"))
    facts = replace(facts, execution_price_upper_bound=None, exposure=replace(facts.exposure, quotes={"QLD": quote}))
    delegate = Mock()
    delegate.submit_order.return_value = replace(report("Submitted"), side="sell")
    strict = port(risk, delegate, lambda order: facts)
    if sellable == 1:
        with pytest.raises(PilotCapRejected, match="NOT_A_REDUCTION"):
            strict.submit_order(SELL)
        delegate.submit_order.assert_not_called()
    else:
        strict.submit_order(SELL)
        delegate.submit_order.assert_called_once()
        item, = risk.read_state().pending
        assert item.order.notional_bound == 100 and not item.reasons


def test_conflicting_fill_correction_requires_explicit_settlement_then_review(tmp_path):
    risk = guard(tmp_path, initialize=True)
    item, grant = prepare(risk)
    risk.session.dispatch(grant, ORDER, lambda: report("Filled", 2, price=49.995))
    first = PilotFill("first", item.order.order_key, D(1), D(50))
    second = replace(first, execution_id="second", notional_usd=D(49))
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        reconcile(risk, snapshot(fills=(first, second)))
    assert guard(tmp_path).read_state().filled_turnover_usd == D("99.99")
    corrected = snapshot(fills=(first, replace(second, notional_usd=D("49.99"))))
    with pytest.raises(PilotCapRejected, match="RECONCILIATION"):
        reconcile(risk, corrected)
    assert not risk.read_state().pending and risk.read_state().review_required
    later = guard(tmp_path, now=NOW + timedelta(seconds=1))
    assert not later.recover(facts=corrected, recovery=reviewed(later)).reasons
