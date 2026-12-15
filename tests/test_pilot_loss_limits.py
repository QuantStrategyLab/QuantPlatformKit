from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from test_pilot_turnover_reservations import report
from pilot_reservation_support import (
    NOW, LATER, ORDER, SELL, approval, guard, marker_write, port, recovery, reviewed, snapshot,
)

DAILY = "PILOT_DAILY_LOSS_LATCHED"
MAX = "MAX_LOSS_REACHED"
REVIEW = "PILOT_RECONCILIATION_REQUIRED"
EVIDENCE = "PILOT_LOSS_EVIDENCE_STOP"
FEE_LIMIT = "PILOT_DAILY_LOSS_LIMIT"


@pytest.mark.parametrize("pnl", [-49, -50, -51])
def test_both_loss_bases_latch_before_missing_costs_bad_order_and_mismatch(tmp_path, pnl):
    risk = guard(tmp_path, initialize=True)
    facts = snapshot(nav=950 if pnl != -51 else 951, pnl=pnl, new_costs_usd=None)
    with pytest.raises(PilotCapRejected) as exc:
        risk.reserve_order(replace(SELL, symbol="OTHER"), facts=facts)
    assert exc.value.reasons[:2] == (MAX, DAILY)
    assert "PILOT_FACTS_INCOMPLETE" in exc.value.reasons
    if pnl != -50:
        assert REVIEW in exc.value.reasons
    restarted = guard(tmp_path)
    state = restarted.read_state()
    assert state.daily_latched_at == state.max_loss_latched_at == NOW
    assert not state.pending
    assert restarted.observe_pilot_risk(facts=snapshot()).reasons[:2] == (MAX, DAILY)
    # Loss locks stop buys only. A sell stays allowed unless a review stop (observation gap) is also set.
    with pytest.raises(PilotCapRejected, match=MAX):
        restarted.reserve_order(ORDER, facts=snapshot())
    if pnl == -50:
        with pytest.raises(PilotCapRejected, match=MAX):
            restarted.reserve_order(SELL, facts=snapshot())
    else:
        assert restarted.reserve_order(SELL, facts=snapshot()).order.side == "sell"


def test_daily_recovery_requires_later_day_close_and_approved_procedure(tmp_path):
    risk = guard(tmp_path, initialize=True)
    assert risk.observe_pilot_risk(facts=snapshot(nav=980)).reasons == (DAILY,)
    assert risk.recover(facts=snapshot(), recovery=recovery(daily_loss_recovery="next-day-review")).reasons == (DAILY,)
    other = guard(tmp_path, now=LATER)
    today = snapshot(LATER, nav=985, start=980)
    for proof in (recovery(), recovery(previous_close_nav_usd=D(980), gap_reconciled=True),
                  recovery(previous_close_nav_usd=D(981), gap_reconciled=True, daily_loss_recovery="next-day-review")):
        assert DAILY in other.recover(facts=today, recovery=proof).reasons
    other = guard(tmp_path, now=LATER + timedelta(seconds=1))
    proof = reviewed(other, previous_close_nav_usd=D(980), daily_loss_recovery="next-day-review")
    assert not other.recover(facts=today, recovery=proof).reasons
    state = other.read_state()
    assert state.day_start_nav_usd == 980 and state.trade_date == LATER.date()
    with pytest.raises(PilotCapRejected):
        other.reserve_order(ORDER, facts=snapshot(LATER, nav=985, start=985))


def test_next_day_breach_cannot_be_cleared_on_that_day(tmp_path):
    guard(tmp_path, initialize=True)
    other = guard(tmp_path, now=LATER)
    assert DAILY in other.observe_pilot_risk(facts=snapshot(LATER, nav=980)).reasons
    proof = recovery(previous_close_nav_usd=D(1000), gap_reconciled=True, daily_loss_recovery="next-day-review")
    assert DAILY in other.recover(facts=snapshot(LATER), recovery=proof).reasons


def test_reapproval_requires_new_owner_step_after_latch_and_actual_loss_check(tmp_path):
    risk = guard(tmp_path, initialize=True)
    risk.observe_pilot_risk(facts=snapshot(nav=950))
    later = NOW + timedelta(seconds=10)
    proof = recovery(approval_id="new", max_loss_reapproval="new-owner-step")
    for step, when in [(1, later), (2, NOW), (2, NOW - timedelta(seconds=1))]:
        other = guard(tmp_path, now=later, config=approval(step, when.isoformat(), "new"))
        assert MAX in other.recover(facts=snapshot(later), recovery=proof).reasons
    other = guard(tmp_path, now=later, config=approval(2, later.isoformat(), "new"))
    assert MAX in other.observe_pilot_risk(facts=snapshot(later)).reasons
    assert MAX in other.recover(facts=snapshot(later, nav=950), recovery=proof).reasons
    assert MAX in other.recover(facts=snapshot(later), recovery=replace(proof, max_loss_reapproval=None)).reasons
    assert other.recover(facts=snapshot(later), recovery=proof).reasons == (DAILY,)
    replay = guard(tmp_path, now=later)
    assert "PILOT_APPROVAL_INVALID" in replay.observe_pilot_risk(facts=snapshot(later)).reasons
    assert replay.read_state().approval_id == "new"


def test_observation_gap_sticky_across_restart_until_review(tmp_path):
    guard(tmp_path, initialize=True)
    later = NOW + timedelta(minutes=3)
    restarted = guard(tmp_path, now=later)
    assert restarted.observe_pilot_risk(facts=snapshot(later)).reasons == (REVIEW,)
    assert guard(tmp_path, now=later).observe_pilot_risk(facts=snapshot(later)).reasons == (REVIEW,)
    assert restarted.recover(facts=snapshot(later), recovery=recovery(previous_watermark=later)).reasons
    restarted = guard(tmp_path, now=later + timedelta(seconds=1))
    assert not restarted.recover(facts=snapshot(later), recovery=reviewed(restarted)).reasons


