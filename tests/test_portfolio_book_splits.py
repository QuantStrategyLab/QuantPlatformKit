"""Fund splits beside unknown orders, purchases and overnight moves."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from portfolio_book_market import Job, START, offline
from quant_platform_kit.portfolio_book.broker import Order
from test_portfolio_book_review import stopped

NEXT = date(2026, 12, 9)
THIRD = date(2026, 12, 10)


@pytest.fixture(autouse=True)
def market(monkeypatch):
    offline(monkeypatch)


def test_split_beside_an_unknown_order():
    j = Job(cash=800, holdings={"SHY": D(50)})
    b = j.b
    b.outcome = "lost"
    j.run()
    old = b.prices.copy()
    j.closes = lambda day: old if day == START.date() else b.prices
    b.tick(NEXT)
    b.closed = None
    b.positions["SHY"] *= 2
    b.prices["SHY"] /= 2
    assert not j.run()["cumulative_locked"]
    b.tick()
    b.closed = START.date()
    result = j.run()
    assert not result["schedule"]["ended"] and len(b.sent) == 1
    assert D(result["schedule"]["index"]) == 1 and not j.j.head().flows


def test_split_after_a_purchase_during_an_outage():
    j = stopped()
    b = j.b
    j.run()
    closes = {START.date(): D("3.99"), NEXT: D(4)}
    j.closes = lambda day: b.prices | {"XLK": closes.get(day, D(2))}
    b.tick(NEXT)
    b.fill(b.manual(Order("XLK", "buy", D(100), D(4), "limit")))
    b.tick(THIRD)
    b.positions["XLK"] *= 2
    b.prices["XLK"] /= 2
    h = j.run()["schedule"]
    assert D(h["peak"]) == D(h["index"]) == 1 and not h["ended"] and not j.j.head().flows


@pytest.mark.parametrize("last,ratio", [("4.2", 2), ("4.2", 3), ("3.7", 2), ("4", D("0.1"))])
def test_split_with_an_overnight_move(last, ratio):
    j = stopped(cash=800, holdings={"GLDM": D(50)})
    b = j.b
    j.run()
    j.closes = lambda day: b.prices | {"GLDM": D(last)}
    b.tick(NEXT)
    b.positions["GLDM"] *= ratio
    b.prices["GLDM"] = D(last) * D("1.04") / ratio
    j.run()
    risk = j.j.head().risk
    assert not j.j.head().flows and abs(D(risk.day_start_nav_usd) - 800 - 50 * D(last)) < D("0.01")


def test_doubled_holding_without_a_split_is_a_transfer():
    j = stopped(cash=800, holdings={"GLDM": D(50)})
    j.run()
    j.b.tick(NEXT)
    j.b.positions["GLDM"] *= 2
    assert not j.run()["cumulative_locked"] and j.j.head().flows == {"USD": 200}


def test_split_and_transfer_at_roll_do_not_invent_loss_or_income():
    j = Job(cash=800, holdings={"XLK": D(50)})
    j.stop = replace(j.stop, enabled=False)
    assert j.run()["state"] == "manual_stop"
    closes = j.b.prices.copy()
    j.closes = lambda _: closes
    j.b.tick(NEXT)
    j.b.positions["XLK"] *= 2
    j.b.prices["XLK"] /= 2
    j.b.positions["SCHD"] = D(20)
    result = j.run()
    assert not result["daily_locked"] and not result["cumulative_locked"]
    assert D(result["schedule"]["index"]) == 1
    assert j.j.head().flows["USD"] == 80
