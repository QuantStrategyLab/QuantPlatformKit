from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta, timezone
from decimal import Decimal as D
from random import Random
from threading import Barrier

import pytest

from portfolio_book_simulator import ALT, DAY, STOCK, UNIT, Crash, Kitefin, MemoryStore
from quant_platform_kit.portfolio_book.broker import Order
from quant_platform_kit.portfolio_book.journal import Attempt, Journal, State
from quant_platform_kit.portfolio_book.reconciliation import Mark, balances, reconcile


def seed(broker, store=None):
    journal = Journal(store or MemoryStore(), "example")
    state = State(broker.day, broker.cash.copy(), broker.positions.copy())
    first = journal.append(state)
    assert first.sequence == 0
    return journal


def reserve(journal, broker, quantity=3, side="buy", tag="own"):
    state = journal.head()
    terms = Order(STOCK, side, D(quantity), broker.price, "limit")
    state.attempts[tag] = Attempt(broker.now - timedelta(seconds=1), terms)
    stored = journal.append(state)
    assert stored


def read(journal, broker, status="exact"):
    marks = {STOCK: Mark(UNIT, broker.close, broker.price)}
    result = reconcile(journal, broker, broker.day, marks)
    assert result.status == status, result.reason
    if result.state:
        assert journal.head() == result.state
    return result


def check_truth(state, broker):
    assert balances(state) == (broker.cash, broker.positions)
    assert (state.income, state.fees, state.flows) == (broker.income, broker.fees, broker.flows)


@pytest.mark.parametrize("timing", ["fill", "next_day"])
def test_own_partial_buy_and_full_sale(timing):
    b = Kitefin(fee_at=timing)
    j = seed(b)
    charge = "0.25" if timing == "fill" else None
    for side in ("buy", "sell"):
        tag = side + "-own"
        reserve(j, b, side=side, tag=tag)
        key = b.place(side, 3, tag)
        first = b.execute(key, 1, charge)
        partial = read(j, b).state
        assert partial.orders[key].status == "working"
        assert partial.attempts[tag].matched == key
        check_truth(partial, b)
        second = b.execute(key, 2, charge)
        check_truth(read(j, b).state, b)
        b.advance()
        if charge is None:
            assert key in read(j, b).state.orders
            for trade in (first, second):
                b.charge(trade, "0.25")
        state = read(j, b).state
        assert not state.fills and not state.orders and not state.attempts
        check_truth(state, b)
        check_truth(read(j, b).state, b)
    assert b.fees == {UNIT: D(1)} and not b.positions


def test_manual_orders_movements_and_all_shares_sold():
    b = Kitefin()
    j = seed(b)
    b.movement("deposit", "100.002")
    b.movement("withdrawal", "-10")
    b.movement("conversion", "-50")
    b.movement("conversion", "70", ALT)
    b.movement("dividend", "2.5", ALT)
    b.movement("tax", "-0.4", ALT)
    b.movement("interest", "1")
    b.movement("fee", "-0.22")
    key = b.place("buy", 6)
    assert not read(j, b).state.attempts
    b.execute(key, 6)
    b.execute(b.place("sell", 2), 2)
    check_truth(read(j, b).state, b)
    b.execute(b.place("sell", 4), 4)
    for _ in range(2):
        state = read(j, b).state
        assert not state.attempts and len(state.orders) == 3
        assert state.income == {UNIT: D(1), ALT: D("2.1")}
        assert state.flows == {UNIT: D("40.002"), ALT: D(70)}
        assert state.fees == {UNIT: D("0.64")}
        check_truth(state, b)
    assert not b.positions


@pytest.mark.parametrize("price,flow", [("10.20", 0), ("8.1", 0), ("12.4", 0), ("12.6", 100), ("20", 100)])
def test_split_tolerance_and_transfers(price, flow):
    b = Kitefin()
    b.positions[STOCK] = D(5)
    j = seed(b)
    b.split(2)
    b.price = D(price)
    if flow:
        b.flows[UNIT] = D(flow)
    for _ in range(2):
        check_truth(read(j, b).state, b)
    b.advance()
    b.transfer(-4)
    check_truth(read(j, b).state, b)
    b.transfer(-6)
    check_truth(read(j, b).state, b)
    b.transfer(12)
    check_truth(read(j, b).state, b)


