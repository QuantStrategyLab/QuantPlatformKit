"""Prove one stable account read and publish all bookings together."""

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from typing import Literal

from quant_platform_kit.common._pilot_loss_basis import _LossBasis

from .broker import Account, Broker
from .journal import Amounts, Gap, Journal, State
from .sessions import day_start, trade_day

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


def _check_fills(state, orders, fills, capabilities):
    """Return the executed shares of each order."""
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
    return quantities


def _check_orders(state, orders, fills, capabilities):
    quantities = _check_fills(state, orders, fills, capabilities)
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


def _identify(state, tag, attempt, echoes, closed, claimed, day, day_of):
    if attempt.broker_id or attempt.answer == "rejected":
        return attempt.broker_id
    rows = (r for k, r in state.orders.items() if k not in claimed)
    if echoes:
        attempt.broker_id = next((r.id for r in rows if r.tag == tag), None)
        return attempt.broker_id
    if closed:
        return min((r.id for r in rows if r.order == attempt.order and r.at > attempt.at
                    and day_of(r.at) == day), default=None)


def _answered(state, attempt, row, final):
    """Check the broker's order against the attempt. Return whether its status is known."""
    if row.status == "unknown":
        if final:
            raise ValueError
        return False
    if (row.order.symbol, row.order.side) != (attempt.order.symbol, attempt.order.side):
        raise ValueError
    whole = row.order == attempt.order and row.status == "filled" and row.filled == 1
    if attempt.broker_id and attempt.smoke and whole:
        state.tested = True
    return True


def _match(state, echoes, closed, today, day_of):
    claimed = {a.broker_id for a in state.attempts.values() if a.broker_id}
    pending = False
    for tag, a in sorted(state.attempts.items(), key=lambda item: item[1].at):
        day = day_of(a.at)
        final = closed is not None and day <= closed and day < today
        key = _identify(state, tag, a, echoes, final, claimed, day, day_of)
        row = state.orders.get(key)
        a.matched = None if final and not row else key
        a.absent = not a.matched and (final or a.answer == "rejected")
        if not row:
            pending |= not a.absent
            continue
        claimed.add(key)
        pending |= not _answered(state, a, row, final)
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


def _split(before, after, price, references):
    """Return the price before a split: a large change of the shares with the opposite change of the price."""
    if min(before, after) <= 0 or before * 2 < after * 3 and after * 2 < before * 3:
        return None
    for old in references:
        if old and Decimal("0.8") < after * price / (before * old) < Decimal("1.25"):
            return old


def _splits(state, expected, changes, marks):
    """Book splits first. They move no money, so they never belong to a cash difference."""
    splits = {}
    for symbol, delta in list(changes.items()):
        mark = marks.get(symbol)
        if not mark or mark.last_close <= 0 or mark.price <= 0:
            raise LookupError
        before = expected.get(symbol, ZERO)
        after = before + delta
        old = _split(before, after, mark.price, (mark.last_close, state.prices.get(symbol)))
        if not old:
            continue
        splits[symbol] = (after, before, old)
        state.prices[symbol] = mark.price
        _add(state.opening_positions, symbol, changes.pop(symbol))
        if symbol == "DBMF" and state.risk:
            h = state.risk.history
            h["units"] = str(Decimal(h.get("units", "1")) * after / before)
    return splits


def _summary(rows):
    totals = {}
    for row in rows:
        # Keep opposing postings separate even for two legs of a conversion.
        bucket = ("+" if row.amount > 0 else "-") + row.kind
        if row.kind == "dividend" and row.symbol == "DBMF":
            bucket += "/DBMF"
        _add(totals.setdefault(bucket, {}), row.currency, row.amount)
    return totals


def _early(state, rows, day_of):
    """Add up the postings from before the last booked difference: they can belong to it."""
    totals = {"+": {}, "-": {}}
    for row in rows:
        if state.adjusted and day_of(row.at) < state.adjusted:
            _add(totals["+" if row.amount > 0 else "-"], row.currency, abs(row.amount))
    return totals


