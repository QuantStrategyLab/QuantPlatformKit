"""In-memory broker and atomic object creation for portfolio book tests."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from threading import Lock
from zoneinfo import ZoneInfo

from quant_platform_kit.portfolio_book.broker import (
    Account, Answer, Quote, Capabilities, Cash, Fill, History, Movement, Order, OrderRecord, Position,
)

DAY = datetime(2026, 2, 2, tzinfo=ZoneInfo("Europe/Paris"))
UNIT, ALT, STOCK = "ZED", "TIK", "LILY"
KINDS = frozenset({"deposit", "withdrawal", "conversion", "dividend", "tax", "interest", "fee", "other"})


class Crash(BaseException):
    pass


class MemoryStore:
    def __init__(self):
        self.data = {}
        self.lock = Lock()
        self.crash = None
        self.barrier = None

    def exists(self, path):
        return path in self.data

    def read_text(self, path):
        return self.data[path]

    def create_text(self, path, data, content_type):
        if self.barrier:
            self.barrier.wait(timeout=5)
        with self.lock:
            if path in self.data:
                return False
            if self.crash == "before":
                raise Crash
            self.data[path] = data
            if self.crash == "after":
                raise Crash
            if self.crash == "timeout":
                raise TimeoutError("private detail")
            return True


def change(totals, key, amount):
    totals[key] = totals.get(key, D(0)) + amount
    if totals[key] == 0:
        del totals[key]


class Kitefin:
    def __init__(self, *, echoes=True, fee_at="fill"):
        self.capabilities = Capabilities(echoes, fee_at, D(1), frozenset({"limit"}), KINDS, True)
        self.day = DAY
        self.cash = {UNIT: D("90000.25")}
        self.positions = {}
        self.income, self.fees, self.flows = {}, {}, {}
        self.order_log, self.fill_log, self.cash_log = {}, {}, {}
        self.closed = None
        self.incomplete = None
        self.outage = None
        self.reads = self.moves = 0
        self.changed = False
        self.close = self.price = D(20)

    @property
    def now(self):
        return self.day + timedelta(hours=10)

    def advance(self):
        self.closed = self.day.date()
        self.day += timedelta(days=1)
        self.close = self.price

    def account(self):
        self.reads += 1
        if self.outage == "account":
            raise ConnectionError("private detail")
        frozen = D(1 if self.changed and self.reads % 2 == 0 else 0)
        return Account({k: Cash(v, v, frozen) for k, v in self.cash.items()},
                       {k: Position(v, v) for k, v in self.positions.items()})

    def _history(self, name, records, since):
        if self.outage == name:
            raise TimeoutError("private detail")
        rows = tuple(row for row in records.values() if row.at >= since)
        if self.incomplete == name:
            return History(rows[:-1], False)
        return History(rows, True, self.closed)

    def orders(self, since):
        return self._history("orders", self.order_log, since)

    def fills(self, since):
        return self._history("fills", self.fill_log, since)

    def movements(self, since):
        return self._history("movements", self.cash_log, since)

    def place(self, side, quantity, tag=None, at=None):
        key = f"o{len(self.order_log)}"
        order = Order(STOCK, side, D(quantity), self.price, "limit")
        self.order_log[key] = OrderRecord(key, at or self.now, order, UNIT, "working", D(0),
                                         tag if self.capabilities.echoes_tag else None)
        return key

    def execute(self, key, quantity, fee="0.14"):
        order = self.order_log[key]
        shares = D(quantity)
        count = order.filled + shares
        status = "filled" if count == order.order.quantity else "working"
        self.order_log[key] = replace(order, filled=count, status=status)
        trade = f"f{len(self.fill_log)}"
        self.fill_log[trade] = Fill(trade, self.now, key, shares, self.price, None)
        if order.order.side == "sell":
            shares = -shares
        change(self.positions, STOCK, shares)
        change(self.cash, UNIT, -shares * self.price)
        if fee is not None:
            self.charge(trade, fee)
        return trade

    def charge(self, trade, fee):
        self.fill_log[trade] = replace(self.fill_log[trade], fee=D(fee))
        change(self.cash, UNIT, -D(fee))
        change(self.fees, UNIT, D(fee))

    def movement(self, kind, amount, currency=UNIT, *, visible=True):
        self.moves += 1
        key = f"m{self.moves}-{self.day.date()}-{kind}"
        row = Movement(key, self.now, currency, D(amount), kind)
        change(self.cash, currency, row.amount)
        if kind in {"deposit", "withdrawal", "conversion"}:
            change(self.flows, currency, row.amount)
        elif kind == "fee":
            change(self.fees, currency, -row.amount)
        elif kind != "other":
            change(self.income, currency, row.amount)
        if visible:
            self.cash_log[key] = row
        return row

    def transfer(self, quantity):
        change(self.positions, STOCK, D(quantity))
        change(self.flows, UNIT, self.close * D(quantity))

    def split(self, factor):
        self.positions[STOCK] *= D(factor)
        self.price /= D(factor)

    def submit(self, order, tag):
        raise AssertionError("unexpected submit")

    def cancel(self, id):
        raise AssertionError("unexpected cancel")


class Market(Kitefin):
    def __init__(self, now, cash, prices, holdings=None):
        super().__init__()
        self.day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        self.instant = now
        self.cash, self.prices = {"USD": D(cash)}, prices
        self.positions = dict(holdings or {})
        self.sent, self.cancelled = [], []
        self.outcome = "filled"
        self.unsettled = self.frozen = D(0)
        self.slow = False

    @property
    def now(self):
        return self.instant

    def tick(self, day=None):
        if day:
            self.closed = self.day.date()
            self.day = datetime.combine(day, self.day.timetz())
            self.instant = self.day + timedelta(hours=10)
        else:
            self.instant += timedelta(minutes=5)

    def account(self):
        a = super().account()
        if c := a.cash.get("USD"):
            a.cash["USD"] = Cash(c.total, c.total - self.unsettled, self.frozen)
        return a

    def quotes(self, symbols):
        if self.outage == "quotes":
            raise TimeoutError("private detail")
        return {s: Quote(self.prices[s], self.prices[s], D(100), D(100), self.now, "feed", False) for s in symbols}

    def fills(self, since):
        history = super().fills(since)
        return replace(history, rows=history.rows[:-1]) if self.slow else history

    def manual(self, order, tag=None):
        key = f"market-{len(self.order_log)}"
        self.order_log[key] = OrderRecord(key, self.now, order, "USD", "working", D(0),
                                         tag if self.capabilities.echoes_tag else None)
        return key

    def fill(self, key, quantity=None):
        row = self.order_log[key]
        n = row.order.quantity - row.filled if quantity is None else D(quantity)
        assert 0 < n <= row.order.quantity - row.filled
        status = "filled" if row.filled + n == row.order.quantity else "working"
        self.order_log[key] = replace(row, status=status, filled=row.filled + n)
        identity = f"fill-{len(self.fill_log)}"
        price = self.prices[row.order.symbol]
        self.fill_log[identity] = Fill(identity, self.now, key, n, price, D(0))
        shares = n if row.order.side == "buy" else -n
        change(self.positions, row.order.symbol, shares)
        self.cash["USD"] -= shares * price

    def submit(self, order, tag):
        self.sent.append((order, tag))
        if self.outcome == "lost":
            return Answer("unknown")
        key = self.manual(order, tag)
        if self.outcome == "rejected":
            self.order_log[key] = replace(self.order_log[key], status="rejected")
            return Answer("rejected", key)
        if self.outcome == "error":
            raise TimeoutError("private detail")
        if self.outcome == "filled":
            self.fill(key)
        return Answer("accepted", key)

    def cancel(self, id):
        assert self.order_log[id].status == "working"
        self.cancelled.append(id)
        self.order_log[id] = replace(self.order_log[id], status="cancelled")
        return Answer("accepted", id)
