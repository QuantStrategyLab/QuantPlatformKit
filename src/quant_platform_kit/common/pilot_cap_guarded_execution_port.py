"""Apply the Owner-signed ``PILOT_LIVE`` cap at submit time.

Long-only equity orders only.  A sell passes as a reduction when the reported
sellable quantity covers it, even without a record or a state store.  A buy
needs a trusted record, fresh facts, room under the cap and a successful
compare-and-set of the guard state.  The wrapper grants no live authority.
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Context, Decimal, localcontext
from threading import RLock
from typing import TYPE_CHECKING, Any, Protocol

from ..risk.pilot_live_cap import (
    RECORD_EXPIRED,
    PilotCapBinding,
    PilotCapDecision,
    PilotCapError,
    evaluate_pilot_cap,
    exact_decimal,
    open_document,
    seal_document,
)
from .models import ExecutionReport, OrderIntent
from .ports import ExecutionPort

if TYPE_CHECKING:
    from .pilot_reservations import PilotReservationGuard, PilotRiskFacts

_CENT = Decimal("0.01")
_CONTEXT = Context(prec=60)
_CAS_ATTEMPTS = 3
_DOCUMENT_SCHEMA = "pilot-live-cap-account.v1"
_DERIVATIVE_KEYS = ("legs", "right", "strike", "expiration", "underlier", "intent_type")


class PilotCapRejected(RuntimeError):
    """The order was refused before the delegate was called."""

    def __init__(self, *reasons: str) -> None:
        super().__init__(", ".join(reasons))
        self.reasons: tuple[str, ...] = reasons


class PilotCapStateStore(Protocol):
    def load(self) -> tuple[str | None, Any]:
        """Return ``(document, version)``; ``None`` only if never written."""

    def compare_and_set(self, document: str, version: Any) -> bool:
        """Write atomically if ``version`` is still current, else return False."""


class InMemoryPilotCapStateStore:
    """Atomic in-process store for tests and dry runs; it does not survive restarts."""

    def __init__(self, document: str | None = None) -> None:
        self._document = document
        self._version = 0
        self._lock = RLock()

    def load(self) -> tuple[str | None, int]:
        with self._lock:
            return self._document, self._version

    def compare_and_set(self, document: str, version: Any) -> bool:
        with self._lock:
            if version != self._version:
                return False
            self._document, self._version = document, self._version + 1
            return True


@dataclass(frozen=True)
class PilotAccountFacts:
    """One broker snapshot of the pilot account.

    ``deployed_capital`` includes the notional of working buy orders, and
    ``sellable`` is net of working sell orders.
    """

    observed_at: datetime
    deployed_capital: float | Decimal
    realized_pnl: float | Decimal
    unrealized_pnl: float | Decimal
    sellable: Mapping[str, float | Decimal]


@dataclass(frozen=True)
class _Pending:
    """An order sent recently enough that a snapshot may not show it yet."""

    id: str
    sent_at: datetime
    side: str
    symbol: str
    amount: Decimal  # dollars for a buy, shares for a sell


@dataclass(frozen=True)
class _Document:
    """Guard state plus what this account's orders still reserve."""

    guard: str | None = None
    watermark: datetime | None = None
    pending: tuple[_Pending, ...] = ()

    def dump(self) -> str:
        return seal_document(
            {
                "schema_version": _DOCUMENT_SCHEMA,
                "guard": self.guard,
                "watermark": None if self.watermark is None else self.watermark.isoformat(),
                "pending": [
                    [item.id, item.sent_at.isoformat(), item.side, item.symbol, str(item.amount)]
                    for item in self.pending
                ],
            }
        )


