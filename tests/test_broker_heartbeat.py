from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

from quant_platform_kit.risk.broker_heartbeat import (
    BrokerHeartbeatError,
    HEARTBEAT_SCHEMA,
    evaluate_broker_heartbeat,
)

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def _obs(
    source: str = "ibkr-gateway",
    *,
    status: str = "ok",
    age_seconds: float = 10,
    latency_ms: object = 100,
    schema: str = HEARTBEAT_SCHEMA,
) -> dict:
    return {
        "schema": schema,
        "source": source,
        "status": status,
        "observed_at": (NOW - timedelta(seconds=age_seconds)).isoformat().replace("+00:00", "Z"),
        "latency_ms": latency_ms,
    }


def _eval(observations, **kwargs):
    return evaluate_broker_heartbeat(observations, required_sources=["ibkr-gateway"], now=NOW, **kwargs)


def test_all_sources_ok_is_healthy() -> None:
    decision = _eval([_obs()])
    assert decision.healthy is True
    assert decision.reason_codes == ()
    assert decision.sources == {"ibkr-gateway": "ok"}
    assert decision.degraded is False


def test_missing_source_is_unhealthy() -> None:
    decision = _eval([])
    assert decision.healthy is False
    assert "MISSING_SOURCE:ibkr-gateway" in decision.reason_codes


def test_failed_source_is_unhealthy() -> None:
    decision = _eval([_obs(status="failed")])
    assert decision.healthy is False
    assert "FAILED_SOURCE:ibkr-gateway" in decision.reason_codes


def test_degraded_is_unhealthy_by_default() -> None:
    decision = _eval([_obs(status="degraded")])
    assert decision.healthy is False
    assert decision.degraded is True
    assert "DEGRADED_SOURCE:ibkr-gateway" in decision.reason_codes


def test_degraded_can_be_allowed() -> None:
    decision = _eval([_obs(status="degraded")], allow_degraded=True)
    assert decision.healthy is True
    assert decision.degraded is True


def test_stale_source_is_unhealthy() -> None:
    decision = _eval([_obs(age_seconds=300)])
    assert decision.healthy is False
    assert "STALE_SOURCE:ibkr-gateway" in decision.reason_codes


def test_future_timestamp_is_unhealthy() -> None:
    decision = _eval([_obs(age_seconds=-3600)])
    assert decision.healthy is False
    assert "FUTURE_TIMESTAMP:ibkr-gateway" in decision.reason_codes


def test_slow_latency_is_unhealthy() -> None:
    decision = _eval([_obs(latency_ms=9_000)])
    assert decision.healthy is False
    assert "SLOW_SOURCE:ibkr-gateway" in decision.reason_codes


def test_invalid_latency_is_unhealthy() -> None:
    decision = _eval([_obs(latency_ms="fast")])
    assert decision.healthy is False
    assert "INVALID_LATENCY:ibkr-gateway" in decision.reason_codes


def test_negative_latency_is_unhealthy() -> None:
    decision = _eval([_obs(latency_ms=-1)])
    assert decision.healthy is False
    assert "INVALID_LATENCY:ibkr-gateway" in decision.reason_codes


def test_unknown_status_is_unhealthy() -> None:
    decision = _eval([_obs(status="maybe")])
    assert decision.healthy is False
    assert "INVALID_STATUS:ibkr-gateway" in decision.reason_codes


def test_wrong_schema_is_unhealthy() -> None:
    decision = _eval([_obs(schema="other")])
    assert decision.healthy is False
    assert "INVALID_SCHEMA" in decision.reason_codes


def test_duplicate_observation_is_unhealthy() -> None:
    decision = _eval([_obs(), _obs()])
    assert decision.healthy is False
    assert "DUPLICATE_SOURCE:ibkr-gateway" in decision.reason_codes


def test_invalid_json_is_unhealthy() -> None:
    decision = _eval(["{not json"])
    assert decision.healthy is False
    assert "INVALID_OBSERVATION" in decision.reason_codes


def test_extra_source_is_ignored() -> None:
    decision = _eval([_obs(), _obs(source="market-data")])
    assert decision.healthy is True
    assert "market-data" not in decision.sources


def test_nanosecond_timestamp_is_accepted() -> None:
    observation = _obs()
    observation["observed_at"] = "2026-11-30T11:59:59.123456789Z"
    decision = _eval([observation])
    assert decision.healthy is True


def test_empty_required_sources_raises() -> None:
    with pytest.raises(BrokerHeartbeatError):
        evaluate_broker_heartbeat([], required_sources=[], now=NOW)


def test_duplicate_required_sources_is_unhealthy() -> None:
    decision = evaluate_broker_heartbeat(
        [_obs()], required_sources=["ibkr-gateway", "ibkr-gateway"], now=NOW
    )
    assert decision.healthy is False
    assert decision.reason_codes == ("DUPLICATE_REQUIRED_SOURCE",)


def test_invalid_windows_raise() -> None:
    with pytest.raises(BrokerHeartbeatError):
        _eval([_obs()], max_age=timedelta(0))
    with pytest.raises(BrokerHeartbeatError):
        _eval([_obs()], max_latency_ms=0)


def test_decision_is_json_serializable() -> None:
    decision = _eval([_obs()])
    payload = json.loads(json.dumps(decision.as_dict()))
    assert payload["healthy"] is True
    assert payload["checked_at"].endswith("Z")


def test_non_string_status_is_unhealthy_not_a_crash() -> None:
    observation = _obs()
    observation["status"] = []
    decision = _eval([observation])
    assert decision.healthy is False
    assert "INVALID_STATUS:ibkr-gateway" in decision.reason_codes


def test_optional_source_duplicate_is_ignored() -> None:
    decision = _eval([_obs(), _obs(source="market-data"), _obs(source="market-data")])
    assert decision.healthy is True


def test_optional_source_with_bad_schema_is_ignored() -> None:
    decision = _eval([_obs(), _obs(source="market-data", schema="other")])
    assert decision.healthy is True


def test_huge_integer_latency_is_unhealthy_not_a_crash() -> None:
    decision = _eval([_obs(latency_ms=10**400)])
    assert decision.healthy is False
    assert "INVALID_LATENCY:ibkr-gateway" in decision.reason_codes


def test_timestamp_normalization_overflow_is_unhealthy_not_a_crash() -> None:
    observation = _obs()
    observation["observed_at"] = "0001-01-01T00:00:00+01:00"
    decision = _eval([observation])
    assert decision.healthy is False
    assert "INVALID_TIMESTAMP:ibkr-gateway" in decision.reason_codes
