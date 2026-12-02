"""PILOT_LIVE cap guard.  All limits here are synthetic."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from types import SimpleNamespace

import pytest

from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import (
    InMemoryPilotCapStateStore,
    PilotAccountFacts,
    PilotCapGuardedExecutionPort,
    PilotCapRejected,
)
from quant_platform_kit.risk.pilot_live_cap import (
    PilotCapBinding,
    PilotCapError,
    evaluate_pilot_cap,
    parse_pilot_cap_record,
    pilot_cap_record_digest,
    seal_document,
)

NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
BINDING = PilotCapBinding("synthetic", "spec-a", "broker-x", "opaque-a")


def record(step=1, *, signed="2026-11-30T00:00:00Z", caps=("1000", "2000"), losses=("50", "100"), **override):
    data = {
        "schema_version": "pilot-live-cap.v1",
        "strategy_id": "synthetic",
        "spec_digest": "spec-a",
        "broker": "broker-x",
        "account_key": "opaque-a",
        "signed_by": "owner",
        "signed_at": signed,
        "valid_until": "2027-06-01T00:00:00Z",
        "current_step": step,
        "steps": [
            {"step": i, "max_capital": cap, "max_loss": loss}
            for i, (cap, loss) in enumerate(zip(caps, losses), start=1)
        ],
    }
    data.update(override)
    return json.dumps(data)


def decide(rec, state=None, *, pnl=("0", "0"), deployed="400", added="100", trusted=None, now=NOW):
    return evaluate_pilot_cap(
        record_json=rec,
        trusted_digest=trusted or (pilot_cap_record_digest(rec) if rec else "0" * 64),
        binding=BINDING,
        state_json=state,
        deployed_capital=Decimal(deployed),
        pnl_since_start=(Decimal(pnl[0]), Decimal(pnl[1])),
        added_exposure=Decimal(added),
        now=now,
    )


def body(text):
    return json.loads(json.loads(text)["body"])


class Harness:
    """A guarded port over a recording delegate with editable inputs."""

    def __init__(self, rec=None, store=None, **kwargs):
        self.record = rec or record()
        self.sent, self.cancelled = [], []
        self.store = store or InMemoryPilotCapStateStore()
        self.clock = NOW
        self.facts = dict(
            observed_at=NOW, deployed_capital=400.0, realized_pnl=0.0, unrealized_pnl=0.0, sellable={"QQQ": 4}
        )
        delegate = SimpleNamespace(
            submit_order=lambda order: self.sent.append(order) or "report",
            cancel_order=lambda order_id: self.cancelled.append(order_id) or "cancelled",
            submit_orders=lambda orders: self.sent.extend(orders),
        )
        options = dict(
            binding=BINDING,
            account_id="acct-a",
            delegate_account_id="acct-a",
            trusted_record_digest=pilot_cap_record_digest(self.record),
            load_record=lambda: self.record,
            load_facts=lambda: PilotAccountFacts(**self.facts),
            state_store=self.store,
            max_facts_age=timedelta(minutes=1),
            reservation_hold=timedelta(seconds=30),
            now=lambda: self.clock,
        )
        options.update(kwargs)
        self.port = PilotCapGuardedExecutionPort(delegate, **options)

    def refused(self, order):
        before = len(self.sent)
        with pytest.raises(PilotCapRejected) as caught:
            self.port.submit_order(order)
        assert len(self.sent) == before
        return caught.value.reasons


def buy(quantity=1, price=100.0, **kwargs):
    return OrderIntent("QQQ", "buy", quantity, "limit", price, **kwargs)


def sell(quantity=1, **kwargs):
    return OrderIntent("QQQ", "sell", quantity, **kwargs)


# --- record -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("rec", "reason"),
    [
        (None, "RECORD_INVALID"),
        ("{}", "RECORD_INVALID"),
        (record(signed_by=""), "RECORD_INVALID"),
        (record(current_step=3), "RECORD_INVALID"),
        (record(extra=1), "RECORD_INVALID"),
        (record(spec_digest="spec-b"), "RECORD_BINDING_MISMATCH"),
        (record(strategy_id="other"), "RECORD_BINDING_MISMATCH"),
        (record(broker="broker-y"), "RECORD_BINDING_MISMATCH"),
        (record(account_key="opaque-b"), "RECORD_BINDING_MISMATCH"),
        (record(valid_until="2026-12-02T15:00:00Z"), "RECORD_EXPIRED"),
        (record(signed="2026-12-03T00:00:00Z"), "RECORD_NOT_YET_VALID"),
    ],
)
def test_bad_record_refuses_new_risk(rec, reason):
    trusted = "0" * 64 if reason == "RECORD_INVALID" else None
    decision = decide(rec, trusted=trusted)
    assert not decision.allowed
    assert decision.reasons == (reason,)
    assert decision.state is None


def test_record_must_match_the_pinned_digest():
    assert decide(record(), trusted="0" * 64).reasons == ("RECORD_UNTRUSTED",)


@pytest.mark.parametrize("value", [50, 50.0, "50.001", "1e3", "-1", "0", "NaN", "050", " 50"])
def test_money_must_be_an_exact_positive_decimal_string(value):
    with pytest.raises(PilotCapError):
        parse_pilot_cap_record(record(losses=(value, "100")))


def test_any_limit_change_changes_the_digest():
    assert pilot_cap_record_digest(record(losses=("50.10", "100"))) != pilot_cap_record_digest(
        record(losses=("50.11", "100"))
    )


# --- capital and loss ---------------------------------------------------------


def test_cap_boundary_is_inclusive():
    assert decide(record(), added="600").allowed
    assert decide(record(), added="600.01").reasons == ("CAPITAL_EXCEEDED",)


def test_exact_loss_trips_the_latch_under_low_ambient_precision():
    rec = record(losses=("10000.01", "20000"))
    with localcontext() as context:
        context.prec = 6
        decision = decide(rec, pnl=("-10050.11", "50.10"))
    assert decision.latched and decision.reasons == ("MAX_LOSS_REACHED",)


def test_latch_survives_recovery_restart_and_old_record_replay():
    rec = record()
    state = decide(rec).state
    # A rejected older record must neither hide the breach nor touch the latch.
    older = record(signed="2026-11-29T00:00:00Z")
    tripped = decide(older, state, pnl=("-50", "0"))
    assert tripped.latched and set(tripped.reasons) == {"RECORD_NOT_NEWER", "MAX_LOSS_REACHED"}
    assert decide(rec, tripped.state).reasons == ("MAX_LOSS_REACHED",)


def test_rejected_replacement_does_not_suppress_the_accepted_loss_limit():
    state = decide(record(losses=("50.11", "100"))).state
    wider = record(losses=("60", "100"), signed="2026-12-01T00:00:00Z")
    decision = decide(wider, state, pnl=("-50.11", "0"))
    assert decision.latched
    assert set(decision.reasons) == {"RECORD_NOT_NEWER", "MAX_LOSS_REACHED"}


def test_only_a_record_signed_after_the_latch_clears_it():
    tripped = decide(record(), decide(record()).state, pnl=("-50", "0")).state
    early = record(2, signed="2026-12-01T00:00:00Z")
    assert set(decide(early, tripped).reasons) == {"RECORD_PREDATES_LATCH", "MAX_LOSS_REACHED"}
    later = NOW + timedelta(days=1)
    fresh = record(2, signed="2026-12-03T00:00:00Z")
    assert decide(fresh, tripped, pnl=("-50", "0"), now=later).allowed
    assert decide(fresh, tripped, pnl=("-100", "0"), now=later).reasons == ("MAX_LOSS_REACHED",)


def test_scale_up_needs_a_higher_step_and_later_signature():
    state = decide(record()).state
    same_step = record(caps=("2000", "3000"), signed="2026-12-01T00:00:00Z")
    assert decide(same_step, state).reasons == ("RECORD_NOT_NEWER",)
    assert decide(record(2), state).reasons == ("RECORD_NOT_NEWER",)
    assert decide(record(2, signed="2026-12-01T00:00:00Z"), state, added="1600").allowed


@pytest.mark.parametrize(
    "field", ["schema_version", "step", "signed_at", "digest", "max_loss", "latched_at"]
)
def test_damaged_state_is_never_fresh(field):
    data = body(decide(record()).state)
    del data[field]
    decision = decide(record(), seal_document(data))
    assert decision.reasons == ("STATE_INVALID",) and decision.state is None


@pytest.mark.parametrize(("field", "value"), [("max_loss", "500"), ("step", 2), ("signed_at", "2026-11-01T00:00:00+00:00")])
def test_state_that_disagrees_with_its_record_is_invalid(field, value):
    data = body(decide(record()).state)
    data[field] = value
    assert decide(record(), seal_document(data), pnl=("-75", "0")).reasons == ("STATE_INVALID",)


def test_damaged_limit_is_invalid_even_during_replacement():
    damaged = decide(record()).state.replace("50", "500")
    newer = record(2, signed="2026-12-01T00:00:00Z")
    assert decide(newer, damaged, pnl=("-75", "0")).reasons == ("STATE_INVALID",)


def test_unrepresentable_timestamp_is_an_invalid_record_and_keeps_the_latch():
    state = decide(record()).state
    broken = record(valid_until="9999-12-31T23:59:59-05:00")
    decision = decide(broken, state, pnl=("-50", "0"))
    assert decision.latched and "RECORD_INVALID" in decision.reasons


@pytest.mark.parametrize("text", ["", "null", "[]", "{}"])
def test_empty_documents_are_not_fresh(text):
    assert decide(record(), text).reasons == ("STATE_INVALID",)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"deployed": "-1000", "added": "2000"},
        {"deployed": "-Infinity"},
        {"added": "-1"},
        {"added": "NaN"},
        {"pnl": ("Infinity", "0")},
        {"pnl": ("0", "NaN")},
    ],
)
def test_evaluator_rejects_malformed_numbers(kwargs):
    with pytest.raises(PilotCapError):
        decide(record(), **kwargs)


# --- guarded port -------------------------------------------------------------


def test_buy_under_the_cap_reaches_the_delegate():
    h = Harness()
    assert h.port.submit_order(buy(6)) == "report"


def test_exact_cap_fill_is_not_refused_by_float_error():
    h = Harness()
    h.facts["deployed_capital"] = 993.0
    assert h.port.submit_order(buy(100, 0.07)) == "report"


def test_reservation_holds_until_a_snapshot_is_clearly_newer():
    h = Harness()
    h.port.submit_order(buy(4))
    assert h.refused(buy(3)) == ("CAPITAL_EXCEEDED",)
    # Newer than the order, but possibly taken before it became working.
    h.clock += timedelta(seconds=5)
    h.facts["observed_at"] = h.clock
    assert h.refused(buy(3)) == ("CAPITAL_EXCEEDED",)
    h.clock += timedelta(seconds=25)
    h.facts.update(observed_at=h.clock, deployed_capital=800.0)
    assert h.port.submit_order(buy(2)) == "report"


def test_replayed_snapshot_is_refused_even_after_restart():
    h = Harness()
    h.port.submit_order(buy(6))
    h.clock += timedelta(seconds=31)
    h.facts.update(observed_at=h.clock, deployed_capital=1000.0)
    assert h.refused(buy(1)) == ("CAPITAL_EXCEEDED",)
    h.facts.update(observed_at=NOW, deployed_capital=400.0)
    assert h.refused(buy(6)) == ("FACTS_STALE",)
    restarted = Harness(store=h.store)
    restarted.clock = h.clock
    assert restarted.refused(buy(6)) == ("FACTS_STALE",)


def test_reservations_survive_a_restart():
    h = Harness()
    h.port.submit_order(buy(6))
    h.port.submit_order(sell(3))
    restarted = Harness(store=h.store)
    assert restarted.refused(buy(6)) == ("CAPITAL_EXCEEDED",)
    assert restarted.refused(sell(2)) == ("NOT_A_REDUCTION",)


def test_dollar_buy_is_bounded_by_the_adapter_rounding():
    h = Harness()
    h.facts["deployed_capital"] = 994.98
    order = OrderIntent("QQQ", "buy", 0, metadata={"notional_usd": 5.025})
    assert h.refused(order) == ("CAPITAL_EXCEEDED",)


@pytest.mark.parametrize(
    "order",
    [
        OrderIntent("QQQ", "BUY", 1, "limit", 100.0),
        OrderIntent("QQQ", "buy ", 1, "limit", 100.0),
        OrderIntent("QQQ", "buy", 1, "LIMIT", 100.0),
        OrderIntent("qqq", "buy", 1, "limit", 100.0),
        OrderIntent("QQQ", "SELL", 1),
        OrderIntent("QQQ", "sell", 1, "stop"),
    ],
)
def test_noncanonical_orders_are_refused_not_reinterpreted(order):
    assert Harness().refused(order) == ("ORDER_INVALID",)


def test_facts_that_expire_while_loading_the_record_are_refused():
    h = Harness()
    original = h.record

    def slow():
        h.clock += timedelta(minutes=2)
        return original

    h.port._load_record = slow
    assert h.refused(buy()) == ("FACTS_STALE",)


def test_market_buy_by_quantity_is_refused():
    assert Harness().refused(OrderIntent("QQQ", "buy", 1)) == ("NOTIONAL_UNKNOWN",)
    assert Harness().refused(OrderIntent("QQQ", "buy", 1, "market", 100.0)) == ("NOTIONAL_UNKNOWN",)
    both = OrderIntent("QQQ", "buy", 1, "limit", 100.0, metadata={"notional_usd": 10})
    assert Harness().refused(both) == ("ORDER_INVALID",)


def test_account_must_be_the_one_the_delegate_submits_to():
    assert Harness().refused(buy(account_id="acct-b")) == ("ACCOUNT_MISMATCH",)
    assert Harness().port.submit_order(buy(account_id="acct-a")) == "report"
    for other in ("acct-b", None):
        with pytest.raises(ValueError):
            Harness(delegate_account_id=other)


def test_loss_is_observed_before_an_unpriceable_buy_is_refused():
    h = Harness()
    h.port.submit_order(buy())
    h.facts["unrealized_pnl"] = -50.0
    assert h.refused(OrderIntent("QQQ", "buy", 1)) == ("NOTIONAL_UNKNOWN",)
    h.facts["unrealized_pnl"] = 0.0
    assert h.refused(buy()) == ("MAX_LOSS_REACHED",)


def test_the_checked_order_is_the_order_sent():
    order = OrderIntent("QQQ", "buy", 0, metadata={"notional_usd": 100})
    h = Harness()
    original = h.record
    h.port._load_record = lambda: order.metadata.update(notional_usd=700) or original
    h.port.submit_order(order)
    assert h.sent[0].metadata == {"notional_usd": 100}


def test_damaged_account_document_refuses_buys_but_not_reductions():
    h = Harness()
    h.port.submit_order(buy())
    text = h.store.load()[0]
    data = body(text)
    twice = {**data, "pending": data["pending"] * 2}
    missing = [{key: value for key, value in data.items() if key != field} for field in data]
    for broken in [text.replace("100", "1"), "{}", *map(seal_document, [twice, *missing, {**data, "watermark": None}])]:
        damaged = Harness(store=InMemoryPilotCapStateStore(broken))
        assert damaged.refused(buy()) == ("STATE_INVALID",)
        assert damaged.port.submit_order(sell()) == "report"


def test_concurrent_sells_cannot_exceed_the_sellable_quantity():
    class Racing(InMemoryPilotCapStateStore):
        race = None

        def compare_and_set(self, document, version):
            race, self.race = self.race, None
            if race:
                race()
            return super().compare_and_set(document, version)

    store = Racing()
    first, second = Harness(store=store), Harness(store=store)
    store.race = lambda: second.port.submit_order(sell(3))
    assert first.refused(sell(3)) == ("NOT_A_REDUCTION",)


def test_sell_before_any_accepted_record_is_still_reserved():
    h = Harness(load_record=lambda: None)
    h.port.submit_order(sell(4))
    assert Harness(store=h.store).refused(sell(4)) == ("NOT_A_REDUCTION",)


def test_transient_write_failure_does_not_lose_a_loss_breach():
    h = Harness()
    h.port.submit_order(buy())
    write = h.store.compare_and_set

    def fail(document, version):
        raise OSError("synthetic outage")

    h.store.compare_and_set = fail
    h.facts["unrealized_pnl"] = -50.0
    assert h.refused(OrderIntent("QQQ", "buy", 1)) == ("NOTIONAL_UNKNOWN",)
    h.store.compare_and_set = write
    h.facts["unrealized_pnl"] = 0.0
    assert h.refused(buy()) == ("MAX_LOSS_REACHED",)
    assert Harness(store=h.store).refused(buy()) == ("MAX_LOSS_REACHED",)


@pytest.mark.parametrize(
    "metadata",
    [{"asset_class": "option"}, {"security_type": "BAG"}, {"legs": [1]}, {"intent_type": "single_leg_option"}],
)
def test_derivatives_are_refused(metadata):
    assert Harness().refused(sell(metadata=metadata)) == ("INSTRUMENT_UNSUPPORTED",)


@pytest.mark.parametrize("quantity", [float("nan"), float("inf"), -1, 0, True])
def test_invalid_quantities_are_refused(quantity):
    assert Harness().refused(buy(quantity)) == ("ORDER_INVALID",)
    assert Harness().refused(sell(quantity)) == ("ORDER_INVALID",)


def test_sell_is_a_reduction_only_within_the_sellable_quantity():
    h = Harness()
    assert h.refused(sell(5)) == ("NOT_A_REDUCTION",)
    assert h.refused(OrderIntent("SPY", "sell", 1)) == ("NOT_A_REDUCTION",)
    h.port.submit_order(sell(3))
    assert h.refused(sell(2)) == ("NOT_A_REDUCTION",)
    h.port.submit_order(sell(1))


def test_reductions_and_cancels_work_without_record_or_state():
    class Broken:
        def load(self):
            raise OSError("synthetic outage")

        def compare_and_set(self, document, version):
            raise OSError("synthetic outage")

    h = Harness(store=Broken(), load_record=lambda: None)
    assert h.refused(buy()) == ("STATE_UNAVAILABLE",)
    assert h.port.submit_order(sell()) == "report"
    assert h.refused(sell(15)) == ("NOT_A_REDUCTION",)
    assert h.port.cancel_order("order-1") == "cancelled"


def test_loss_seen_on_a_sell_latches_later_buys():
    h = Harness()
    h.port.submit_order(buy())
    h.facts["unrealized_pnl"] = -50.0
    h.port.submit_order(sell())
    h.facts["unrealized_pnl"] = 0.0
    assert h.refused(buy()) == ("MAX_LOSS_REACHED",)
    restarted = Harness(store=InMemoryPilotCapStateStore(h.store.load()[0]))
    assert restarted.refused(buy()) == ("MAX_LOSS_REACHED",)


def test_concurrent_latch_is_never_overwritten():
    class Racing(InMemoryPilotCapStateStore):
        race = None

        def load(self):
            loaded = super().load()
            race, self.race = self.race, None
            if race:
                race()
            return loaded

    store = Racing()
    h = Harness(store=store)
    h.port.submit_order(buy())
    other = Harness(store=store)
    other.facts["realized_pnl"] = -50.0

    def race():
        assert other.refused(buy()) == ("MAX_LOSS_REACHED",)

    store.race = race
    assert h.refused(buy()) == ("MAX_LOSS_REACHED",)


def test_persistent_conflict_refuses():
    store = InMemoryPilotCapStateStore()
    store.compare_and_set = lambda document, version: False
    assert Harness(store=store).refused(buy()) == ("STATE_CONFLICT",)


def test_stale_future_or_broken_facts_refuse_everything():
    h = Harness()
    h.facts["observed_at"] = NOW - timedelta(minutes=2)
    assert h.refused(buy()) == ("FACTS_STALE",)
    h.facts["observed_at"] = NOW + timedelta(seconds=1)
    assert h.refused(sell()) == ("FACTS_STALE",)
    h.facts.update(observed_at=NOW, realized_pnl=float("nan"))
    assert h.refused(buy()) == ("FACTS_UNAVAILABLE",)


def test_other_delegate_methods_are_not_reachable():
    assert not hasattr(Harness().port, "submit_orders")


def test_blocking_record_load_does_not_expire_reservation():
    """P1 regression: slow record/store load before CAS must not consume reservation_hold."""
    store = InMemoryPilotCapStateStore()
    h1 = Harness(store=store)
    h2 = Harness(store=store)
    calls = 0

    def slow_load_record():
        nonlocal calls
        calls += 1
        if calls == 2:
            h1.clock = NOW + timedelta(seconds=31)
        return h1.record

    h1.port._load_record = slow_load_record

    def intercept_delegate(order):
        h2.clock = NOW + timedelta(seconds=31)
        h2.facts["observed_at"] = NOW + timedelta(seconds=30)
        assert h2.refused(buy(6, 100.0)) == ("CAPITAL_EXCEEDED",)
        h1.sent.append(order)
        return "report"

    h1.port._delegate.submit_order = intercept_delegate
    assert h1.port.submit_order(buy(6, 100.0)) == "report"
    assert len(h1.sent) == 1


def test_blocking_cas_keeps_full_hold_window_for_concurrent_wrapper():
    """P1 regression: a 29s CAS delay must not let a concurrent wrapper drop the reservation at 30s."""
    store = InMemoryPilotCapStateStore()
    h1 = Harness(store=store)
    h2 = Harness(store=store)
    orig_cas = store.compare_and_set

    def delayed_cas(document, version):
        ok = orig_cas(document, version)
        if body(document)["pending"] and h1.clock == NOW:
            h1.clock = NOW + timedelta(seconds=29)
        return ok

    store.compare_and_set = delayed_cas

    def submit(order):
        h1.sent.append(order)
        # Concurrent wrapper at t+30s with snapshot before order 1 settled must still see reservation.
        h2.clock = NOW + timedelta(seconds=30)
        h2.facts["observed_at"] = h2.clock
        assert h2.refused(buy(6, 100.0)) == ("CAPITAL_EXCEEDED",)
        return "report"

    h1.port._delegate.submit_order = submit
    assert h1.port.submit_order(buy(6, 100.0)) == "report"
    assert len(h1.sent) == 1
    # After submit_order finishes (at t+29s), reservation is tightened and expires cleanly after hold (t+59s).
    store.compare_and_set = orig_cas
    h2.clock = NOW + timedelta(seconds=60)
    h2.facts["observed_at"] = h2.clock
    assert h2.port.submit_order(buy(6, 100.0)) == "report"


def test_record_expiration_rechecked_after_reservation_write():
    """P2 regression: if CAS blocks past valid_until, buy is refused before delegate."""
    expiring = record(valid_until=(NOW + timedelta(seconds=1)).isoformat().replace("+00:00", "Z"))
    store = InMemoryPilotCapStateStore()
    h = Harness(rec=expiring, store=store)
    orig_cas = store.compare_and_set
    cas_calls = 0

    def slow_cas(document, version):
        nonlocal cas_calls
        cas_calls += 1
        result = orig_cas(document, version)
        if cas_calls == 2:
            h.clock = NOW + timedelta(seconds=2)
        return result

    store.compare_and_set = slow_cas
    assert h.refused(buy(6, 100.0)) == ("RECORD_EXPIRED",)
