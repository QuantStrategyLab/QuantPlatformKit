from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

from quant_platform_kit.risk.central_halt import (
    CentralHaltError,
    HALT_SCHEMA,
    HaltDecision,
    build_halt_marker,
    evaluate_central_halt,
)

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def _marker(
    *,
    halted: bool = False,
    reason: str = "owner review",
    updated_at: datetime | None = None,
    expires_at: datetime | None = None,
) -> dict[str, object]:
    return build_halt_marker(
        halted=halted,
        reason=reason,
        updated_at=updated_at or (NOW - timedelta(hours=1)),
        expires_at=expires_at,
    )


def test_missing_marker_fails_closed() -> None:
    decision = evaluate_central_halt(None, now=NOW)
    assert isinstance(decision, HaltDecision)
    assert decision.halted is True
    assert decision.reason == "MISSING_MARKER"
    assert decision.is_valid is False


@pytest.mark.parametrize("marker", ["", "{", "[]", "null", 42])
def test_unparseable_marker_fails_closed(marker: object) -> None:
    decision = evaluate_central_halt(marker, now=NOW)
    assert decision.halted is True
    assert decision.is_valid is False


def test_wrong_schema_fails_closed() -> None:
    decision = evaluate_central_halt({"schema": "other", "halted": False}, now=NOW)
    assert decision.halted is True
    assert decision.reason == "INVALID_SCHEMA"


def test_fresh_halt_is_honored() -> None:
    decision = evaluate_central_halt(_marker(halted=True, reason="manual stop"), now=NOW)
    assert decision.halted is True
    assert decision.reason == "manual stop"
    assert decision.is_valid is True


def test_fresh_clear_marker_clears() -> None:
    decision = evaluate_central_halt(_marker(halted=False), now=NOW)
    assert decision.halted is False
    assert decision.reason == "CLEAR"
    assert decision.is_valid is True


def test_stale_clear_marker_fails_closed() -> None:
    decision = evaluate_central_halt(
        _marker(updated_at=NOW - timedelta(hours=30)), now=NOW
    )
    assert decision.halted is True
    assert decision.reason == "STALE_MARKER"


def test_expired_clear_marker_fails_closed() -> None:
    decision = evaluate_central_halt(
        _marker(updated_at=NOW - timedelta(hours=2), expires_at=NOW - timedelta(minutes=1)),
        now=NOW,
    )
    assert decision.halted is True
    assert decision.reason == "EXPIRED_MARKER"


def test_expired_halt_marker_stays_halted() -> None:
    decision = evaluate_central_halt(
        _marker(halted=True, updated_at=NOW - timedelta(days=3)), now=NOW
    )
    assert decision.halted is True
    assert decision.reason == "owner review"


def test_future_timestamp_fails_closed() -> None:
    decision = evaluate_central_halt(
        _marker(updated_at=NOW + timedelta(minutes=30)), now=NOW
    )
    assert decision.halted is True
    assert decision.reason == "FUTURE_TIMESTAMP"


def test_bad_timestamp_fails_closed() -> None:
    marker = _marker()
    marker["updated_at"] = "not-a-date"
    decision = evaluate_central_halt(marker, now=NOW)
    assert decision.halted is True
    assert decision.reason == "INVALID_TIMESTAMP"


def test_non_boolean_halt_flag_fails_closed() -> None:
    marker = _marker()
    marker["halted"] = "false"
    decision = evaluate_central_halt(marker, now=NOW)
    assert decision.halted is True
    assert decision.reason == "INVALID_SCHEMA"


def test_bytes_marker_is_accepted() -> None:
    payload = json.dumps(_marker(halted=False)).encode("utf-8")
    decision = evaluate_central_halt(payload, now=NOW)
    assert decision.halted is False


def test_decision_is_json_serializable() -> None:
    decision = evaluate_central_halt(_marker(halted=True), now=NOW)
    payload = json.loads(json.dumps(decision.as_dict()))
    assert payload["halted"] is True
    assert payload["checked_at"].endswith("Z")


def test_build_marker_validates_inputs() -> None:
    with pytest.raises(CentralHaltError):
        build_halt_marker(halted=True, reason="x", updated_at=datetime(2026, 1, 1))
    with pytest.raises(CentralHaltError):
        build_halt_marker(
            halted=True,
            reason="x",
            updated_at=NOW,
            expires_at=NOW - timedelta(minutes=1),
        )
    with pytest.raises(CentralHaltError):
        build_halt_marker(halted=True, reason="  ", updated_at=NOW)


def test_invalid_evaluation_windows_raise() -> None:
    with pytest.raises(CentralHaltError):
        evaluate_central_halt(_marker(), now=NOW, max_age=timedelta(0))
    with pytest.raises(CentralHaltError):
        evaluate_central_halt(_marker(), now=datetime(2026, 1, 1))


def test_schema_constant_is_stable() -> None:
    marker = _marker()
    assert marker["schema"] == HALT_SCHEMA


def test_duplicate_keys_fail_closed() -> None:
    marker = '{"schema":"qsl.central_halt.v1","halted":false,"halted":false,"reason":"x","updated_at":"2026-11-30T11:00:00Z"}'
    decision = evaluate_central_halt(marker, now=NOW)
    assert decision.halted is True
    assert decision.reason == "INVALID_MARKER"


def test_non_finite_json_constant_fails_closed() -> None:
    marker = '{"schema":"qsl.central_halt.v1","halted":false,"reason":"x","updated_at":NaN}'
    decision = evaluate_central_halt(marker, now=NOW)
    assert decision.halted is True
    assert decision.reason == "INVALID_MARKER"


def test_non_rfc3339_separator_fails_closed() -> None:
    marker = _marker()
    marker["updated_at"] = "2026-11-30X11:00:00+00:00"
    decision = evaluate_central_halt(marker, now=NOW)
    assert decision.halted is True
    assert decision.reason == "INVALID_TIMESTAMP"


def test_nanosecond_timestamp_is_accepted_and_truncated() -> None:
    marker = _marker()
    marker["updated_at"] = "2026-11-30T11:00:00.123456789Z"
    decision = evaluate_central_halt(marker, now=NOW)
    assert decision.halted is False
    assert decision.is_valid is True
