"""Prove one stable account read and publish all bookings together."""

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from .broker import Account, Broker
from .journal import Amounts, Gap, Journal, State

ZERO = Decimal(0)
FINAL = {"filled", "cancelled", "expired", "rejected"}
# Broker records can arrive dated a few days back. Differences stay reversible for longer.
OVERLAP, REVERSIBLE = timedelta(days=10), timedelta(days=45)


@dataclass(frozen=True)
class Mark:
    currency: str
    last_close: Decimal
    price: Decimal


@dataclass(frozen=True)
class Result:
    status: Literal["exact", "unexplained", "waiting_for_broker"]
    reason: str
    state: State | None = None
    account: Account | None = None


def _add(values, key, amount):
    total = values.get(key, ZERO) + amount
    if total:
        values[key] = total
    else:
        values.pop(key, None)


def _index(history, since, previous):
    rows = {}
    for row in history.rows:
        if row.at < since or rows.setdefault(row.id, row) != row:
            raise ValueError
    if previous.keys() - rows.keys():
        raise ValueError
    return rows


def _check_orders(state, orders, fills, capabilities):
    quantities = {}
    for key, fill in fills.items():
        old = state.fills.get(key)
        if old and (fill != replace(old, fee=fill.fee) or fill.fee is None is not old.fee):
            raise ValueError
        if fill.quantity <= 0 or fill.at < orders[fill.order_id].at:
            raise ValueError
        if fill.fee is None and capabilities.fee_at == "fill":
            raise ValueError
        _add(quantities, fill.order_id, fill.quantity)
    for key, row in orders.items():
        old = state.orders.get(key)
        if old:
            # The owner can change the price or size of a working order in the broker's app.
            terms = replace(old.order, quantity=row.order.quantity, limit=row.order.limit, kind=row.order.kind)
            updated = old if old.status in FINAL else replace(old, order=terms, status=row.status, filled=row.filled)
            if old.filled > row.filled or updated != row:
                raise ValueError
        size = row.order.quantity
        if size <= 0 or row.filled != quantities.get(key, ZERO) or row.filled > size:
            raise ValueError
        if row.status == "filled" and row.filled != size:
            raise ValueError


def _match(state, echoes, closed, zone):
    claimed = {a.broker_id for a in state.attempts.values() if a.broker_id}
    pending = False
    for tag, attempt in sorted(state.attempts.items(), key=lambda item: item[1].at):
        day = attempt.at.astimezone(zone).date()
        final_list = closed is not None and day <= closed
        candidates = sorted(
            key for key, row in state.orders.items()
            if key not in claimed
            and (row.tag == tag if echoes else
                 row.order == attempt.order and row.at > attempt.at and row.at.astimezone(zone).date() == day)
        )
        match = attempt.broker_id
        if not match and attempt.answer != "rejected" and candidates and (len(candidates) == 1 or final_list):
            match = candidates[0]
        if final_list and match not in state.orders:
            match = None
        attempt.matched = match
        attempt.absent = not match and (final_list or attempt.answer == "rejected")
        if match:
            claimed.add(match)
            row = state.orders.get(match)
            if row is None or row.status == "unknown":
                if final_list:
                    raise ValueError
                pending = True
            elif (row.order.symbol, row.order.side) != (attempt.order.symbol, attempt.order.side):
                raise ValueError
            elif attempt.smoke and row.order == attempt.order and row.status == "filled" and row.filled == 1:
                state.tested = True
        elif not attempt.absent:
            pending = True
    return pending


def _trade(state, fill, cash, positions):
    row = state.orders[fill.order_id]
    shares = fill.quantity if row.order.side == "buy" else -fill.quantity
    _add(positions, row.order.symbol, shares)
    _add(cash, row.currency, -shares * fill.price - (fill.fee or ZERO))


def balances(state: State) -> tuple[Amounts, Amounts]:
    cash, positions = state.opening_cash.copy(), state.opening_positions.copy()
    for fill in state.fills.values():
        _trade(state, fill, cash, positions)
    for row in state.movements.values():
        _add(cash, row.currency, row.amount)
    return cash, positions


