"""Broker and gateway heartbeat contract for order-path callers.

Callers collect one heartbeat observation per required source (broker gateway,
market-data adapter, VPS probe) and evaluate them immediately before an order
submission. The evaluator fails closed: a missing, malformed, stale, failed,
degraded, or slow source makes the aggregate unhealthy unless the caller
explicitly accepts degraded sources.

The module performs no I/O. It does not call a broker and has no order, account,
or runtime authority.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import re

from quant_platform_kit.common.jsonio import strict_json_loads
from quant_platform_kit.common.observability_contracts import (
    HEARTBEAT_SCHEMA,
    STATUS_DEGRADED,
    STATUS_FAILED,
    STATUS_OK,
)

DEFAULT_MAX_AGE = timedelta(minutes=2)
DEFAULT_MAX_LATENCY_MS = 5_000
MAX_CLOCK_SKEW = timedelta(minutes=5)

_STATUSES = frozenset({STATUS_OK, STATUS_DEGRADED, STATUS_FAILED})

_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


class BrokerHeartbeatError(ValueError):
    """Raised when evaluator configuration is invalid."""


@dataclass(frozen=True)
class HeartbeatDecision:
    """Aggregate heartbeat state for the required sources."""

    healthy: bool
    reason_codes: tuple[str, ...]
    checked_at: datetime
    sources: Mapping[str, str]
    degraded: bool

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-serializable decision for logs and receipts."""
        return {
            "healthy": self.healthy,
            "reason_codes": list(self.reason_codes),
            "checked_at": self.checked_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "sources": dict(self.sources),
            "degraded": self.degraded,
        }