@pytest.mark.parametrize("changes", [
    {"day_net_flow_usd": None}, {"currency": "EUR"}, {"reconciled": False},
    {"since": NOW + timedelta(seconds=1)},
])
def test_only_independent_coverage_gap_requires_review_after_clean_snapshot(tmp_path, changes):
    risk = guard(tmp_path, initialize=True)
    assert risk.observe_pilot_risk(facts=snapshot(**changes)).reasons
    assert guard(tmp_path).observe_pilot_risk(facts=snapshot()).reasons == ((REVIEW,) if "since" in changes else ())


def test_projected_fees_refuse_without_latching_actual_loss(tmp_path):
    risk = guard(tmp_path, initialize=True)
    with pytest.raises(PilotCapRejected, match="PILOT_DAILY_LOSS_LIMIT"):
        risk.reserve_order(ORDER, facts=snapshot(nav=981, new_costs_usd=D(1)))
    assert not risk.read_state().daily_latched_at
    assert risk.reserve_order(ORDER, facts=snapshot(nav=981))


def test_loss_write_fails_before_commit_no_fresh_nav_auto_resume(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, initialize=True)
    save = store.compare_and_set

    def fail_once(document, version):
        monkeypatch.setattr(store, "compare_and_set", save)
        raise OSError("unavailable")

    monkeypatch.setattr(store, "compare_and_set", fail_once)
    with pytest.raises(PilotCapRejected):
        risk.observe_pilot_risk(facts=snapshot(nav=950))
    assert guard(tmp_path).observe_pilot_risk(facts=snapshot()).reasons == (MAX, DAILY, REVIEW)


def test_new_approval_cannot_mask_old_cap_during_replacement(tmp_path):
    import json
    from test_pilot_execution_limits import document, parse
    from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

    guard(tmp_path, initialize=True)
    later = NOW + timedelta(seconds=10)
    raw, _ = approval(2, later.isoformat(), "new")
    updated = json.loads(raw)
    updated["steps"][-1]["max_loss"] = "100"
    raw = json.dumps(updated)
    cap = parse_pilot_cap_record(raw)
    data = document() | dict(approval_id="new", signed_at=later.isoformat(), valid_until=updated["valid_until"],
                             current_step=2, cap_record_digest=cap.digest)
    other = guard(tmp_path, now=later, config=(raw, parse(data, cap_record=cap, now=later)))
    result = other.recover(facts=snapshot(later, nav=950), recovery=recovery(
        approval_id="new", max_loss_reapproval="new-owner-step"))
    assert result.state.max_loss_latched_at == later and result.state.approval_id == "approval-a"


@pytest.mark.parametrize("conflict", ["unreconciled", "baseline", "first_day", "both"])
def test_loss_recalculation_keeps_exposure_conflicts_and_daily_locks(tmp_path, conflict):
    risk = guard(tmp_path, initialize=True)
    facts = snapshot()
    if conflict == "unreconciled":
        facts = replace(facts, exposure=replace(facts.exposure, reconciled=False))
    elif conflict in ("baseline", "both"):
        facts = snapshot(nav=980, start=980, first_day=conflict == "baseline")
    else:
        facts = snapshot(first_day=False)
    assert REVIEW in risk.observe_pilot_risk(facts=facts).reasons
    other = guard(tmp_path)
    assert other.read_state().review_required
    result = other.observe_pilot_risk(facts=snapshot())
    if conflict == "unreconciled":
        assert result.reasons == (REVIEW,)
        other = guard(tmp_path, now=NOW + timedelta(seconds=1))
        assert not other.recover(facts=snapshot(), recovery=reviewed(other)).reasons
    else:
        assert result.reasons == ((DAILY,) if conflict in ("baseline", "both") else ())


@pytest.mark.parametrize("field", ["account_id", "account_key"])
def test_foreign_snapshot_cannot_latch_target_losses(tmp_path, field):
    risk = guard(tmp_path, initialize=True)
    facts = snapshot(nav=950)
    foreign = replace(facts, exposure=replace(facts.exposure, **{field: "other"}))
    result = risk.observe_pilot_risk(facts=foreign)
    assert "ACCOUNT_MISMATCH" in result.reasons and REVIEW in result.reasons
    state = guard(tmp_path).read_state()
    assert state.review_required and not state.max_loss_latched_at and not state.daily_latched_at


@pytest.mark.parametrize("mode", ["observe", "recover", "same_id"])
def test_new_approval_cannot_mask_accepted_daily_loss(tmp_path, mode):
    guard(tmp_path, initialize=True)
    later = NOW + timedelta(seconds=10)
    config = approval(max_daily_loss_usd="40") if mode == "same_id" else approval(
        2, later.isoformat(), "new", max_daily_loss_usd="40")
    other = guard(tmp_path, now=later, config=config)
    facts = snapshot(later, nav=980)
    if mode == "recover":
        result = other.recover(facts=facts, recovery=recovery(
            approval_id="new", max_loss_reapproval="new-owner-step"))
    else:
        result = other.observe_pilot_risk(facts=facts)
    assert DAILY in result.reasons
    assert result.state.max_daily_loss_usd == 20
    assert guard(tmp_path).read_state().daily_latched_at == later
    with pytest.raises(PilotCapRejected, match=DAILY):
        other.reserve_order(ORDER, facts=snapshot(later))


def test_matching_loss_signal_precedes_unreconciled_exposure(tmp_path):
    risk = guard(tmp_path, initialize=True)
    facts = snapshot(nav=950)
    facts = replace(facts, exposure=replace(facts.exposure, reconciled=False))
    assert risk.observe_pilot_risk(facts=facts).reasons == (MAX, DAILY, REVIEW)
    assert guard(tmp_path).observe_pilot_risk(facts=snapshot()).reasons == (MAX, DAILY, REVIEW)


