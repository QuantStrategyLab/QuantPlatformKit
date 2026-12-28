"""Protected account FUSE evidence, independent of legacy opt-in settings."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from quant_platform_kit.risk.account_new_risk_gate import InjectedReconciliationSnapshot
from quant_platform_kit.risk.fuse_readback_store import (
    PilotFuseRejected,
    PilotFuseSource,
    inject_pilot_fuse,
    load_pilot_fuse_readback,
    require_pilot_fuse,
)
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding

NOW = datetime(2026, 1, 2, 15, tzinfo=timezone.utc)
DAY = NOW.date()
BINDING = PilotCapBinding("test-strategy", "strategy-spec", "ibkr", "test-key")


@pytest.fixture
def data():
    return {
        "account_key": "test-key", "broker": "ibkr", "strategy_id": "test-strategy",
        "strategy_spec_digest": "strategy-spec", "trade_date": DAY.isoformat(),
        "generated_at": "2026-01-02T14:59:30Z", "valid_until": "2026-01-02T15:01:00Z",
        "calendar_version": "calendar-a", "spec_digest": "fuse-spec",
        "producer_version": "producer-a", "enforcement_mode": "enforce",
        "loss_breakers_armed": True,
        "readback": {
            "trade_date": DAY.isoformat(), "session_allowed": True, "session_state": "regular",
            "fuse_latched": False, "fuse_level": "L0", "blocks_orders": False,
            "blocks_eligibility": False, "calendar_version": "calendar-a", "spec_digest": "fuse-spec",
        },
    }


@pytest.fixture
def source(data):
    def reader(bucket, obj):
        assert (bucket, obj) == ("example-test", "state/test.json")
        return json.dumps(data).encode()

    return PilotFuseSource(
        uri="gs://example-test/state/test.json", gcs_reader=reader,
        spec_digest="fuse-spec", calendar_version="calendar-a", producer_version="producer-a",
        session_state="regular", max_fuse_age_seconds=120,
    )


def load(source, now=NOW):
    return load_pilot_fuse_readback(
        source=source, expected_binding=BINDING, trade_date=DAY, now=now,
    )


def refused(source, reason):
    with pytest.raises(PilotFuseRejected) as exc:
        load(source)
    assert str(exc.value) == exc.value.reason == reason


def test_enforces_verified_state_and_retains_stricter_legacy_switch(source):
    evidence = load(source)
    assert evidence.binding == BINDING
    assert evidence.readback.spec_digest != BINDING.spec_digest
    decision = require_pilot_fuse(evidence=evidence, trade_date=DAY, now=NOW)
    assert decision.effective_mode == "enforce" and decision.legacy_switch_enabled
    assert not decision.blocks_new_risk and not decision.stale_or_invalid
    snapshot = InjectedReconciliationSnapshot(
        "COMPLETE", "VERIFIED", "CLOSED", fuse_mode="observe", fuse_observe_until="2099-01-01",
        legacy_new_risk_switch_enabled=False,
    )
    result = inject_pilot_fuse(snapshot, evidence=evidence, trade_date=DAY, now=NOW)
    assert result.fuse_enabled and result.fuse_mode == "enforce" and result.fuse_observe_until is None
    assert result.fuse_trade_date == DAY.isoformat() and result.fuse_readback is evidence.readback
    assert not result.legacy_new_risk_switch_enabled


@pytest.mark.parametrize("field", ["account_key", "broker", "strategy_id", "strategy_spec_digest"])
def test_distinct_strategy_binding(source, data, field):
    data[field] = "other"
    refused(source, "FUSE_STATE_BINDING_MISMATCH")


@pytest.mark.parametrize(("field", "value"), [
    ("uri", ""), ("uri", "file:///state"), ("uri", "gs://example-test/../wrong"),
    ("gcs_reader", None), ("spec_digest", ""), ("calendar_version", ""),
    ("producer_version", ""), ("session_state", "unknown"), ("max_fuse_age_seconds", True),
    ("max_fuse_age_seconds", 0),
])
def test_requires_approved_source_and_pins(source, field, value):
    setattr(source, field, value)
    refused(source, "FUSE_STATE_SOURCE_INVALID")


def test_no_source_timeout_or_missing_state(source):
    refused(None, "FUSE_STATE_SOURCE_INVALID")

    def timeout(*args):
        raise TimeoutError("private details")

    source.gcs_reader = timeout
    refused(source, "FUSE_STATE_READ_FAILED")
    source.gcs_reader = lambda *_: None
    refused(source, "FUSE_READBACK_MISSING_FAIL_CLOSED")
    with pytest.raises(PilotFuseRejected, match="FUSE_READBACK_MISSING"):
        require_pilot_fuse(evidence=None, trade_date=DAY, now=NOW)


@pytest.mark.parametrize(("field", "value"), [
    ("enforcement_mode", "shadow_would_have_tripped"), ("enforcement_mode", "observe"),
    ("loss_breakers_armed", False), ("loss_breakers_armed", 1), ("producer_version", "other"),
])
def test_shadow_or_unarmed_never_permits(source, data, field, value):
    data[field] = value
    refused(source, "FUSE_STATE_PRODUCER_INVALID")
    assert source.latest_generated_at is None


@pytest.mark.parametrize(("field", "reason"), [
    ("spec_digest", "FUSE_STATE_SPEC_DIGEST_MISMATCH"),
    ("calendar_version", "FUSE_STATE_CALENDAR_VERSION_MISMATCH"),
    ("trade_date", "FUSE_READBACK_STALE_FAIL_CLOSED"),
])
def test_outer_and_inner_must_match_each_other_and_approval(source, data, field, reason):
    data[field] = "2025-12-31"
    refused(source, reason)
    data["readback"][field] = data[field]
    refused(source, reason)


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("session_allowed", False, "FUSE_SESSION_BLOCKED"),
    ("session_state", "half_day", "FUSE_SESSION_BLOCKED"),
    ("session_state", "closed", "FUSE_READBACK_INVALID_FAIL_CLOSED"),
    ("fuse_latched", True, "FUSE_LATCHED_BLOCKED"),
    ("blocks_orders", True, "FUSE_ORDERS_BLOCKED"),
    ("blocks_eligibility", True, "FUSE_ELIGIBILITY_BLOCKED"),
    ("blocks_orders", 0, "FUSE_READBACK_INVALID_FAIL_CLOSED"),
    *[("fuse_level", level, "FUSE_LEVEL_BLOCKED") for level in ("L1", "L2", "L3", "L4", "other")],
])
def test_blocking_and_contradictory_flags(source, data, field, value, reason):
    data["readback"][field] = value
    refused(source, reason)


def test_half_day_must_match_trusted_calendar(source, data):
    source.session_state = "half_day"
    refused(source, "FUSE_SESSION_BLOCKED")
    data["readback"]["session_state"] = "half_day"
    data["generated_at"] = NOW.isoformat()
    assert load(source).readback.session_state == "half_day"


@pytest.mark.parametrize(("field", "value", "observed_age"), [
    ("generated_at", "2026-01-02T15:00:01Z", None),
    ("generated_at", "2026-01-02T14:57:59Z", 121),
    ("generated_at", "2026-01-02T14:59:30", None),
    ("valid_until", NOW.isoformat(), 30),
    ("valid_until", "2026-01-02T14:59:59Z", 30),
])
def test_future_stale_naive_or_expired(source, data, field, value, observed_age):
    data[field] = value
    refused(source, "FUSE_READBACK_STALE_FAIL_CLOSED")
    expected = None if observed_age is None else NOW - timedelta(seconds=observed_age)
    assert source.latest_generated_at == expected


@pytest.mark.parametrize(("field", "value"), [
    ("uri", ""), ("uri", "gs://example-test/state/other.json"),
    ("spec_digest", "other-spec"), ("calendar_version", "calendar-b"),
])
def test_final_check_rejects_changed_source_until_reload(source, data, field, value):
    evidence = load(source)
    original = getattr(source, field)
    setattr(source, field, value)
    with pytest.raises(PilotFuseRejected, match="FUSE_STATE_SOURCE_INVALID"):
        require_pilot_fuse(evidence=evidence, trade_date=DAY, now=NOW)
    setattr(source, field, original)
    with pytest.raises(PilotFuseRejected):
        require_pilot_fuse(evidence=evidence, trade_date=DAY, now=NOW)
    data["generated_at"] = NOW.isoformat()
    assert not require_pilot_fuse(evidence=load(source), trade_date=DAY, now=NOW).blocks_new_risk


def test_freshness_rechecked_at_submission_and_injection(source, data):
    data["generated_at"] = (NOW - timedelta(seconds=120)).isoformat()
    evidence = load(source)
    with pytest.raises(PilotFuseRejected, match="FUSE_READBACK_STALE"):
        require_pilot_fuse(evidence=evidence, trade_date=DAY, now=NOW + timedelta(seconds=1))
    with pytest.raises(PilotFuseRejected, match="FUSE_READBACK_STALE"):
        inject_pilot_fuse(
            InjectedReconciliationSnapshot("COMPLETE", "VERIFIED", "CLOSED"),
            evidence=evidence, trade_date=DAY, now=evidence.valid_until,
        )


def test_expired_latch_prevents_replay_of_older_valid_l0(source, data):
    data.update(generated_at="2026-01-02T14:59:50Z", valid_until="2026-01-02T15:00:00Z")
    data["readback"]["fuse_latched"] = True
    refused(source, "FUSE_READBACK_STALE_FAIL_CLOSED")
    data.update(generated_at="2026-01-02T14:59:30Z", valid_until="2026-01-02T15:01:00Z")
    data["readback"]["fuse_latched"] = False
    refused(source, "FUSE_READBACK_STALE_FAIL_CLOSED")
    assert source.latest_generated_at == NOW - timedelta(seconds=10)


def test_blocked_observation_prevents_replay_even_after_restart(source, data):
    first = load(source)
    data["generated_at"] = NOW.isoformat()
    data["readback"]["fuse_latched"] = True
    refused(source, "FUSE_LATCHED_BLOCKED")
    with pytest.raises(PilotFuseRejected, match="FUSE_READBACK_STALE"):
        require_pilot_fuse(evidence=first, trade_date=DAY, now=NOW)
    data["readback"]["fuse_latched"] = False
    data["generated_at"] = first.generated_at.isoformat()
    restarted = replace(source)
    refused(restarted, "FUSE_READBACK_STALE_FAIL_CLOSED")
    data["generated_at"] = (NOW + timedelta(seconds=1)).isoformat()
    assert load(restarted, NOW + timedelta(seconds=1)).generated_at > first.generated_at


def test_contradictory_same_time_cannot_clear_a_stop(source, data):
    first = load(source)
    assert load(source).generated_at == first.generated_at
    data["readback"]["fuse_latched"] = True
    with pytest.raises(PilotFuseRejected):
        load(source)
    data["readback"]["fuse_latched"] = False
    refused(source, "FUSE_READBACK_STALE_FAIL_CLOSED")
    with pytest.raises(PilotFuseRejected):
        require_pilot_fuse(evidence=first, trade_date=DAY, now=NOW)


def test_failed_refresh_invalidates_previous_good_evidence(source):
    evidence = load(source)
    source.gcs_reader = lambda *_: b""
    refused(source, "FUSE_READBACK_MISSING_FAIL_CLOSED")
    with pytest.raises(PilotFuseRejected):
        require_pilot_fuse(evidence=evidence, trade_date=DAY, now=NOW)


def test_incomplete_duplicate_invalid_or_oversize_evidence(source, data):
    for key in list(data):
        value = data.pop(key)
        with pytest.raises(PilotFuseRejected):
            load(source)
        data[key] = value
    valid = json.dumps(data).encode()
    for raw in (b"invalid", b'{"loss_breakers_armed":false,' + valid[1:], valid.ljust(262145)):
        source.gcs_reader = lambda *_, raw=raw: raw
        with pytest.raises(PilotFuseRejected):
            load(source)


def test_signed_loss_reduction_requires_live_l1(source, data):
    data["reason"] = "LOSS_LOCK_REDUCE_ONLY"
    data["readback"].update(fuse_latched=True, fuse_level="L1", blocks_orders=True, blocks_eligibility=True)
    evidence = load_pilot_fuse_readback(source=source, expected_binding=BINDING, trade_date=DAY, now=NOW,
                                        allow_reductions=True)
    assert evidence.reductions_only
    require_pilot_fuse(evidence=evidence, trade_date=DAY, now=NOW, reduction=True)
    for now, reduction in [(NOW, False), (NOW + timedelta(minutes=1), True)]:
        with pytest.raises(PilotFuseRejected):
            require_pilot_fuse(evidence=evidence, trade_date=DAY, now=now, reduction=reduction)
