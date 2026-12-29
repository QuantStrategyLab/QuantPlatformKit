"""What the read-only broker probes conclude from three histories."""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from portfolio_book_simulator import Kitefin
from quant_platform_kit.portfolio_book.evidence import cash_exact, load, movements_repeat
from quant_platform_kit.portfolio_book.reconciliation import State


def histories(broker, since):
    return broker.orders(since), broker.fills(since), broker.movements(since)


def traded():
    broker = Kitefin(fee_at="next_day")
    state = State(broker.now, dict(broker.cash), {})
    charged, waiting = broker.place("buy", 3), broker.place("buy", 2)
    broker.execute(charged, 3)
    trade = broker.execute(waiting, 2, fee=None)
    broker.place("buy", 1)
    broker.movement("deposit", "40.10")
    return broker, state, charged, waiting, trade


def test_a_missing_charge_is_not_exact():
    broker, state, charged, waiting, trade = traded()
    assert load(state, broker, *histories(broker, state.since)) == ({charged, waiting}, {charged})
    assert not cash_exact(state, broker.account())
    broker.charge(trade, "0.20")
    assert load(state, broker, *histories(broker, state.since))[1] == {charged, waiting}
    assert cash_exact(state, broker.account())


def test_unexplained_cash_is_not_exact():
    broker, state, *_, trade = traded()
    broker.charge(trade, "0.20")
    broker.movement("fee", "-0.01", visible=False)
    load(state, broker, *histories(broker, state.since))
    assert not cash_exact(state, broker.account())


def test_movements_must_keep_their_ids():
    broker, state, *_ = traded()
    load(state, broker, *histories(broker, state.since))
    assert movements_repeat(state, broker)
    broker.incomplete = "movements"
    assert not movements_repeat(state, broker)
    broker.incomplete = None
    broker.cash_log = {"x": replace(r, id="x") for r in broker.cash_log.values()}
    assert not movements_repeat(state, broker)


def test_an_order_without_its_execution_is_refused():
    broker, state, *_ = traded()
    orders, fills, movements = histories(broker, state.since)
    with pytest.raises(ValueError):
        load(state, broker, orders, replace(fills, rows=fills.rows[1:]), movements)