@pytest.mark.parametrize("outage", ["once", "persistent"])
def test_failed_first_read_checks_original_loss_limits(tmp_path, outage):
    import json
    from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

    guard(tmp_path, initialize=True)
    later = NOW + timedelta(seconds=10)
    raw, limits = approval(2, later.isoformat(), "new", max_daily_loss_usd="60")
    updated = json.loads(raw)
    updated["steps"][-1]["max_loss"] = "100"
    raw = json.dumps(updated)
    config = raw, replace(limits, cap_record=parse_pilot_cap_record(raw))
    store = FilePilotCapStateStore(tmp_path / "cap")
    load = store.load

    def unavailable():
        if outage == "once":
            store.load = load
        raise OSError()

    store.load = unavailable
    other = guard(tmp_path, now=later, store=store, config=config)
    with pytest.raises(PilotCapRejected, match="STATE_UNAVAILABLE"):
        other.observe_pilot_risk(facts=snapshot(later, nav=950))
    original = guard(tmp_path, now=later)
    state = original.read_state()
    assert state.daily_latched_at == state.max_loss_latched_at == later
    assert state.review_required and state.approval_id == "approval-a"
    original = guard(tmp_path, now=later + timedelta(seconds=1))
    assert original.recover(facts=snapshot(later), recovery=reviewed(original)).reasons == (MAX, DAILY)
    with pytest.raises(PilotCapRejected, match=MAX):
        original.reserve_order(ORDER, facts=snapshot(later))


@pytest.mark.parametrize("failure", ["exposure", "approval", "fills"])
def test_initialization_preserves_losses_before_validation(tmp_path, failure):
    raw, limits = approval()
    risk = guard(tmp_path, config=(None if failure == "approval" else raw, limits))
    facts = snapshot(nav=950)
    if failure == "exposure":
        facts = replace(facts, exposure=replace(facts.exposure, reconciled=False))
    if failure == "fills":
        facts = replace(facts, exposure=replace(facts.exposure, filled_turnover_usd=D(1)))
    with pytest.raises(PilotCapRejected, match=REVIEW):
        risk.initialize(approval_id="approval-a", facts=facts)
    assert risk.session.read_state()["pilot_stops"]
    other = guard(tmp_path)
    assert other.initialize(approval_id="approval-a", facts=snapshot()).reasons == (MAX, DAILY, REVIEW)
    with pytest.raises(PilotCapRejected, match=MAX):
        other.reserve_order(ORDER, facts=snapshot())


def test_concurrent_initialization_preserves_losses_at_accepted_limits(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, store=store, config=approval(max_daily_loss_usd="60"))
    load = store.load

    def initialize_before_read():
        monkeypatch.setattr(store, "load", load)
        guard(tmp_path, initialize=True)
        return load()

    monkeypatch.setattr(store, "load", initialize_before_read)
    facts = snapshot(nav=950, pnl=-50)
    facts = replace(facts, exposure=replace(facts.exposure, reconciled=False))
    with pytest.raises(PilotCapRejected, match="PILOT_APPROVAL_INVALID"):
        risk.initialize(approval_id="approval-a", facts=facts)
    other = guard(tmp_path, now=NOW + timedelta(seconds=1))
    state = other.read_state()
    assert state.max_daily_loss_usd == 20 and state.review_required
    assert state.daily_latched_at == state.max_loss_latched_at == NOW
    assert other.recover(facts=snapshot(), recovery=reviewed(other)).reasons == (MAX, DAILY)
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match=MAX):
        port(other, delegate).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("nav, exposure_nav", [(950, 949), (1000, 950), (950, 1000)])
def test_initial_nav_conflict_preserves_worse_loss_through_gap_review(tmp_path, nav, exposure_nav):
    risk = guard(tmp_path)
    facts = snapshot(nav=nav)
    facts = replace(facts, exposure=replace(facts.exposure, nav_usd=D(exposure_nav), reconciled=False))
    with pytest.raises(PilotCapRejected, match=REVIEW):
        risk.initialize(approval_id="approval-a", facts=facts)
    loss = D(1000 - min(nav, exposure_nav))
    assert risk.session.read_state()["pilot_stops"][-1][-1] == (loss, loss)
    other = guard(tmp_path, now=NOW + timedelta(seconds=1))
    expected = (MAX, DAILY, REVIEW, EVIDENCE)
    assert other.initialize(approval_id="approval-a", facts=snapshot()).reasons == expected
    assert other.recover(facts=snapshot(), recovery=reviewed(other)).reasons == (MAX, DAILY)
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match=MAX):
        port(other, delegate).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


def test_initial_pnl_conflict_survives_daily_recovery(tmp_path):
    risk = guard(tmp_path)
    nav = D("950.01")
    facts = snapshot(nav=nav, pnl=D("-49.99"))
    facts = replace(facts, account=replace(facts.account, realized_pnl=D(-50)))
    with pytest.raises(PilotCapRejected, match=REVIEW):
        risk.initialize(approval_id="approval-a", facts=facts)
    stop, = risk.session.read_state()["pilot_stops"]
    assert stop[-1][1] == D(50)
    assert stop[4] is True

    restarted = guard(tmp_path)
    assert restarted.initialize(approval_id="approval-a", facts=snapshot()).reasons == (MAX, DAILY, REVIEW, EVIDENCE)
    later = NOW + timedelta(seconds=1)
    restarted = guard(tmp_path, now=later)
    assert restarted.read_state().last_gap_at is None
    assert restarted.recover(facts=snapshot(later), recovery=recovery()).reasons == (MAX, DAILY)
    other = guard(tmp_path, now=LATER)
    today = snapshot(LATER, start=nav)
    other.record_observation_gap()
    other = guard(tmp_path, now=LATER + timedelta(seconds=1))
    proof = reviewed(other, previous_close_nav_usd=nav, daily_loss_recovery="next-day-review")
    assert other.recover(facts=today, recovery=proof).reasons == (MAX,)
    assert other.read_state().max_loss_latched_at == NOW
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match=MAX):
        port(other, delegate, lambda order: today).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


