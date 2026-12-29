"""A broker can show the shares of a working order before it lists any execution."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from portfolio_book_simulator import STOCK, UNIT, Kitefin
from test_portfolio_book import check_truth, read, reserve, seed


def unlisted(broker, key):
    """Hide the executions of an order, as a broker does that reports them only at the end."""
    fills = {k: f for k, f in broker.fill_log.items() if f.order_id == key}
    record = broker.order_log[key]
    for k in fills:
        del broker.fill_log[k]
    broker.order_log[key] = replace(record, status="working", filled=D(0))
    return fills


@pytest.mark.parametrize("own", [True, False])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("shares_first", [True, False])
def test_shares_of_a_working_order_are_no_transfer_or_split(side, own, shares_first):
    b = Kitefin()
    b.positions[STOCK] = D(4)
    b.close = b.price * 2  # Doubled or halved holdings would pass for a split.
    j = seed(b)
    if own:
        reserve(j, b, 4, side)
    key = b.place(side, 4, "own" if own else None)
    cash = b.cash.copy()
    b.execute(key, 4 if side == "buy" else 2, "0")
    fills = unlisted(b, key)
    paid = b.cash.copy()
    if shares_first:
        b.cash = cash
    state = read(j, b, "unexplained").state
    assert not state.flows and state.opening_positions == {STOCK: 4}
    b.cash = paid
    state = read(j, b, "unexplained").state
    assert not state.flows and state.opening_positions == {STOCK: 4}
    b.fill_log |= fills
    done = sum(f.quantity for f in fills.values())
    b.order_log[key] = replace(b.order_log[key], status="filled" if done == 4 else "cancelled", filled=done)
    check_truth(read(j, b).state, b)


def test_working_order_does_not_hide_other_share_changes():
    b = Kitefin()
    b.positions[STOCK] = D(4)
    j = seed(b)
    b.place("buy", 2)
    b.transfer(3)
    assert read(j, b).state.flows == {UNIT: 3 * b.close}
    b.transfer(-1)
    assert read(j, b).state.flows == {UNIT: 2 * b.close}