@pytest.mark.parametrize("amount,kind", [(12, "dividend"), (-12, "fee")])
@pytest.mark.parametrize("delay", [1, 8, None])
def test_difference_and_late_reversal_across_folds(amount, kind, delay):
    b = Kitefin()
    j = seed(b)
    b.movement("deposit", "10")
    late = b.movement(kind, amount, visible=False)
    for _ in range(2):
        result = read(j, b, "unexplained")
        assert result.reason == "cash_difference" and result.state.gaps[UNIT].amount == amount
    for day in range(1, 12):
        b.advance()
        if day == delay:
            b.cash_log[late.id] = late
        for _ in range(2):
            state = read(j, b).state
            assert balances(state) == (b.cash, b.positions)
            assert not state.movements and state.since == b.day
            if delay is None or day < delay:
                assert state.credits == ({UNIT: D(amount)} if amount > 0 else {})
                assert state.losses == ({UNIT: D(-amount)} if amount < 0 else {})
                assert not state.income and not state.fees
            else:
                assert not state.credits and not state.losses
                check_truth(state, b)
        b.movement("withdrawal", "-1")


def test_changed_difference_needs_another_session_and_separate_currency():
    b = Kitefin()
    j = seed(b)
    b.cash[UNIT] -= D(5)
    b.cash[ALT] = D(7)
    read(j, b, "unexplained")
    b.advance()
    b.cash[UNIT] -= D(2)
    state = read(j, b, "unexplained").state
    assert state.credits == {ALT: D(7)} and not state.losses
    b.advance()
    state = read(j, b).state
    assert state.losses == {UNIT: D(7)}
    check_truth(state, b)


@pytest.mark.parametrize("name", ["orders", "fills", "movements"])
def test_page_limit_and_disappearing_records(name):
    b = Kitefin()
    j = seed(b)
    b.execute(b.place("buy", 3), 3)
    b.movement("deposit", 45)
    b.incomplete = name
    assert read(j, b, "waiting_for_broker").state is None
    assert j.head().sequence == 0
    b.incomplete = None
    good = read(j, b).state
    getattr(b, {"orders": "order_log", "fills": "fill_log", "movements": "cash_log"}[name]).clear()
    assert read(j, b, "waiting_for_broker").reason == "incomplete_evidence"
    assert j.head() == good


@pytest.mark.parametrize("name", ["orders", "fills", "movements", "account"])
def test_outage_and_unstable_reads(name):
    b = Kitefin()
    j = seed(b)
    b.outage = name
    assert read(j, b, "waiting_for_broker").reason == "incomplete_evidence"
    b.outage = None
    b.changed = True
    assert read(j, b, "waiting_for_broker").reason == "account_changed"
    assert j.head().sequence == 0
    b.changed = False
    check_truth(read(j, b).state, b)


@pytest.mark.parametrize("echoes", [True, False])
@pytest.mark.parametrize("arrivals", [0, 1, 2])
def test_unknown_submit_outcome(echoes, arrivals):
    b = Kitefin(echoes=echoes)
    j = seed(b)
    reserve(j, b)
    early = b.place("buy", 3, at=b.now - timedelta(minutes=1))
    b.place("sell", 3)
    b.place("buy", 4)
    keys = [b.place("buy", 3, "own" if i == 0 else None) for i in range(arrivals)]
    for key in keys:
        b.execute(key, 3)
    pending = not arrivals or not echoes
    result = read(j, b, "waiting_for_broker" if pending else "exact")
    attempt = result.state.attempts["own"]
    assert attempt.matched == (None if pending else keys[0])
    assert not attempt.absent
    if pending:
        assert result.reason == "order_unknown"
    check_truth(result.state, b)
    b.advance()
    state = read(j, b).state
    assert state.attempts["own"].absent == (arrivals == 0)
    assert state.attempts["own"].matched == (keys[0] if keys else None)
    assert early in state.orders
    check_truth(state, b)


def test_unknown_order_state_and_second_candidate_appears_later():
    b = Kitefin(echoes=False)
    j = seed(b)
    reserve(j, b)
    key = b.place("buy", 3)
    b.order_log[key] = replace(b.order_log[key], status="unknown")
    assert read(j, b, "waiting_for_broker").state.attempts["own"].matched is None
    b.execute(key, 3)
    assert read(j, b, "waiting_for_broker").state.attempts["own"].matched is None
    b.place("buy", 3)
    assert not read(j, b, "waiting_for_broker").state.attempts["own"].matched
    b.advance()
    b.closed = None
    read(j, b, "waiting_for_broker")
    b.closed = DAY.date()
    assert read(j, b).state.attempts["own"].matched == key


