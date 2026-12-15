"""Observation markers kept inside the one pilot state document.

An observation first compare-and-sets a marker (its own ``op_id`` and the
verified trading day) into the main state.  Only the CAS that stores the
observation result removes that marker.  A marker whose result was never
stored blocks new risk for the rest of its day, and only a verified day roll
clears a marker dated strictly before the new day.  Nothing here reads a
clock, lists objects or deletes them.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

from ._pilot_cap_shared import PilotCapRejected, PilotCapStateStore

OBSERVATION_UNRECORDED = "PILOT_OBSERVATION_UNRECORDED"
INITIALIZATION_REVIEW = "PILOT_INITIALIZATION_REVIEW_REQUIRED"
MAX_MARKERS = 8


@dataclass(frozen=True)
class Observation:
    op_id: str
    trade_date: date


def parse_observations(items: Any, days: Any) -> tuple[tuple[Observation, ...], tuple[date, ...]]:
    ok = isinstance(items, list) and isinstance(days, list) and len(items) <= MAX_MARKERS
    if not ok or len(days) > MAX_MARKERS:
        raise ValueError("invalid observation markers")
    markers = []
    for item in items:
        if not isinstance(item, dict) or item.keys() != {"op_id", "trade_date"} or not isinstance(item["op_id"], str):
            raise ValueError("invalid observation marker")
        markers.append(Observation(item["op_id"], date.fromisoformat(item["trade_date"])))
    if len({m.op_id for m in markers}) != len(markers):
        raise ValueError("duplicate observation marker")
    return tuple(markers), tuple(date.fromisoformat(day) for day in days)


def is_blocked(state: Any) -> bool:
    return bool(state.pending_observations or state.blocked_days)


def add_marker(state: Any, marker: Observation) -> Any:
    """Add a marker; when the cap would be exceeded, fold the old ones into whole-day blocks."""

    markers = (*state.pending_observations, marker)
    days = state.blocked_days
    if len(markers) > MAX_MARKERS:
        days = tuple(sorted({*days, *(m.trade_date for m in markers[:-1])}))
        if len(days) > MAX_MARKERS:
            # Blocking through the latest day is a superset of every earlier block.
            days = (days[-1],)
        markers = (marker,)
    return replace(state, pending_observations=markers, blocked_days=days)


def remove_marker(state: Any, op_id: str | None) -> Any:
    """Remove only the caller's own marker."""

    markers = tuple(m for m in state.pending_observations if m.op_id != op_id)
    return replace(state, pending_observations=markers)


def roll_day(state: Any, new_day: date) -> Any:
    """Clear only what is dated strictly before the verified new trading day."""

    return replace(
        state,
        pending_observations=tuple(m for m in state.pending_observations if m.trade_date >= new_day),
        blocked_days=tuple(d for d in state.blocked_days if d >= new_day),
    )


def day_opened(state: Any, facts: Any, recovery: Any) -> bool:
    """Protected day-open evidence names the facts' day and precedes the observation."""

    opened = recovery.day_opened_at
    return (recovery.day_opened_on == facts.exposure.trade_date > state.trade_date
            and isinstance(opened, datetime) and opened.utcoffset() is not None
            and state.watermark < opened <= facts.loss.observed_at)


def verified_day(state: Any, facts: Any, recovery: Any) -> date | None:
    """Return the operation's verified trading day, or ``None`` when it cannot be proved.

    The state's own day is verified, because it only advances through a verified
    recovery. A later day needs that recovery's day-open evidence; no clock
    stands in for it.
    """

    day = facts.exposure.trade_date
    if day == state.trade_date:
        return day
    return day if recovery is not None and day_opened(state, facts, recovery) else None


def not_submitted(attempt: dict) -> bool:
    """True for a grant closed as a definite non-submission (terminal, unfilled, no broker order)."""

    observation = attempt["observation"] or {}
    return (attempt["certainty"] == "TERMINAL" and not attempt["filled_quantity"]
            and not observation.get("broker_order_id") and observation.get("status") in ("Rejected", "rejected"))


def claim_initialization(store: PilotCapStateStore, check_lease: Callable[[], None], *, main_exists: bool) -> None:
    """Create the create-only ``initialized`` object, or reject when state was lost."""

    try:
        text, version = store.load()
        if text is not None:
            if not main_exists:
                raise PilotCapRejected(INITIALIZATION_REVIEW)
            return
        check_lease()
        created = store.compare_and_set('{"initialized":true}', version) is True
    except PilotCapRejected:
        raise
    except Exception as exc:
        raise PilotCapRejected("STATE_UNAVAILABLE") from exc
    if not created:
        raise PilotCapRejected("STATE_CONFLICT")


def settlement_blocked(state: Any, resolving: bool, can_clear_evidence: bool) -> bool:
    """For a strict settlement (opt-in, used by the IB settlement choke point): a state that carries a marker, a block or a real review must not settle or release.
    A daily or cumulative LOSS lock alone does not block it: settling an order that was already submitted adds no risk.

    Checked on the state the settlement CAS would write (without this operation's own marker), on every
    retry. A review without an observation gap only permits settlement when the proof clears it.
    """
    clearing = can_clear_evidence and state.loss_evidence_stopped_at is not None
    proving = (resolving or clearing) and state.last_gap_at is None
    return bool(is_blocked(state) or (state.review_required and not proving))


def hold_watermark(state: Any, facts: Any) -> Any:
    """Observation only: facts may not go backwards, and the watermark moves to them."""
    if facts.exposure.observed_at < state.watermark:
        raise PilotCapRejected("FACTS_STALE")
    return replace(state, watermark=facts.exposure.observed_at)


def strict_gate(state: Any, journal: Any, errors: tuple, strict: tuple, blockers: tuple,
                *, can_clear_evidence: bool) -> tuple:
    """Check both current loss reasons and persisted stops before either settlement path can release."""
    if strict and (blockers or settlement_blocked(state, strict[0], can_clear_evidence)):
        return None, (*errors, "PILOT_SETTLEMENT_BLOCKED")
    return journal, errors


def held(session: Any, strict: tuple) -> ExitStack:
    """A strict settlement holds the account's writer mutexes (the ones a fallback journal stop takes) from the
    final check through the release CAS, so no stop can land between them. Same order as the session itself."""
    stack = ExitStack()
    if strict:
        stack.enter_context(session._mutex)
        stack.enter_context(session._account_mutex)
    return stack
