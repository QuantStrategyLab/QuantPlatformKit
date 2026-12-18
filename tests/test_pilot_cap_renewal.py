"""Same-step renewal against the persisted account, with synthetic approvals."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import hashlib
import json
from unittest.mock import Mock

import pytest

from quant_platform_kit.common._pilot_observation_marker import Observation
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.common.pilot_reservations import PilotFill
from quant_platform_kit.risk.pilot_live_cap import (
    PilotCapError, _parse_state, parse_pilot_cap_record, pilot_cap_record_digest,
)
from pilot_reservation_support import NOW, ORDER, guard, snapshot
from test_pilot_execution_limits import CAP_RAW, DAY, EXPIRES, SIGNED, document, parse

STEPS = [
    {"step": 1, "max_capital": "1200", "max_loss": "50"},
    {"step": 2, "max_capital": "1500", "max_loss": "75"},
]
OLD = json.dumps(json.loads(CAP_RAW) | {"steps": STEPS})
NEW = json.loads(OLD) | {
    "replaces": pilot_cap_record_digest(OLD),
    "signed_at": NOW.isoformat(), "valid_until": "2027-01-10T00:00:00Z",
}


def config(raw, **limits):
    cap = parse_pilot_cap_record(raw)
    data = document() | {
        "current_step": cap.step, "cap_record_digest": cap.digest,
        "signed_at": cap.signed_at.isoformat(), "valid_until": cap.valid_until.isoformat(),
        "strategy_id": cap.binding.strategy_id,
    }
    return raw, parse(data | limits, binding=cap.binding, cap_record=cap, now=cap.signed_at)


@pytest.fixture
def account(tmp_path):
    store = FilePilotCapStateStore(tmp_path / "cap")
    guard(tmp_path, config=config(OLD), store=store, initialize=True)
    return store


def test_optional_link_is_canonical_and_absence_keeps_legacy_digest():
    canonical = json.dumps(json.loads(OLD), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    old = parse_pilot_cap_record(OLD)
    assert old.replaces is None
    assert old.digest == pilot_cap_record_digest(OLD) == hashlib.sha256(canonical.encode()).hexdigest()
    linked = parse_pilot_cap_record(json.dumps(NEW))
    assert linked.replaces == old.digest
    assert linked.digest == pilot_cap_record_digest(json.dumps(NEW, sort_keys=True, indent=2))
    assert linked.digest != pilot_cap_record_digest(json.dumps(NEW | {"replaces": "a" * 64}))
    unlinked = NEW.copy()
    del unlinked["replaces"]
    assert linked.digest != pilot_cap_record_digest(json.dumps(unlinked))


@pytest.mark.parametrize("value", [None, 1, "", "F" * 64, "g" * 64, "a" * 63, "b" * 65, "a" * 64 + "\n"])
def test_invalid_link_is_never_treated_as_absent(value):
    raw = json.dumps(NEW | {"replaces": value})
    for read in (parse_pilot_cap_record, pilot_cap_record_digest):
        with pytest.raises(PilotCapError):
            read(raw)


def test_renew_expired_cap_changes_only_embedded_digest_and_signature(tmp_path, account):
    prior = guard(tmp_path, config=config(OLD))
    prior.reserve_order(ORDER, facts=snapshot())
    prior.observe_pilot_risk(facts=snapshot(nav=950, pnl=-51))
    state = prior.read_state()
    assert state.max_loss_latched_at == state.daily_latched_at == NOW
    assert state.review_required and state.loss_evidence_stopped_at and state.pending
    before = replace(
        state, fills=(PilotFill("fill-a", "other-order", Decimal(1), Decimal(37)),),
        filled_turnover_usd=Decimal(37), pending_observations=(Observation("unfinished", DAY),),
        blocked_days=(DAY,), last_gap_at=NOW,
    )
    assert account.compare_and_set(before._dump(), account.load()[1])
    raw, limits = config(json.dumps(NEW | {"signed_at": (NOW + timedelta(minutes=1)).isoformat()}))
    later = NOW + timedelta(days=1)
    assert later > parse_pilot_cap_record(OLD).valid_until
    risk = guard(tmp_path, now=later, config=(raw, limits))
    renewed = risk.renew_cap(predecessor_json=json.dumps(json.loads(OLD), sort_keys=True))
    expected = replace(_parse_state(before.guard), digest=limits.cap_record.digest, signed_at=limits.cap_record.signed_at)
    assert renewed == replace(before, guard=expected.dump())
    assert account.load()[0] == renewed._dump()
    assert risk.read_state() == renewed
    assert risk._approved(renewed) and not prior._approved(renewed)


def test_renewal_never_reassesses_a_latched_loss_after_nav_recovers(tmp_path, account):
    old = guard(tmp_path, config=config(OLD))
    old.observe_pilot_risk(facts=snapshot(nav=950))
    later = NOW + timedelta(seconds=1)
    risk = guard(tmp_path, config=config(json.dumps(NEW | {"signed_at": later.isoformat()})), now=later)
    risk.renew_cap(predecessor_json=OLD)
    with pytest.raises(PilotCapRejected, match="MAX_LOSS_REACHED"):
        risk.reserve_order(ORDER, facts=snapshot(later))
    assert risk.read_state().max_loss_latched_at == NOW


@pytest.mark.parametrize("change", [
    {"steps": [STEPS[0] | {"max_capital": "1201"}, STEPS[1]]},
    {"steps": [STEPS[0] | {"max_capital": "1199"}, STEPS[1]]},
    {"steps": [STEPS[0] | {"max_loss": "51"}, STEPS[1]]},
    {"steps": [STEPS[0], STEPS[1] | {"max_loss": "76"}]},
    {"steps": STEPS[:1]},
    {"current_step": 2},
    {"strategy_id": "another-strategy"},
    {"replaces": "a" * 64},
    {"signed_at": SIGNED},
    {"signed_at": "2026-12-06T23:59:59Z"},
    {"valid_until": EXPIRES},
    {"valid_until": "2026-12-08T23:59:59Z"},
])
def test_changed_or_non_advancing_cap_refuses(tmp_path, account, change):
    risk = guard(tmp_path, config=config(json.dumps(NEW | change)))
    before = account.load()
    with pytest.raises(PilotCapRejected, match="PILOT_APPROVAL_INVALID"):
        risk.renew_cap(predecessor_json=OLD)
    assert account.load() == before


@pytest.mark.parametrize("change", [
    {"approval_id": "another-approval"}, {"initial_nav_usd": "999"}, {"max_daily_loss_usd": "21"},
    {"max_order_notional_usd": "101"}, {"max_daily_turnover_usd": "299"}, {"allowed_quote_sources": ["other"]},
])
def test_changed_limits_refuse(tmp_path, account, change):
    risk = guard(tmp_path, config=config(json.dumps(NEW), **change))
    before = account.load()
    with pytest.raises(PilotCapRejected, match="PILOT_APPROVAL_INVALID"):
        risk.renew_cap(predecessor_json=OLD)
    assert account.load() == before


def test_only_the_persisted_predecessor_and_pinned_successor_are_accepted(tmp_path, account):
    other = json.dumps(json.loads(OLD) | {"signed_by": "other"})
    fork = json.dumps(NEW | {"replaces": pilot_cap_record_digest(other)})
    raw, limits = config(json.dumps(NEW))
    before = account.load()
    for previous, candidate in [
        ("broken", (raw, limits)), (other, (raw, limits)), (other, config(fork)), (OLD, (fork, limits)),
    ]:
        with pytest.raises(PilotCapRejected, match="PILOT_APPROVAL_INVALID"):
            guard(tmp_path, config=candidate).renew_cap(predecessor_json=previous)
        assert account.load() == before


def test_successor_window_is_closed_at_expiry(tmp_path, account):
    candidate = config(json.dumps(NEW))
    cap = candidate[1].cap_record
    before = account.load()
    for now in (cap.signed_at - timedelta(microseconds=1), cap.valid_until, cap.valid_until + timedelta(days=1)):
        with pytest.raises(PilotCapRejected, match="PILOT_APPROVAL_INVALID"):
            guard(tmp_path, now=now, config=candidate).renew_cap(predecessor_json=OLD)
        assert account.load() == before


def test_repeat_is_read_only_and_fork_and_rollback_refuse(tmp_path, account, monkeypatch):
    candidate = config(json.dumps(NEW))
    renewed = guard(tmp_path, config=candidate).renew_cap(predecessor_json=OLD)
    before = account.load()
    write = Mock()
    monkeypatch.setattr(account, "compare_and_set", write)
    assert guard(tmp_path, config=candidate, store=account).renew_cap(predecessor_json=OLD) == renewed
    fork = config(json.dumps(NEW | {"valid_until": "2027-01-11T00:00:00Z"}))
    for previous, target in [(OLD, fork), (candidate[0], config(OLD))]:
        with pytest.raises(PilotCapRejected, match="PILOT_APPROVAL_INVALID"):
            guard(tmp_path, config=target, store=account).renew_cap(predecessor_json=previous)
    write.assert_not_called()
    assert account.load() == before


@pytest.mark.parametrize("text", [None, "corrupt"])
def test_renewal_cannot_initialize_or_repair_state(tmp_path, text):
    store = FilePilotCapStateStore(tmp_path / "cap")
    if text:
        assert store.compare_and_set(text, store.load()[1])
    before = store.load()
    with pytest.raises(PilotCapRejected, match="STATE_INVALID"):
        guard(tmp_path, config=config(json.dumps(NEW)), store=store).renew_cap(predecessor_json=OLD)
    assert store.load() == before
    assert not (tmp_path / "cap-initialized").exists()


@pytest.mark.parametrize("result,reason", [
    (False, "STATE_CONFLICT"), (None, "PILOT_RESERVATION_UNCERTAIN"), (OSError(), "PILOT_RESERVATION_UNCERTAIN"),
])
def test_conflict_or_unknown_result_refuses_without_retry(tmp_path, account, monkeypatch, result, reason):
    before = account.load()
    write = Mock(side_effect=[result])
    monkeypatch.setattr(account, "compare_and_set", write)
    with pytest.raises(PilotCapRejected, match=reason):
        guard(tmp_path, config=config(json.dumps(NEW)), store=account).renew_cap(predecessor_json=OLD)
    write.assert_called_once()
    assert write.call_args.args[1] == before[1]
    assert account.load() == before


def test_lost_acknowledgement_refuses_then_reloads_the_whole_successor(tmp_path, account, monkeypatch):
    original = account.compare_and_set
    writes = []

    def lose_reply(document, version):
        writes.append(document)
        assert original(document, version)
        raise OSError("reply lost")

    monkeypatch.setattr(account, "compare_and_set", lose_reply)
    candidate = config(json.dumps(NEW))
    risk = guard(tmp_path, config=candidate, store=account)
    with pytest.raises(PilotCapRejected, match="PILOT_RESERVATION_UNCERTAIN"):
        risk.renew_cap(predecessor_json=OLD)
    restarted = guard(tmp_path, config=candidate, store=account)
    renewed = restarted.renew_cap(predecessor_json=OLD)
    assert writes == [renewed._dump()]
    assert account.load()[0] == renewed._dump()


def test_already_accepted_cap_still_requires_matching_limits(tmp_path, account):
    raw = json.dumps(NEW)
    guard(tmp_path, config=config(raw)).renew_cap(predecessor_json=OLD)
    before = account.load()
    with pytest.raises(PilotCapRejected, match="PILOT_APPROVAL_INVALID"):
        guard(tmp_path, config=config(raw, max_positions=1)).renew_cap(predecessor_json=OLD)
    assert account.load() == before


def test_inconsistent_embedded_guard_cannot_be_repaired_by_renewal(tmp_path, account):
    risk = guard(tmp_path, config=config(json.dumps(NEW)))
    state = risk.read_state()
    invalid = replace(_parse_state(state.guard), signed_at=NOW)
    assert account.compare_and_set(replace(state, guard=invalid.dump())._dump(), account.load()[1])
    before = account.load()
    with pytest.raises(PilotCapRejected, match="STATE_INVALID"):
        risk.renew_cap(predecessor_json=OLD)
    assert account.load() == before