def _require_aware(value: object, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise BrokerHeartbeatError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise BrokerHeartbeatError(f"{field_name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not _RFC3339_RE.fullmatch(value.strip()):
        raise ValueError("timestamp must be RFC 3339")
    text = value.strip()
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _decode(observation: object) -> Mapping[str, object]:
    if isinstance(observation, Mapping):
        return observation
    if isinstance(observation, bytes):
        observation = observation.decode("utf-8")
    if isinstance(observation, str):
        parsed = strict_json_loads(observation)
        if isinstance(parsed, Mapping):
            return parsed
    raise ValueError("observation must be a JSON object")


def _validate_source(source: object) -> str:
    if not isinstance(source, str) or not source or source != source.strip():
        raise ValueError("source must be a non-empty string")
    return source


def _validate_required(required_sources: Sequence[str]) -> list[str]:
    required = [_validate_source(source) for source in required_sources]
    if not required:
        raise BrokerHeartbeatError("required_sources must not be empty")
    return required


def _index_observations(
    observations: Sequence[object], required: frozenset[str]
) -> tuple[dict[str, Mapping[str, object]], list[str]]:
    parsed: dict[str, Mapping[str, object]] = {}
    reasons: list[str] = []
    for observation in observations:
        try:
            payload = _decode(observation)
        except (ValueError, UnicodeDecodeError):
            reasons.append("INVALID_OBSERVATION")
            continue
        raw_source = payload.get("source")
        if isinstance(raw_source, str) and raw_source not in required:
            continue
        # New collectors emit schema_version; keep accepting legacy schema,
        # but reject payloads where both fields are present and disagree.
        if "schema" in payload and "schema_version" in payload:
            if payload.get("schema") != payload.get("schema_version"):
                reasons.append("INVALID_SCHEMA")
                continue
            schema_value = payload.get("schema_version")
        else:
            schema_value = (
                payload.get("schema")
                if "schema" in payload
                else payload.get("schema_version")
            )
        if schema_value != HEARTBEAT_SCHEMA:
            reasons.append("INVALID_SCHEMA")
            continue
        try:
            source = _validate_source(raw_source)
        except ValueError:
            reasons.append("INVALID_SOURCE")
            continue
        if source not in required:
            continue
        if source in parsed:
            reasons.append(f"DUPLICATE_SOURCE:{source}")
            continue
        parsed[source] = payload
    return parsed, reasons


def _evaluate_one(
    source: str,
    payload: Mapping[str, object],
    *,
    checked_at: datetime,
    max_age: timedelta,
    max_latency_ms: float,
    allow_degraded: bool,
) -> tuple[list[str], str, bool]:
    status = payload.get("status")
    if not isinstance(status, str) or status not in _STATUSES:
        return [f"INVALID_STATUS:{source}"], "invalid", False
    status_text = str(status)
    degraded = status == STATUS_DEGRADED
    try:
        observed_at = _parse_timestamp(payload.get("observed_at"))
    except (ValueError, OverflowError):
        return [f"INVALID_TIMESTAMP:{source}"], status_text, degraded
    if observed_at > checked_at + MAX_CLOCK_SKEW:
        return [f"FUTURE_TIMESTAMP:{source}"], status_text, degraded
    if checked_at - observed_at > max_age:
        return [f"STALE_SOURCE:{source}"], status_text, degraded
    latency = payload.get("latency_ms")
    if latency is not None:
        if isinstance(latency, bool) or not isinstance(latency, (int, float)):
            return [f"INVALID_LATENCY:{source}"], status_text, degraded
        try:
            latency_value = float(latency)
        except OverflowError:
            return [f"INVALID_LATENCY:{source}"], status_text, degraded
        if not math.isfinite(latency_value) or latency_value < 0:
            return [f"INVALID_LATENCY:{source}"], status_text, degraded
        if latency_value > max_latency_ms:
            return [f"SLOW_SOURCE:{source}"], status_text, degraded
    if status == STATUS_FAILED:
        return [f"FAILED_SOURCE:{source}"], status_text, degraded
    if status == STATUS_DEGRADED and not allow_degraded:
        return [f"DEGRADED_SOURCE:{source}"], status_text, degraded
    return [], status_text, degraded


def evaluate_broker_heartbeat(
    observations: Sequence[object],
    *,
    required_sources: Sequence[str],
    now: datetime,
    max_age: timedelta = DEFAULT_MAX_AGE,
    max_latency_ms: float = DEFAULT_MAX_LATENCY_MS,
    allow_degraded: bool = False,
) -> HeartbeatDecision:
    """Evaluate required heartbeat sources and fail closed on any uncertainty."""
    checked_at = _require_aware(now, "now")
    if not isinstance(max_age, timedelta) or max_age <= timedelta(0):
        raise BrokerHeartbeatError("max_age must be a positive timedelta")
    if isinstance(max_latency_ms, bool) or not isinstance(max_latency_ms, (int, float)):
        raise BrokerHeartbeatError("max_latency_ms must be a number")
    if not math.isfinite(float(max_latency_ms)) or float(max_latency_ms) <= 0:
        raise BrokerHeartbeatError("max_latency_ms must be finite and positive")
    if not isinstance(allow_degraded, bool):
        raise BrokerHeartbeatError("allow_degraded must be a boolean")

    required = _validate_required(required_sources)
    if len(set(required)) != len(required):
        return HeartbeatDecision(
            healthy=False,
            reason_codes=("DUPLICATE_REQUIRED_SOURCE",),
            checked_at=checked_at,
            sources={},
            degraded=False,
        )

    parsed, reasons = _index_observations(observations, frozenset(required))
    source_status: dict[str, str] = {}
    degraded = False
    for source in required:
        payload = parsed.get(source)
        if payload is None:
            reasons.append(f"MISSING_SOURCE:{source}")
            continue
        source_reasons, status_text, source_degraded = _evaluate_one(
            source,
            payload,
            checked_at=checked_at,
            max_age=max_age,
            max_latency_ms=float(max_latency_ms),
            allow_degraded=allow_degraded,
        )
        source_status[source] = status_text
        degraded = degraded or source_degraded
        reasons.extend(source_reasons)

    return HeartbeatDecision(
        healthy=not reasons,
        reason_codes=tuple(reasons),
        checked_at=checked_at,
        sources=source_status,
        degraded=degraded,
    )


__all__ = (
    "BrokerHeartbeatError",
    "DEFAULT_MAX_AGE",
    "DEFAULT_MAX_LATENCY_MS",
    "HEARTBEAT_SCHEMA",
    "HeartbeatDecision",
    "STATUS_DEGRADED",
    "STATUS_FAILED",
    "STATUS_OK",
    "evaluate_broker_heartbeat",
)
