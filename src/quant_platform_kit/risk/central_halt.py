"""Central halt marker contract for order-path callers.

The marker is a single JSON object published outside every repository. A caller
reads it immediately before submitting orders and treats *any* uncertainty as
halted: a missing file, bad JSON, an unknown schema, a stale heartbeat, an
expired marker, or a clock skew beyond the tolerance all produce
``halted=True``.

This module only evaluates a marker value. It performs no I/O and has no order,
broker, or runtime authority; platform runtimes still keep their per-repository
``RUNTIME_TARGET_ENABLED`` backstop.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re

from quant_platform_kit.common.jsonio import strict_json_loads

HALT_SCHEMA = "qsl.central_halt.v1"
DEFAULT_MAX_AGE = timedelta(hours=26)
DEFAULT_CLOCK_SKEW = timedelta(minutes=5)

_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)

_MISSING = "MISSING_MARKER"
_INVALID_MARKER = "INVALID_MARKER"
_INVALID_SCHEMA = "INVALID_SCHEMA"
_INVALID_TIMESTAMP = "INVALID_TIMESTAMP"
_FUTURE_TIMESTAMP = "FUTURE_TIMESTAMP"
_STALE_MARKER = "STALE_MARKER"
_EXPIRED_MARKER = "EXPIRED_MARKER"
_HALTED_BY_MARKER = "HALTED_BY_MARKER"
_CLEAR = "CLEAR"


class CentralHaltError(ValueError):
    """Raised when a marker cannot be built or an evaluation input is invalid."""


@dataclass(frozen=True)
class HaltDecision:
    """The evaluated halt state and the reason for it."""

    halted: bool
    reason: str
    is_valid: bool
    checked_at: datetime
    marker_updated_at: datetime | None

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-serializable decision for logs and receipts."""
        return {
            "halted": self.halted,
            "reason": self.reason,
            "is_valid": self.is_valid,
            "checked_at": self.checked_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "marker_updated_at": (
                self.marker_updated_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                if self.marker_updated_at is not None
                else None
            ),
        }