def _positions(state, expected, actual, marks):
    for symbol in actual.keys() | expected.keys():
        before = expected.get(symbol, ZERO)
        after = actual[symbol].quantity if symbol in actual else ZERO
        if before == after:
            continue
        mark = marks.get(symbol)
        if not mark or mark.last_close <= 0 or mark.price <= 0:
            raise LookupError
        prior = before * mark.last_close
        if abs(after * mark.price - prior) > prior * Decimal("0.02"):
            _add(state.flows, mark.currency, (after - before) * mark.last_close)
        _add(state.opening_positions, symbol, after - before)


def _summary(rows):
    totals = {}
    for row in rows:
        # Keep opposing postings separate even for two legs of a conversion.
        bucket = ("+" if row.amount > 0 else "-") + row.kind
        _add(totals.setdefault(bucket, {}), row.currency, row.amount)
    return totals


def _movements(state, rows):
    # While a difference is outstanding, replay even backdated postings.
    # Keep just totals for the portion already in opening cash.
    past = _summary(r for r in rows.values() if r.at < state.since)
    delta = _summary(r for k, r in rows.items() if k not in state.movements)
    if any(rows[key] != old for key, old in state.movements.items()):
        raise ValueError
    for kind, amounts in state.folded.items():
        for currency, amount in amounts.items():
            if abs(past.get(kind, {}).get(currency, ZERO)) < abs(amount):
                raise ValueError
            _add(delta.setdefault(kind, {}), currency, -amount)
            _add(state.opening_cash, currency, -amount)
    for amounts in past.values():
        for currency, amount in amounts.items():
            _add(state.opening_cash, currency, amount)
    state.folded = past
    state.movements = {k: r for k, r in rows.items() if r.at >= state.since}
    new = {}
    for bucket, amounts in delta.items():
        kind = bucket[1:]
        for currency, amount in amounts.items():
            _add(new, (currency, amount > 0), abs(amount))
            if kind in {"dividend", "tax", "interest"}:
                _add(state.income, currency, amount)
            elif kind == "fee":
                _add(state.fees, currency, -amount)
            elif kind in {"deposit", "withdrawal", "conversion"}:
                _add(state.flows, currency, amount)
    return new


def _differences(state, expected, actual, new, day):
    gaps = {}
    for key in actual.keys() | expected.keys():
        gap = (actual[key].total if key in actual else ZERO) - expected.get(key, ZERO)
        change = new.get((key, gap < 0), ZERO)
        if gap and change:
            ledger = state.credits if gap < 0 else state.losses
            matched = min(change, abs(gap), ledger.get(key, ZERO))
            _add(ledger, key, -matched)
            reversal = -matched if gap < 0 else matched
            _add(state.opening_cash, key, reversal)
            gap -= reversal
        if not gap:
            continue
        old = state.gaps.get(key)
        if old and old.day < day and old.amount == gap:
            _add(state.opening_cash, key, gap)
            _add(state.credits if gap > 0 else state.losses, key, abs(gap))
            state.adjusted = day
        else:
            gaps[key] = Gap(day, gap)
    state.gaps = gaps


