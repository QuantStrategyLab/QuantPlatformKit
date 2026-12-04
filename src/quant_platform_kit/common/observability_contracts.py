"""Pure cross-platform observability contracts shared by QPK consumers.

The helpers in this module are deterministic and perform no I/O. They have no
broker, account, order, or trading authority.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from typing import AbstractSet

HEARTBEAT_SCHEMA = "qsl.broker_heartbeat.v1"
STATUS_OK = "ok"
STATUS_DEGRADED = "degraded"
STATUS_FAILED = "failed"

STATIC_SOURCE_BINDING_KIND = "deployment_scope_stable"
LEGACY_SOURCE_BINDING_KIND = "deployment_scope_token_version"
VALID_SOURCE_BINDING_KINDS = frozenset(
    {STATIC_SOURCE_BINDING_KIND, LEGACY_SOURCE_BINDING_KIND}
)

SAFE_SNAPSHOT_FAILURE_CATEGORIES = frozenset(
    {
        "snapshot_data_invalid",
        "broker_token_expired",
        "broker_auth_rejected",
        "broker_upstream_timeout",
        "collection_error",
    }
)

ALLOWED_ROUTINE_OBSERVATION_KEYS = frozenset(
    {"watch", "opportunity_watch", "panic_reversal", "taco_rebound"}
)

_SNAPSHOT_DATA_INVALID = "snapshot_data_invalid"
_BROKER_TOKEN_EXPIRED = "broker_token_expired"
_BROKER_AUTH_REJECTED = "broker_auth_rejected"
_BROKER_UPSTREAM_TIMEOUT = "broker_upstream_timeout"
_COLLECTION_ERROR = "collection_error"

_BOUND = "bound"
_UNAVAILABLE = "unavailable"
_OBSERVATION_COUNTS_KEY = "routine_observation_counts"
_INVALID_OBSERVATIONS = "candidate_plugin_observations_invalid"
_CONFLICTING_OBSERVATIONS = "candidate_plugin_observations_conflict"

_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_REASON_CODE_PATTERN = re.compile(r"^[a-z0-9_.-]{1,64}$")
_WORD_PATTERN = re.compile(r"[a-z0-9]+")
_CAMEL_BOUNDARY_PATTERN = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_ACRONYM_BOUNDARY_PATTERN = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")

_HEARTBEAT_STATUSES = frozenset({STATUS_OK, STATUS_DEGRADED, STATUS_FAILED})

_TOKEN_WORDS = frozenset({"token", "tokens"})
_TOKEN_EXPIRY_WORDS = frozenset({"expire", "expired", "expires", "expiry", "revoked"})
_TIMEOUT_WORDS = frozenset({"timeout", "timeouts", "deadline"})
_AUTH_WORDS = frozenset(
    {
        "auth",
        "authentication",
        "authorization",
        "unauthorized",
        "unauthenticated",
        "forbidden",
        "permission",
        "denied",
        "signature",
    }
)
_HTTP_AUTH_STATUS_PATTERN = re.compile(
    r"(?:\b(?:http|status|code|error|response|request|gateway|broker)\b[^a-z0-9]{0,16}\b(?:401|403)\b)"
    r"|(?:\b(?:401|403)\b[^a-z0-9]{0,16}\b(?:unauthorized|forbidden|auth|denied|error)\b)",
    re.IGNORECASE,
)
_DATA_INVALID_WORDS = frozenset(
    {
        "invalid",
        "malformed",
        "corrupt",
        "corrupted",
        "validation",
        "schema",
        "parse",
        "parsing",
        "decode",
        "decoding",
        "json",
        "serialization",
        "deserialization",
    }
)


def _unavailable_source_binding(
    kind: str = STATIC_SOURCE_BINDING_KIND,
) -> dict[str, object]:
    return {"kind": kind, "status": _UNAVAILABLE, "id": None}


def _required_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _canonical_json_sha256(payload: Mapping[str, str]) -> str:
    encoded = json.dumps(
        dict(payload),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_static_source_binding(
    *,
    project_id: str | None,
    service: str | None,
    account_scope: str | None,
    region: str | None = None,
) -> dict[str, object]:
    """Build a stable deployment-scope source binding.

    The digest uses the same canonical JSON shape as
    ``LongBridgePlatform/src/longbridge_platform/application/broker_reconciliation.py``
    (``build_account_snapshot_source_binding(..., stable_binding=True)``):
    sorted keys (``account_scope`` uppercased, ``project_id``, ``service``,
    optional non-empty ``region``), compact separators, and ASCII escaping.
    Missing or non-string required fields stay unavailable.
    """
    project = _required_text(project_id)
    service_name = _required_text(service)
    scope = _required_text(account_scope)
    if project is None or service_name is None or scope is None:
        return _unavailable_source_binding()
    if region is not None and not isinstance(region, str):
        return _unavailable_source_binding()

    payload: dict[str, str] = {
        "account_scope": scope.upper(),
        "project_id": project,
        "service": service_name,
    }
    region_name = region.strip() if isinstance(region, str) else ""
    if region_name:
        payload["region"] = region_name

    return {
        "kind": STATIC_SOURCE_BINDING_KIND,
        "status": _BOUND,
        "id": _canonical_json_sha256(payload),
    }


def validate_source_binding(
    value: object,
    *,
    allowed_kinds: AbstractSet[str] = VALID_SOURCE_BINDING_KINDS,
) -> dict[str, object]:
    """Validate and normalize a source binding, failing closed on any defect."""
    if not isinstance(value, Mapping):
        return _unavailable_source_binding()
    kind = value.get("kind")
    recognized_kind = (
        kind
        if isinstance(kind, str) and kind in allowed_kinds
        else STATIC_SOURCE_BINDING_KIND
    )
    binding_id = value.get("id")
    if (
        isinstance(kind, str)
        and kind in allowed_kinds
        and value.get("status") == _BOUND
        and isinstance(binding_id, str)
        and _SHA256_PATTERN.fullmatch(binding_id) is not None
    ):
        return {"kind": kind, "status": _BOUND, "id": binding_id}
    return _unavailable_source_binding(kind=recognized_kind)


_URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)


def _exception_words(exc: BaseException) -> frozenset[str]:
    parts = (type(exc).__name__, str(exc))
    words: list[str] = []
    for part in parts:
        cleaned = _URL_PATTERN.sub(" ", part)
        text = cleaned.replace("_", " ").replace("-", " ")
        text = _CAMEL_BOUNDARY_PATTERN.sub(" ", text)
        text = _ACRONYM_BOUNDARY_PATTERN.sub(" ", text)
        words.extend(_WORD_PATTERN.findall(text.lower()))
    return frozenset(words)


def _is_token_expired(words: frozenset[str]) -> bool:
    if words & {"401001", "401003"}:
        return True
    return bool(words & _TOKEN_WORDS) and bool(words & _TOKEN_EXPIRY_WORDS)


def _is_upstream_timeout(words: frozenset[str]) -> bool:
    if words & _TIMEOUT_WORDS:
        return True
    if "timed" in words and "out" in words:
        return True
    if "time" in words and "out" in words:
        return True
    if words & {"connect", "connection", "network", "socket"}:
        return True
    return False


def _is_auth_rejected(words: frozenset[str], cleaned_text: str = "") -> bool:
    if words & _AUTH_WORDS:
        return True
    if words & {"401004", "403205"}:
        return True
    if cleaned_text and _HTTP_AUTH_STATUS_PATTERN.search(cleaned_text):
        return True
    if ("app" in words or "api" in words) and "key" in words:
        return True
    if "access" in words and ("denied" in words or "rejected" in words):
        return True
    if ("credential" in words or "credentials" in words) and (
        words & {"invalid", "missing", "rejected", "revoked"}
    ):
        return True
    if words & _TOKEN_WORDS and words & {"invalid", "missing", "rejected"}:
        return True
    if "not" in words and "authorized" in words:
        return True
    if ("login" in words or "signin" in words) and (
        "failed" in words or "rejected" in words
    ):
        return True
    return False


def _is_data_invalid(words: frozenset[str]) -> bool:
    if words & _DATA_INVALID_WORDS:
        return True
    if ("key" in words or "index" in words) and "error" in words:
        return True
    if ("data" in words or "payload" in words or "snapshot" in words) and (
        words & {"bad", "missing", "unexpected", "unreadable"}
    ):
        return True
    if "missing" in words and words & {"column", "field", "key"}:
        return True
    return False


def classify_snapshot_failure_category(
    exc: BaseException,
    *,
    data_invalid_types: tuple[type[BaseException], ...] = (),
) -> str:
    """Map an exception to one closed snapshot failure category.

    The exception class and message are only used as redacted matching input;
    arbitrary exception text is never returned to callers.
    """
    if not isinstance(exc, BaseException):
        return _COLLECTION_ERROR
    if data_invalid_types:
        try:
            if isinstance(exc, data_invalid_types):
                return _SNAPSHOT_DATA_INVALID
        except TypeError:
            # Never-raise invariant: malformed caller type tuples degrade safely
            # to closed-set word heuristics instead of leaking raw exceptions.
            pass

    words = _exception_words(exc)
    cleaned_text = _URL_PATTERN.sub(" ", f"{type(exc).__name__} {exc}")
    if _is_token_expired(words):
        return _BROKER_TOKEN_EXPIRED
    if isinstance(exc, (TimeoutError, ConnectionError)) or "504" in words:
        return _BROKER_UPSTREAM_TIMEOUT
    if _is_auth_rejected(words, cleaned_text):
        return _BROKER_AUTH_REJECTED
    if _is_upstream_timeout(words):
        return _BROKER_UPSTREAM_TIMEOUT
    if _is_data_invalid(words):
        return _SNAPSHOT_DATA_INVALID
    return _COLLECTION_ERROR


def sanitize_error_reason(
    reason: object,
    *,
    allowed: AbstractSet[str] = SAFE_SNAPSHOT_FAILURE_CATEGORIES,
    fallback: str = _COLLECTION_ERROR,
) -> str:
    """Return an allowlisted reason code, or an allowlisted fallback."""
    if not isinstance(fallback, str) or fallback not in allowed:
        raise ValueError("invalid_fallback_reason")
    if isinstance(reason, str):
        candidate = reason.strip()
        if candidate in allowed:
            return candidate
    return fallback


def _validate_observation_counts(
    value: object,
    *,
    allowed_keys: AbstractSet[str],
) -> dict[str, int]:
    if not isinstance(value, Mapping):
        raise ValueError(_INVALID_OBSERVATIONS)
    normalized: dict[str, int] = {}
    for key, count in value.items():
        if key not in allowed_keys:
            raise ValueError(_INVALID_OBSERVATIONS)
        if type(count) is not int or count < 0:
            raise ValueError(_INVALID_OBSERVATIONS)
        normalized[key] = count
    return normalized


def reconcile_routine_observation_counts(
    existing_source: Mapping[str, object],
    incoming: object,
    *,
    allowed_keys: AbstractSet[str] = ALLOWED_ROUTINE_OBSERVATION_KEYS,
) -> tuple[bool, dict[str, int] | None]:
    """Reconcile digest-candidate observation counts symmetrically.

    Returns ``(has_value, value)`` so callers can keep an omitted key omitted
    when the incoming side has no value. Malformed incoming values, malformed
    existing values being compared, and genuine non-empty mismatches fail
    closed with ``ValueError``.
    """
    if not isinstance(existing_source, Mapping):
        raise ValueError(_INVALID_OBSERVATIONS)

    key_present = _OBSERVATION_COUNTS_KEY in existing_source
    old_value = existing_source.get(_OBSERVATION_COUNTS_KEY)
    if key_present and old_value is not None and not isinstance(old_value, Mapping):
        raise ValueError(_INVALID_OBSERVATIONS)

    if incoming is None:
        if not key_present:
            return False, None
        if old_value is None:
            return True, None
        return True, _validate_observation_counts(old_value, allowed_keys=allowed_keys)

    incoming_norm = _validate_observation_counts(incoming, allowed_keys=allowed_keys)
    if key_present:
        old_norm = (
            {}
            if old_value is None
            else _validate_observation_counts(old_value, allowed_keys=allowed_keys)
        )
        if old_norm != incoming_norm:
            raise ValueError(_CONFLICTING_OBSERVATIONS)
    return True, dict(incoming_norm)


def _format_rfc3339_utc(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("invalid_observed_at")
    utc_value = value.astimezone(timezone.utc)
    formatted = utc_value.strftime("%Y-%m-%dT%H:%M:%S")
    if utc_value.microsecond:
        formatted += f".{utc_value.microsecond:06d}"
    return f"{formatted}Z"


def build_broker_heartbeat_observation(
    source: str,
    status: str,
    observed_at: datetime,
    latency_ms: int | float | None = None,
    reason_code: str | None = None,
) -> dict[str, object]:
    """Build one ``qsl.broker_heartbeat.v1`` observation without performing I/O."""
    if not isinstance(source, str):
        raise ValueError("invalid_source")
    source_name = source.strip()
    if not source_name:
        raise ValueError("invalid_source")

    if not isinstance(status, str) or status not in _HEARTBEAT_STATUSES:
        raise ValueError("invalid_status")

    observation: dict[str, object] = {
        "schema": HEARTBEAT_SCHEMA,
        "schema_version": HEARTBEAT_SCHEMA,
        "source": source_name,
        "status": status,
        "observed_at": _format_rfc3339_utc(observed_at),
    }

    if latency_ms is not None:
        if isinstance(latency_ms, bool) or not isinstance(latency_ms, (int, float)):
            raise ValueError("invalid_latency_ms")
        try:
            latency_value = float(latency_ms)
        except OverflowError as exc:
            raise ValueError("invalid_latency_ms") from exc
        if not math.isfinite(latency_value) or latency_value < 0:
            raise ValueError("invalid_latency_ms")
        observation["latency_ms"] = latency_ms

    if reason_code is not None:
        if not isinstance(reason_code, str) or _REASON_CODE_PATTERN.fullmatch(reason_code) is None:
            raise ValueError("invalid_reason_code")
        observation["reason_code"] = reason_code

    return observation


__all__ = (
    "ALLOWED_ROUTINE_OBSERVATION_KEYS",
    "HEARTBEAT_SCHEMA",
    "LEGACY_SOURCE_BINDING_KIND",
    "SAFE_SNAPSHOT_FAILURE_CATEGORIES",
    "STATIC_SOURCE_BINDING_KIND",
    "STATUS_DEGRADED",
    "STATUS_FAILED",
    "STATUS_OK",
    "VALID_SOURCE_BINDING_KINDS",
    "build_broker_heartbeat_observation",
    "build_static_source_binding",
    "classify_snapshot_failure_category",
    "reconcile_routine_observation_counts",
    "sanitize_error_reason",
    "validate_source_binding",
)