@pytest.mark.parametrize("point", ["before", "after"])
def test_crash_at_each_creation(point):
    b = Kitefin()
    store = MemoryStore()
    j = Journal(store, "example")
    initial = State(b.day, b.cash.copy(), {})
    for step in range(5):
        if step == 1:
            b.transfer(5)
            b.movement("deposit", 4)
        if step == 2:
            late = b.movement("tax", -1, visible=False)
        if step == 3:
            b.advance()
        if step == 4:
            b.cash_log[late.id] = late
        status = "unexplained" if step == 2 else "exact"
        store.crash = point
        with pytest.raises(Crash):
            j.append(initial) if not step else read(j, b, status)
        store.crash = None
        j = Journal(store, "example")
        if step:
            read(j, b, status)
        else:
            stored = j.append(initial)
            assert (stored is None) == (point == "after")
    check_truth(j.head(), b)
    assert not j.head().losses


def test_timeout_after_write_and_corrupt_head():
    b = Kitefin()
    j = seed(b)
    b.movement("interest", "2")
    j.store.crash = "timeout"
    assert read(j, b, "waiting_for_broker").reason == "journal_unavailable"
    j.store.crash = None
    check_truth(read(j, b).state, b)
    j.store.data[j.path(2)] = "{"
    assert read(j, b, "waiting_for_broker").reason == "journal_unavailable"
    assert not j.store.exists(j.path(3))


def test_two_simultaneous_writers_and_stale_copy():
    b = Kitefin()
    j = seed(b)
    before = j.head()
    b.movement("dividend", 16)
    j.store.barrier = Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        reads = [pool.submit(reconcile, Journal(j.store, j.root), b, b.day, {}) for _ in range(2)]
        assert sorted(task.result().reason for task in reads) == ["balanced", "head_changed"]
    j.store.barrier = None
    stored = j.append(before)
    assert stored is None
    assert j.head().sequence == 1
    check_truth(j.head(), b)


def test_month_of_folds_matches_full_replay():
    b = Kitefin()
    folded, retained = seed(b), seed(b)
    for day in range(35):
        b.execute(b.place("buy", 2), 2)
        b.movement("dividend", "0.55")
        b.movement("conversion", 3, ALT)
        if day % 2:
            b.execute(b.place("sell", 2), 2)
        b.advance()
        compact = read(folded, b).state
        history = reconcile(retained, b, DAY, {}).state
        assert balances(compact) == balances(history)
        check_truth(compact, b)
        check_truth(history, b)
        assert not compact.orders and not compact.fills and not compact.movements
        assert len(history.movements) == (day + 1) * 2
    assert len(folded.store.data[folded.path(35)]) < 2 * len(folded.store.data[folded.path(1)])


def test_step_and_aware_time():
    b = Kitefin()
    b.capabilities = replace(b.capabilities, quantity_step=D("0.5"))
    j = seed(b)
    key = b.place("buy", "1.5", at=b.now.astimezone(timezone.utc))
    b.execute(key, "1.5")
    check_truth(read(j, b).state, b)
    # The step limits our own orders, not what the owner holds or trades.
    b.place("buy", "1.25")
    read(j, b)
    b.place("buy", 1, at=b.now.replace(tzinfo=None))
    read(j, b, "waiting_for_broker")


def random_event(b, j, rng, event):
    held = int(b.positions.get(STOCK, 0))
    simple = {0: lambda: b.movement("deposit", rng.randrange(1, 80)),
              1: lambda: b.movement("withdrawal", -rng.randrange(1, 50)),
              2: lambda: (b.movement("conversion", -3), b.movement("conversion", 4, ALT)),
              3: lambda: (b.movement("dividend", "1.37", ALT), b.movement("tax", "-0.15", ALT)),
              4: lambda: b.movement("fee", "-0.09"), 5: lambda: b.transfer(rng.randint(-held, 4)),
              6: held and (lambda: b.split("0.5" if held % 2 == 0 and held > 30 else 2)),
              7: lambda: b.movement("interest", "0.52")}
    if action := simple.get(event):
        action()
        return None
    return random_order(b, j, rng, event, held)


def random_order(b, j, rng, event, held):
    side = "sell" if held and event in (8, 9, 10) else "buy"
    size = rng.randint(1, held) if side == "sell" else rng.randint(1, 6)
    size = held if event == 9 and held else size
    tag = f"order-{b.day.date()}" if event >= 10 else None
    if tag:
        reserve(j, b, size, side, tag)
    key = b.place(side, size, tag)
    if size > 1 and rng.choice([True, False]):
        b.execute(key, 1)
        check_truth(read(j, b).state, b)
        size -= 1
    fee = None if event == 11 else "0.03"
    trade = b.execute(key, size, fee)
    return trade if fee is None else None