def _fold(state, start, rows):
    blocked = [r.at for r in state.orders.values() if r.status not in FINAL]
    blocked.extend(state.orders[f.order_id].at for f in state.fills.values() if f.fee is None)
    for attempt in state.attempts.values():
        row = state.orders.get(attempt.matched)
        if not attempt.absent and (row is None or row.status not in FINAL or row.at >= start):
            blocked.append(attempt.at)
    if blocked:
        earliest = min(blocked).astimezone(start.tzinfo)
        start = min(start, earliest.replace(hour=0, minute=0, second=0, microsecond=0))
    crosses = any(state.orders[f.order_id].at < start <= f.at for f in state.fills.values())
    if state.gaps or state.since >= start or crosses:
        return
    for key, fill in list(state.fills.items()):
        if fill.at < start:
            _trade(state, fill, state.opening_cash, state.opening_positions)
            del state.fills[key]
    state.orders = {k: r for k, r in state.orders.items() if r.at >= start}
    state.attempts = {k: a for k, a in state.attempts.items() if a.at >= start}
    for key, row in list(state.movements.items()):
        if row.at < start:
            _add(state.opening_cash, row.currency, row.amount)
            del state.movements[key]
    if state.adjusted and start.date() - state.adjusted > REVERSIBLE:
        for currency, amount in state.credits.items():
            _add(state.flows, currency, amount)
        state.adjusted, state.credits, state.losses = None, {}, {}
    window = REVERSIBLE if state.credits or state.losses else OVERLAP
    since = state.movement_since = max(state.movement_since or state.since, start - window)
    state.folded = _summary(r for r in rows.values() if since <= r.at < start)
    state.since = start


def _status(state, fills, difference, allowance):
    if difference:
        return "unexplained", "position_difference"
    if not state.gaps:
        return "exact", "balanced"
    open_fees = {}
    for fill in fills.values():
        if fill.fee is None:
            _add(open_fees, state.orders[fill.order_id].currency, allowance)
    if all(-open_fees.get(key, ZERO) <= gap.amount < 0 for key, gap in state.gaps.items()):
        return "exact", "fee_pending"
    return "unexplained", "cash_difference"


def _read(state, broker):
    account = deepcopy(broker.account())
    histories = (broker.orders(state.since), broker.fills(state.since),
                 broker.movements(state.movement_since or state.since))
    if any(h.complete is not True for h in histories):
        raise ValueError
    if account != broker.account():
        return None
    return account, *histories


def _book(state, evidence, caps, start, marks):
    account, history, executions, movements = evidence
    orders = _index(history, state.since, state.orders)
    fills = _index(executions, state.since, state.fills)
    rows = _index(movements, state.movement_since or state.since, state.movements)
    _check_orders(state, orders, fills, caps)
    new = _movements(state, rows)
    for key, fill in fills.items():
        old = state.fills.get(key)
        change = (fill.fee or ZERO) - (old.fee or ZERO if old else ZERO)
        currency = orders[fill.order_id].currency
        _add(state.fees, currency, change)
        if old and change:
            _add(new, (currency, change < 0), abs(change))
    state.orders, state.fills = orders, fills
    pending = _match(state, caps.echoes_tag, history.closed_through, start.tzinfo)
    cash, positions = balances(state)
    _differences(state, cash, account.cash, new, start.date())
    held = {key: row.quantity for key, row in account.positions.items() if row.quantity}
    # Shares and cash that differ together are usually a fill that is not listed yet.
    difference = held != positions and bool(state.gaps)
    prior = positions, state.flows.copy()
    if not difference:
        _positions(state, positions, account.positions, marks)
    if pending:
        return Result("waiting_for_broker", "order_unknown", state, account), prior
    return Result(*_status(state, fills, difference, caps.max_pending_fee), state, account), prior


def reconcile(journal: Journal, broker: Broker, session_start: datetime, marks: dict[str, Mark]) -> Result:
    """Use the configured market's session boundary, including its time zone."""
    try:
        state = journal.head()
    except Exception:
        return Result("waiting_for_broker", "journal_unavailable")
    try:
        evidence = _read(state, broker)
        if evidence is None:
            return Result("waiting_for_broker", "account_changed")
        result, _ = _book(state, evidence, broker.capabilities, session_start, marks)
        _fold(state, session_start, {r.id: r for r in evidence[-1].rows})
    except Exception:
        return Result("waiting_for_broker", "incomplete_evidence")
    try:
        step = journal.append(state)
    except Exception:
        return Result("waiting_for_broker", "journal_unavailable")
    if step is None:
        return Result("waiting_for_broker", "head_changed")
    return replace(result, state=step)
