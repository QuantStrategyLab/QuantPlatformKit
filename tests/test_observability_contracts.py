"""Unit tests for the shared, zero-I/O observability contracts."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from types import MappingProxyType
from typing import Any

import pytest

from quant_platform_kit.common.observability_contracts import (
    ALLOWED_ROUTINE_OBSERVATION_KEYS,
    LEGACY_SOURCE_BINDING_KIND,
    SAFE_SNAPSHOT_FAILURE_CATEGORIES,
    STATIC_SOURCE_BINDING_KIND,
    VALID_SOURCE_BINDING_KINDS,
    build_broker_heartbeat_observation,
    build_static_source_binding,
    classify_snapshot_failure_category,
    reconcile_routine_observation_counts,
    sanitize_error_reason,
    validate_source_binding,
)
from quant_platform_kit.risk.broker_heartbeat import (
    HEARTBEAT_SCHEMA,
    evaluate_broker_heartbeat,
)

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)

PROJECT_ID = "example-project"
SERVICE = "example-service"
ACCOUNT_SCOPE = "U00000001"
REGION = "us-central1"

# Reference vectors independently verified byte-identical against
# LongBridgePlatform/src/longbridge_platform/application/broker_reconciliation.py
# build_account_snapshot_source_binding(..., stable_binding=True) for:
#   BASE_DIGEST   = sha256('{"account_scope":"U00000001","project_id":"example-project","service":"example-service"}')
#   REGION_DIGEST = sha256('{"account_scope":"U00000001","project_id":"example-project","region":"us-central1","service":"example-service"}')
BASE_DIGEST = "341ae2c310ec7e05de7eec4ae7e669aeb272bb4957f031c9cc45172e56059037"
REGION_DIGEST = "d18c4ebe015ca4629154274c776503bed08a423b16654b3fec985d14c970a180"

UNAVAILABLE_BINDING = {
    "kind": STATIC_SOURCE_BINDING_KIND,
    "status": "unavailable",
    "id": None,
}


def _binding(**overrides: Any) -> dict[str, object]:
    kwargs: dict[str, Any] = {
        "project_id": PROJECT_ID,
        "service": SERVICE,
        "account_scope": ACCOUNT_SCOPE,
    }
    kwargs.update(overrides)
    return build_static_source_binding(**kwargs)


def _observation(**overrides: Any) -> dict[str, object]:
    kwargs: dict[str, Any] = {
        "source": "ibkr-gateway",
        "status": "ok",
        "observed_at": NOW,
    }
    kwargs.update(overrides)
    return build_broker_heartbeat_observation(**kwargs)


def test_public_constants_are_closed_and_exact() -> None:
    assert STATIC_SOURCE_BINDING_KIND == "deployment_scope_stable"
    assert LEGACY_SOURCE_BINDING_KIND == "deployment_scope_token_version"
    assert VALID_SOURCE_BINDING_KINDS == frozenset(
        {STATIC_SOURCE_BINDING_KIND, LEGACY_SOURCE_BINDING_KIND}
    )
    assert SAFE_SNAPSHOT_FAILURE_CATEGORIES == frozenset(
        {
            "snapshot_data_invalid",
            "broker_token_expired",
            "broker_auth_rejected",
            "broker_upstream_timeout",
            "collection_error",
        }
    )
    assert ALLOWED_ROUTINE_OBSERVATION_KEYS == frozenset(
        {"watch", "opportunity_watch", "panic_reversal", "taco_rebound"}
    )


# ---------------------------------------------------------------------------
# Static source binding
# ---------------------------------------------------------------------------


def test_build_static_source_binding_is_deterministic_and_canonical() -> None:
    first = _binding()
    second = _binding()
    assert first == {
        "kind": STATIC_SOURCE_BINDING_KIND,
        "status": "bound",
        "id": BASE_DIGEST,
    }
    assert second == first


def test_build_static_source_binding_strips_and_uppercases_scope() -> None:
    binding = _binding(
        project_id=f"  {PROJECT_ID}  ",
        service=f"  {SERVICE}  ",
        account_scope=f"  {ACCOUNT_SCOPE.lower()}  ",
    )
    assert binding["id"] == BASE_DIGEST


def test_build_static_source_binding_includes_non_empty_region_only() -> None:
    assert _binding(region=REGION)["id"] == REGION_DIGEST
    assert _binding(region=f"  {REGION}  ")["id"] == REGION_DIGEST
    assert _binding(region=None)["id"] == BASE_DIGEST
    assert _binding(region="")["id"] == BASE_DIGEST
    assert _binding(region="   ")["id"] == BASE_DIGEST


@pytest.mark.parametrize(
    "overrides",
    [
        {"project_id": None},
        {"project_id": ""},
        {"project_id": "   "},
        {"project_id": 123},
        {"service": None},
        {"service": ""},
        {"service": "   "},
        {"service": object()},
        {"account_scope": None},
        {"account_scope": ""},
        {"account_scope": "   "},
        {"account_scope": 123},
        {"region": 123},
    ],
)
def test_build_static_source_binding_fails_closed(overrides: dict[str, Any]) -> None:
    assert _binding(**overrides) == UNAVAILABLE_BINDING


def test_validate_source_binding_accepts_static_and_legacy() -> None:
    binding_id = "a" * 64
    static = {
        "kind": STATIC_SOURCE_BINDING_KIND,
        "status": "bound",
        "id": binding_id,
        "ignored": "field",
    }
    legacy = {
        "kind": LEGACY_SOURCE_BINDING_KIND,
        "status": "bound",
        "id": binding_id,
    }
    assert validate_source_binding(static) == {
        "kind": STATIC_SOURCE_BINDING_KIND,
        "status": "bound",
        "id": binding_id,
    }
    assert validate_source_binding(legacy) == legacy
    assert validate_source_binding(MappingProxyType(static)) == {
        "kind": STATIC_SOURCE_BINDING_KIND,
        "status": "bound",
        "id": binding_id,
    }
    assert validate_source_binding(static, allowed_kinds={STATIC_SOURCE_BINDING_KIND}) == {
        "kind": STATIC_SOURCE_BINDING_KIND,
        "status": "bound",
        "id": binding_id,
    }
    assert (
        validate_source_binding(legacy, allowed_kinds={STATIC_SOURCE_BINDING_KIND})
        == UNAVAILABLE_BINDING
    )


@pytest.mark.parametrize("kind", [STATIC_SOURCE_BINDING_KIND, LEGACY_SOURCE_BINDING_KIND])
def test_validate_source_binding_preserves_recognized_kind_on_failure(kind: str) -> None:
    assert validate_source_binding(
        {"kind": kind, "status": "bound", "id": "not-a-sha256"}
    ) == {"kind": kind, "status": "unavailable", "id": None}
    assert validate_source_binding(
        {"kind": kind, "status": "unavailable", "id": None}
    ) == {"kind": kind, "status": "unavailable", "id": None}


@pytest.mark.parametrize(
    "value",
    [
        None,
        "binding",
        [],
        {},
        {"kind": STATIC_SOURCE_BINDING_KIND, "status": "bound"},
        {"kind": STATIC_SOURCE_BINDING_KIND, "status": "unavailable", "id": "a" * 64},
        {"kind": STATIC_SOURCE_BINDING_KIND, "status": "bound", "id": None},
        {"kind": STATIC_SOURCE_BINDING_KIND, "status": "bound", "id": "a" * 63},
        {"kind": STATIC_SOURCE_BINDING_KIND, "status": "bound", "id": "a" * 65},
        {"kind": STATIC_SOURCE_BINDING_KIND, "status": "bound", "id": "A" * 64},
        {"kind": STATIC_SOURCE_BINDING_KIND, "status": "bound", "id": "g" * 64},
        {"kind": "other", "status": "bound", "id": "a" * 64},
        {"kind": None, "status": "bound", "id": "a" * 64},
    ],
)
def test_validate_source_binding_fails_closed(value: object) -> None:
    assert validate_source_binding(value) == UNAVAILABLE_BINDING


# ---------------------------------------------------------------------------
# Redacted snapshot failure categories
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ValueError("snapshot data invalid"), "snapshot_data_invalid"),
        (ValueError("bad data"), "snapshot_data_invalid"),
        (ValueError("malformed json payload"), "snapshot_data_invalid"),
        (RuntimeError("invalid schema"), "snapshot_data_invalid"),
        (RuntimeError("json error"), "snapshot_data_invalid"),
        (KeyError(), "snapshot_data_invalid"),
        (KeyError("missing"), "snapshot_data_invalid"),
        (RuntimeError("unreadable snapshot"), "snapshot_data_invalid"),
        (RuntimeError("missing field"), "snapshot_data_invalid"),
        (RuntimeError("broker token expired"), "broker_token_expired"),
        (RuntimeError("tokens expired"), "broker_token_expired"),
        (RuntimeError("token_expired"), "broker_token_expired"),
        (RuntimeError("expired token"), "broker_token_expired"),
        (RuntimeError("token is revoked"), "broker_token_expired"),
        (RuntimeError("token is expired"), "broker_token_expired"),
        (RuntimeError("401001"), "broker_token_expired"),
        (TimeoutError("upstream timeout"), "broker_upstream_timeout"),
        (RuntimeError("timeouts occurred"), "broker_upstream_timeout"),
        (RuntimeError("deadline exceeded"), "broker_upstream_timeout"),
        (RuntimeError("timed out"), "broker_upstream_timeout"),
        (RuntimeError("gateway 504"), "broker_upstream_timeout"),
        (RuntimeError("broker auth rejected"), "broker_auth_rejected"),
        (PermissionError("denied"), "broker_auth_rejected"),
        (RuntimeError("401 unauthorized"), "broker_auth_rejected"),
        (RuntimeError("403 forbidden"), "broker_auth_rejected"),
        (RuntimeError("forbidden"), "broker_auth_rejected"),
        (RuntimeError("not authorized"), "broker_auth_rejected"),
        (RuntimeError("login failed"), "broker_auth_rejected"),
        (RuntimeError("access rejected"), "broker_auth_rejected"),
        (RuntimeError("credential invalid"), "broker_auth_rejected"),
        (RuntimeError("token missing"), "broker_auth_rejected"),
        (RuntimeError("token invalid"), "broker_auth_rejected"),
        (RuntimeError("403205 ip is not allowed"), "broker_auth_rejected"),
        (RuntimeError("signature mismatch"), "broker_auth_rejected"),
        (RuntimeError("app key invalid"), "broker_auth_rejected"),
        (RuntimeError("authentication timeout"), "broker_auth_rejected"),
        (ConnectionError("connection refused"), "broker_upstream_timeout"),
        (RuntimeError("connection refused"), "broker_upstream_timeout"),
        (RuntimeError("network unreachable"), "broker_upstream_timeout"),
        (RuntimeError("collection failed"), "collection_error"),
        (RuntimeError("unexpected"), "collection_error"),
        (RuntimeError("author wrote a book"), "collection_error"),
    ],
)
def test_classify_snapshot_failure_category(exc: BaseException, expected: str) -> None:
    assert classify_snapshot_failure_category(exc) == expected
    assert classify_snapshot_failure_category(exc) in SAFE_SNAPSHOT_FAILURE_CATEGORIES


def test_classify_snapshot_failure_category_honours_data_invalid_types() -> None:
    assert (
        classify_snapshot_failure_category(
            ValueError("arbitrary broker text"),
            data_invalid_types=(ValueError,),
        )
        == "snapshot_data_invalid"
    )
    assert (
        classify_snapshot_failure_category(
            RuntimeError("arbitrary broker text"),
            data_invalid_types=(ValueError,),
        )
        == "collection_error"
    )


def test_classify_snapshot_failure_category_never_returns_exception_text() -> None:
    category = classify_snapshot_failure_category(
        RuntimeError("account U12345678 token expired at gs://example-bucket")
    )
    assert category == "broker_token_expired"
    assert "U12345678" not in category
    assert "example-bucket" not in category


def test_classify_snapshot_failure_category_non_exception_falls_back() -> None:
    assert classify_snapshot_failure_category("not an exception") == "collection_error"  # type: ignore[arg-type]


def test_classify_snapshot_failure_category_ignores_bad_type_tuple() -> None:
    assert (
        classify_snapshot_failure_category(
            RuntimeError("anything"),
            data_invalid_types=("not-a-type",),  # type: ignore[arg-type]
        )
        == "collection_error"
    )


def test_sanitize_error_reason_uses_closed_allowlist() -> None:
    assert sanitize_error_reason(" broker_token_expired ") == "broker_token_expired"
    assert sanitize_error_reason("raw broker text") == "collection_error"
    assert sanitize_error_reason(None) == "collection_error"
    assert sanitize_error_reason(123) == "collection_error"
    assert sanitize_error_reason("BROKER_TOKEN_EXPIRED") == "collection_error"
    assert sanitize_error_reason("safe", allowed={"safe"}, fallback="safe") == "safe"
    assert sanitize_error_reason("raw", allowed={"safe"}, fallback="safe") == "safe"
    with pytest.raises(ValueError, match="invalid_fallback_reason"):
        sanitize_error_reason("raw", allowed={"safe"}, fallback="other")
    with pytest.raises(ValueError, match="invalid_fallback_reason"):
        sanitize_error_reason("raw", allowed=set(), fallback="")


# ---------------------------------------------------------------------------
# routine_observation_counts reconciliation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("existing", "incoming", "expected"),
    [
        ({}, None, (False, None)),
        ({"other": 1}, None, (False, None)),
        ({"routine_observation_counts": None}, None, (True, None)),
        ({"routine_observation_counts": {}}, None, (True, {})),
        (
            {"routine_observation_counts": {"watch": 1}},
            None,
            (True, {"watch": 1}),
        ),
        ({}, {}, (True, {})),
        ({}, {"watch": 0}, (True, {"watch": 0})),
        ({"routine_observation_counts": None}, {}, (True, {})),
        ({"routine_observation_counts": {}}, {}, (True, {})),
        (
            {"routine_observation_counts": {"watch": 1}},
            {"watch": 1},
            (True, {"watch": 1}),
        ),
        (
            {"routine_observation_counts": {"watch": 0, "panic_reversal": 2}},
            {"panic_reversal": 2, "watch": 0},
            (True, {"watch": 0, "panic_reversal": 2}),
        ),
    ],
)
def test_reconcile_routine_observation_counts_equivalent_cases(
    existing: dict[str, object],
    incoming: object,
    expected: tuple[bool, dict[str, int] | None],
) -> None:
    assert reconcile_routine_observation_counts(existing, incoming) == expected


@pytest.mark.parametrize(
    ("existing", "incoming"),
    [
        ({"routine_observation_counts": {"watch": 1}}, {"watch": 2}),
        ({"routine_observation_counts": {"watch": 1}}, {}),
        ({"routine_observation_counts": None}, {"watch": 1}),
        ({"routine_observation_counts": {}}, {"watch": 1}),
        (
            {"routine_observation_counts": {"watch": 1}},
            {"watch": 1, "panic_reversal": 0},
        ),
    ],
)
def test_reconcile_routine_observation_counts_conflicts(
    existing: dict[str, object],
    incoming: object,
) -> None:
    with pytest.raises(ValueError) as excinfo:
        reconcile_routine_observation_counts(existing, incoming)
    assert str(excinfo.value) == "candidate_plugin_observations_conflict"


@pytest.mark.parametrize(
    "incoming",
    [
        {"unknown": 1},
        {"watch": -1},
        {"watch": 1.0},
        {"watch": "1"},
        {"watch": True},
        {"watch": False},
        {"watch": None},
        [("watch", 1)],
        "watch",
        1,
    ],
)
def test_reconcile_routine_observation_counts_rejects_invalid_incoming(
    incoming: object,
) -> None:
    with pytest.raises(ValueError) as excinfo:
        reconcile_routine_observation_counts({}, incoming)
    assert str(excinfo.value) == "candidate_plugin_observations_invalid"


@pytest.mark.parametrize(
    "existing",
    [
        {"routine_observation_counts": []},
        {"routine_observation_counts": "watch"},
        {"routine_observation_counts": 1},
    ],
)
def test_reconcile_routine_observation_counts_rejects_invalid_existing(
    existing: dict[str, object],
) -> None:
    with pytest.raises(ValueError) as excinfo:
        reconcile_routine_observation_counts(existing, None)
    assert str(excinfo.value) == "candidate_plugin_observations_invalid"


@pytest.mark.parametrize(
    "existing",
    [
        {"routine_observation_counts": {"watch": True}},
        {"routine_observation_counts": {"watch": -1}},
        {"routine_observation_counts": {"unknown": 1}},
    ],
)
def test_reconcile_routine_observation_counts_rejects_invalid_existing_on_compare(
    existing: dict[str, object],
) -> None:
    with pytest.raises(ValueError) as excinfo:
        reconcile_routine_observation_counts(existing, {"watch": 1})
    assert str(excinfo.value) == "candidate_plugin_observations_invalid"


def test_reconcile_routine_observation_counts_rejects_non_mapping_existing() -> None:
    with pytest.raises(ValueError) as excinfo:
        reconcile_routine_observation_counts([], None)  # type: ignore[arg-type]
    assert str(excinfo.value) == "candidate_plugin_observations_invalid"


def test_reconcile_routine_observation_counts_supports_custom_keys() -> None:
    assert reconcile_routine_observation_counts(
        {},
        {"custom": 2},
        allowed_keys={"custom"},
    ) == (True, {"custom": 2})
    with pytest.raises(ValueError) as excinfo:
        reconcile_routine_observation_counts(
            {},
            {"watch": 1},
            allowed_keys={"custom"},
        )
    assert str(excinfo.value) == "candidate_plugin_observations_invalid"


def test_reconcile_routine_observation_counts_returns_copies() -> None:
    old = {"watch": 1}
    existing = {"routine_observation_counts": old}
    has_value, value = reconcile_routine_observation_counts(existing, None)
    assert has_value is True
    assert value == {"watch": 1}
    assert value is not old
    assert value is not None
    value["watch"] = 99
    assert old == {"watch": 1}

    incoming = {"watch": 2}
    has_value, value = reconcile_routine_observation_counts(
        {"routine_observation_counts": {"watch": 2}},
        incoming,
    )
    assert has_value is True
    assert value == {"watch": 2}
    assert value is not incoming
    assert value is not None
    value["watch"] = 99
    assert incoming == {"watch": 2}


def test_reconcile_routine_observation_counts_accepts_mapping_proxy() -> None:
    existing = MappingProxyType({"routine_observation_counts": MappingProxyType({"watch": 1})})
    assert reconcile_routine_observation_counts(existing, {"watch": 1}) == (
        True,
        {"watch": 1},
    )


# ---------------------------------------------------------------------------
# qsl.broker_heartbeat.v1 observation builder
# ---------------------------------------------------------------------------


def test_build_broker_heartbeat_observation_happy_path() -> None:
    observation = _observation(latency_ms=120, reason_code="gateway.ok")
    assert observation == {
        "schema": HEARTBEAT_SCHEMA,
        "schema_version": HEARTBEAT_SCHEMA,
        "source": "ibkr-gateway",
        "status": "ok",
        "observed_at": "2026-11-30T12:00:00Z",
        "latency_ms": 120,
        "reason_code": "gateway.ok",
    }


def test_build_broker_heartbeat_observation_accepts_positional_arguments() -> None:
    assert build_broker_heartbeat_observation("ibkr-gateway", "ok", NOW) == _observation()


def test_build_broker_heartbeat_observation_omits_optional_fields() -> None:
    observation = _observation()
    assert observation == {
        "schema": HEARTBEAT_SCHEMA,
        "schema_version": HEARTBEAT_SCHEMA,
        "source": "ibkr-gateway",
        "status": "ok",
        "observed_at": "2026-11-30T12:00:00Z",
    }
    assert "latency_ms" not in observation
    assert "reason_code" not in observation


def test_build_broker_heartbeat_observation_formats_rfc3339_utc() -> None:
    plus_one = NOW.astimezone(timezone(timedelta(hours=1)))
    assert _observation(observed_at=plus_one)["observed_at"] == "2026-11-30T12:00:00Z"
    assert (
        _observation(observed_at=NOW.replace(microsecond=123456))["observed_at"]
        == "2026-11-30T12:00:00.123456Z"
    )
    assert (
        _observation(observed_at=NOW.replace(microsecond=120000))["observed_at"]
        == "2026-11-30T12:00:00.120000Z"
    )


def test_build_broker_heartbeat_observation_strips_source() -> None:
    assert _observation(source="  ibkr-gateway  ")["source"] == "ibkr-gateway"


@pytest.mark.parametrize("source", [None, 1, "", "   ", object()])
def test_build_broker_heartbeat_observation_rejects_bad_source(source: object) -> None:
    with pytest.raises(ValueError, match="invalid_source"):
        _observation(source=source)


@pytest.mark.parametrize("status", [None, "", "OK", "unknown", 1])
def test_build_broker_heartbeat_observation_rejects_bad_status(status: object) -> None:
    with pytest.raises(ValueError, match="invalid_status"):
        _observation(status=status)


@pytest.mark.parametrize(
    "observed_at",
    [None, "2026-11-30T12:00:00Z", date(2026, 11, 30), datetime(2026, 11, 30, 12, 0)],
)
def test_build_broker_heartbeat_observation_rejects_bad_timestamp(
    observed_at: object,
) -> None:
    with pytest.raises(ValueError, match="invalid_observed_at"):
        _observation(observed_at=observed_at)


@pytest.mark.parametrize("latency_ms", [0, 1, 1.5, 100.0, 10**9])
def test_build_broker_heartbeat_observation_accepts_valid_latency(
    latency_ms: int | float,
) -> None:
    assert _observation(latency_ms=latency_ms)["latency_ms"] == latency_ms


@pytest.mark.parametrize(
    "latency_ms",
    [
        True,
        False,
        -1,
        -0.5,
        float("nan"),
        float("inf"),
        float("-inf"),
        "100",
        10**400,
        object(),
    ],
)
def test_build_broker_heartbeat_observation_rejects_bad_latency(
    latency_ms: object,
) -> None:
    with pytest.raises(ValueError, match="invalid_latency_ms"):
        _observation(latency_ms=latency_ms)


@pytest.mark.parametrize(
    "reason_code",
    ["ok", "broker.auth_rejected", "a", "a" * 64, "a-b_c.d", "gateway.timeout"],
)
def test_build_broker_heartbeat_observation_accepts_valid_reason_code(
    reason_code: str,
) -> None:
    assert _observation(reason_code=reason_code)["reason_code"] == reason_code


@pytest.mark.parametrize(
    "reason_code",
    ["", "Bad", "bad code", "bad/code", "a" * 65, 1, object()],
)
def test_build_broker_heartbeat_observation_rejects_bad_reason_code(
    reason_code: object,
) -> None:
    with pytest.raises(ValueError, match="invalid_reason_code"):
        _observation(reason_code=reason_code)


def test_build_broker_heartbeat_observation_integrates_with_evaluator() -> None:
    observation = _observation(latency_ms=10)
    decision = evaluate_broker_heartbeat(
        [observation],
        required_sources=["ibkr-gateway"],
        now=NOW,
    )
    assert decision.healthy is True
    assert decision.reason_codes == ()
    assert decision.sources == {"ibkr-gateway": "ok"}
    assert decision.degraded is False


def test_build_broker_heartbeat_observation_integrates_after_json_round_trip() -> None:
    observation = _observation()
    round_tripped = json.loads(json.dumps(observation))
    decision = evaluate_broker_heartbeat(
        [round_tripped],
        required_sources=["ibkr-gateway"],
        now=NOW,
    )
    assert decision.healthy is True


def test_build_broker_heartbeat_observation_degraded_and_failed() -> None:
    degraded = _observation(status="degraded")
    assert (
        evaluate_broker_heartbeat(
            [degraded],
            required_sources=["ibkr-gateway"],
            now=NOW,
        ).healthy
        is False
    )
    allowed = evaluate_broker_heartbeat(
        [degraded],
        required_sources=["ibkr-gateway"],
        now=NOW,
        allow_degraded=True,
    )
    assert allowed.healthy is True
    assert allowed.degraded is True

    failed = _observation(status="failed")
    failed_decision = evaluate_broker_heartbeat(
        [failed],
        required_sources=["ibkr-gateway"],
        now=NOW,
    )
    assert failed_decision.healthy is False
    assert "FAILED_SOURCE:ibkr-gateway" in failed_decision.reason_codes


def test_build_broker_heartbeat_observation_stale_source() -> None:
    stale = _observation(observed_at=NOW - timedelta(minutes=3))
    decision = evaluate_broker_heartbeat(
        [stale],
        required_sources=["ibkr-gateway"],
        now=NOW,
    )
    assert decision.healthy is False
    assert "STALE_SOURCE:ibkr-gateway" in decision.reason_codes


def test_evaluator_rejects_wrong_schema_version() -> None:
    observation = _observation()
    observation["schema_version"] = "other"
    decision = evaluate_broker_heartbeat(
        [observation],
        required_sources=["ibkr-gateway"],
        now=NOW,
    )
    assert decision.healthy is False
    assert "INVALID_SCHEMA" in decision.reason_codes


def test_evaluator_still_accepts_legacy_schema_key() -> None:
    legacy = {
        "schema": HEARTBEAT_SCHEMA,
        "source": "ibkr-gateway",
        "status": "ok",
        "observed_at": "2026-11-30T12:00:00Z",
    }
    decision = evaluate_broker_heartbeat(
        [legacy],
        required_sources=["ibkr-gateway"],
        now=NOW,
    )
    assert decision.healthy is True


def test_evaluator_rejects_conflicting_schema_and_schema_version() -> None:
    for conflicting in (
        {
            "schema": HEARTBEAT_SCHEMA,
            "schema_version": "other",
            "source": "ibkr-gateway",
            "status": "ok",
            "observed_at": "2026-11-30T12:00:00Z",
        },
        {
            "schema": "other",
            "schema_version": HEARTBEAT_SCHEMA,
            "source": "ibkr-gateway",
            "status": "ok",
            "observed_at": "2026-11-30T12:00:00Z",
        },
    ):
        decision = evaluate_broker_heartbeat(
            [conflicting],
            required_sources=["ibkr-gateway"],
            now=NOW,
        )
        assert decision.healthy is False
        assert "INVALID_SCHEMA" in decision.reason_codes


def test_evaluator_accepts_schema_version_only_payload() -> None:
    payload = {
        "schema_version": HEARTBEAT_SCHEMA,
        "source": "ibkr-gateway",
        "status": "ok",
        "observed_at": "2026-11-30T12:00:00Z",
    }
    decision = evaluate_broker_heartbeat(
        [payload],
        required_sources=["ibkr-gateway"],
        now=NOW,
    )
    assert decision.healthy is True


def test_classifier_handles_exact_codes_and_504_url_with_auth_path() -> None:
    assert classify_snapshot_failure_category(RuntimeError("invalid row 4032")) == "snapshot_data_invalid"
    assert classify_snapshot_failure_category(RuntimeError("invalid row 403")) == "snapshot_data_invalid"
    assert classify_snapshot_failure_category(RuntimeError("api key invalid")) == "broker_auth_rejected"
    assert classify_snapshot_failure_category(RuntimeError("denied")) == "broker_auth_rejected"
    assert classify_snapshot_failure_category(RuntimeError("HTTP 403")) == "broker_auth_rejected"
    assert classify_snapshot_failure_category(RuntimeError("HTTP status 401")) == "broker_auth_rejected"
    assert (
        classify_snapshot_failure_category(
            RuntimeError("HTTP Error 504: Gateway Timeout for url: https://example.com/auth")
        )
        == "broker_upstream_timeout"
    )
    assert (
        classify_snapshot_failure_category(
            RuntimeError("HTTP Error 504: Gateway Timeout for url: https://host.example/403/x")
        )
        == "broker_upstream_timeout"
    )
    assert classify_snapshot_failure_category(RuntimeError("401003 access token expired")) == "broker_token_expired"
    assert classify_snapshot_failure_category(RuntimeError("401004 token invalid")) == "broker_auth_rejected"
    assert classify_snapshot_failure_category(RuntimeError("403205 ip is not allowed")) == "broker_auth_rejected"


def test_reconcile_validates_existing_mapping_when_incoming_is_none() -> None:
    with pytest.raises(ValueError, match="candidate_plugin_observations_invalid"):
        reconcile_routine_observation_counts({"routine_observation_counts": {"watch": True}}, None)


def test_evaluator_accepts_matching_schema_and_schema_version() -> None:
    dual = {
        "schema": HEARTBEAT_SCHEMA,
        "schema_version": HEARTBEAT_SCHEMA,
        "source": "ibkr-gateway",
        "status": "ok",
        "observed_at": "2026-11-30T12:00:00Z",
    }
    decision = evaluate_broker_heartbeat(
        [dual],
        required_sources=["ibkr-gateway"],
        now=NOW,
    )
    assert decision.healthy is True


def test_evaluator_accepts_builder_microsecond_timestamp_end_to_end() -> None:
    observed_at = datetime(2026, 11, 30, 11, 59, 58, 120000, tzinfo=timezone.utc)
    observation = build_broker_heartbeat_observation(
        source="ibkr-gateway",
        status="ok",
        observed_at=observed_at,
        latency_ms=42.5,
    )
    assert observation["observed_at"] == "2026-11-30T11:59:58.120000Z"
    decision = evaluate_broker_heartbeat(
        [observation],
        required_sources=["ibkr-gateway"],
        now=NOW,
    )
    assert decision.healthy is True
    assert decision.reason_codes == ()
    assert decision.sources == {"ibkr-gateway": "ok"}

    slow_obs = build_broker_heartbeat_observation(
        source="ibkr-gateway",
        status="ok",
        observed_at=observed_at,
        latency_ms=5000.5,
    )
    slow_decision = evaluate_broker_heartbeat(
        [slow_obs],
        required_sources=["ibkr-gateway"],
        now=NOW,
    )
    assert slow_decision.healthy is False
    assert "SLOW_SOURCE:ibkr-gateway" in slow_decision.reason_codes