def _refold(state, past, delta):
    """Replace the postings already in opening cash by what the broker lists for the same days now."""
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


def _count(state, kind, currency, amount):
    if kind in {"dividend", "tax", "interest"}:
        _add(state.income, currency, amount)
    elif kind == "fee":
        _add(state.fees, currency, -amount)
    elif kind in {"deposit", "withdrawal", "conversion"}:
        _add(state.flows, currency, amount)


def _movements(state, rows):
    # While a difference is outstanding, replay even backdated postings.
    # Keep just totals for the portion already in opening cash.
    past = _summary(r for r in rows.values() if r.at < state.since)
    delta = _summary(r for k, r in rows.items() if k not in state.movements)
    if any(rows[key] != old for key, old in state.movements.items()):
        raise ValueError
    _refold(state, past, delta)
    state.movements = {k: r for k, r in rows.items() if r.at >= state.since}
    new = {}
    for bucket, amounts in delta.items():
        kind, _, symbol = bucket[1:].partition("/")
        for currency, amount in amounts.items():
            _add(new, (currency, amount > 0), abs(amount))
            if symbol and state.risk and (shares := balances(state)[1].get(symbol)):
                h = state.risk.history
                h["income"] = str(Decimal(h.get("income", "0")) + amount * Decimal(h.get("units", "1")) / shares)
            _count(state, kind, currency, amount)
    return new


def _differences(state, expected, actual, new, late, day):
    gaps = {}
    for key in actual.keys() | expected.keys():
        gap = (actual[key].total if key in actual else ZERO) - expected.get(key, ZERO)
        # A posting from before a booked difference replaces it. Of the others, only the visible rest can.
        loss = min(state.losses.get(key, ZERO), late.get((key, False), ZERO))
        credit = min(state.credits.get(key, ZERO), late.get((key, True), ZERO))
        rest = gap - loss + credit
        if rest > 0:
            loss += min(rest, state.losses.get(key, ZERO) - loss, new.get((key, False), ZERO) - late.get((key, False), ZERO))
        else:
            credit += min(-rest, state.credits.get(key, ZERO) - credit, new.get((key, True), ZERO) - late.get((key, True), ZERO))
        _add(state.losses, key, -loss)
        _add(state.credits, key, -credit)
        _add(state.opening_cash, key, loss - credit)
        if gap != loss - credit:
            gaps[key] = Gap(day, gap - loss + credit)
    return gaps


def _value(held, prices):
    return sum((n * prices[s] for s, n in held.items() if n), ZERO)


def _reopen(state, evidence, prices, currency, now, day):
    account = evidence[0]
    actual = {s: p.quantity for s, p in account.positions.items() if p.quantity}
    try:
        rows = _index(evidence[-1], state.movement_since or state.since, state.movements)
        recovered = deepcopy(state)
        new = _movements(recovered, rows)
        state = recovered
    except (ValueError, KeyError):
        new = {}
    cash, positions = balances(state)
    money = {c: row.total for c, row in account.cash.items()}
    difference = _value(actual, prices) - _value(positions, prices)
    gaps = _differences(state, cash, account.cash, new, {}, day)
    difference += gaps[currency].amount if currency in gaps else ZERO
    _add(state.credits if difference > 0 else state.losses, currency, abs(difference))
    return State(now + timedelta(microseconds=1), money, actual, sequence=state.sequence,
                 risk=state.risk, signal=state.signal, tested=state.tested, flows=state.flows,
                 income=state.income, fees=state.fees, credits=state.credits, losses=state.losses,
                 adjusted=day, reopened=now, prices={s: prices[s] for s in actual})


