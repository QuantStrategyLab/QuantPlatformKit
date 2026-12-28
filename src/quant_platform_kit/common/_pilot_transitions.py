"""Approval, day and step transitions of the account guard. Its caller owns the lock and the store."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ..risk.pilot_execution_limits import permits
from ..risk.pilot_live_cap import _parse_state, exact_decimal
from . import _pilot_observation_marker as _marker, _pilot_schedule as schedule
from ._pilot_approval import _APPROVAL, _check_reauthorization, _execution_limits, _renewed_guard
from ._pilot_cap_shared import PilotCapRejected
from ._pilot_loss_basis import _EVIDENCE, _LossBasis
from ._pilot_loss_lock import _REVIEW
from ._pilot_reservation_types import PilotRecovery, PilotRiskFacts

if TYPE_CHECKING:
    from .pilot_reservations import PilotRiskState


def _check(condition: bool, code: str = _REVIEW) -> None:
    if not condition:
        raise PilotCapRejected(code)


class _PilotTransitions:
    """Part of PilotReservationGuard, which supplies the state access."""

    _cap: Any
    _limits: Any
    _load: Any
    _lock: Any
    _now: Any
    _record: Any
    _save: Any
    _validate: Any
    read_state: Any
    session: Any

    @staticmethod
    def _journal_amounts(state, journal):
        amounts = {}
        for item in state.pending:
            attempt = journal["attempts"].get(item.attempt_id)
            if (attempt and attempt["certainty"] in ("TERMINAL", "KNOWN_PENDING")
                    and attempt["order_sha256"] == item.order_sha256 and attempt["intent_id"] == item.intent_id
                    and attempt["filled_quantity"]):
                if "pilot_resolution" in attempt:
                    # The legacy float average may be a recurring decimal.
                    amounts[item.order.order_key] = Decimal(attempt["pilot_resolution"]["filled_notional_usd"])
                    continue
                price = exact_decimal(attempt["observation"]["average_fill_price"], "average_fill_price")
                amounts[item.order.order_key] = price * exact_decimal(attempt["filled_quantity"], "filled_quantity")
        return amounts

    @staticmethod
    def _abandon(state, facts, recovery, journal):
        """Release reservations confirmed abandoned before any grant took effect."""
        if not recovery.unsubmitted_reservation_ids:
            return state
        _check(set(recovery.unsubmitted_reservation_ids) == {item.reservation_id for item in state.pending})
        for item in state.pending:
            # A grant whose bind failed was closed as a definite non-submission.
            _check(item.attempt_id is None and all(
                _marker.not_submitted(a) for a in journal["attempts"].values()
                if a["intent_id"] == item.intent_id and a["order_sha256"] == item.order_sha256))
            _check(not any(f.order_key == item.order.order_key for f in facts.fills))
        return replace(state, pending=())

    def _close_history(self, state, facts, recovery, now):
        if not state.history:
            return state
        _check(facts.loss.reconciled and facts.loss.nav_usd == recovery.previous_close_nav_usd)
        basis = _LossBasis.from_facts(facts)[0]
        closed = schedule.observe(state, self._limits, basis, state.trade_date, now, close=True)
        return replace(closed, history=dict(closed.history, previous_session=state.trade_date.isoformat(),
                                            opened=recovery.day_opened_at.isoformat()))

    def active_limits(self, state):
        _check(self._approved(state), _APPROVAL)
        return schedule.active(self._limits, state)

    def monthly_open(self, *, day: date, prior_session: date, opened: datetime, cutoff: datetime):
        """Advance only at a verified monthly opening under the existing account writer."""
        with self._lock:
            self.session.require_writer_authority()
            state, version = self._load()
            _check(self.read_state() == state and self._approved(state))
            h = state.history
            _check(h and not state.pending and not state.review_required and not _marker.is_blocked(state))
            _check(day == state.trade_date and prior_session < day and prior_session.month != day.month)
            _check(h["previous_session"] == prior_session.isoformat() and datetime.fromisoformat(h["opened"]) == opened)
            now = self._now()
            _check(opened <= now < cutoff and permits(self._limits, now, reduction=False))
            _check("breach" in h and h["step"] == 1 and not h["ended"] and h["breach"]["day"] < day.isoformat())
            self._record()
            updated = schedule.activate(state, self._limits.lower_limits)
            _check(self._save(updated, version, confirm=True), "STATE_CONFLICT")
            return updated

    def prove_pending_gap(self, proof: PilotRecovery, facts: PilotRiskFacts):
        """Confirm coverage only. Strict terminal settlement still has to follow."""
        with self._lock:
            self.session.require_writer_authority()
            state, version = self._load()
            _check(state.history and state.pending and not _marker.is_blocked(state) and self._approved(state))
            _check(state.trade_date == proof.previous_trade_date == facts.exposure.trade_date)
            _check(proof.approval_id == state.approval_id and state.watermark == proof.previous_watermark)
            _check(state.review_version == proof.previous_review_version and state.stop_sequence == proof.previous_stop_sequence)
            _check(proof.gap_reconciled is True and state.last_gap_at < proof.reviewed_at <= self._now())
            _check(facts.loss.reconciled and facts.exposure.reconciled and facts.loss.observed_at == state.watermark)
            self._validate(facts, self._now())
            updated = replace(state, last_gap_at=None, review_required=state.loss_evidence_stopped_at is not None)
            _check(self._save(updated, version), "STATE_CONFLICT")

    def renew_cap(self, *, predecessor_json: str) -> PilotRiskState:
        """Apply the pinned same-step successor without releasing any lock or reservation."""
        with self._lock:
            self.session.require_writer_authority()
            state, version = self._load()
            guard = _renewed_guard(state.guard, predecessor_json, self._record(), self._limits.cap_record, self._now())
            renewed = replace(state, guard=guard)
            _check(self._approved(renewed), _APPROVAL)
            if guard != state.guard:
                _check(self._save(renewed, version), "STATE_CONFLICT")
            return renewed

    def _reapprove(self, state, facts, recovery, record, now):
        limits = self._limits
        guard = state.guard
        if recovery.predecessor_json is not None:
            _check_reauthorization(state, recovery.predecessor_json, record, limits)
            # The verified successor must pass the current capital and loss checks on its own.
            guard = None
        if guard is None or _parse_state(guard).digest != limits.cap_record.digest:
            _check(recovery.max_loss_reapproval == limits.max_loss_reapproval
                   and state.approval_id != limits.approval_id, _APPROVAL)
            cap = self._cap(record, guard, facts, Decimal(0), now)
            if not cap.allowed:
                raise PilotCapRejected(*cap.reasons)
            _check(cap.state is not None, _APPROVAL)
            state = replace(state, guard=cap.state, approval_id=limits.approval_id,
                            max_daily_loss_usd=limits.max_daily_loss_usd, execution_limits=_execution_limits(self._limits))
        return state

    def _approved(self, state):
        return (state.approval_id == self._limits.approval_id
                and state.max_daily_loss_usd == schedule.active(self._limits, state).max_daily_loss_usd
                and state.execution_limits == _execution_limits(self._limits)
                and _parse_state(state.guard).digest == self._limits.cap_record.digest)

    def _action(self, state, item):
        _check(schedule.allowed(state, item), "PILOT_TARGET_LIMIT")
        if not state.history:
            return
        _check(permits(self._limits, self._now(), reduction=item.side == "sell"), _APPROVAL)
        _check(not state.history.get("disputed"), _EVIDENCE)
        if item.side == "buy":
            _check(state.initial_nav_usd + Decimal(state.history["flow"]) > 0, "CAPITAL_EXCEEDED")
