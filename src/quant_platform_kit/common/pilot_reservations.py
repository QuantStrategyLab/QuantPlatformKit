"""Stage A account state. Only a confirmed reservation may precede a grant.

The caller supplies protected approvals and complete broker-day snapshots.
Use one shared cap object and the original submission journal per physical
account. No timer, missing order or restart releases an obligation.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from threading import RLock
from typing import Any, cast
from uuid import uuid4

from ..risk.pilot_execution_limits import (
    LimitDecision, PilotExecutionLimits, PilotReservation,
    _CONTEXT, _age, _checked_ask, _nonnegative, _outstanding, _positive, _shares, _text, _valid_trend,
    evaluate_pilot_losses, evaluate_symbol_exposure, permits,
)
from ..risk.pilot_live_cap import (
    MAX_LOSS_REACHED, PilotCapError, _parse_state, evaluate_pilot_cap, exact_decimal,
    open_document, parse_pilot_cap_record, seal_document,
)
from . import _pilot_observation_marker as _marker, _pilot_schedule as schedule
from ._pilot_approval import _APPROVAL, _EXECUTION_FIELDS, _check_reauthorization, _execution_limits, _renewed_guard
from ._pilot_fills import _check_unchanged_fills, _retain_disputed_fills
from ._pilot_reservation_types import (
    PilotFill, PilotOrderEvidence, PilotOrderReservation, PilotRecovery, PilotRiskFacts, PilotUnknownResolution,
)
from ._pilot_loss_basis import _EVIDENCE, _FACTS, _LossBasis
from ._pilot_loss_lock import _DAILY, _REVIEW, _reasons, _unknown, blocking, reducing_sell, settlement_gate
from .execution_state import AccountSubmissionError, AccountSubmissionGrant, AccountSubmissionSession
from .models import OrderIntent
from ._pilot_cap_shared import (
    PilotCapRejected, PilotCapStateStore, _CAS_ATTEMPTS, _aware,
)

_SCHEMA = "pilot-live-cap-account.v3"
_UNCERTAIN = "PILOT_RESERVATION_UNCERTAIN"
_OPTIONAL = ("provisional_fills", "pending_observations", "blocked_days", "init_incomplete", "history", "sleeve")


@dataclass(frozen=True)
class PilotRiskState:
    schema_version: str
    account_root: str
    account_key: str
    approval_id: str
    initial_nav_usd: Decimal
    max_daily_loss_usd: Decimal
    guard: str
    trade_date: date
    first_day: bool
    day_start_nav_usd: Decimal
    watermark: datetime
    filled_turnover_usd: Decimal
    fills: tuple[PilotFill, ...]
    pending: tuple[PilotOrderReservation, ...]
    daily_latched_at: datetime | None
    daily_latched_on: date | None
    review_required: bool
    stop_sequence: int
    execution_limits: dict[str, Any]
    review_version: int
    last_gap_at: datetime | None
    loss_evidence_stopped_at: datetime | None = None
    loss_evidence_reason: str | None = None
    provisional_fills: tuple[PilotFill, ...] = ()
    pending_observations: tuple[_marker.Observation, ...] = ()
    blocked_days: tuple[date, ...] = ()
    init_incomplete: bool = False
    history: dict[str, Any] | None = None
    sleeve: dict[str, Any] | None = None

    @property
    def max_loss_latched_at(self) -> datetime | None:
        return _parse_state(self.guard).latched_at

    def _dump(self) -> str:
        def encode(value):
            if isinstance(value, dict):
                return {key: encode(item) for key, item in value.items()}
            if isinstance(value, tuple):
                return [encode(item) for item in value]
            if isinstance(value, Decimal):
                return str(value)
            if isinstance(value, date):
                return value.isoformat()
            return value

        data = asdict(self)
        for name in _OPTIONAL:
            if not data[name]:
                del data[name]
        return seal_document(encode(data))


@dataclass(frozen=True)
class PilotRiskDecision:
    reasons: tuple[str, ...]
    state: PilotRiskState


def _check(condition: bool, code: str = _REVIEW) -> None:
    if not condition:
        raise PilotCapRejected(code)


def _fills(items: tuple[PilotFill, ...]) -> dict[str, PilotFill]:
    unique = {}
    for item in items:
        _check(isinstance(item, PilotFill) and _text(item.execution_id) and _text(item.order_key))
        item = replace(item, quantity=_shares(item.quantity), notional_usd=_positive(item.notional_usd))
        _check(item.quantity > 0)
        _check(unique.setdefault(item.execution_id, item) == item)
    return unique


def _check_total(fills: Mapping[str, PilotFill], total: Decimal, *, reviewing=False) -> None:
    gross = sum((item.notional_usd for item in fills.values()), Decimal(0))
    recorded = exact_decimal(total, "filled")
    _check(gross == recorded or (reviewing and gross < recorded))


def _parse_fills(items) -> tuple[PilotFill, ...]:
    _check(isinstance(items, list))
    for item in items:
        _check(isinstance(item["quantity"], str) and isinstance(item["notional_usd"], str))
        item["quantity"] = Decimal(item["quantity"])
        item["notional_usd"] = Decimal(item["notional_usd"])
    return tuple(PilotFill(**item) for item in items)


def _open_state(text: str | None) -> dict[str, Any]:
    """Open the sealed document; optional fields are omitted when empty."""
    names = {f.name for f in fields(PilotRiskState)}
    try:
        present = set(json.loads(json.loads(text or "")["body"]))
    except Exception as exc:
        raise PilotCapError("document is not valid") from exc
    # Earlier v2 documents predate both evidence fields.
    evidence = {"loss_evidence_stopped_at", "loss_evidence_reason"}
    names -= set(_OPTIONAL) - present
    names -= evidence if not present & evidence else set()
    data = open_document(text, names)
    data["pending_observations"], data["blocked_days"] = _marker.parse_observations(
        data.get("pending_observations", []), data.get("blocked_days", []))
    _check(data.get("init_incomplete", True) is True)
    data.setdefault("init_incomplete", False)
    _check(not data["init_incomplete"] or data.get("loss_evidence_stopped_at") is not None)
    return data


def _check_terms(data):
    terms = data["execution_limits"]
    optional = {"trend", "books", "lower_limits"}
    _check(isinstance(terms, dict) and terms.keys() - optional == _EXECUTION_FIELDS - optional)
    _check(("books" in terms) == ("lower_limits" in terms))
    if "books" in terms:
        h = data["history"]
        _check(h["step"] in (1, 2) and type(h["ended"]) is bool)
        _check((h["step"] == 1 and not h["ended"]) or "breach" in h)
        _check(bool(_parse_state(data["guard"]).latched_at) == (h["ended"] or ("breach" in h and h["step"] == 1)))
    else:
        _check("history" not in data)
    if "trend" in terms:
        _check(_valid_trend(terms["trend"]))


def _parse(text: str | None) -> PilotRiskState:
    data = _open_state(text)
    if data.get("loss_evidence_stopped_at") is not None:
        data["loss_evidence_stopped_at"] = _aware(data["loss_evidence_stopped_at"])
        _check(data["loss_evidence_reason"] == _EVIDENCE and data["review_required"] is True)
    else:
        _check(data.get("loss_evidence_reason") is None)
    _check(data["schema_version"] == _SCHEMA)
    _parse_state(data["guard"])
    for key in ("account_root", "account_key", "approval_id"):
        _check(_text(data[key]))
    for key in ("first_day", "review_required"):
        _check(type(data[key]) is bool)
    for key in ("stop_sequence", "review_version"):
        _check(type(data[key]) is int and data[key] >= 0)
    _check_terms(data)
    _nonnegative(Decimal(data["execution_limits"]["pnl_tolerance_usd"]))
    _check(_text(data["execution_limits"]["stop_recovery"]))
    if data["last_gap_at"] is not None:
        data["last_gap_at"] = _aware(data["last_gap_at"])
    _check(data["review_required"] == (data["last_gap_at"] is not None
                                       or data.get("loss_evidence_stopped_at") is not None))
    for key in ("initial_nav_usd", "max_daily_loss_usd", "day_start_nav_usd", "filled_turnover_usd"):
        _check(isinstance(data[key], str))
        data[key] = Decimal(data[key])
    _positive(data["initial_nav_usd"])
    _positive(data["max_daily_loss_usd"])
    _positive(data["day_start_nav_usd"])
    _check(isinstance(data["pending"], list))
    data["trade_date"] = date.fromisoformat(data["trade_date"])
    data["watermark"] = _aware(data["watermark"])
    if data["daily_latched_at"] is not None:
        data["daily_latched_at"] = _aware(data["daily_latched_at"])
        data["daily_latched_on"] = date.fromisoformat(data["daily_latched_on"])
    else:
        _check(data["daily_latched_on"] is None)
    data["fills"] = _parse_fills(data["fills"])
    data["provisional_fills"] = _parse_fills(data.get("provisional_fills", []))
    all_fills = data["fills"] + data["provisional_fills"]
    unique = _fills(all_fills)
    _check_total(unique, data["filled_turnover_usd"], reviewing=data["review_required"])
    _check(len(unique) == len(all_fills))

    pending = []
    for item in data["pending"]:
        _check(item.keys() == {f.name for f in fields(PilotOrderReservation)})
        item["created_at"] = _aware(item["created_at"])
        for key in ("order", "working"):
            raw = item[key]
            if key == "working" and raw is None:
                continue
            raw["trade_date"] = date.fromisoformat(raw["trade_date"])
            for name in ("quantity", "limit_price", "notional_bound"):
                _check(isinstance(raw[name], str))
                raw[name] = _positive(Decimal(raw[name]))
            order = item[key] = PilotReservation(**raw)
            _check(order.trade_date == data["trade_date"] and order.account_key == data["account_key"])
            _check(order.side in ("buy", "sell") and _text(order.symbol) and _text(order.order_key))
            _check(_shares(order.quantity) * order.limit_price <= order.notional_bound)
        _check(item["reasons"] == [])
        item["reasons"] = tuple(item["reasons"])
        saved = PilotOrderReservation(**item)
        _check(all(map(_text, (saved.reservation_id, saved.intent_id, saved.order_sha256))))
        _check(saved.order.order_key == f"{saved.intent_id}/{saved.order_sha256}")
        _check(saved.attempt_id is None or _text(saved.attempt_id))
        _check(saved.broker_order_id is None or (_text(saved.broker_order_id) and saved.attempt_id is not None))
        _check(saved.working is None or (bool(saved.broker_order_id) and saved.working.order_key == saved.order.order_key))
        pending.append(saved)
    _check(len({p.reservation_id for p in pending}) == len({p.order.order_key for p in pending}) == len(pending))
    bound = {p.order.order_key for p in pending if p.attempt_id}
    _check(all(f.order_key in bound for f in data["provisional_fills"]))
    data["pending"] = tuple(pending)
    return PilotRiskState(**data)


def _check_first_day(facts: PilotRiskFacts, loss: LimitDecision, disputed: bool) -> None:
    _check(not disputed or facts.loss.first_day is True)
    _check((disputed or loss.daily_loss_usd is not None) and facts.loss.first_day is True, _FACTS)


class PilotReservationGuard:
    """Strict CAS coordinator. Observation and reconciliation cannot grant orders."""

    def __init__(
        self, *, session: AccountSubmissionSession, limits: PilotExecutionLimits,
        load_record: Callable[[], str], state_store: PilotCapStateStore,
        initialized_store: PilotCapStateStore,
        max_observation_gap: timedelta, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if (not isinstance(limits, PilotExecutionLimits) or not isinstance(session, AccountSubmissionSession)
                or session.broker != limits.cap_record.binding.broker or max_observation_gap <= timedelta(0)
                or not callable(load_record) or state_store is None or initialized_store is None):
            raise ValueError(_APPROVAL)
        self.session = session
        self._limits = limits
        self._load_record = load_record
        self._store = state_store
        self._initialized = initialized_store  # create-only "initialized" object, fixed location
        self._gap = max_observation_gap
        self._now = now
        self._lock = RLock()
        self._unsaved: set[str] = set()

    def _load(self) -> tuple[PilotRiskState, Any]:
        try:
            text, version = self._store.load()
        except Exception as exc:
            raise PilotCapRejected("STATE_UNAVAILABLE") from exc
        try:
            with localcontext(_CONTEXT):
                state = _parse(text)
        except Exception as exc:
            raise PilotCapRejected("STATE_INVALID") from exc
        return self._bound(state), version

    def _bound(self, state: PilotRiskState) -> PilotRiskState:
        _check(state.account_root == self.session.account_root
               and state.account_key == self._limits.cap_record.binding.account_key, "ACCOUNT_MISMATCH")
        _check(state.initial_nav_usd == self._limits.initial_nav_usd, _APPROVAL)
        return state

    def read_state(self) -> PilotRiskState:
        """Read-only recovery. Does not claim writer ownership."""
        state, _ = self._load()
        try:
            journal = self.session.read_state()
        except Exception as exc:
            raise PilotCapRejected("STATE_UNAVAILABLE", _REVIEW) from exc
        state = self._journal_stops(state, journal)
        if _unknown(state, journal):
            return replace(state, review_required=True)
        return state

    def _save(self, state: PilotRiskState, version: Any, *, confirm: bool = False) -> bool:
        try:
            document = state._dump()
            self.session._require_run_lease()
            result = self._store.compare_and_set(document, version)
            if result is True and confirm:
                _check(self.read_state() == state, _UNCERTAIN)
            if result is True or result is False:
                return result
        except Exception as exc:
            raise PilotCapRejected(_UNCERTAIN) from exc
        raise PilotCapRejected(_UNCERTAIN)

    def _record(self) -> str:
        try:
            raw = self._load_record()
            _check(parse_pilot_cap_record(raw) == self._limits.cap_record, _APPROVAL)
            return raw
        except Exception as exc:
            raise PilotCapRejected(_APPROVAL) from exc

    def _cap(self, record, guard, facts, added, now):
        cap = self._limits.cap_record
        return evaluate_pilot_cap(
            record_json=record, binding=cap.binding, trusted_digest=cap.digest, state_json=guard,
            deployed_capital=exact_decimal(facts.account.deployed_capital, "capital"),
            pnl_since_start=(facts.loss.realized_pnl_since_start, facts.loss.unrealized_pnl_since_start),
            added_exposure=added, now=now,
        )

    def _identify(self, facts: PilotRiskFacts) -> None:
        exposure, loss, account = facts.exposure, facts.loss, facts.account
        _check(exposure.account_id == self.session.account_id and exposure.account_key == loss.account_key
               == self._limits.cap_record.binding.account_key, "ACCOUNT_MISMATCH")
        _check(exposure.observed_at == account.observed_at == loss.observed_at)

    def _evaluate_loss(
        self, facts: PilotRiskFacts, now: datetime, state: PilotRiskState | None = None,
        *, initializing: bool = False,
    ) -> tuple[LimitDecision, tuple[Decimal | None, Decimal | None] | None, _LossBasis | None]:
        loss, limits = facts.loss, schedule.active(self._limits, state)
        initial = limits.initial_nav_usd
        basis, conflicts = _LossBasis.from_facts(facts)
        tolerance = limits.pnl_tolerance_usd
        if state is not None:
            tolerance = Decimal(state.execution_limits["pnl_tolerance_usd"])
        if state is not None and state.trade_date == facts.exposure.trade_date:
            baseline, first = state.day_start_nav_usd, state.first_day
        elif initializing:
            baseline, first = initial, True
        else:
            baseline, first = basis.start, basis.first_day
        # PR-1 must not latch against a conflicting snapshot baseline either.
        checked = loss
        if baseline is not None and first is not None:
            checked = replace(loss, day_start_nav_usd=baseline, first_day=first)
        floor = schedule.loss_threshold(state, limits.cap_record.max_loss)
        decision = evaluate_pilot_losses(facts=checked, limits=limits, now=now, floor=floor)
        reasons = [*decision.reasons, *conflicts]
        if basis.conflicts(baseline, first, initial, tolerance):
            reasons.append(_EVIDENCE)
        if loss.currency != "USD":
            return replace(decision, reasons=tuple(dict.fromkeys((*reasons, _EVIDENCE)))), None, None
        if loss.reconciled is not True:
            reasons.append(_EVIDENCE)
        try:
            _age(schedule.loss_time(loss.observed_at, now, limits), loss.observed_at, limits.max_facts_age_seconds, _FACTS)
        except (ValueError, ArithmeticError):
            return replace(decision, reasons=tuple(dict.fromkeys(reasons))), None, None

        amounts = basis.measure(initial, baseline, first)
        if amounts:
            daily, cumulative = amounts
            if daily is not None:
                if daily >= limits.max_daily_loss_usd:
                    reasons.append(_DAILY)
                else:
                    try:
                        costs = _nonnegative(loss.pending_costs_usd) + _nonnegative(loss.new_costs_usd)
                        if daily + costs >= limits.max_daily_loss_usd:
                            reasons.append("PILOT_DAILY_LOSS_LIMIT")
                    except (ValueError, ArithmeticError):
                        reasons.append(_FACTS)
            if schedule.reached(state, basis, initial, floor, cumulative):
                reasons.append(MAX_LOSS_REACHED)
        return replace(decision, reasons=tuple(dict.fromkeys(reasons))), amounts, basis

    def _validate(self, facts: PilotRiskFacts, now: datetime, *, disputed=False, pending=()) -> dict[str, PilotFill]:
        exposure, loss, account = facts.exposure, facts.loss, facts.account
        if not disputed:
            _check(_positive(exposure.nav_usd) == loss.nav_usd
                   and account.realized_pnl == loss.realized_pnl_since_start
                   and account.unrealized_pnl == loss.unrealized_pnl_since_start)
        _check(facts.continuous_since <= loss.observed_at and type(exposure.trade_date) is date)
        _age(now, loss.observed_at, self._limits.max_facts_age_seconds, "FACTS_STALE")
        _outstanding(exposure, pending)
        _check(isinstance(facts.fills, tuple))
        return _fills(facts.fills)

    def _initial_latch(self, state, loss, disputed, facts, now, journal):
        reasons = [r for r in loss.reasons if not disputed or r in (_DAILY, MAX_LOSS_REACHED, _EVIDENCE)]
        stamp = facts.exposure.observed_at if disputed else now
        state = schedule.observe(state, self._limits, _LossBasis.from_facts(facts)[0], facts.exposure.trade_date, now)
        state = schedule.trend(state, facts, self._limits)
        return self._journal_stops(self._latch(state, reasons, stamp, facts.exposure.trade_date), journal)

    def _init_refused(self, facts, now, exc) -> None:
        """Initialization is refused: keep any provable loss and admit nothing."""
        loss, losses, basis = self._evaluate_loss(facts, now, initializing=True)
        self._missed(loss.reasons, now, facts.exposure.trade_date, losses, basis)
        reasons = (*loss.reasons, *getattr(exc, "reasons", (_FACTS,)), _REVIEW)
        raise PilotCapRejected(*dict.fromkeys(reasons)) from exc

    def _continue_init(self, facts, now, text, version) -> PilotRiskDecision:
        """Continue an incomplete first initialization on the loaded state, keeping every obligation."""
        try:
            loaded = self._bound(_parse(text))  # same account binding as every other load
            _marker.claim_initialization(self._initialized, self.session._require_run_lease, main_exists=True)
            state, _, _, errors = self._prepare_commit(loaded, facts, now, None, None)
            loss, losses, _ = self._evaluate_loss(facts, now, state)
            reasons = {*loss.reasons, *self._accepted_breaches(state, losses), *errors}
            state = self._latch(state, reasons - {_FACTS} if _EVIDENCE in reasons else reasons,
                                now, facts.exposure.trade_date)
            if facts.exposure.trade_date == state.trade_date:  # a later day waits for a verified recovery
                state = replace(state, watermark=max(state.watermark, facts.loss.observed_at))
            _check(self._save(state, version), "STATE_CONFLICT")
        except Exception as exc:
            self._init_refused(facts, now, exc)
        return PilotRiskDecision(_reasons(state, *loss.reasons), state)

    def initialize(self, *, approval_id: str, facts: PilotRiskFacts) -> PilotRiskDecision:
        """Explicit create-only setup for an approved new account before its first order."""
        with self._lock, localcontext(_CONTEXT):
            self.session.require_writer_authority()
            _check(approval_id == self._limits.approval_id, _APPROVAL)
            now = self._now()
            trade_date = facts.exposure.trade_date
            _check(type(trade_date) is date, _FACTS)
            try:
                self._identify(facts)
            except (PilotCapRejected, AttributeError, ValueError, TypeError, ArithmeticError) as exc:
                self._missed({_REVIEW}, now, trade_date)
                raise PilotCapRejected(*getattr(exc, "reasons", (_FACTS,)), _REVIEW) from exc
            try:
                text, version = self._store.load()
            except Exception:
                self._init_refused(facts, now, PilotCapRejected("STATE_UNAVAILABLE"))
            try:
                # Eligible: no state, or a first initialization that stopped on evidence.
                _check(text is None or _parse(text).init_incomplete, _APPROVAL)
                journal = self.session.read_state()
                _check(facts.exposure.reconciled is True and not facts.fills and not facts.exposure.working
                       and not journal["attempts"] and not journal["circuit_breaker_open"])
            except Exception as exc:
                self._init_refused(facts, now, exc)
            if text is not None:
                return self._continue_init(facts, now, text, version)
            loss, losses, basis = self._evaluate_loss(facts, now, initializing=True)
            evidence_only = False
            try:
                disputed = _EVIDENCE in loss.reasons
                fills = self._validate(facts, now, disputed=disputed)
                _check_total(fills, facts.exposure.filled_turnover_usd)
                record = self._record()
                # Only a fully covered loss dispute can be replayed without gap review.
                evidence_only = disputed
                _check_first_day(facts, loss, disputed)
                cap = self._cap(record, None, facts, Decimal(0), now)
                if cap.state is None:
                    raise PilotCapRejected(_APPROVAL)
                state = PilotRiskState(
                    _SCHEMA, self.session.account_root, facts.loss.account_key, approval_id,
                    self._limits.initial_nav_usd, self._limits.max_daily_loss_usd, cap.state, trade_date, True,
                    self._limits.initial_nav_usd, facts.loss.observed_at, Decimal(0), (), (), None, None, False, 0,
                    _execution_limits(self._limits), 0, None, init_incomplete=disputed,
                    history=schedule.initial(self._limits), sleeve=schedule.initial_sleeve(self._limits),
                )
                state = self._initial_latch(state, loss, disputed, facts, now, journal)
                if journal.get("pilot_evidence_only"):
                    # The new watermark would hide a gap since the first failed observation.
                    state = self._check_observation_gap(state, facts, now, state.loss_evidence_stopped_at)
                _marker.claim_initialization(self._initialized, self.session._require_run_lease, main_exists=False)
                _check(self._save(state, version), "STATE_CONFLICT")
                _check(not disputed)
            except Exception as exc:
                stopped_at = facts.exposure.observed_at if evidence_only else now
                self._missed(loss.reasons, stopped_at, trade_date, losses, basis, evidence_only=evidence_only)
                reasons = (*loss.reasons, *getattr(exc, "reasons", (_FACTS,)), _REVIEW)
                raise PilotCapRejected(*dict.fromkeys(reasons)) from exc
            return PilotRiskDecision(_reasons(state, *loss.reasons, *(() if cap.allowed else cap.reasons)), state)

    @staticmethod
    def _stop(state, now):
        return replace(state, review_required=True, review_version=state.review_version + 1,
                       last_gap_at=max(now, state.last_gap_at or now))

    @staticmethod
    def _accepted_breaches(state, losses):
        reasons = []
        if losses is not None:
            if losses[0] is not None and losses[0] >= state.max_daily_loss_usd:
                reasons.append(_DAILY)
            guard = _parse_state(state.guard)
            if (not state.history and losses[1] is not None and losses[1] >= guard.max_loss
                    and (guard.latched_at is None or state.loss_evidence_stopped_at is not None)):
                reasons.append(MAX_LOSS_REACHED)
        return reasons

    @staticmethod
    def _latch(state, reasons, now, trade_date):
        guard = _parse_state(state.guard)
        if not state.history and MAX_LOSS_REACHED in reasons and guard.latched_at is None:
            state = replace(state, guard=replace(guard, latched_at=now).dump())
        if _DAILY in reasons and (state.daily_latched_on is None or trade_date > state.daily_latched_on):
            state = replace(state, daily_latched_at=now, daily_latched_on=trade_date)
        if _EVIDENCE in reasons:
            state = replace(state, loss_evidence_stopped_at=state.loss_evidence_stopped_at or now,
                            loss_evidence_reason=_EVIDENCE)
        if _REVIEW in reasons or _FACTS in reasons:
            state = PilotReservationGuard._stop(state, now)
        elif _EVIDENCE in reasons:
            state = replace(state, review_required=True, review_version=state.review_version + 1)
        return state

    def _recheck_losses(self, state, day, reasons, losses, basis):
        if basis is not None and day == state.trade_date:
            initial, start, first = state.initial_nav_usd, state.day_start_nav_usd, state.first_day
            with localcontext(_CONTEXT):
                if basis.start != start or basis.first_day is not first:
                    # A provisional daily breach used the unconfirmed baseline.
                    reasons.discard(_DAILY)
                if basis.conflicts(start, first, initial, Decimal(state.execution_limits["pnl_tolerance_usd"])):
                    reasons.add(_EVIDENCE)
                losses = basis.measure(initial, start, first)
        reasons.update(self._accepted_breaches(state, losses))
        return losses

    def _journal_stops(self, state, journal):
        """Import each fallback stop once, including on read-only restart."""
        _check(state.stop_sequence <= journal["generation"])
        for sequence, observed, day, daily, cumulative, losses in journal.get("pilot_stops", ()):
            if sequence > state.stop_sequence:
                reasons = set() if sequence in journal.get("pilot_evidence_only", ()) else {_REVIEW}
                if daily:
                    reasons.add(_DAILY)
                if cumulative:
                    reasons.add(MAX_LOSS_REACHED)
                stopped, raw = journal.get("pilot_stop_evidence", {}).get(sequence, (False, None))
                if stopped:
                    reasons.add(_EVIDENCE)
                basis = _LossBasis(**raw) if raw else None
                self._recheck_losses(state, day, reasons, losses, basis)
                state = schedule.observe(state, self._limits, basis, day, observed)
                state = replace(self._latch(state, reasons, observed, day), stop_sequence=sequence)
        return state

    def _missed(self, reasons, now, trade_date, losses=None, basis=None, *, evidence_only=False):
        """Never replay a transaction. Retry only the stops against fresh versions."""
        self._unsaved.update({_DAILY, MAX_LOSS_REACHED, _EVIDENCE}.intersection(reasons))
        if not evidence_only:
            self._unsaved.add(_REVIEW)
            for _ in range(_CAS_ATTEMPTS):
                try:
                    current, version = self._load()
                    losses = self._recheck_losses(current, trade_date, self._unsaved, losses, basis)
                    current = schedule.observe(current, self._limits, basis, trade_date, now)
                    if self._save(self._latch(current, self._unsaved, now, trade_date), version):
                        self._unsaved.clear()
                        return
                except PilotCapRejected:
                    break
        try:
            self.session._record_pilot_stop(
                observed_at=now, trade_date=trade_date, losses=losses,
                daily=_DAILY in self._unsaved, cumulative=MAX_LOSS_REACHED in self._unsaved,
                evidence_stop=_EVIDENCE in self._unsaved, basis=asdict(basis) if basis else None,
                evidence_only=_REVIEW not in self._unsaved,
            )
        except Exception as exc:
            self._unsaved.add(_REVIEW)
            raise PilotCapRejected(_UNCERTAIN, _REVIEW) from exc
        self._unsaved.clear()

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

    def _observe_unknown(self, state, unknown, item, facts, now, reasons):
        """Keep new UNKNOWN executions provisional until their own terminal agrees."""
        observed = facts.loss.observed_at
        _check(observed >= state.watermark and observed >= item.created_at
               and (not state.loss_evidence_stopped_at or observed >= state.loss_evidence_stopped_at), "FACTS_STALE")
        _check(set(reasons) <= {_DAILY, MAX_LOSS_REACHED, "PILOT_DAILY_LOSS_LIMIT", "PILOT_MAX_LOSS_LIMIT"})
        fills = self._validate(facts, now)
        _check_total(fills, facts.exposure.filled_turnover_usd)
        unknown_keys = {p.order.order_key for p in unknown.values()}
        return self._cover_fills(state, facts, fills, None, unknown_keys=unknown_keys), fills

    def _resolve_unknown(self, state, journal, item, facts, fills, resolution):
        """Preview both stores before either can release the obligation."""
        _check(isinstance(resolution, PilotUnknownResolution)
               and resolution.account_id == self.session.account_id and resolution.attempt_id == item.attempt_id)
        self._record()
        _check(self._approved(state), _APPROVAL)
        attempt = journal["attempts"][item.attempt_id]
        _check(item.order.quantity == exact_decimal(attempt["quantity"], "quantity"))
        observed = facts.loss.observed_at
        data = dict(attempt_id=item.attempt_id, broker_order_id=resolution.broker_order_id,
                    order_ref=resolution.order_ref, status=resolution.status,
                    filled_quantity=int(_shares(resolution.filled_quantity)),
                    filled_notional_usd=str(_nonnegative(resolution.filled_notional_usd)),
                    recorded_at=observed.astimezone(timezone.utc).isoformat())
        if "pilot_resolution" in attempt:
            # Restart after journal confirmation but before the release CAS.
            saved = attempt["pilot_resolution"]
            _check(observed >= _aware(saved["recorded_at"])
                   and Decimal(saved["filled_notional_usd"]) == resolution.filled_notional_usd
                   and data == dict(saved, recorded_at=data["recorded_at"],
                                    filled_notional_usd=data["filled_notional_usd"]))
        else:
            terminal = self.session._pilot_terminal(journal, data)
            journal = dict(journal, attempts={**journal["attempts"], item.attempt_id: terminal})
        evidence = PilotOrderEvidence(item.attempt_id, resolution.broker_order_id, item.order.order_key)
        merged = self._merge(state, facts, fills, journal, (item.reservation_id, evidence),
                             self._journal_amounts(state, journal), None)
        # Only this order's independent terminal can replace its provisional gross.
        key = item.order.order_key
        waiting = tuple(f for f in state.provisional_fills if f.order_key != key)
        waiting_ids = {f.execution_id for f in waiting}
        confirmed = tuple(f for k, f in fills.items() if k not in waiting_ids)
        gross = sum((f.notional_usd for f in (*confirmed, *waiting)), Decimal(0))
        return replace(merged, fills=confirmed, provisional_fills=waiting, filled_turnover_usd=gross), data

    def _commit_unknown(self, state, version, journal, unknown, facts, now, resolution,
                        reasons, stops, losses, basis):
        """Keep the reservation through the cap and journal confirmations."""
        terminal = None
        try:
            item = next(iter(unknown.values()))
            if isinstance(resolution, PilotUnknownResolution):
                item = unknown.get(resolution.attempt_id, item)
            state, fills = self._observe_unknown(state, unknown, item, facts, now, reasons)
            if resolution is not None:
                settled, terminal = self._resolve_unknown(state, journal, item, facts, fills, resolution)
        except (AccountSubmissionError, PilotCapRejected, ValueError, ArithmeticError, TypeError) as exc:
            reasons.extend(getattr(exc, "reasons", (_REVIEW,)))
        except Exception as exc:
            reasons.append(getattr(exc, "code", _FACTS))
            state = self._stop(state, now)

        try:
            if terminal:
                self.session.require_writer_authority()
            # Confirm turnover and loss latches while still holding the order.
            _check(self._save(state, version), "STATE_CONFLICT")
            confirmed, version = self._load()
            _check(confirmed == state, _UNCERTAIN)
            if terminal:
                if "pilot_resolution" not in journal["attempts"][item.attempt_id]:
                    self.session._resolve_pilot_unknown(journal, terminal)
                if state.loss_evidence_stopped_at is not None:
                    stops.add(_EVIDENCE)
                    settled = replace(settled, loss_evidence_stopped_at=None, loss_evidence_reason=None,
                                      review_required=state.last_gap_at is not None, init_incomplete=False)
                _check(self._save(settled, version), "STATE_CONFLICT")
                state = settled
            if _unknown(state, journal):
                state = replace(state, review_required=True)
            if terminal:
                _check(self.read_state() == state, _UNCERTAIN)
        except Exception as exc:
            self._missed(stops, now, facts.exposure.trade_date, losses, basis)
            raise PilotCapRejected(*getattr(exc, "reasons", (_UNCERTAIN,)), _REVIEW) from exc
        self._unsaved.clear()
        return PilotRiskDecision(_reasons(state, *reasons), state)

    @staticmethod
    def _cover_fills(state, facts, fills, reconciliation, *, unknown_keys=()):
        exposure = facts.exposure
        _check(exposure.reconciled is True and state.trade_date == exposure.trade_date
               and state.first_day is facts.loss.first_day
               and state.day_start_nav_usd == facts.loss.day_start_nav_usd)
        for prior in state.fills:
            current = fills.get(prior.execution_id)
            if current != prior:
                # Only explicit settlement can correct a disputed amount.
                _check(state.review_required and reconciliation and current is not None
                       and replace(current, notional_usd=prior.notional_usd) == prior
                       and reconciliation[1].order_key == prior.order_key)
        # Settlement freezes the execution set. Only a reservation bound to
        # a journal attempt can explain additional executions.
        known = {item.execution_id for item in state.fills}
        bound = {item.order.order_key for item in state.pending if item.attempt_id}
        _check(all(key in known or fill.order_key in bound for key, fill in fills.items()))
        gross = exact_decimal(exposure.filled_turnover_usd, "filled")
        provisional = {k: f for k, f in fills.items() if k not in known and f.order_key in unknown_keys}
        for prior in state.provisional_fills:
            _check(prior.execution_id in provisional)
            current = provisional[prior.execution_id]
            _check(replace(current, notional_usd=prior.notional_usd) == prior)
            if current.notional_usd < prior.notional_usd:
                gross += prior.notional_usd - current.notional_usd
                provisional[prior.execution_id] = prior
        _check(gross >= state.filled_turnover_usd or reconciliation is not None)
        return replace(state, watermark=exposure.observed_at, filled_turnover_usd=gross,
                       fills=tuple(f for k, f in fills.items() if k not in provisional),
                       provisional_fills=tuple(provisional.values()))

    def _merge(self, state, facts, fills, journal, reconciliation, amounts, bound_attempt):
        """Transfer coverage only when the journal and complete broker facts agree."""
        working = {item.order_key: item for item in facts.exposure.working}
        pending = []
        found = False
        for item in state.pending:
            key = item.order.order_key
            remaining = working.pop(key, None)
            filled = sum(f.quantity for f in fills.values() if f.order_key == key)
            if item.attempt_id is None:
                _check(not filled and remaining is None)
                pending.append(item)
                continue
            attempt = journal["attempts"].get(item.attempt_id)
            if attempt is None:
                raise PilotCapRejected(_REVIEW)
            _check(attempt["order_sha256"] == item.order_sha256 and attempt["intent_id"] == item.intent_id)
            if reconciliation and attempt["certainty"] == "UNKNOWN":
                # A previous working order can become unknown after another
                # submission. Retain it and its account stop until its own proof.
                pending.append(item)
                continue
            if item.attempt_id == bound_attempt:
                # The current dispatch still owns this unsubmitted reservation.
                _check(attempt["certainty"] == "PREPARED" and not filled and remaining is None)
                pending.append(item)
                continue
            observation = attempt["observation"]
            _check(attempt["certainty"] in ("TERMINAL", "KNOWN_PENDING"))
            broker_id = observation["broker_order_id"]
            _check(item.broker_order_id in (None, broker_id))
            _check(filled == exact_decimal(attempt["filled_quantity"], "filled_quantity"))
            _check(sum(f.notional_usd for f in fills.values() if f.order_key == key) == amounts.get(key, 0))
            if reconciliation and item.reservation_id == reconciliation[0]:
                _check(reconciliation[1] == PilotOrderEvidence(item.attempt_id, broker_id, key))
                found = True
            elif reconciliation:
                # Several working orders may have changed together. Settle one
                # at a time, retaining every other obligation until its turn.
                pending.append(item)
                continue
            else:
                # A terminal observation needs explicit settlement before release.
                _check(item.working is not None and remaining == item.working)
            if attempt["certainty"] == "TERMINAL":
                _check(remaining is None and (broker_id or (not filled and observation["status"] in
                                                           ("Rejected", "rejected"))))
                continue
            if remaining is None:
                raise PilotCapRejected(_REVIEW)
            _check(broker_id and remaining.quantity + filled == item.order.quantity)
            _check(replace(remaining, quantity=item.order.quantity,
                           notional_bound=item.order.notional_bound) == item.order)
            remaining = replace(remaining, quantity=_shares(remaining.quantity),
                                limit_price=_positive(remaining.limit_price),
                                notional_bound=_positive(remaining.notional_bound))
            pending.append(replace(item, broker_order_id=broker_id, working=remaining))
        _check(not working and (not reconciliation or found))
        linked = {p.attempt_id for p in pending}
        for attempt_id, attempt in journal["attempts"].items():
            _check(attempt["certainty"] == "TERMINAL"
                   or (attempt_id == bound_attempt and attempt_id in linked and attempt["certainty"] == "PREPARED")
                   or (reconciliation and attempt["certainty"] == "UNKNOWN" and attempt_id in linked)
                   or (attempt["certainty"] == "KNOWN_PENDING" and attempt_id in linked))
        return replace(state, pending=tuple(pending))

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

    def _prepare_recovery(self, state, facts, recovery, journal, now):
        """Validate the close and gap proof before using a new daily baseline."""
        limits = self._limits
        _check(recovery.approval_id == limits.approval_id and recovery.previous_trade_date == state.trade_date
               and recovery.previous_watermark == state.watermark)
        if recovery.predecessor_json is not None:
            return state
        state = self._abandon(state, facts, recovery, journal)
        _check(not state.pending)
        if state.last_gap_at is not None:
            _check(recovery.gap_reconciled is True and recovery.previous_review_version == state.review_version
                   and recovery.previous_stop_sequence == state.stop_sequence
                   and isinstance(recovery.reviewed_at, datetime) and recovery.reviewed_at.utcoffset() is not None
                   and state.last_gap_at < recovery.reviewed_at <= now)
            state = replace(state, review_required=state.loss_evidence_stopped_at is not None, last_gap_at=None)
        if facts.exposure.trade_date > state.trade_date:
            _check(facts.loss.first_day is False and recovery.previous_close_nav_usd == facts.loss.day_start_nav_usd
                   and _marker.day_opened(state, facts, recovery))
            if state.daily_latched_at:
                _check(facts.exposure.trade_date > state.daily_latched_on
                       and recovery.daily_loss_recovery == limits.daily_loss_recovery)
            state = self._close_history(state, facts, recovery, now)
            state = _marker.roll_day(state, facts.exposure.trade_date)
            state = replace(state, trade_date=facts.exposure.trade_date, first_day=False, fills=(),
                            filled_turnover_usd=Decimal(0), day_start_nav_usd=_positive(recovery.previous_close_nav_usd),
                            daily_latched_at=None, daily_latched_on=None)
        return state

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

    def _reserve(self, state, facts, order, journal, record, now):
        _check(not journal["circuit_breaker_open"], "DRAWDOWN_BRAKE_TRIPPED")
        _check(journal["domain_binding"] is None or self.session.account_domain is not None)
        uncovered = tuple(item.order for item in state.pending if item.working is None)
        decision = evaluate_symbol_exposure(
            order=order, facts=facts.exposure, pending=uncovered, limits=schedule.active(self._limits, state),
            execution_price_upper_bound=facts.execution_price_upper_bound, now=now,
        )
        if not decision.allowed:
            raise PilotCapRejected(*decision.reasons)
        digest, _ = self.session._order(order)
        intent = self.session.intent_id
        key = f"{intent}/{digest}"
        _check(not any(p.order.order_key == key for p in state.pending)
               and not any(a["intent_id"] == intent and a["order_sha256"] == digest
                           for a in journal["attempts"].values()))
        if self.session.account_domain is not None:
            _check(digest in journal["risk_reservations"])
        item = PilotReservation(
            key, state.account_key, state.trade_date, order.symbol, order.side,
            exact_decimal(order.quantity, "quantity"), exact_decimal(order.limit_price, "price"),
            cast(Decimal, decision.notional_bound),
        )
        added = sum((p.notional_bound for p in (*uncovered, item) if p.side == "buy"), Decimal(0))
        cap = self._cap(record, state.guard, facts, added, now)
        self._action(state, item)
        if state.history:
            limits = schedule.active(self._limits, state)
            if item.side == "buy":
                _check(facts.account.deployed_capital + added <= limits.cap_record.max_capital, "CAPITAL_EXCEEDED")
        elif not cap.allowed and blocking(cap.reasons, reducing_sell(order, facts, state.pending)):
            raise PilotCapRejected(*cap.reasons)
        if item.side == "sell":
            held = exact_decimal(facts.account.sellable.get(item.symbol, 0), "sellable")
            reserved = sum(p.quantity for p in uncovered if p.symbol == item.symbol and p.side == "sell")
            _check(item.quantity + reserved <= held, "NOT_A_REDUCTION")
        reservation = PilotOrderReservation(uuid4().hex, intent, digest, now, item, reasons=decision.reasons)
        return replace(state, pending=(*state.pending, reservation))

    def _validated_snapshot(self, state, facts, now, loss, disputed, recovery, order, bound_attempt):
        observed = facts.loss.observed_at
        if observed < state.watermark or (not disputed and state.loss_evidence_stopped_at
                                          and observed < state.loss_evidence_stopped_at):
            raise PilotCapRejected("FACTS_STALE")
        # At dispatch the bound order is still a reservation, absent from broker working orders.
        uncovered = tuple(p.order for p in state.pending if p.working is None) if bound_attempt else ()
        fills = self._validate(facts, now, disputed=disputed, pending=uncovered)
        _check(loss.daily_loss_usd is not None or disputed, _FACTS)
        record = self._record()
        if recovery or order is not None:
            try:
                self.session.require_writer_authority()
            except Exception as exc:
                raise PilotCapRejected("RECONCILE_ONLY") from exc
        return fills, record

    def _advance(self, state, facts, now, loss, order, reconciliation, recovery, prepared,
                 reasons, journal, retry, bound_attempt):
        """Update coverage even if the proposed order fails its limits."""
        disputed = _EVIDENCE in reasons
        fills, record = self._validated_snapshot(state, facts, now, loss, disputed, recovery, order, bound_attempt)
        original = state
        amounts = self._journal_amounts(state, journal)
        reported = exact_decimal(facts.exposure.filled_turnover_usd, "filled")
        try:
            _check_total(fills, reported)
            if disputed or (recovery and recovery.predecessor_json is not None):
                _check_unchanged_fills(state, facts, fills, reported)
                if disputed or reasons:
                    return state
                return self._reapprove(prepared, facts, recovery, record, now)
            if recovery:
                if reasons and (not state.history or blocking(reasons, True)):
                    return state
                state = self._reapprove(prepared, facts, recovery, record, now)
            _check(self._approved(state), _APPROVAL)
            state = self._cover_fills(state, facts, fills, reconciliation)
            state = self._merge(state, facts, fills, journal, reconciliation, amounts, bound_attempt)
        except PilotCapRejected as exc:
            if _REVIEW not in exc.reasons or original.trade_date != facts.exposure.trade_date:
                raise
            reasons.extend(exc.reasons)
            return _retain_disputed_fills(original, fills, amounts, reported)
        return self._after_coverage(state, facts, now, order, record, reasons, journal, retry)

    def _after_coverage(self, state, facts, now, order, record, reasons, journal, retry):
        if (state.loss_evidence_stopped_at is not None and not retry
                and set(blocking(reasons, bool(state.history))) <= {"PILOT_DAILY_LOSS_LIMIT", "PILOT_MAX_LOSS_LIMIT"}):
            state = replace(state, loss_evidence_stopped_at=None, loss_evidence_reason=None,
                            review_required=state.last_gap_at is not None, init_incomplete=False)
        if order is not None and not blocking(_reasons(state, *reasons), reducing_sell(order, facts, state.pending)):
            try:
                proposed = self._reserve(state, facts, order, journal, record, now)
                if retry:
                    # Recompute after a conflict, but never issue a grant for this request.
                    reasons.append("STATE_CONFLICT")
                else:
                    state = proposed
            except PilotCapRejected as exc:
                reasons.extend(exc.reasons)
        return state

    def _load_for_commit(self, stops, now, facts, marker=None):
        """Load the state without this operation's own marker (it is removed by the result CAS)."""
        try:
            state, version = self._load()
            return _marker.remove_marker(state, marker), version
        except PilotCapRejected as exc:
            loss, losses, basis = self._evaluate_loss(facts, now)
            stops.update(loss.reasons)
            if "STATE_UNAVAILABLE" in exc.reasons or stops or (losses and any(losses)):
                self._missed(stops, now, facts.exposure.trade_date, losses, basis)
                raise PilotCapRejected(*exc.reasons, _REVIEW) from exc
            raise

    def _check_observation_gap(self, state, facts, now, since):
        since = max(since, state.last_gap_at or since)
        if facts.loss.observed_at - since > self._gap or facts.continuous_since > since:
            return self._stop(state, now)
        return state

    def _prepare_commit(self, state, facts, now, recovery, bound, hold=False):
        """Keep the original stops until a verified recovery passes the loss checks."""
        stored = state
        try:
            journal = self.session._owned_grant(bound) if bound else self.session.read_state()
            state = self._journal_stops(state, journal)
            state = self._check_observation_gap(state, facts, now, state.watermark)
            state = _marker.hold_watermark(state, facts) if hold else state
            prepared = None
            if recovery:
                _check(not self._unsaved)
                if recovery.predecessor_json is not None:
                    _check(state == stored)
                prepared = self._prepare_recovery(state, facts, recovery, journal, now)
            return state, journal, prepared, ("PILOT_OBSERVATION_ONLY",) * hold
        except PilotCapRejected as exc:
            return state, None, None, exc.reasons
        except Exception as exc:
            return self._stop(state, now), None, None, (getattr(exc, "code", _FACTS),)

    @staticmethod
    def _unwritable(exc, state, stored, marker) -> bool:
        """A reader that changed nothing needs no result CAS, unless it holds a marker."""
        return exc.reasons == ("RECONCILE_ONLY",) and state == stored and not marker

    def _mark_observation(self, facts, recovery, admitting, stops) -> str | PilotRiskDecision:
        """CAS this operation's marker, dated to its verified day, into the main state.

        Exactly three outcomes: the marker id (persisted); a stop-only decision (day
        unverifiable); or a raised rejection (storage fault). The last two never
        return to normal evaluation. An admitting request gets one CAS attempt.
        """
        now = self._now()
        reauthorizing = recovery and recovery.predecessor_json is not None
        for _ in range(1 if admitting or reauthorizing else _CAS_ATTEMPTS):
            stored, version = self._load_for_commit(stops, now, facts)
            if reauthorizing:  # Never fold prior markers into a day block during re-authorization.
                _check(len(stored.pending_observations) < _marker.MAX_MARKERS, _marker.OBSERVATION_UNRECORDED)
            day = _marker.verified_day(stored, facts, recovery)
            if day is None:
                return self._unmarked(facts, stops, now)
            op_id = uuid4().hex
            try:
                marked = _marker.add_marker(stored, _marker.Observation(op_id, day))
                if stored.history and stored.history.get("sample"):
                    linked = dict(stored.history["sample"], operation=op_id)
                    marked = replace(marked, history=dict(stored.history, sample=linked))
                if self._save(marked, version):
                    return op_id
            except PilotCapRejected as exc:
                self._unrecorded(exc, stops, now, facts)
        self._unrecorded(PilotCapRejected("STATE_CONFLICT"), stops, now, facts)
        return ""

    def _unmarked(self, facts, stops, now) -> PilotRiskDecision:
        loss, losses, basis = self._evaluate_loss(facts, now)
        stops.update(loss.reasons)
        self._missed(stops, now, facts.exposure.trade_date, losses, basis)
        state = self.read_state()
        return PilotRiskDecision(_reasons(state, *loss.reasons, _REVIEW), state)

    def _unrecorded(self, exc, stops, now, facts) -> None:
        loss, losses, basis = self._evaluate_loss(facts, now)
        stops.update(loss.reasons)
        if exc.reasons != ("STATE_CONFLICT",) or stops or (losses and any(losses)):
            self._missed(stops, now, facts.exposure.trade_date, losses, basis)
        raise PilotCapRejected(*exc.reasons, _REVIEW) from exc

    @staticmethod
    def _denied_on_retry(attempt, order, bound) -> tuple[str, ...]:
        """A CAS conflict during an admission request denies it, whatever a retry finds."""
        return ("STATE_CONFLICT",) if attempt and (order is not None or bound is not None) else ()

    def _stop_on_review(self, state, before, reasons, now):
        if state.review_version == before and any(code in (_REVIEW, _FACTS) for code in reasons):
            return self._stop(state, now)
        return state

    def _save_result(self, before, state, version, reasons, stops, now, trade_date, losses, basis, recovery):
        clearing = before.loss_evidence_stopped_at is not None and state.loss_evidence_stopped_at is None
        if state.last_gap_at is not None:
            stops.add(_REVIEW)
        if clearing:
            stops.add(_EVIDENCE)
        try:
            saved = self._save(state, version, confirm=clearing)
        except PilotCapRejected as exc:
            self._missed(stops, now, trade_date, losses, basis)
            raise PilotCapRejected(*exc.reasons, _REVIEW) from exc
        if saved:
            self._unsaved.clear()
            # A fallback journal stop need not conflict with the cap CAS.
            state = self.read_state() if recovery and not clearing else state
            return PilotRiskDecision(_reasons(state, *reasons), state)
        if recovery or clearing:
            self._missed(stops, now, trade_date, losses, basis)
            raise PilotCapRejected("STATE_CONFLICT", _REVIEW)
        return None

    def _commit(self, facts, *, order=None, reconciliation=None, recovery=None, bound=None, resolution=None, hold=False, strict=()) -> PilotRiskDecision:
        if not isinstance(facts, PilotRiskFacts) or type(getattr(facts.exposure, "trade_date", None)) is not date:
            self.record_observation_gap()
            raise PilotCapRejected(_FACTS)
        with self._lock, localcontext(_CONTEXT), _marker.held(self.session, strict):
            trade_date = facts.exposure.trade_date
            try:
                self._identify(facts)
            except (PilotCapRejected, AttributeError, ValueError, TypeError, ArithmeticError) as exc:
                self._missed({_REVIEW}, self._now(), trade_date)
                state = self.read_state()
                return PilotRiskDecision(_reasons(state, *getattr(exc, "reasons", (_FACTS,))), state)

            stops = set(self._unsaved)
            # Marker first: if it cannot be stored nothing is evaluated or admitted.
            marker = self._mark_observation(facts, recovery, order is not None or bound is not None, stops)
            if isinstance(marker, PilotRiskDecision):
                return marker
            for attempt in range(_CAS_ATTEMPTS):
                now = self._now()
                stored, version = self._load_for_commit(stops, now, facts, marker)
                state, journal, prepared, errors = self._prepare_commit(stored, facts, now, recovery, bound, hold)
                # A failed proof or journal read must not suppress provable losses.
                loss, losses, basis = self._evaluate_loss(facts, now, prepared or state)
                reasons = [*loss.reasons, *self._accepted_breaches(state, losses)]
                # Loss-source errors alone must not create a separate observation gap.
                stops.update(set(reasons) - {_REVIEW, _FACTS} if _EVIDENCE in reasons else reasons)
                stamp = schedule.loss_time(facts.loss.observed_at, now, self._limits)
                state = schedule.observe(state, self._limits, basis, trade_date, stamp)
                state = self._latch(schedule.trend(state, facts, self._limits), stops, stamp, trade_date)
                unknown, errors = settlement_gate(
                    state, journal, errors, strict, reasons, reconciliation, resolution, attempt)
                if unknown:
                    return self._commit_unknown(state, version, journal, unknown, facts, now, resolution,
                                                reasons, stops, losses, basis)
                loss_reason_count = len(reasons)
                before = state
                try:
                    if errors:
                        reasons.extend(errors)
                    else:
                        state = self._advance(state, facts, now, loss, order, reconciliation, recovery, prepared,
                                              reasons, journal, retry=attempt > 0,
                                              bound_attempt=getattr(bound, "attempt_id", None))
                except PilotCapRejected as exc:
                    reasons.extend(exc.reasons)
                    if self._unwritable(exc, state, stored, marker):
                        return PilotRiskDecision(_reasons(state, *reasons), state)
                except Exception as exc:
                    reasons.append(getattr(exc, "code", _FACTS))
                    state = self._stop(state, now)
                reasons.extend(self._denied_on_retry(attempt, order, bound))
                state = self._stop_on_review(state, before.review_version, reasons[loss_reason_count:], now)
                result = self._save_result(before, state, version, reasons, stops, now, trade_date, losses, basis, recovery)
                if result is not None:
                    return result
            self._missed(stops, now, trade_date, losses, basis)
            raise PilotCapRejected("STATE_CONFLICT", _REVIEW)

    def observe_pilot_risk(self, *, facts: PilotRiskFacts, resolution: PilotUnknownResolution | None = None, strict: bool = False) -> PilotRiskDecision:
        result = self._commit(facts, resolution=resolution, strict=(resolution is not None,) * strict)
        if strict and resolution is not None and blocking(result.reasons, True):
            raise PilotCapRejected(*result.reasons)
        return result

    def hold_pilot_observation(self, *, facts: PilotRiskFacts) -> PilotRiskDecision:  # no proof parameter: never settles
        return self._commit(facts, hold=True)

    def record_observation_gap(self) -> None:
        """Stop admission when no complete observation could be obtained."""
        with self._lock:
            now = self._now()
            self._missed({_REVIEW}, now, now.date())

    def recover(self, *, facts: PilotRiskFacts, recovery: PilotRecovery, strict: bool = False) -> PilotRiskDecision:
        """Apply verified close, gap, loss evidence or Owner decisions without issuing a grant."""
        return self._commit(facts, recovery=recovery, strict=(False,) * strict)

    def reserve_order(self, order: OrderIntent, *, facts: PilotRiskFacts) -> PilotOrderReservation:
        result = self._commit(facts, order=order)
        if blocking(result.reasons, True):
            raise PilotCapRejected(*result.reasons)  # a non-lock reason rejects with the original reasons first
        _check(isinstance(order, OrderIntent), "ORDER_INVALID")
        try:
            key = f"{self.session.intent_id}/{self.session._order(order)[0]}"
        except AccountSubmissionError as exc:
            raise PilotCapRejected(*result.reasons, "ORDER_INVALID") from exc
        others = tuple(p for p in result.state.pending if p.order.order_key != key)
        if blocking(result.reasons, reducing_sell(order, facts, others)):
            raise PilotCapRejected(*result.reasons)
        item = result.state.pending[-1]
        _check(item.order.order_key == key)  # a lock-only decision must not hand back an older reservation
        self._require_fresh(facts, result.state, order.side)
        return item

    def _require_fresh(self, facts: PilotRiskFacts, state: PilotRiskState, side: str) -> None:
        now = self._now()
        _check(permits(self._limits, now, reduction=side == "sell"), _APPROVAL)
        _check(facts.loss.observed_at >= state.watermark, "FACTS_STALE")
        try:
            _age(now, facts.loss.observed_at, self._limits.max_facts_age_seconds, "FACTS_STALE")
        except ValueError as exc:
            raise PilotCapRejected("FACTS_STALE") from exc
        symbols = {symbol for symbol, quantity in facts.exposure.holdings.items() if quantity}
        symbols.update(p.order.symbol for p in state.pending)
        try:
            for symbol in symbols:
                quote = facts.exposure.quotes[symbol]
                _checked_ask(quote, symbol)
                _check(quote.source in self._limits.allowed_quote_sources, "PILOT_QUOTE_INVALID")
                _age(now, quote.as_of, self._limits.max_quote_age_seconds, "PILOT_QUOTE_INVALID")
        except (KeyError, AttributeError, ValueError) as exc:
            raise PilotCapRejected("PILOT_QUOTE_INVALID") from exc

    def require_bound(
        self, *, reservation_id: str, grant: AccountSubmissionGrant, facts: PilotRiskFacts,
    ) -> None:
        """Recheck the persisted stops and binding inside dispatch, before the broker call."""
        # Dispatch holds the session mutex. Never wait for a concurrent
        # reservation holding the guard lock while it waits on the session.
        _check(self._lock.acquire(blocking=False), _REVIEW)
        try:
            result = self._commit(facts, bound=grant)
        finally:
            self._lock.release()
        state = result.state
        item = next((p for p in state.pending if p.reservation_id == reservation_id), None)
        others = tuple(p for p in state.pending if p is not item)
        if blocking(result.reasons, item is not None and reducing_sell(item.order, facts, others)):
            raise PilotCapRejected(*result.reasons)
        _check(not self._unsaved and self._approved(state))
        if item is None:
            raise PilotCapRejected(_REVIEW)
        _check(item.attempt_id == grant.attempt_id
               and item.intent_id == grant.intent_id and item.order_sha256 == grant.order_sha256)
        self._action(state, item.order)
        self._require_fresh(facts, state, item.order.side)

    def bind_submission(self, *, reservation_id: str, grant: AccountSubmissionGrant) -> None:
        with self._lock, self.session._mutex:
            self.session.require_writer_authority()
            journal = self.session._owned_grant(grant)
            attempt = journal["attempts"][grant.attempt_id]
            _check(attempt["certainty"] == "PREPARED" and attempt.get("new_risk") is True
                   and not journal["circuit_breaker_open"])
            state, version = self._load()
            state = self._journal_stops(state, journal)
            item = next((p for p in state.pending if p.reservation_id == reservation_id), None)
            if item is None:
                raise PilotCapRejected(_REVIEW)
            # Dispatch re-proves the sell against fresh facts (require_bound).
            _check(not self._unsaved and not blocking(_reasons(state), item.order.side == "sell")
                   and self._approved(state))
            _check(item.attempt_id is None and item.intent_id == grant.intent_id
                   and item.order_sha256 == grant.order_sha256)
            self._action(state, item.order)
            if state.history and item.order.side == "sell":
                state = replace(state, history=dict(state.history, sales=state.history.get("sales", 0) + 1))
            bound = replace(item, attempt_id=grant.attempt_id)
            pending = tuple(bound if p is item else p for p in state.pending)
            _check(self._save(replace(state, pending=pending), version), "STATE_CONFLICT")

    def reconcile_submission(
        self, *, reservation_id: str, outcome: PilotOrderEvidence, facts: PilotRiskFacts, strict: bool = False,
    ) -> None:
        result = self._commit(facts, reconciliation=(reservation_id, outcome), strict=(False,) * strict)
        # A loss lock alone never refuses the settlement of an existing submission; every other reason does.
        if blocking(result.reasons, True):
            raise PilotCapRejected(*result.reasons)