def crash_and_recover(j, b, rng, status="exact"):
    j.store.crash = rng.choice([None, "before", "after"])
    if j.store.crash:
        with pytest.raises(Crash):
            read(j, b, status)
        j.store.crash = None
    return read(Journal(j.store, j.root), b, status).state


def test_random_500_days_with_crashes():
    rng = Random(16802)
    b = Kitefin(fee_at="next_day")
    j = seed(b)
    deferred = delayed = None
    for _ in range(500):
        if deferred:
            b.charge(deferred, "0.12")
        if delayed:
            if rng.choice([True, False]):
                crash_and_recover(j, b, rng)
            b.cash_log[delayed.id] = delayed
            check_truth(crash_and_recover(j, b, rng), b)
            delayed = None
        if rng.randrange(8) == 0:
            b.incomplete = rng.choice(["orders", "fills", "movements"])
            read(j, b, "waiting_for_broker")
            b.incomplete = None
        deferred = random_event(b, j, rng, rng.randrange(13))
        check_truth(crash_and_recover(j, b, rng), b)
        if rng.randrange(10) == 0:
            delayed = b.movement("dividend", "1.13", visible=False)
            crash_and_recover(j, b, rng, "unexplained")
        b.price = D(rng.randrange(10, 50))
        read(j, b, "unexplained" if delayed else "exact")  # Observe the pre-split price.
        b.advance()
    if deferred:
        b.charge(deferred, "0.12")
    if delayed:
        b.cash_log[delayed.id] = delayed
    assert b.day == DAY + timedelta(days=500)
    final = crash_and_recover(j, b, rng)
    assert not final.orders and not final.credits and not final.losses
    check_truth(final, b)


def test_unfinished_day_keeps_its_order_and_folds_the_earlier_day():
    b = Kitefin(fee_at="next_day")
    j = seed(b)
    b.execute(b.place("buy", 5), 5)
    b.advance()
    reserve(j, b, side="sell")
    key = b.place("sell", 3, tag="own")
    fill = b.execute(key, 2, None)
    b.advance()
    state = read(j, b).state
    assert state.since == DAY + timedelta(days=1)
    assert state.opening_positions == {STOCK: D(5)}
    assert state.attempts["own"].matched == key and list(state.orders) == [key]
    check_truth(state, b)
    b.charge(fill, "0.2")
    b.execute(key, 1)
    check_truth(read(j, b).state, b)
    b.advance()
    state = read(j, b).state
    assert not state.orders and not state.attempts
    check_truth(state, b)


def test_late_fill_fee_replaces_a_loss():
    b = Kitefin(fee_at="next_day")
    j = seed(b)
    fill = b.execute(b.place("buy", 1), 1, None)
    b.cash[UNIT] -= D("0.25")
    read(j, b, "unexplained")
    b.advance()
    assert read(j, b).state.losses == {UNIT: D("0.25")}
    b.cash[UNIT] += D("0.25")
    b.charge(fill, "0.25")
    state = read(j, b).state
    assert not state.losses
    check_truth(state, b)


def test_known_broker_id_cannot_be_replaced_by_similar_order():
    b = Kitefin(echoes=False)
    j = seed(b)
    reserve(j, b)
    b.place("buy", 3)
    state = j.head()
    state.attempts["own"].broker_id = "o1"
    j.append(state)
    assert read(j, b, "waiting_for_broker").reason == "order_unknown"
    key = b.place("buy", 3)
    assert read(j, b).state.attempts["own"].matched == key


def test_duplicate_pages_missing_fill_and_conflicting_rows():
    b = Kitefin()
    j = seed(b)
    fill = b.execute(b.place("buy", 2), 2)
    row = b.fill_log.pop(fill)
    read(j, b, "waiting_for_broker")
    b.fill_log.update(first=row, repeated=row)
    check_truth(read(j, b).state, b)
    b.fill_log["repeated"] = replace(row, price=row.price + D(1))
    assert read(j, b, "waiting_for_broker").state is None
    assert j.head().sequence == 1