def _close(state, day, day_of, currency, cash, prior, prices):
    """Undo later postings before folding the journal at the session boundary."""
    held, flows, splits, booked = prior
    money, positions, flow = {currency: cash}, held.copy(), flows.get(currency, ZERO)
    credits = state.credits
    if booked:
        since, amounts, changes, credits_before = booked
        if day < since:
            money[currency] -= amounts.get(currency, ZERO)
            credits = credits_before
        else:
            for symbol, n in changes.items():
                _add(positions, symbol, n)
    flow += credits.get(currency, ZERO)
    if currency in state.gaps:
        flow += state.gaps[currency].amount
    for row in state.movements.values():
        if row.currency == currency and day_of(row.at) > day:
            money[currency] -= row.amount
            if row.kind in {"deposit", "withdrawal", "conversion"}:
                flow -= row.amount
    for fill in state.fills.values():
        if day_of(fill.at) > day:
            _trade(state, replace(fill, quantity=-fill.quantity, fee=-(fill.fee or ZERO)), money, positions)
    for symbol, (after, before, old) in splits.items():
        # An unadjusted close shows on which side of the split a past session lies.
        if symbol in positions and abs(prices[symbol] * after - old * before) < abs(prices[symbol] - old) * before:
            positions[symbol] *= after / before
    nav = money.get(currency, ZERO) + _value(positions, prices)
    return _LossBasis(None, None, None, flow, nav, None)


def _arriving(state, positions, held, start):
    """An order of today that is still working can explain new shares before the broker lists its fills."""
    for row in state.orders.values():
        if row.status in FINAL or row.at < start:
            continue
        symbol = row.order.symbol
        delta = held.get(symbol, ZERO) - positions.get(symbol, ZERO)
        if 0 < (delta if row.order.side == "buy" else -delta) <= row.order.quantity - row.filled:
            return True
    return False


def _mature(state, gaps, day):
    """The cash differences that did not change since an earlier day."""
    return {k: g.amount for k, g in gaps.items() if k in state.gaps
            and state.gaps[k].day < day and state.gaps[k].amount == g.amount}


def _adjust(state, mature, changes, joint, marks, day):
    """Move proved differences into the opening balances."""
    for key, amount in mature.items():
        _add(state.opening_cash, key, amount)
        del state.gaps[key]
    for symbol, delta in changes.items():
        _add(state.opening_positions, symbol, delta)
        _add(mature if joint else state.flows, marks[symbol].currency, delta * marks[symbol].last_close)
    state.share_gap = {}
    for key, amount in mature.items():
        _add(state.credits if amount > 0 else state.losses, key, abs(amount))
        state.adjusted = day


def _settle(state, gaps, positions, held, marks, day, pending):
    changes = held.copy()
    for symbol, n in positions.items():
        _add(changes, symbol, -n)
    known = not pending and marks is not None
    splits = _splits(state, positions, changes, marks) if known else {}
    joint = bool(changes and gaps)
    mature = _mature(state, gaps, day)
    same = changes == state.share_gap and mature.keys() == gaps.keys() == state.gaps.keys()
    since = min((g.day for g in state.gaps.values()), default=day)
    state.gaps, state.share_gap = gaps, changes
    if pending or (changes and not known) or (joint and not same):
        return splits, None
    booked = since, mature.copy(), changes if joint else {}, state.credits.copy()
    _adjust(state, mature, changes, joint, marks, day)
    if known:
        state.prices = {s: marks[s].price for s in held if s in marks}
    return splits, booked


def _fold_start(state, start, day_of, calendar):
    """The first day that an open order, a missing fee or an unanswered attempt still needs."""
    blocked = [r.at for r in state.orders.values() if r.status not in FINAL]
    blocked.extend(state.orders[f.order_id].at for f in state.fills.values() if f.fee is None)
    for attempt in state.attempts.values():
        row = state.orders.get(attempt.matched)
        if not attempt.absent and (row is None or row.status not in FINAL or row.at >= start):
            blocked.append(attempt.at)
    if blocked:
        start = min(start, day_start(day_of(min(blocked)), start.tzinfo, calendar))
    return start


def _drop(state, start):
    """Add the rows before the start to the opening balances and forget them."""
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