def test_second_day_pnl_conflict_survives_gap_review(tmp_path):
    guard(tmp_path, initialize=True)
    nav = D("950.01")
    guard(tmp_path, now=LATER).record_observation_gap()
    now = LATER + timedelta(seconds=1)
    risk = guard(tmp_path, now=now)
    facts = snapshot(now, start=nav, nav=nav, pnl=D("-49.99"))
    assert not risk.recover(facts=facts, recovery=reviewed(risk, previous_close_nav_usd=nav)).reasons
    conflict = replace(facts, account=replace(facts.account, unrealized_pnl=D("-0.01")))
    assert risk.observe_pilot_risk(facts=conflict).reasons == (MAX, REVIEW, EVIDENCE)

    later = now + timedelta(seconds=1)
    other = guard(tmp_path, now=later)
    assert other.read_state().max_loss_latched_at == now
    rebound = snapshot(later, start=nav)
    proof = recovery(previous_trade_date=LATER.date(), previous_watermark=now, gap_reconciled=True)
    assert other.recover(facts=conflict, recovery=proof).reasons == (MAX, REVIEW, EVIDENCE)
    assert other.observe_pilot_risk(facts=rebound).reasons == (MAX,)
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match=MAX):
        port(other, delegate, lambda order: rebound).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("nav, loss_pnl, account_pnl", [
    ("950.01", "-50", "-49.99"),
    ("950.01", "-50", "NaN"),
    ("950.01", "NaN", "-50"),
    ("950", "NaN", "NaN"),
])
def test_pnl_conflict_keeps_each_valid_loss_source(tmp_path, nav, loss_pnl, account_pnl):
    risk = guard(tmp_path, initialize=True)
    facts = snapshot(nav=D(nav), pnl=D(loss_pnl))
    facts = replace(facts, account=replace(facts.account, realized_pnl=D(account_pnl)))
    result = risk.observe_pilot_risk(facts=facts)
    assert result.reasons[:3] == (MAX, DAILY, REVIEW)
    assert guard(tmp_path).read_state().max_loss_latched_at == NOW


def _second_day(tmp_path, start):
    guard(tmp_path, initialize=True)
    guard(tmp_path, now=LATER).record_observation_gap()
    now = LATER + timedelta(seconds=1)
    risk = guard(tmp_path, now=now)
    proof = reviewed(risk, previous_close_nav_usd=start)
    assert not risk.recover(facts=snapshot(now, start=start, nav=start), recovery=proof).reasons
    return risk, now


_SOURCES = ("hit", "below", "nan", "missing")


@pytest.mark.parametrize("start,nav,pnl,daily", [
    pytest.param("1000", "980.01", "-19.99", "19.99", id="initial-daily"),
    pytest.param("990", "970.01", "-29.99", "19.99", id="second-daily"),
    pytest.param("1000", "950.01", "-49.99", "49.99", id="initial-cumulative"),
    pytest.param("950.01", "950.01", "-49.99", "0", id="second-cumulative"),
])
@pytest.mark.parametrize("exposure_nav", _SOURCES)
@pytest.mark.parametrize("loss_nav", _SOURCES)
@pytest.mark.parametrize("loss_pnl", _SOURCES)
@pytest.mark.parametrize("account_pnl", _SOURCES)
def test_loss_evidence_matrix(tmp_path, start, nav, pnl, daily, exposure_nav, loss_nav, loss_pnl, account_pnl):
    def value(source, below):
        return {"hit": D(below) - D("0.01"), "below": D(below), "nan": D("NaN"), "missing": None}[source]

    initial = start == "1000"
    risk, now = (guard(tmp_path), NOW) if initial else _second_day(tmp_path, D(start))
    facts = snapshot(now, start=start)
    facts = replace(
        facts, exposure=replace(facts.exposure, nav_usd=value(exposure_nav, nav)),
        loss=replace(facts.loss, nav_usd=value(loss_nav, nav), realized_pnl_since_start=value(loss_pnl, pnl)),
        account=replace(facts.account, realized_pnl=value(account_pnl, pnl)),
    )
    sources = {exposure_nav, loss_nav, loss_pnl, account_pnl}
    disputed = bool(sources & {"nan", "missing"}) or exposure_nav != loss_nav or loss_pnl != account_pnl
    extra = D("0.01") if "hit" in sources else D(0)
    amounts = (D(daily) + extra, -D(pnl) + extra) if sources & {"hit", "below"} else None
    daily_hit = amounts is not None and amounts[0] >= 20
    cumulative_hit = amounts is not None and amounts[1] >= 50

    if initial and disputed:
        with pytest.raises(PilotCapRejected, match=REVIEW):
            risk.initialize(approval_id="approval-a", facts=facts)
        stop, = risk.session.read_state()["pilot_stops"]
        assert stop[3:] == (daily_hit, cumulative_hit, amounts)
        result = guard(tmp_path).initialize(approval_id="approval-a", facts=snapshot())
    elif initial:
        result = risk.initialize(approval_id="approval-a", facts=facts)
    else:
        result = risk.observe_pilot_risk(facts=facts)
    assert (REVIEW in result.reasons) == disputed
    assert (DAILY in result.reasons) == daily_hit
    assert (MAX in result.reasons) == cumulative_hit

    other = guard(tmp_path, now=now)
    state = other.read_state()
    assert state.review_required == disputed
    assert state.loss_evidence_reason == (EVIDENCE if disputed else None)
    assert state.loss_evidence_stopped_at == (now if disputed else None)
    assert state.daily_latched_at == (now if daily_hit else None)
    assert state.max_loss_latched_at == (now if cumulative_hit else None)
    delegate = Mock()
    if disputed:
        with pytest.raises(PilotCapRejected, match=REVIEW):
            port(other, delegate, lambda order: facts).submit_order(ORDER)
    if disputed or daily_hit or cumulative_hit:
        other.record_observation_gap()
        later = now + timedelta(seconds=1)
        other = guard(tmp_path, now=later)
        rebound = snapshot(later, start=start)
        proof = reviewed(other, previous_trade_date=now.date())
        if disputed:
            result = other.recover(facts=facts, recovery=proof)
            assert result.state.review_required and result.state.loss_evidence_stopped_at == now
            assert EVIDENCE in result.reasons
            later += timedelta(seconds=1)
            other = guard(tmp_path, now=later)
            proof = reviewed(other, previous_trade_date=now.date())
        result = other.recover(facts=rebound, recovery=proof)
        assert not result.state.review_required and result.state.loss_evidence_stopped_at is None
        assert EVIDENCE not in result.reasons
        assert (DAILY in result.reasons) == daily_hit
        assert (MAX in result.reasons) == cumulative_hit
        if daily_hit or cumulative_hit:
            with pytest.raises(PilotCapRejected, match=MAX if cumulative_hit else DAILY):
                port(other, delegate, lambda order: rebound).submit_order(ORDER)
        else:
            assert not result.reasons
    delegate.submit_order.assert_not_called()

    if not (initial and disputed):
        # Exercise the same evidence through the journal when the cap is unreadable.
        store = Mock()
        store.load.side_effect = OSError()
        offline = guard(tmp_path, now=now, store=store)
        with pytest.raises(PilotCapRejected, match="STATE_UNAVAILABLE"):
            if initial:
                offline.initialize(approval_id="approval-a", facts=facts)
            else:
                offline.observe_pilot_risk(facts=facts)
        assert offline.session.read_state()["pilot_stops"][-1][3:] == (daily_hit, cumulative_hit, amounts)


