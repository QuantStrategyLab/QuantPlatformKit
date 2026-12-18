"""Explicit same-step Owner recovery against synthetic protected approvals."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import json

import pytest

from quant_platform_kit.common._pilot_approval import _execution_limits
from quant_platform_kit.common._pilot_observation_marker import MAX_MARKERS, Observation
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.common.pilot_reservations import PilotFill
from quant_platform_kit.risk.pilot_live_cap import _parse_state, pilot_cap_record_digest
from pilot_reservation_support import NOW, ORDER, guard, marker_write, recovery, snapshot
from test_pilot_cap_renewal import NEW, OLD, STEPS, config

AFTER = NOW + timedelta(seconds=5)
CAP = NEW | {"signed_at": AFTER.isoformat()}
PROOF = recovery(approval_id="successor", max_loss_reapproval="new-owner-step", predecessor_json=OLD)
MAX = "MAX_LOSS_REACHED"
DAILY = "PILOT_DAILY_LOSS_LATCHED"
INVALID = "PILOT_APPROVAL_INVALID"


def successor(**changes):
    return config(json.dumps(CAP), **({"approval_id": PROOF.approval_id} | changes))


@pytest.fixture
def locked(tmp_path):
    risk = guard(tmp_path, config=config(OLD), initialize=True)
    assert risk.observe_pilot_risk(facts=snapshot(nav=950)).reasons == (MAX, DAILY)
    return risk.read_state()


@pytest.mark.parametrize("lower", [False, True])
def test_only_approval_terms_and_cumulative_lock_change(tmp_path, lower):
    prior = guard(tmp_path, config=config(OLD), initialize=True)
    item = prior.reserve_order(ORDER, facts=snapshot())
    prior.observe_pilot_risk(facts=snapshot(nav=950, pnl=-51))
    before = prior.read_state()
    assert before.daily_latched_at == before.max_loss_latched_at == NOW
    assert before.review_required and before.loss_evidence_stopped_at and before.pending
    fill = PilotFill("fill-1", "settled", D(1), D(35))
    before = replace(before, fills=(fill,), filled_turnover_usd=D(35), last_gap_at=NOW,
                     pending_observations=(Observation("pending", NOW.date()),), blocked_days=(NOW.date(),))
    store = FilePilotCapStateStore(tmp_path / "cap")
    assert store.compare_and_set(before._dump(), store.load()[1])
    steps = [STEPS[0] | {"max_capital": "1000", "max_loss": "40"}] if lower else STEPS
    reduced = dict(max_order_notional_usd="90", max_daily_loss_usd="18", max_daily_turnover_usd="225",
                   max_positions=1, nominal_caps={"QLD": 0.2, "QQQ": 0.3},
                   max_position_usd_by_symbol={"QLD": "200", "QQQ": "300"}) if lower else {}
    raw, limits = config(json.dumps(CAP | {"steps": steps}), approval_id=PROOF.approval_id, **reduced)
    risk = guard(tmp_path, config=(raw, limits), now=AFTER)
    proof = replace(PROOF, predecessor_json=json.dumps(json.loads(OLD), sort_keys=True),
                    unsubmitted_reservation_ids=(item.reservation_id,), gap_reconciled=True,
                    reviewed_at=AFTER, previous_review_version=before.review_version,
                    previous_stop_sequence=before.stop_sequence)
    result = risk.recover(facts=snapshot(AFTER, fills=(fill,)), recovery=proof)
    cap = limits.cap_record
    expected = replace(_parse_state(before.guard), digest=cap.digest, max_loss=cap.max_loss,
                       signed_at=cap.signed_at, latched_at=None)
    assert result.state == replace(before, guard=expected.dump(), approval_id=limits.approval_id,
                                   max_daily_loss_usd=limits.max_daily_loss_usd,
                                   execution_limits=_execution_limits(limits))
    assert DAILY in result.reasons and MAX not in result.reasons
    assert risk._approved(result.state) and not prior._approved(result.state)
    assert store.load()[0] == result.state._dump()


@pytest.mark.parametrize("change", [
    {"steps": [STEPS[0] | {"max_capital": "1201"}, STEPS[1]]},
    {"steps": [STEPS[0] | {"max_loss": "51"}, STEPS[1]]},
    {"steps": [STEPS[0], STEPS[1] | {"max_capital": "1501"}]},
    {"steps": [STEPS[0], STEPS[1] | {"max_loss": "76"}]},
    {"steps": [*STEPS, STEPS[1] | {"step": 3}]},
    {"current_step": 2}, {"strategy_id": "another-strategy"}, {"replaces": "a" * 64},
    {"signed_at": NOW.isoformat()}, {"signed_at": (NOW - timedelta(seconds=1)).isoformat()},
])
def test_invalid_successor_cap(tmp_path, locked, change):
    candidate = config(json.dumps(CAP | change), approval_id=PROOF.approval_id)
    risk = guard(tmp_path, config=candidate, now=AFTER)
    result = risk.recover(facts=snapshot(AFTER), recovery=PROOF)
    assert INVALID in result.reasons and result.state == locked


@pytest.mark.parametrize("change", [
    {"approval_id": "approval-a"}, {"max_daily_loss_usd": "21"}, {"max_daily_turnover_usd": "301"},
    {"max_order_notional_usd": "101"}, {"max_positions": 3}, {"total_effective_exposure_cap": 1.3},
    {"max_position_usd_by_symbol": {"QLD": "301", "QQQ": "200"}},
    {"nominal_caps": {"QLD": 0.4, "QQQ": 0.2}}, {"pnl_tolerance_usd": "0.02"},
    {"max_facts_age_seconds": 31}, {"cash_reserve_usd": "1"}, {"allowed_quote_sources": ["other"]},
])
def test_reused_approval_or_relaxed_execution_limit(tmp_path, locked, change):
    candidate = successor(**change)
    proof = replace(PROOF, approval_id=candidate[1].approval_id)
    result = guard(tmp_path, config=candidate, now=AFTER).recover(facts=snapshot(AFTER), recovery=proof)
    assert INVALID in result.reasons and result.state == locked


def test_lowering_historical_nav_to_fit_lower_cap_refuses(tmp_path, locked):
    raw = json.dumps(CAP | {"steps": [STEPS[0] | {"max_capital": "999"}]})
    candidate = config(raw, initial_nav_usd="999", approval_id=PROOF.approval_id)
    with pytest.raises(PilotCapRejected, match=INVALID):
        guard(tmp_path, config=candidate, now=AFTER).recover(facts=snapshot(AFTER), recovery=PROOF)
    state = guard(tmp_path, config=config(OLD)).read_state()
    assert state.review_required and state.guard == locked.guard
    assert state.initial_nav_usd == locked.initial_nav_usd and state.approval_id == locked.approval_id


@pytest.mark.parametrize("proof", [
    replace(PROOF, max_loss_reapproval=None), replace(PROOF, max_loss_reapproval="wrong"),
    replace(PROOF, approval_id="wrong"), replace(PROOF, predecessor_json=None),
    replace(PROOF, predecessor_json="broken"), replace(PROOF, predecessor_json=json.dumps(NEW)),
])
def test_missing_or_wrong_proof_cannot_clear_loss(tmp_path, locked, proof):
    risk = guard(tmp_path, config=successor(), now=AFTER)
    result = risk.recover(facts=snapshot(AFTER), recovery=proof)
    assert MAX in result.reasons and result.state.guard == locked.guard


def test_predecessor_and_pinned_successor_must_both_verify(tmp_path, locked):
    other = json.dumps(json.loads(OLD) | {"signed_by": "other"})
    fork = json.dumps(CAP | {"replaces": pilot_cap_record_digest(other)})
    for candidate in (config(fork, approval_id=PROOF.approval_id), (fork, successor()[1])):
        risk = guard(tmp_path, config=candidate, now=AFTER)
        result = risk.recover(facts=snapshot(AFTER), recovery=replace(PROOF, predecessor_json=other))
        assert INVALID in result.reasons and result.state == locked


@pytest.mark.parametrize("facts,reason", [
    (snapshot(AFTER, nav=989), MAX),
    (snapshot(AFTER, nav=990), MAX),
    (snapshot(AFTER, nav=D("990.01"), pnl=-10), MAX),
    (snapshot(AFTER, nav=990, pnl=D("-9.99")), MAX),
    (snapshot(AFTER, nav=995), DAILY),
    (snapshot(AFTER, deployed=1100), "CAPITAL_EXCEEDED"),
])
def test_current_loss_and_capital_rechecked_against_tighter_terms(tmp_path, locked, facts, reason):
    raw = json.dumps(CAP | {"steps": [STEPS[0] | {"max_capital": "1000", "max_loss": "10"}]})
    candidate = config(raw, approval_id=PROOF.approval_id, max_daily_loss_usd="5" if reason == DAILY else "20")
    result = guard(tmp_path, config=candidate, now=AFTER).recover(facts=facts, recovery=PROOF)
    assert reason in result.reasons and result.state == locked


def test_same_step_requires_persisted_cumulative_lock(tmp_path):
    before = guard(tmp_path, config=config(OLD), initialize=True).read_state()
    risk = guard(tmp_path, config=successor(), now=AFTER)
    result = risk.recover(facts=snapshot(AFTER), recovery=PROOF)
    assert INVALID in result.reasons and result.state == before


def test_normal_cycle_and_renewal_do_not_reauthorize(tmp_path, locked):
    risk = guard(tmp_path, config=successor(), now=AFTER)
    assert MAX in risk.observe_pilot_risk(facts=snapshot(AFTER)).reasons
    with pytest.raises(PilotCapRejected, match=INVALID):
        risk.renew_cap(predecessor_json=OLD)
    renewed = guard(tmp_path, config=config(json.dumps(CAP)), now=AFTER).renew_cap(predecessor_json=OLD)
    assert renewed.max_loss_latched_at == locked.max_loss_latched_at
    assert MAX in risk.recover(facts=snapshot(AFTER), recovery=PROOF).reasons


def test_replay_rollback_and_fork_cannot_replace_accepted_state(tmp_path, locked):
    raw, limits = successor()
    risk = guard(tmp_path, config=(raw, limits), now=AFTER)
    accepted = risk.recover(facts=snapshot(AFTER), recovery=PROOF)
    assert accepted.reasons == (DAILY,)
    assert INVALID in risk.recover(facts=snapshot(AFTER), recovery=PROOF).reasons
    # Even after a second breach a sibling of the accepted record has no authority.
    stopped = risk.observe_pilot_risk(facts=snapshot(AFTER, nav=950)).state
    assert stopped.max_loss_latched_at == AFTER
    later = AFTER + timedelta(seconds=1)
    fork = config(json.dumps(CAP | {"signed_at": later.isoformat()}), approval_id="fork")
    for candidate, previous in [(fork, OLD), (config(OLD), raw), ((raw, limits), OLD)]:
        proof = replace(PROOF, approval_id=candidate[1].approval_id, previous_watermark=AFTER,
                        predecessor_json=previous)
        result = guard(tmp_path, config=candidate, now=later).recover(facts=snapshot(later), recovery=proof)
        assert INVALID in result.reasons and result.state == stopped


def test_marker_capacity_cannot_rewrite_prior_markers(tmp_path, locked):
    store = FilePilotCapStateStore(tmp_path / "cap")
    markers = tuple(Observation(str(i), NOW.date()) for i in range(MAX_MARKERS))
    before = replace(locked, pending_observations=markers)
    assert store.compare_and_set(before._dump(), store.load()[1])
    risk = guard(tmp_path, config=successor(), now=AFTER)
    with pytest.raises(PilotCapRejected, match="PILOT_OBSERVATION_UNRECORDED"):
        risk.recover(facts=snapshot(AFTER), recovery=PROOF)
    assert risk.read_state() == before


@pytest.mark.parametrize("failure,reason", [(False, "STATE_CONFLICT"), (None, "PILOT_RESERVATION_UNCERTAIN")])
def test_failed_result_cas_never_retries_approval(tmp_path, locked, monkeypatch, failure, reason):
    store = FilePilotCapStateStore(tmp_path / "cap")
    save = store.compare_and_set
    attempts = []

    def fail_approval(document, version):
        if not marker_write(document) and json.loads(json.loads(document)["body"])["approval_id"] == PROOF.approval_id:
            assert version == store.load()[1]
            attempts.append(version)
            return failure
        return save(document, version)

    monkeypatch.setattr(store, "compare_and_set", fail_approval)
    risk = guard(tmp_path, config=successor(), now=AFTER, store=store)
    with pytest.raises(PilotCapRejected, match=reason):
        risk.recover(facts=snapshot(AFTER), recovery=PROOF)
    assert len(attempts) == 1 and risk.read_state().guard == locked.guard