def test_partial_late_records_and_incomplete_folded_history():
    b = Kitefin()
    j = seed(b)
    deposit = b.movement("deposit", 100)
    first = b.movement("interest", 2, visible=False)
    second = b.movement("dividend", 3, visible=False)
    read(j, b, "unexplained")
    b.advance()
    assert read(j, b).state.credits == {UNIT: D(5)}
    b.cash_log.pop(deposit.id)
    read(j, b, "waiting_for_broker")
    b.cash_log.update({deposit.id: deposit, first.id: first})
    for _ in range(2):
        assert read(j, b).state.credits == {UNIT: D(3)}
    b.advance()
    b.cash_log[second.id] = second
    state = read(j, b).state
    assert not state.credits
    check_truth(state, b)


def test_reservation_crash_does_not_overwrite_winner():
    b = Kitefin()
    j = seed(b)
    original = j.head()
    j.store.crash = "before"
    with pytest.raises(Crash):
        reserve(j, b)
    assert j.head() == original
    j.store.crash = "after"
    with pytest.raises(Crash):
        reserve(j, b)
    j.store.crash = None
    stored = j.append(original)
    assert stored is None
    assert read(j, b, "waiting_for_broker").state.attempts["own"].matched is None
    key = b.place("buy", 3, "own")
    assert read(j, b).state.attempts["own"].matched == key


def test_owner_changes_a_working_order_in_the_app():
    b = Kitefin()
    j = seed(b)
    reserve(j, b)
    keys = b.place("buy", 3, "own"), b.place("buy", 2)
    read(j, b)
    for key in keys:
        row = b.order_log[key]
        b.order_log[key] = replace(row, order=replace(row.order, quantity=D(4), limit=D(21)))
        b.execute(key, 4)
    check_truth(read(j, b).state, b)


def test_fractional_holding_and_corrected_fee():
    b = Kitefin()
    b.positions[STOCK] = D("0.37")
    j = seed(b)
    fill = b.execute(b.place("buy", "1.5"), "1.5", "0.40")
    read(j, b)
    for fee in ("0.55", "0.31"):
        b.cash[UNIT] += b.fill_log[fill].fee - D(fee)
        b.fees[UNIT] = D(fee)
        b.fill_log[fill] = replace(b.fill_log[fill], fee=D(fee))
        check_truth(read(j, b).state, b)


def test_a_fill_listed_late_is_no_transfer():
    b = Kitefin()
    j = seed(b)
    key = b.place("buy", 2)
    fill = b.execute(key, 2)
    rows = b.order_log.pop(key), b.fill_log.pop(fill)
    result = read(j, b, "unexplained")
    assert result.reason == "position_difference" and not result.state.flows
    b.order_log[key], b.fill_log[fill] = rows
    check_truth(read(j, b).state, b)
    # A record that never comes is booked in the next session and leaves no profit or loss.
    key = b.place("buy", 1)
    fill = b.execute(key, 1, "0")
    del b.order_log[key], b.fill_log[fill]
    read(j, b, "unexplained")
    b.advance()
    state = read(j, b).state
    assert not state.losses and not state.flows and not state.credits
    assert balances(state) == (b.cash, b.positions)


def test_backdated_withdrawal_after_its_day_was_folded():
    b = Kitefin()
    j = seed(b)
    for _ in range(4):
        read(j, b)
        b.advance()
    state = read(j, b).state
    row = b.movement("withdrawal", -70, visible=False)
    b.cash_log[row.id] = replace(row, at=state.since - timedelta(days=2))
    state = read(j, b).state
    assert not state.losses
    check_truth(state, b)


@pytest.mark.parametrize("charge,status", [("0.02", "exact"), ("0.03", "unexplained")])
def test_small_charge_before_its_record(charge, status):
    b = Kitefin(fee_at="next_day")
    b.capabilities = replace(b.capabilities, max_pending_fee=D("0.02"))
    j = seed(b)
    b.execute(b.place("buy", 1), 1, None)
    b.cash[UNIT] -= D(charge)
    read(j, b, status)


def test_old_gain_becomes_a_flow_and_the_history_window_closes():
    b = Kitefin()
    j = seed(b)
    b.cash[UNIT] += D(9)
    read(j, b, "unexplained")
    b.advance()
    state = read(j, b).state
    assert state.credits == {UNIT: D(9)} and state.adjusted == date(2026, 2, 3)
    while b.day < DAY + timedelta(days=60):
        b.advance()
        state = read(j, b).state
    assert not state.credits and state.flows == {UNIT: D(9)}
    assert state.since - state.movement_since == timedelta(days=10)
    assert balances(state) == (b.cash, b.positions)