def test_all_invalid_sources_preserve_existing_locks(tmp_path):
    risk = guard(tmp_path, initialize=True)
    risk.observe_pilot_risk(facts=snapshot(nav=950))
    facts = snapshot(nav=D("NaN"), pnl=D("NaN"))
    assert risk.observe_pilot_risk(facts=facts).reasons[:3] == (MAX, DAILY, REVIEW)
    state = guard(tmp_path).read_state()
    assert state.review_required and state.daily_latched_at == state.max_loss_latched_at == NOW


def test_second_day_component_loss_excludes_previous_and_current_flows(tmp_path):
    risk, now = _second_day(tmp_path, D(990))
    # Prior P&L = 990 - 1000 - (15 - 5) = -20. Today's P&L = -40 - (-20).
    facts = snapshot(now, start=990, nav=D("975.01"), pnl=-40, pilot_net_flow_usd=D(15), day_net_flow_usd=D(5))
    assert risk.observe_pilot_risk(facts=facts).reasons == (DAILY,)
    assert guard(tmp_path, now=now).read_state().daily_latched_at == now


@pytest.mark.parametrize("start,nav,day_flow,pilot_flow,daily,cumulative", [
    (1000, 950, None, 0, 50, 50),
    (1000, 950, 1, 0, 51, 50),
    (990, 970, 0, None, 20, 30),
    (990, 950, D("NaN"), 0, None, 50),
    (990, 950, 0, None, 40, 50),
])
def test_partial_flows_keep_provable_losses(tmp_path, start, nav, day_flow, pilot_flow, daily, cumulative):
    initial = start == 1000
    risk, now = (guard(tmp_path), NOW) if initial else _second_day(tmp_path, D(start))
    facts = snapshot(now, start=start, nav=nav, day_net_flow_usd=day_flow, pilot_net_flow_usd=pilot_flow)
    delegate = Mock()
    if initial:
        with pytest.raises(PilotCapRejected, match=REVIEW):
            risk.initialize(approval_id="approval-a", facts=facts)
        stop, = risk.session.read_state()["pilot_stops"]
        assert stop[-1] == (daily, cumulative)
        risk.initialize(approval_id="approval-a", facts=snapshot())
    else:
        with pytest.raises(PilotCapRejected, match=REVIEW):
            port(risk, delegate, lambda order: facts).submit_order(ORDER)
    later = now + timedelta(seconds=1)
    other = guard(tmp_path, now=later)
    state = other.read_state()
    assert state.daily_latched_at == (now if daily is not None else None)
    assert state.max_loss_latched_at == (now if cumulative >= 50 else None)
    assert state.loss_evidence_stopped_at == now and state.loss_evidence_reason == EVIDENCE
    clean = snapshot(later, start=start)
    result = other.observe_pilot_risk(facts=clean)
    assert EVIDENCE not in result.reasons
    assert (DAILY in result.reasons) == (daily is not None)
    assert (MAX in result.reasons) == (cumulative >= 50)
    with pytest.raises(PilotCapRejected, match=MAX if cumulative >= 50 else DAILY):
        port(other, delegate, lambda order: clean).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("offline", [False, True])
def test_confirmed_baseline_prevents_hidden_daily_loss(tmp_path, offline):
    risk, now = _second_day(tmp_path, D(990))
    facts = snapshot(now, start=970, nav=970, pnl=-30)
    if offline:
        store = Mock()
        store.load.side_effect = OSError()
        risk = guard(tmp_path, now=now, store=store)
    delegate = Mock()
    with pytest.raises(PilotCapRejected):
        port(risk, delegate, lambda order: facts).submit_order(ORDER)
    later = now + timedelta(seconds=1)
    other = guard(tmp_path, now=later)
    state = other.read_state()
    assert state.day_start_nav_usd == 990 and state.daily_latched_at == now
    assert state.loss_evidence_stopped_at == now
    clean = snapshot(later, start=990)
    result = other.observe_pilot_risk(facts=clean)
    assert DAILY in result.reasons and EVIDENCE not in result.reasons
    assert (REVIEW in result.reasons) == offline
    with pytest.raises(PilotCapRejected, match=DAILY):
        port(other, delegate, lambda order: clean).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("start,nav,pnl,pending,new", [
    (1000, "981.01", "-19", "0.60", "0.40"),
    (990, "971.01", "-29", "0.60", "0.40"),
    (1000, "980.02", "-19.99", "0", "0.01"),
])
def test_max_daily_loss_plus_costs_refuses_only_this_order(tmp_path, start, nav, pnl, pending, new):
    risk, now = (guard(tmp_path, initialize=True), NOW) if start == 1000 else _second_day(tmp_path, D(start))
    facts = snapshot(now, start=start, nav=D(nav), pnl=D(pnl), pending_costs_usd=D(pending), new_costs_usd=D(new))
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match=FEE_LIMIT):
        port(risk, delegate, lambda order: facts).submit_order(ORDER)
    state = risk.read_state()
    assert not state.daily_latched_at and not state.max_loss_latched_at and not state.review_required
    assert not state.loss_evidence_stopped_at and not state.pending
    risk.record_observation_gap()
    other = guard(tmp_path, now=now + timedelta(seconds=1))
    clean = snapshot(now, start=start)
    assert not other.recover(facts=clean, recovery=reviewed(other, previous_trade_date=now.date())).reasons
    with pytest.raises(PilotCapRejected, match=FEE_LIMIT):
        port(other, delegate, lambda order: facts).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("entry", ["observe", "recover"])