def _fold(state, start, rows, calendar=None):
    day_of = partial(trade_day, zone=start.tzinfo, calendar=calendar)
    start = _fold_start(state, start, day_of, calendar)
    crosses = any(state.orders[f.order_id].at < start <= f.at for f in state.fills.values())
    if state.gaps or state.since >= start or crosses:
        return
    _drop(state, start)
    if state.adjusted and day_of(start) - state.adjusted > REVERSIBLE:
        for currency, amount in state.credits.items():
            _add(state.flows, currency, amount)
        state.adjusted, state.credits, state.losses = None, {}, {}
    window = REVERSIBLE if state.credits or state.losses else OVERLAP
    since = state.movement_since = max(state.movement_since or state.since, start - window)
    state.folded = _summary(r for r in rows.values() if since <= r.at < start)
    state.since, state.early = start, _early(state, (r for r in rows.values() if r.at >= since), day_of)


def _status(state, allowance):
    if state.share_gap:
        return "unexplained", "position_difference"
    if not state.gaps:
        return "exact", "balanced"
    open_fees = {}
    for fill in state.fills.values():
        if fill.fee is None:
            _add(open_fees, state.orders[fill.order_id].currency, allowance)
    if all(-open_fees.get(key, ZERO) <= gap.amount < 0 for key, gap in state.gaps.items()):
        return "exact", "fee_pending"
    return "unexplained", "cash_difference"


def _utc(row):
    if row.at.utcoffset() is None:
        raise ValueError
    return replace(row, at=row.at.astimezone(timezone.utc))


def _read(state, broker, calendar=None):
    account = deepcopy(broker.account())
    histories = (broker.orders(state.since), broker.fills(state.since),
                 broker.movements(state.movement_since or state.since))
    if any(h.complete is not True for h in histories):
        raise ValueError
    if account != broker.account():
        return None
    orders, fills, movements = (replace(h, rows=tuple(sorted(h.rows, key=lambda r: r.id))) for h in histories)
    if calendar:  # Trading goes on while the clock repeats an hour. Local times are ambiguous then.
        orders, fills, movements = (replace(h, rows=tuple(map(_utc, h.rows))) for h in (orders, fills, movements))
    return account, orders, fills, movements


def _charges(state, orders, fills, day_of):
    """Book new fees. Return the changes of known fills, and those from before the last booked difference."""
    new, late = {}, {}
    for key, fill in fills.items():
        old = state.fills.get(key)
        change = (fill.fee or ZERO) - (old.fee or ZERO if old else ZERO)
        currency = orders[fill.order_id].currency
        _add(state.fees, currency, change)
        if old and change:
            _add(new, (currency, change < 0), abs(change))
            if state.adjusted and day_of(fill.at) < state.adjusted:
                _add(late, (currency, change < 0), abs(change))
    return new, late


def _book(state, evidence, caps, start, marks, calendar=None):
    day_of = partial(trade_day, zone=start.tzinfo, calendar=calendar)
    today = day_of(start)
    account, history, executions, movements = evidence
    orders = _index(history, state.since, state.orders)
    fills = _index(executions, state.since, state.fills)
    rows = _index(movements, state.movement_since or state.since, state.movements)
    _check_orders(state, orders, fills, caps)
    held = {key: row.quantity for key, row in account.positions.items() if row.quantity}
    new, late = _charges(state, orders, fills, day_of)
    state.orders, state.fills = orders, fills
    for sign, amounts in _early(state, rows.values(), day_of).items():
        for currency, amount in amounts.items():
            _add(late, (currency, sign == "+"), max(ZERO, amount - state.early.get(sign, {}).get(currency, ZERO)))
    for key, amount in _movements(state, rows).items():
        _add(new, key, amount)
    pending = _match(state, caps.echoes_tag, history.closed_through, today, day_of)
    cash, positions = balances(state)
    gaps = _differences(state, cash, account.cash, new, late, today)
    flows = state.flows.copy()
    hold = pending or _arriving(state, positions, held, start)
    splits, booked = _settle(state, gaps, positions, held, marks, today, hold)
    state.early = _early(state, rows.values(), day_of)
    status = ("waiting_for_broker", "order_unknown") if pending else _status(state, caps.max_pending_fee)
    return Result(*status, state, account), (positions, flows, splits, booked)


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
