"""Two calendar years of five-minute opportunities with independent broker invariants."""

from collections import Counter
from dataclasses import replace
from decimal import Decimal as D
from random import Random

import pandas_market_calendars
import pytest

from portfolio_book_market import Job, START, approval, calendar, offline
from portfolio_book_simulator import Crash
from quant_platform_kit.portfolio_book.broker import Account, Order
from quant_platform_kit.portfolio_book.reconciliation import balances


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
        pending = b.capabilities.max_pending_fee * sum(f.fee is None for f in b.fill_log.values())
        assert amount + limits.fee_buffer_usd + limits.cash_reserve_usd + pending <= cash.settled - cash.frozen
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


def delayed_first_order(job):
    b = job.b
    b.capabilities = replace(b.capabilities, fee_at="next_day", max_pending_fee=D(".25"))
    assert job.run()["reason"] == "order_accepted"
    order = b.order_log.pop("market-0")
    fill = b.fill_log.pop("fill-0")
    b.tick()
    assert job.run()["reason"] == "order_unknown" and len(b.sent) == 1
    b.order_log[order.id] = order
    b.tick()
    assert job.run()["reason"] == "incomplete_evidence" and len(b.sent) == 1
    b.fill_log[fill.id] = replace(fill, fee=None)
    b.tick()


def midmonth(job, days, index, rng, counts):
    b = job.b
    b.tick(days[10])
    if index == 0:
        b.fill_log["fill-0"] = replace(b.fill_log["fill-0"], fee=D(".25"))
        b.cash["USD"] -= D(".25")
        b.fees["USD"] = D(".25")
    if index % 3 == 0:
        counts["quiet"] += 1
        return
    if index == 4:
        old = b.prices.copy()
        job.closes = lambda day: old if day < days[9] else b.prices
        b.positions["SHY"] *= 2
        b.prices["SHY"] /= 2
        assert job.run()["reason"] == "no_order"
    symbol = rng.choice(sorted(b.positions))
    b.fill(b.manual(Order(symbol, "sell", D(1), b.prices[symbol], "limit")))
    counts["manual"] += 1
    kind, amount = rng.choice([("deposit", 4), ("withdrawal", -4)])
    row = b.movement(kind, amount, "USD", visible=False)
    counts[kind] += 1
    assert job.run()["broker_reconciliation"] == "mismatch"
    b.tick()
    b.cash_log[row.id] = row
    if index == 22:
        for s, n in list(b.positions.items()):
            b.fill(b.manual(Order(s, "sell", n, b.prices[s], "limit")))
        amount = b.cash["USD"]
        b.movement("withdrawal", -amount, "USD")
        b.cash["USD"] = D(0)
        assert job.run()["reason"] == "no_order"
        b.tick(days[11])
        b.movement("deposit", amount, "USD")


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

    append = job.j.append

    def record(state):
        # Prices are flat in split-adjusted units. The only expense is a single small fee.
        risk = state.risk
        if risk.daily_latched_at or risk.max_loss_latched_at or risk.history["ended"] or risk.history.get("trend_ended"):
            pytest.fail(f"unjustified loss decision on {b.day.date()}")
        return append(state)

    monkeypatch.setattr(job.j, "append", record)
    monkeypatch.setattr(b, "submit", send)
    delayed_first_order(job)
    for index in range(24):
        year, month = divmod(START.month - 1 + index, 12)
        days = [d for d in calendar() if (d.year, d.month) == (START.year + year, month + 1)]
        if index:
            b.tick(days[0])
        if index == 12:
            job.limits = approval(b.now)
        quiet = index % 3 == 0
        book = rebalance(job, rng, counts, monkeypatch, quiet)
        midmonth(job, days, index, rng, counts)
        assert job.run()["reason"] == "no_order"
        b.tick(days[-1])
        assert job.run()["reason"] == "no_order"
        if quiet:
            check_month(job, book)
    assert len(tags) == len(b.sent) > 50 and counts["quiet"] == 8
    assert all(counts[k] for k in ("manual", "quiet", "withdrawal", "deposit", "crash", "stop", "missing",
                                   "unsettled", "outage"))
    state = job.j.head()
    assert balances(state) == (b.cash, b.positions) and state.flows == b.flows
    assert state.fees == b.fees and not state.gaps and not state.credits and not state.losses
    nav = b.cash["USD"] + sum(n * b.prices[s] for s, n in b.positions.items())
    pnl = nav - job.limits.initial_nav_usd - D(state.risk.history["flow"])
    assert pnl == b.income.get("USD", 0) - b.fees["USD"] == D("-.25")
    print("Simulation", len(tags), "orders", dict(counts), "PnL", pnl)