@pytest.mark.parametrize("issue", ["daily", "both", "baseline", "first_day", "missing", "pnl", "time", "account"])
def test_evidence_recovery_rechecks_all_sources_before_clearing(tmp_path, issue, entry):
    risk, now = _second_day(tmp_path, D(990))
    assert EVIDENCE in risk.observe_pilot_risk(facts=snapshot(now, start=990, day_net_flow_usd=None)).reasons
    later = now + timedelta(seconds=1)
    other = guard(tmp_path, now=later)
    facts = snapshot(later, start=990)
    if issue in ("daily", "both"):
        facts = snapshot(later, start=990, nav=970 if issue == "daily" else 950)
    elif issue == "baseline":
        facts = snapshot(later, start=970, nav=970)
    elif issue == "first_day":
        facts = snapshot(later, start=990, first_day=True)
    elif issue == "missing":
        facts = replace(facts, loss=replace(facts.loss, day_start_nav_usd=None))
    elif issue == "pnl":
        facts = snapshot(later, start=990, pnl=D("-0.02"))
    elif issue == "time":
        facts = replace(facts, account=replace(facts.account, observed_at=now))
    else:
        facts = replace(facts, exposure=replace(facts.exposure, account_id="other"))
    proof = recovery(previous_trade_date=now.date(), previous_watermark=now, gap_reconciled=True)
    result = other.recover(facts=facts, recovery=proof) if entry == "recover" else other.observe_pilot_risk(facts=facts)
    assert EVIDENCE in result.reasons
    state = guard(tmp_path, now=later).read_state()
    assert state.loss_evidence_stopped_at == now and state.loss_evidence_reason == EVIDENCE
    assert (state.daily_latched_at == later) == (issue in ("daily", "both", "baseline"))
    assert (state.max_loss_latched_at == later) == (issue == "both")
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match=EVIDENCE):
        port(other, delegate, lambda order: facts).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("day_flow,pilot_flow,pnl,expected", [
    (None, 0, -50, (None, D(50))),
    (0, None, D("NaN"), (D(40), None)),
])
def test_partial_losses_replayed_from_fallback(tmp_path, day_flow, pilot_flow, pnl, expected):
    _, now = _second_day(tmp_path, D(990))
    store = Mock()
    store.load.side_effect = OSError()
    offline = guard(tmp_path, now=now, store=store)
    facts = snapshot(now, start=990, nav=950, pnl=pnl, day_net_flow_usd=day_flow, pilot_net_flow_usd=pilot_flow)
    with pytest.raises(PilotCapRejected, match="STATE_UNAVAILABLE"):
        offline.observe_pilot_risk(facts=facts)
    stop, = offline.session.read_state()["pilot_stops"]
    assert stop[-1] == expected
    other = guard(tmp_path, now=now + timedelta(seconds=1))
    result = other.recover(facts=snapshot(now, start=990), recovery=reviewed(other, previous_trade_date=now.date()))
    assert EVIDENCE not in result.reasons
    assert result.state.daily_latched_at == (now if expected[0] else None)
    assert result.state.max_loss_latched_at == (now if expected[1] else None)


@pytest.mark.parametrize("offline", [False, True])
def test_high_unconfirmed_baseline_stops_without_spurious_daily_latch(tmp_path, offline):
    risk, now = _second_day(tmp_path, D(990))
    if offline:
        store = Mock()
        store.load.side_effect = OSError()
        risk = guard(tmp_path, now=now, store=store)
    with pytest.raises(PilotCapRejected):
        risk.reserve_order(ORDER, facts=snapshot(now, start=1010, nav=990))
    state = guard(tmp_path, now=now).read_state()
    assert state.loss_evidence_stopped_at == now and not state.daily_latched_at


def test_v2_evidence_fields_must_be_present_together(tmp_path):
    import json
    from quant_platform_kit.risk.pilot_live_cap import seal_document

    risk = guard(tmp_path, initialize=True)
    store = FilePilotCapStateStore(tmp_path / "cap")
    document, version = store.load()
    body = json.loads(json.loads(document)["body"])
    del body["loss_evidence_reason"]
    assert store.compare_and_set(seal_document(body), version)
    with pytest.raises(PilotCapRejected, match="STATE_INVALID"):
        risk.read_state()
    del body["loss_evidence_stopped_at"]
    assert store.compare_and_set(seal_document(body), store.load()[1])
    assert not risk.read_state().loss_evidence_stopped_at
    assert EVIDENCE in risk.observe_pilot_risk(facts=snapshot(day_net_flow_usd=None)).reasons
    assert guard(tmp_path).read_state().loss_evidence_reason == EVIDENCE


@pytest.mark.parametrize("entry", ["observe", "reserve", "recover"])
@pytest.mark.parametrize("bad", [
    snapshot(day_net_flow_usd=None), snapshot(pnl=D("-0.02")), snapshot(first_day=False),
    snapshot(start=999), snapshot(nav_usd=None), snapshot(realized_pnl_since_start=D("NaN")),
])
def test_clean_snapshot_automatically_resumes_orders(tmp_path, entry, bad):
    risk = guard(tmp_path, initialize=True)
    assert EVIDENCE in risk.observe_pilot_risk(facts=bad).reasons
    later = NOW + timedelta(seconds=1)
    other = guard(tmp_path, now=later)
    assert other.read_state().loss_evidence_stopped_at == NOW
    clean = snapshot(later, nav=999, pnl=D("-1.01"))
    if entry == "observe":
        assert not other.observe_pilot_risk(facts=clean).reasons
    elif entry == "recover":
        assert not other.recover(facts=clean, recovery=recovery()).reasons
    delegate = Mock()
    delegate.submit_order.return_value = report("rejected")
    port(other, delegate, lambda order: clean).submit_order(ORDER)
    delegate.submit_order.assert_called_once()
    state = guard(tmp_path).read_state()
    assert state.loss_evidence_stopped_at is None and state.loss_evidence_reason is None
    assert not state.review_required