def _require_aware(value: object, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise CentralHaltError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise CentralHaltError(f"{field_name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parse_timestamp(value: object, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise CentralHaltError(f"{field_name} must be a non-empty RFC 3339 string")
    text = value.strip()
    if not _RFC3339_RE.fullmatch(text):
        raise CentralHaltError(f"{field_name} must be RFC 3339")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise CentralHaltError(f"{field_name} must be RFC 3339") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CentralHaltError(f"{field_name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _decode_marker(marker: object) -> Mapping[str, object]:
    if isinstance(marker, Mapping):
        return marker
    if isinstance(marker, bytes):
        try:
            text = marker.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CentralHaltError("marker bytes must be UTF-8") from exc
    elif isinstance(marker, str):
        text = marker
    else:
        raise CentralHaltError("marker must be a mapping, string, or bytes")
    try:
        parsed = strict_json_loads(text)
    except ValueError as exc:
        raise CentralHaltError("marker is not valid strict JSON") from exc
    if not isinstance(parsed, Mapping):
        raise CentralHaltError("marker must decode to a JSON object")
    return parsed


def build_halt_marker(
    *,
    halted: bool,
    reason: str,
    updated_at: datetime,
    expires_at: datetime | None = None,
    actor: str = "owner",
) -> dict[str, object]:
    """Build a validated marker for publication by the operations lane."""
    if not isinstance(halted, bool):
        raise CentralHaltError("halted must be a boolean")
    if not isinstance(reason, str) or not reason.strip():
        raise CentralHaltError("reason must be a non-empty string")
    if not isinstance(actor, str) or not actor.strip():
        raise CentralHaltError("actor must be a non-empty string")
    updated = _require_aware(updated_at, "updated_at")
    expires = _require_aware(expires_at, "expires_at") if expires_at is not None else None
    if expires is not None and expires <= updated:
        raise CentralHaltError("expires_at must be later than updated_at")
    return {
        "schema": HALT_SCHEMA,
        "halted": halted,
        "reason": reason.strip(),
        "actor": actor.strip(),
        "updated_at": updated.isoformat().replace("+00:00", "Z"),
        "expires_at": expires.isoformat().replace("+00:00", "Z") if expires is not None else None,
    }


def _decision(
    *,
    halted: bool,
    reason: str,
    is_valid: bool,
    now: datetime,
    marker_updated_at: datetime | None,
) -> HaltDecision:
    return HaltDecision(
        halted=halted,
        reason=reason,
        is_valid=is_valid,
        checked_at=now,
        marker_updated_at=marker_updated_at,
    )


def evaluate_central_halt(
    marker: object,
    *,
    now: datetime,
    max_age: timedelta = DEFAULT_MAX_AGE,
    clock_skew: timedelta = DEFAULT_CLOCK_SKEW,
) -> HaltDecision:
    """Evaluate one marker, failing closed on every uncertain input."""
    checked_at = _require_aware(now, "now")
    if not isinstance(max_age, timedelta) or max_age <= timedelta(0):
        raise CentralHaltError("max_age must be a positive timedelta")
    if not isinstance(clock_skew, timedelta) or clock_skew < timedelta(0):
        raise CentralHaltError("clock_skew must be a non-negative timedelta")

    if marker is None:
        return _decision(
            halted=True, reason=_MISSING, is_valid=False, now=checked_at, marker_updated_at=None
        )

    try:
        payload = _decode_marker(marker)
    except (CentralHaltError, json.JSONDecodeError):
        return _decision(
            halted=True, reason=_INVALID_MARKER, is_valid=False, now=checked_at, marker_updated_at=None
        )

    if payload.get("schema") != HALT_SCHEMA:
        return _decision(
            halted=True, reason=_INVALID_SCHEMA, is_valid=False, now=checked_at, marker_updated_at=None
        )
    halted_value = payload.get("halted")
    if not isinstance(halted_value, bool):
        return _decision(
            halted=True, reason=_INVALID_SCHEMA, is_valid=False, now=checked_at, marker_updated_at=None
        )
    reason_value = payload.get("reason")
    if not isinstance(reason_value, str) or not reason_value.strip():
        reason_value = _HALTED_BY_MARKER
    try:
        updated_at = _parse_timestamp(payload.get("updated_at"), "updated_at")
    except CentralHaltError:
        return _decision(
            halted=True, reason=_INVALID_TIMESTAMP, is_valid=False, now=checked_at, marker_updated_at=None
        )

    expires_raw = payload.get("expires_at")
    expires_at: datetime | None = None
    if expires_raw is not None:
        try:
            expires_at = _parse_timestamp(expires_raw, "expires_at")
        except CentralHaltError:
            return _decision(
                halted=True,
                reason=_INVALID_TIMESTAMP,
                is_valid=False,
                now=checked_at,
                marker_updated_at=updated_at,
            )

    if updated_at > checked_at + clock_skew:
        return _decision(
            halted=True,
            reason=_FUTURE_TIMESTAMP,
            is_valid=False,
            now=checked_at,
            marker_updated_at=updated_at,
        )

    # An explicit halt is sticky: staleness or expiry cannot clear it.
    if halted_value:
        return _decision(
            halted=True,
            reason=reason_value.strip(),
            is_valid=True,
            now=checked_at,
            marker_updated_at=updated_at,
        )

    if checked_at - updated_at > max_age:
        return _decision(
            halted=True,
            reason=_STALE_MARKER,
            is_valid=False,
            now=checked_at,
            marker_updated_at=updated_at,
        )
    if expires_at is not None and checked_at >= expires_at:
        return _decision(
            halted=True,
            reason=_EXPIRED_MARKER,
            is_valid=False,
            now=checked_at,
            marker_updated_at=updated_at,
        )
    return _decision(
        halted=False, reason=_CLEAR, is_valid=True, now=checked_at, marker_updated_at=updated_at
    )


__all__ = (
    "CentralHaltError",
    "DEFAULT_CLOCK_SKEW",
    "DEFAULT_MAX_AGE",
    "HALT_SCHEMA",
    "HaltDecision",
    "build_halt_marker",
    "evaluate_central_halt",
)