def _aware(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("timestamp must carry a timezone")
    return parsed


def _parse_document(text: str | None) -> _Document:
    if text is None:
        return _Document()
    data = open_document(text, {"schema_version", "guard", "watermark", "pending"})
    if data["schema_version"] != _DOCUMENT_SCHEMA or not isinstance(data["guard"], (str, type(None))):
        raise ValueError("unsupported document")
    pending = []
    for item_id, sent_at, side, symbol, amount in data["pending"]:
        value = Decimal(amount)
        if side not in {"buy", "sell"} or not value.is_finite() or value <= 0:
            raise ValueError("invalid pending order")
        pending.append(_Pending(item_id, _aware(sent_at), side, symbol, value))
    if len({item.id for item in pending}) != len(pending):
        raise ValueError("duplicate pending order")
    return _Document(data["guard"], _aware(data["watermark"]), tuple(pending))


class PilotCapGuardedExecutionPort:
    """Wrap one account's execution port with the pilot cap.

    ``delegate_account_id`` is the account the delegate really submits to; it
    must be the capped account.  ``reservation_hold`` must exceed the longest
    ``submit_order`` call plus the broker's snapshot delay: until a snapshot is
    that much newer than an order, the order still counts on top of the facts.
    Buys are limit orders or dollar orders with zero quantity, because a market
    order by quantity has no upper price.  Only ``submit_order`` and
    ``cancel_order`` are exposed, so no other submit method can bypass the guard.
    """

    def __init__(
        self,
        delegate: ExecutionPort,
        *,
        binding: PilotCapBinding,
        account_id: str,
        delegate_account_id: str,
        trusted_record_digest: str,
        load_record: Callable[[], str | None],
        load_facts: Callable[[], PilotAccountFacts],
        state_store: PilotCapStateStore,
        max_facts_age: timedelta,
        reservation_hold: timedelta,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if (
            not account_id
            or delegate_account_id != account_id
            or max_facts_age <= timedelta(0)
            or reservation_hold <= timedelta(0)
        ):
            raise ValueError("PILOT_CAP_POLICY_INVALID")
        self._delegate = delegate
        self._binding = binding
        self._account_id = account_id
        self._trusted_digest = trusted_record_digest
        self._load_record = load_record
        self._load_facts = load_facts
        self._store = state_store
        self._max_facts_age = max_facts_age
        self._hold = reservation_hold
        self._now = now
        self._lock = RLock()
        # Backs up the stored copy so reductions stay bounded during an outage.
        self._memory = _Document()
        # The worst loss not yet covered by a successful write.
        self._unsaved_pnl: tuple[Decimal, Decimal] | None = None

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        with self._lock:
            # What is checked is exactly what is sent.
            order = copy.deepcopy(order)
            facts = self._facts()
            # Loss first: an order refused for another reason still latches.
            self._commit(facts, None)
            side, symbol, quantity = self._validate(order)
            amount = quantity if side == "sell" else self._buy_notional(order, quantity)
            # Reserve until the latest time these facts remain valid, so blocking
            # load/record/CAS operations cannot eat into post-submit reservation_hold
            # while still staying bounded if the process exits before finalizing.
            pending = _Pending(uuid.uuid4().hex, facts.observed_at + self._max_facts_age, side, symbol, amount)
            valid_until = self._commit(facts, pending)
            try:
                self._check_age(facts)
                if side == "buy":
                    self._check_valid_until(valid_until)
            except PilotCapRejected:
                self._finalize_pending(pending.id, remove=True)
                raise
            try:
                return self._delegate.submit_order(order)
            finally:
                self._finalize_pending(pending.id, remove=False)

    def _check_age(self, facts: PilotAccountFacts) -> None:
        if not timedelta(0) <= self._now() - facts.observed_at <= self._max_facts_age:
            raise PilotCapRejected("FACTS_STALE")

    def _check_valid_until(self, valid_until: datetime | None) -> None:
        now = self._now()
        if valid_until is None or now.utcoffset() is None or now.astimezone(timezone.utc) >= valid_until:
            raise PilotCapRejected(RECORD_EXPIRED)

    def _finalize_pending(self, item_id: str, *, remove: bool) -> None:
        """Remove a never-submitted reservation, or stamp actual post-submit time."""

        stamped_at: datetime | None = None
        store_updated = False
        for _ in range(_CAS_ATTEMPTS):
            try:
                text, version = self._store.load()
                stored = _parse_document(text)
            except Exception:
                break
            if not any(i.id == item_id for i in stored.pending):
                store_updated = True
                break
            if remove:
                next_pending = tuple(i for i in stored.pending if i.id != item_id)
            else:
                stamped_at = self._now()
                next_pending = tuple(
                    replace(i, sent_at=stamped_at) if i.id == item_id else i for i in stored.pending
                )
            updated = replace(stored, pending=next_pending)
            try:
                if self._store.compare_and_set(updated.dump(), version) is True:
                    store_updated = True
                    break
            except Exception:
                break
        if remove:
            if store_updated:
                self._memory = replace(
                    self._memory,
                    pending=tuple(i for i in self._memory.pending if i.id != item_id),
                )
        else:
            stamped_at = stamped_at or self._now()
            self._memory = replace(
                self._memory,
                pending=tuple(
                    replace(i, sent_at=stamped_at) if i.id == item_id else i for i in self._memory.pending
                ),
            )

    def cancel_order(self, *args: Any, **kwargs: Any) -> Any:
        """Cancels never add risk, so they bypass every check."""

        return self._delegate.cancel_order(*args, **kwargs)  # type: ignore[attr-defined]

    def _validate(self, order: OrderIntent) -> tuple[str, str, Decimal]:
        if order.account_id not in (None, self._account_id):
            raise PilotCapRejected("ACCOUNT_MISMATCH")
        metadata = dict(order.metadata or {})
        if (
            any(metadata.get(key) for key in _DERIVATIVE_KEYS)
            or str(metadata.get("asset_class") or "equity").lower() not in {"equity", "etf", "stock"}
            or str(metadata.get("security_type") or "STK").upper() != "STK"
        ):
            raise PilotCapRejected("INSTRUMENT_UNSUPPORTED")
        # Adapters compare these fields literally, so only canonical values pass:
        # what is checked must mean the same to every delegate.
        side, symbol = order.side, order.symbol
        if (
            side not in ("buy", "sell")
            or order.order_type not in ("market", "limit")
            or not isinstance(symbol, str)
            or not symbol
            or symbol != symbol.strip().upper()
        ):
            raise PilotCapRejected("ORDER_INVALID")
        dollars = metadata.get("notional_usd") is not None
        try:
            quantity = exact_decimal(order.quantity, "quantity")
        except PilotCapError:
            raise PilotCapRejected("ORDER_INVALID") from None
        if (
            quantity < 0
            or (side == "sell" and dollars)
            or (quantity == 0) != dollars
        ):
            raise PilotCapRejected("ORDER_INVALID")
        return side, symbol, quantity

    def _facts(self) -> PilotAccountFacts:
        try:
            facts = self._load_facts()
            # Detach from the caller's mutable mapping.
            facts = replace(facts, sellable=dict(facts.sellable))
            self._now() - facts.observed_at  # both must be comparable
            for name in ("deployed_capital", "realized_pnl", "unrealized_pnl"):
                exact_decimal(getattr(facts, name), name)
            if exact_decimal(facts.deployed_capital, "deployed_capital") < 0:
                raise PilotCapError("deployed_capital must not be negative")
        except Exception as exc:
            raise PilotCapRejected("FACTS_UNAVAILABLE") from exc
        self._check_age(facts)
        return facts

    def _merge(self, stored: _Document, facts: PilotAccountFacts) -> _Document:
        """Combine stored and in-process reservations; refuse replayed snapshots."""

        marks = [mark for mark in (stored.watermark, self._memory.watermark) if mark is not None]
        if marks and facts.observed_at < max(marks):
            raise PilotCapRejected("FACTS_STALE")
        items = {item.id: item for item in (*self._memory.pending, *stored.pending)}
        pending = tuple(i for i in items.values() if facts.observed_at < i.sent_at + self._hold)
        return _Document(stored.guard, facts.observed_at, pending)

    @staticmethod
    def _reserved(document: _Document, side: str, symbol: str | None = None) -> Decimal:
        with localcontext(_CONTEXT):
            return sum(
                (i.amount for i in document.pending if i.side == side and symbol in (None, i.symbol)),
                Decimal(0),
            )

    def _check_reduction(self, facts: PilotAccountFacts, document: _Document, item: _Pending) -> None:
        try:
            held = exact_decimal(facts.sellable.get(item.symbol, 0), "sellable")
        except PilotCapError:
            raise PilotCapRejected("FACTS_UNAVAILABLE") from None
        with localcontext(_CONTEXT):
            if item.amount + self._reserved(document, "sell", item.symbol) > held:
                raise PilotCapRejected("NOT_A_REDUCTION")

    @staticmethod
    def _buy_notional(order: OrderIntent, quantity: Decimal) -> Decimal:
        """Upper bound of the dollars the delegate may spend on this order."""

        try:
            with localcontext(_CONTEXT):
                if quantity == 0:
                    # Adapters round to cents with binary floats; bound both results.
                    notional = dict(order.metadata)["notional_usd"]
                    amount = max(
                        exact_decimal(notional, "notional_usd"), Decimal(str(round(float(notional), 2)))
                    )
                elif order.order_type == "limit":
                    # Adapters may format the price to cents.
                    price = exact_decimal(order.limit_price, "limit_price")
                    amount = quantity * price.quantize(_CENT, ROUND_CEILING)
                else:
                    raise PilotCapError("a market buy by quantity has no upper price")
                amount = amount.quantize(_CENT, ROUND_CEILING)
        except Exception as exc:
            raise PilotCapRejected("NOTIONAL_UNKNOWN") from exc
        if amount <= 0:
            raise PilotCapRejected("NOTIONAL_UNKNOWN")
        return amount

    def _pnl(self, facts: PilotAccountFacts) -> tuple[Decimal, Decimal]:
        current = (
            exact_decimal(facts.realized_pnl, "realized_pnl"),
            exact_decimal(facts.unrealized_pnl, "unrealized_pnl"),
        )
        if self._unsaved_pnl is None:
            return current
        with localcontext(_CONTEXT):
            return min(current, self._unsaved_pnl, key=sum)

    def _evaluate(self, facts: PilotAccountFacts, added: Decimal, guard: str | None) -> PilotCapDecision:
        try:
            record = self._load_record()
        except Exception:
            record = None
        return evaluate_pilot_cap(
            record_json=record,
            trusted_digest=self._trusted_digest,
            binding=self._binding,
            state_json=guard,
            deployed_capital=exact_decimal(facts.deployed_capital, "deployed_capital"),
            pnl_since_start=self._pnl(facts),
            added_exposure=added,
            now=self._now(),
        )

    def _commit(self, facts: PilotAccountFacts, item: _Pending | None) -> datetime | None:
        """Re-check against the stored document and write the result atomically.

        ``item=None`` only records the snapshot and a possible max-loss latch.
        Returns the approved record's ``valid_until`` for buys, else ``None``.
        """

        is_buy = item is not None and item.side == "buy"
        for _ in range(_CAS_ATTEMPTS):
            try:
                text, version = self._store.load()
            except Exception:
                self._without_store(facts, item, "STATE_UNAVAILABLE")
                return None
            try:
                stored = _parse_document(text)
            except Exception:
                self._without_store(facts, item, "STATE_INVALID")
                return None
            document = self._merge(stored, facts)
            if item is not None and not is_buy:
                self._check_reduction(facts, document, item)
            added = Decimal(0)
            if item is not None and is_buy:
                with localcontext(_CONTEXT):
                    added = item.amount + self._reserved(document, "buy")
            decision = self._evaluate(facts, added, document.guard)
            refused = is_buy and not decision.allowed
            if item is not None and not refused:
                document = replace(document, pending=(*document.pending, item))
            document = replace(document, guard=decision.state or document.guard)
            if document.guard is None and not document.pending:
                if refused:
                    raise PilotCapRejected(*decision.reasons)
                return None
            try:
                # Always write, so anything another process saved after our load
                # makes this compare-and-set fail and the checks run again.
                saved = self._store.compare_and_set(document.dump(), version) is True
            except Exception:
                self._without_store(facts, item, "STATE_UNAVAILABLE")
                return None
            if saved:
                self._unsaved_pnl = None
                self._memory = replace(document, guard=None)
                if refused:
                    raise PilotCapRejected(*decision.reasons)
                return decision.record_valid_until if is_buy else None
        self._unsaved_pnl = self._pnl(facts)
        if item is not None:
            raise PilotCapRejected("STATE_CONFLICT")
        return None

    def _without_store(self, facts: PilotAccountFacts, item: _Pending | None, reason: str) -> None:
        """No usable stored document: refuse buys, bound sells by what we know."""

        self._unsaved_pnl = self._pnl(facts)
        self._memory = self._merge(_Document(), facts)
        if item is None:
            return
        if item.side == "buy":
            raise PilotCapRejected(reason)
        self._check_reduction(facts, self._memory, item)
        self._memory = replace(self._memory, pending=(*self._memory.pending, item))


class StrictPilotCapGuardedExecutionPort:
    """Stage A only. The delegate performs the final pre-place checks.

    Dispatch records the original result. Even a successful return requires
    explicit reconciliation against a complete post-submit snapshot.
    """

    def __init__(
        self, delegate: ExecutionPort, *, delegate_account_id: str,
        guard: PilotReservationGuard, load_facts: Callable[[OrderIntent], PilotRiskFacts],
    ) -> None:
        from .pilot_reservations import PilotReservationGuard

        if (not isinstance(guard, PilotReservationGuard) or not callable(load_facts)
                or delegate_account_id != guard.session.account_id):
            raise ValueError("PILOT_CAP_POLICY_INVALID")
        self._delegate = delegate
        self._guard = guard
        self._load_facts = load_facts

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        from .pilot_reservations import PilotRiskFacts
        from .session_guarded_execution_port import SessionGuardRejected

        order = copy.deepcopy(order)
        try:
            facts = self._load_facts(copy.deepcopy(order))
            if not isinstance(facts, PilotRiskFacts):
                raise ValueError("expected pilot risk facts")
        except Exception as exc:
            self._guard.record_observation_gap()
            raise PilotCapRejected("PILOT_FACTS_INCOMPLETE") from exc
        item = self._guard.reserve_order(order, facts=facts)
        session = self._guard.session
        grant = session.reserve(order, new_risk=True)
        self._guard.bind_submission(reservation_id=item.reservation_id, grant=grant)

        def submit() -> ExecutionReport:
            try:
                self._guard.require_bound(reservation_id=item.reservation_id, grant=grant, facts=facts)
            except PilotCapRejected as exc:
                raise SessionGuardRejected(exc.reasons[0]) from exc
            return self._delegate.submit_order(order)

        return session.dispatch(grant, order, submit)

    def cancel_order(self, *args: Any, **kwargs: Any) -> Any:
        return self._delegate.cancel_order(*args, **kwargs)


__all__ = (
    "InMemoryPilotCapStateStore",
    "PilotAccountFacts",
    "PilotCapGuardedExecutionPort",
    "PilotCapRejected",
    "PilotCapStateStore",
    "StrictPilotCapGuardedExecutionPort",
)