@pytest.mark.parametrize("gap_first", [True, False])
def test_evidence_recalculation_preserves_independent_gap(tmp_path, gap_first):
    risk = guard(tmp_path, initialize=True)
    if gap_first:
        risk.record_observation_gap()
    bad = snapshot(day_net_flow_usd=None)
    assert EVIDENCE in risk.observe_pilot_risk(facts=bad).reasons
    if not gap_first:
        risk.record_observation_gap()
    later = NOW + timedelta(seconds=1)
    other = guard(tmp_path, now=later)
    assert EVIDENCE in other.recover(facts=bad, recovery=reviewed(other)).reasons
    assert other.observe_pilot_risk(facts=snapshot(later)).reasons == (REVIEW,)
    assert other.read_state().review_required
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match=REVIEW):
        port(other, delegate, lambda order: snapshot(later)).submit_order(ORDER)
    delegate.submit_order.assert_not_called()


@pytest.mark.parametrize("failure", ["conflict", "before", "after", "readback", "unchanged"])
def test_evidence_clear_requires_confirmed_cas(tmp_path, failure):
    import json

    store = FilePilotCapStateStore(tmp_path / "cap")
    risk = guard(tmp_path, initialize=True, store=store)
    assert EVIDENCE in risk.observe_pilot_risk(facts=snapshot(day_net_flow_usd=None)).reasons
    save, load = store.compare_and_set, store.load
    proposed = []

    def write(document, version):
        if marker_write(document):
            return save(document, version)
        proposed.append(json.loads(json.loads(document)["body"]))
        store.compare_and_set = save
        if failure == "conflict":
            return False
        if failure == "before":
            raise OSError()
        if failure == "unchanged":
            return True
        assert save(document, version)
        if failure == "after":
            raise TimeoutError()

        def unreadable():
            store.load = load
            raise OSError()

        store.load = unreadable
        return True

    store.compare_and_set = write
    delegate = Mock()
    with pytest.raises(PilotCapRejected):
        port(risk, delegate).submit_order(ORDER)
    assert len(proposed) == 1 and proposed[0]["loss_evidence_stopped_at"] is None
    assert proposed[0]["pending"]
    delegate.submit_order.assert_not_called()
    assert not risk.session.read_state()["attempts"]
    assert guard(tmp_path).read_state().loss_evidence_reason == EVIDENCE


@pytest.mark.parametrize("case", ["clean", "breach", "stale", "write_failure"])
def test_bound_recheck_requires_clean_evidence_and_preserves_reservation(tmp_path, case):
    from pilot_reservation_support import prepare

    store = FilePilotCapStateStore(tmp_path / "cap")
    clock = [NOW]
    risk = guard(tmp_path, initialize=True, store=store, now=lambda: clock[0])
    item, grant = prepare(risk)
    clock[0] += timedelta(seconds=1)
    bad = snapshot(clock[0], day_net_flow_usd=None)
    assert EVIDENCE in risk.observe_pilot_risk(facts=bad).reasons
    if case == "write_failure":
        store.compare_and_set = Mock(side_effect=OSError())
    facts = snapshot(NOW if case == "stale" else clock[0], nav=980 if case == "breach" else 1000)
    delegate = Mock()
    delegate.submit_order.return_value = report("rejected")

    def submit():
        risk.require_bound(reservation_id=item.reservation_id, grant=grant, facts=facts)
        return delegate.submit_order(ORDER)

    if case == "clean":
        risk.session.dispatch(grant, ORDER, submit)
        delegate.submit_order.assert_called_once()
    else:
        with pytest.raises(PilotCapRejected):
            risk.session.dispatch(grant, ORDER, submit)
        delegate.submit_order.assert_not_called()
    state = guard(tmp_path).read_state()
    assert state.pending[0].attempt_id == grant.attempt_id
    assert (state.loss_evidence_reason == EVIDENCE) == (case != "clean")
    assert (state.daily_latched_at == clock[0]) == (case == "breach")
    if case == "write_failure":
        assert risk.session.read_state()["pilot_stops"]


def test_clean_recalculation_preserves_projected_fee_refusal(tmp_path):
    risk = guard(tmp_path, initialize=True)
    assert EVIDENCE in risk.observe_pilot_risk(facts=snapshot(day_net_flow_usd=None)).reasons
    with pytest.raises(PilotCapRejected, match=FEE_LIMIT):
        risk.reserve_order(ORDER, facts=snapshot(nav=981, new_costs_usd=D(1)))
    state = guard(tmp_path).read_state()
    assert not state.loss_evidence_stopped_at and not state.daily_latched_at and not state.pending
    assert risk.reserve_order(ORDER, facts=snapshot(nav=981))


def test_clean_recalculation_latches_component_loss_at_tolerance_boundary(tmp_path):
    risk, now = _second_day(tmp_path, D("950.01"))
    assert EVIDENCE in risk.observe_pilot_risk(facts=snapshot(now, start="950.01", pilot_net_flow_usd=None)).reasons
    facts = snapshot(now, start="950.01", nav=D("950.01"), pnl=-50)
    delegate = Mock()
    with pytest.raises(PilotCapRejected, match=MAX):
        port(risk, delegate, lambda order: facts).submit_order(ORDER)
    delegate.submit_order.assert_not_called()
    state = guard(tmp_path, now=now).read_state()
    assert state.max_loss_latched_at == state.loss_evidence_stopped_at == now
    assert not state.daily_latched_at and not state.pending


