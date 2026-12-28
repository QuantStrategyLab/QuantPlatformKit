"""Persisted execution limits and same-step pilot cap transitions."""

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
        if isinstance(value, PilotExecutionLimits):
            return dict(_execution_limits(value), max_daily_loss_usd=str(value.max_daily_loss_usd))
        if isinstance(value, Mapping):
            return {key: encode(value[key]) for key in sorted(value)}
        if isinstance(value, frozenset):
            return sorted(value)
        if isinstance(value, Decimal):
            return str(value)
        return value

    return {key: encode(getattr(limits, key)) for key in sorted(_EXECUTION_FIELDS)
            if getattr(limits, key) is not None}


def _predecessor(predecessor_json: str) -> PilotCapRecord:
    try:
        return parse_pilot_cap_record(predecessor_json)
    except PilotCapError as exc:
        raise PilotCapRejected(_APPROVAL) from exc


def _renewed_guard(
    guard: str, predecessor_json: str, successor_json: str, successor: PilotCapRecord, now: datetime,
) -> str:
    """The stored digest authenticates the old terms even after expiry."""
    stored = _parse_state(guard)
    previous = _predecessor(predecessor_json)

    # Compare the entire signed schedule, including inactive steps and both money limits.
    if not (
        successor.replaces == previous.digest
        and successor.binding == previous.binding
        and successor.step == previous.step and successor.lower == previous.lower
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


def _steps_within(predecessor_json: str, successor_json: str) -> bool:
    previous = _record_data(predecessor_json)["steps"]
    steps = _record_data(successor_json)["steps"]
    # Both parsed schedules are numbered consecutively from one.
    return len(steps) <= len(previous) and all(
        Decimal(step[key]) <= Decimal(old[key])
        for step, old in zip(steps, previous, strict=False)
        for key in ("max_capital", "max_loss")
    )


def _limits_within(previous: dict[str, Any], successor: dict[str, Any]) -> bool:
    # Only ceilings may decrease. Reducing a reserve or a leverage factor
    # would allow more exposure under the same nominal limits.
    if previous.keys() != successor.keys():
        return False
    for key, value in successor.items():
        old = previous[key]
        if key in {"max_position_usd_by_symbol", "nominal_caps"}:
            if value.keys() != old.keys() or any(Decimal(v) > Decimal(old[k]) for k, v in value.items()):
                return False
        elif key in {
            "max_order_notional_usd", "max_daily_turnover_usd", "pnl_tolerance_usd", "max_positions",
            "total_nominal_exposure_cap", "total_effective_exposure_cap", "max_half_spread_bps",
            "max_limit_deviation_bps", "max_quote_age_seconds", "max_clock_skew_seconds",
            "max_clock_rtt_ms", "max_facts_age_seconds", "max_fuse_age_seconds",
        }:
            if Decimal(value) > Decimal(old):
                return False
        elif value != old:
            return False
    return True


def _check_reauthorization(state, predecessor_json: str, successor_json: str, limits: PilotExecutionLimits) -> None:
    stored = _parse_state(state.guard)
    previous = _predecessor(predecessor_json)
    successor = limits.cap_record
    if not (
        successor.lower is None and previous.lower is None
        and successor.replaces == stored.digest == previous.digest
        and (stored.step, stored.signed_at, stored.max_loss) == (previous.step, previous.signed_at, previous.max_loss)
        and stored.latched_at is not None
        and successor.signed_at > stored.latched_at
        and successor.binding == previous.binding
        and successor.step == stored.step
        and _steps_within(predecessor_json, successor_json)
        and state.initial_nav_usd <= successor.max_capital
        and limits.max_daily_loss_usd <= state.max_daily_loss_usd
        and _limits_within(state.execution_limits, _execution_limits(limits))
    ):
        raise PilotCapRejected(_APPROVAL)
