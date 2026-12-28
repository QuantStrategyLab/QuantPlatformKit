"""Two calendar years of five-minute opportunities with independent broker invariants."""

from collections import Counter
from dataclasses import replace
from decimal import Decimal as D
from random import Random

import pytest

from portfolio_book_market import Job, START, approval, calendar, offline
from portfolio_book_simulator import Crash
from quant_platform_kit.portfolio_book.broker import Account, Order
from quant_platform_kit.portfolio_book.reconciliation import balances

pytest.importorskip("pandas_market_calendars")


def check_send(job, order, tag, tags, turnover):
    b, limits = job.b, job.limits
    symbol, day = order.symbol, b.now.date()
    assert tag not in tags and job.stop.enabled
    tags.add(tag)
    state = job.j.head()
    assert state.attempts[tag].order == order
    amount = order.quantity * order.limit
    turnover[day] += amount
    assert amount <= limits.max_order_notional_usd and turnover[day] <= limits.max_daily_turnover_usd
    nav = b.cash["USD"] + sum(n * b.prices[s] for s, n in b.positions.items())
    n = b.positions.get(symbol, 0)
    if order.side == "buy":
        assert not state.risk.daily_latched_at and not state.risk.max_loss_latched_at
        assert b.now < limits.cap_record.valid_until
        assert state.tested or order.quantity == 1
        cash = b.account().cash["USD"]
        assert amount + limits.fee_buffer_usd + limits.cash_reserve_usd <= cash.settled - cash.frozen
        assert (n + order.quantity) * order.limit <= min(limits.max_position_usd_by_symbol[symbol],
                                                        limits.nominal_caps[symbol] * nav)
    else:
        assert n >= order.quantity
        if symbol == "SHY":
            book = state.signal["book"]
            weight = D(book["targets"][book["choice"]]["SHY"])
            assert weight >= D(".15")
            assert n - order.quantity >= D(book["nav"]) * D(".15") // order.limit


def check_month(job, book):
    b = job.b
    assert balances(job.j.head()) == (b.cash, b.positions)
    assert book["choice"] != "skip"
    targets = book["targets"][book["choice"]]
    nav = D(book["nav"])
    for symbol in set(targets) | set(b.positions):
        price = b.prices[symbol]
        target = nav * D(targets.get(symbol, 0)) // price
        error = abs(b.positions.get(symbol, 0) - target) * price
        assert error * 10000 <= nav * job.limits.no_trade_band_bps, (b.day, symbol, error, nav)


def fault(job, rng, counts, mp):
    b = job.b
    event = rng.randrange(16)
    if event == 0:
        job.stop = replace(job.stop, enabled=False)
        counts["stop"] += 1
    elif event == 1:
        b.outage = rng.choice(["account", "orders", "movements", "quotes", "fills"])
        counts["outage"] += 1
    elif event == 2:
        b.unsettled = b.cash["USD"]
        counts["unsettled"] += 1
    elif event == 3:
        mp.setattr(b, "account", lambda: Account({}, {}))
        counts["missing"] += 1
    elif event == 4:
        original = job.j.store.create_text
        when = rng.choice(["before", "after"])
        step = rng.randint(1, 4)

        def interrupt(*args):
            nonlocal step
            step -= 1
            if step == 0:
                mp.setattr(job.j.store, "crash", when)
            return original(*args)

        mp.setattr(job.j.store, "create_text", interrupt)
    return event


def rebalance(job, rng, counts, monkeypatch, quiet):
    b = job.b
    for _ in range(55):
        with monkeypatch.context() as mp:
            event = 5 if quiet else fault(job, rng, counts, mp)
            try:
                status = job.run()
                if event > 4 and status["reason"] == "order_unknown":
                    assert not quiet and status["unknown_attempts"] == 1
                    # A crash after reservation costs the rest of this session.
                    before = len(b.sent)
                    b.tick()
                    assert job.run()["reason"] == "order_unknown" and len(b.sent) == before
                    counts["interrupted"] += 1
                    return
                if event > 4 and status["reason"] == "no_order":
                    return job.j.head().signal["book"]
            except Crash:
                counts["crash"] += 1
        job.stop = replace(job.stop, enabled=True)
        b.outage, b.unsettled = None, D(0)
        b.tick()
    raise AssertionError((job.b.now, status["reason"], job.j.head().sequence, counts))


def test_two_years(monkeypatch):
    offline(monkeypatch)
    rng = Random(1681228)
    job = Job()
    b, tags, turnover, counts = job.b, set(), Counter(), Counter()
    submit = b.submit

    def send(order, tag):
        try:
            check_send(job, order, tag, tags, turnover)
            return submit(order, tag)
        except Exception as exc:
            # Runner transport handling must never turn an invariant failure into an outage.
            pytest.fail(str(exc))

    monkeypatch.setattr(b, "submit", send)
    for index in range(24):
        year, month = divmod(START.month - 1 + index, 12)
        days = [d for d in calendar() if (d.year, d.month) == (START.year + year, month + 1)]
        if index:
            b.tick(days[0])
        if index == 12:
            job.limits = approval(b.now)
        quiet = index % 3 == 0
        book = rebalance(job, rng, counts, monkeypatch, quiet)
        b.tick(days[10])
        if not quiet:
            symbol = rng.choice(sorted(b.positions))
            b.fill(b.manual(Order(symbol, "sell", D(1), b.prices[symbol], "limit")))
            counts["manual"] += 1
            kind, amount = rng.choice([("deposit", 4), ("withdrawal", -4)])
            b.movement(kind, amount, "USD")
            counts[kind] += 1
        else:
            counts["quiet"] += 1
        assert job.run()["reason"] == "no_order"
        b.tick(days[-1])
        assert job.run()["reason"] == "no_order"
        if quiet:
            check_month(job, book)
    assert len(tags) == len(b.sent) > 50 and counts["quiet"] == 8
    assert all(counts[k] for k in ("manual", "quiet", "withdrawal", "deposit", "crash", "stop", "missing",
                                   "unsettled", "outage"))
    print("Simulation", len(tags), "orders", dict(counts))
