"""Persisted execution limits and same-step renewal of the accepted pilot cap."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields, replace
from datetime import datetime
from decimal import Decimal
from typing import Any

from ..risk.pilot_execution_limits import PilotExecutionLimits, _valid_at
from ..risk.pilot_live_cap import PilotCapError, PilotCapRecord, _parse_state, _record_data, parse_pilot_cap_record
from ._pilot_cap_shared import PilotCapRejected

_APPROVAL = "PILOT_APPROVAL_INVALID"
_EXECUTION_FIELDS = {field.name for field in fields(PilotExecutionLimits)} - {
    "cap_record", "approval_id", "initial_nav_usd", "max_daily_loss_usd",
}


def _execution_limits(limits: PilotExecutionLimits) -> dict[str, Any]:
    """Persist the approved values alongside the separately bound cap record."""
    def encode(value):
        if isinstance(value, Mapping):
            return {key: encode(value[key]) for key in sorted(value)}
        if isinstance(value, frozenset):
            return sorted(value)
        if isinstance(value, Decimal):
            return str(value)
        return value

    return {key: encode(getattr(limits, key)) for key in sorted(_EXECUTION_FIELDS)}


def _renewed_guard(
    guard: str, predecessor_json: str, successor_json: str, successor: PilotCapRecord, now: datetime,
) -> str:
    """The stored digest authenticates the old terms even after expiry."""
    stored = _parse_state(guard)
    try:
        previous = parse_pilot_cap_record(predecessor_json)
    except PilotCapError as exc:
        raise PilotCapRejected(_APPROVAL) from exc

    # Compare the entire signed schedule, including inactive steps and both money limits.
    if not (
        successor.replaces == previous.digest
        and successor.binding == previous.binding
        and successor.step == previous.step
        and _record_data(successor_json)["steps"] == _record_data(predecessor_json)["steps"]
        and successor.signed_at > previous.signed_at
        and successor.valid_until > previous.valid_until
        and _valid_at(successor, now)
    ):
        raise PilotCapRejected(_APPROVAL)

    accepted = successor if stored.digest == successor.digest else previous
    if stored.digest != accepted.digest:
        raise PilotCapRejected(_APPROVAL)
    if (stored.step, stored.signed_at, stored.max_loss) != (accepted.step, accepted.signed_at, accepted.max_loss):
        raise PilotCapRejected("STATE_INVALID")
    if stored.digest == successor.digest:
        return guard
    return replace(stored, digest=successor.digest, signed_at=successor.signed_at).dump()