@pytest.mark.parametrize("case,expected", [
    ("missing_flow", (MAX, DAILY, REVIEW, EVIDENCE)),
    ("actual", (DAILY,)),
    ("fees", (FEE_LIMIT,)),
])
def test_bound_rechecks_new_loss_facts_without_prior_stop(tmp_path, case, expected):
    clock = [NOW]
    risk = guard(tmp_path, initialize=True, now=lambda: clock[0])
    initial = snapshot(nav=D("980.50"), new_costs_usd=D("0.25"))
    item = risk.reserve_order(ORDER, facts=initial)
    assert item.order.notional_bound == 100
    grant = risk.session.reserve(ORDER, new_risk=True)
    risk.bind_submission(reservation_id=item.reservation_id, grant=grant)
    assert risk.read_state().loss_evidence_stopped_at is None

    clock[0] += timedelta(seconds=1)
    facts = {
        "missing_flow": snapshot(clock[0], nav=940, day_net_flow_usd=None),
        "actual": snapshot(clock[0], nav=980),
        "fees": snapshot(clock[0], nav=D("980.50"), new_costs_usd=D("1.00")),
    }[case]
    delegate = Mock()
    delegate.submit_order.return_value = report("rejected")

    def submit():
        risk.require_bound(reservation_id=item.reservation_id, grant=grant, facts=facts)
        return delegate.submit_order(ORDER)

    with pytest.raises(PilotCapRejected) as exc:
        risk.session.dispatch(grant, ORDER, submit)
    delegate.submit_order.assert_not_called()
    assert exc.value.reasons[:len(expected)] == expected
    state = guard(tmp_path).read_state()
    assert state.pending == (replace(item, attempt_id=grant.attempt_id),)
    assert state.daily_latched_at == (clock[0] if DAILY in expected else None)
    assert state.max_loss_latched_at == (clock[0] if MAX in expected else None)
    assert state.loss_evidence_stopped_at == (clock[0] if EVIDENCE in expected else None)


@pytest.mark.parametrize("stopped", [False, True])
def test_evidence_stop_rolls_over_after_close_review(tmp_path, stopped):
    risk = guard(tmp_path, initialize=True)
    if stopped:
        assert EVIDENCE in risk.observe_pilot_risk(facts=snapshot(day_net_flow_usd=None)).reasons
    today = snapshot(LATER)
    other = guard(tmp_path, now=LATER)
    # The overnight interval must be reconciled against its persisted version.
    first = other.recover(facts=today, recovery=recovery(previous_close_nav_usd=D(1000)))
    assert REVIEW in first.reasons and first.state.trade_date == NOW.date()
    other = guard(tmp_path, now=LATER + timedelta(seconds=1))
    proof = reviewed(other, previous_close_nav_usd=D(1000))
    result = other.recover(facts=today, recovery=proof)
    assert not result.reasons
    state = guard(tmp_path).read_state()
    assert state.trade_date == LATER.date() and state.day_start_nav_usd == 1000
    assert not state.first_day and not state.review_required and state.loss_evidence_stopped_at is None
    delegate = Mock()
    delegate.submit_order.return_value = report("rejected")
    port(other, delegate, lambda order: today).submit_order(ORDER)
    delegate.submit_order.assert_called_once()


@pytest.mark.parametrize("nav,close,expected", [
    (970, 990, DAILY), (950, 960, MAX), (1000, 999, REVIEW),
])
def test_evidence_rollover_requires_matching_close_and_rechecks_losses(tmp_path, nav, close, expected):
    risk = guard(tmp_path, initialize=True)
    assert EVIDENCE in risk.observe_pilot_risk(facts=snapshot(day_net_flow_usd=None)).reasons
    guard(tmp_path, now=LATER).record_observation_gap()
    now = LATER + timedelta(seconds=1)
    other = guard(tmp_path, now=now)
    today = snapshot(now, nav=nav, start=1000 if expected == REVIEW else close)
    result = other.recover(facts=today, recovery=reviewed(other, previous_close_nav_usd=D(close)))
    assert expected in result.reasons
    state = guard(tmp_path).read_state()
    assert state.loss_evidence_stopped_at == NOW
    assert state.daily_latched_on == (LATER.date() if expected == DAILY else None)
    assert state.max_loss_latched_at == (now if expected == MAX else None)
    if expected == REVIEW:
        assert state.trade_date == NOW.date()


@pytest.mark.parametrize("gap,seconds,coverage_start,processing_delay", [
    (None, 1, 0, 0), (None, 120, 0, 0),
    ("interruption", 181, 181, 0), ("interruption", 121, 0, 0), ("interruption", 1, 1, 0),
    ("interruption", 121, 0, 3), ("interruption", 60, 2, 3), (None, 120, 0, 3),
    ("observation", 1, 0, 0), ("storage", 1, 0, 0), ("exposure", 1, 0, 0),
])
def test_initial_evidence_only_resumes_without_gap_review(
    tmp_path, gap, seconds, coverage_start, processing_delay,
):
    risk = guard(tmp_path, now=NOW + timedelta(seconds=processing_delay))
    if gap == "observation":
        risk.record_observation_gap()
    if gap == "storage":
        store = Mock()
        store.load.side_effect = OSError()
        risk = guard(tmp_path, store=store)
    bad = snapshot(day_net_flow_usd=None)
    if gap == "exposure":
        bad = replace(bad, exposure=replace(bad.exposure, reconciled=False))
    with pytest.raises(PilotCapRejected, match=REVIEW):
        risk.initialize(approval_id="approval-a", facts=bad)
    later = NOW + timedelta(seconds=seconds)
    other = guard(tmp_path, now=later)
    clean = snapshot(later, since=NOW + timedelta(seconds=coverage_start))
    created = other.initialize(approval_id="approval-a", facts=clean)
    assert created.state.loss_evidence_stopped_at == NOW
    expected_gap = later if gap == "interruption" else NOW if gap else None
    assert created.state.last_gap_at == expected_gap
    other = guard(tmp_path, now=later)
    assert other.observe_pilot_risk(facts=clean).reasons == ((REVIEW,) if gap else ())
    state = other.read_state()
    assert state.loss_evidence_stopped_at is None and state.review_required == bool(gap)
    assert state.last_gap_at == expected_gap
    delegate = Mock()
    delegate.submit_order.return_value = report("rejected")
    if gap:
        with pytest.raises(PilotCapRejected, match=REVIEW):
            port(other, delegate, lambda order: clean).submit_order(ORDER)
        delegate.submit_order.assert_not_called()
    else:
        port(other, delegate, lambda order: clean).submit_order(ORDER)
        delegate.submit_order.assert_called_once()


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
