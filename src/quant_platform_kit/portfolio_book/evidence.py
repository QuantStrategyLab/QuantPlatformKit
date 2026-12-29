"""What a read-only probe of a broker adapter can prove. Results are flags and counts, never identifiers."""

from datetime import timedelta

from .reconciliation import FINAL, _check_orders, balances


def load(state, broker, orders, fills, movements):
    """Put three histories into a scratch state. Return the final executed orders and the charged ones."""
    records, executions, state.movements = ({r.id: r for r in h.rows} for h in (orders, fills, movements))
    _check_orders(state, records, executions, broker.capabilities)
    state.orders, state.fills = records, executions
    final = {r.id for r in records.values() if r.status in FINAL and r.filled}
    return final, {f.order_id for f in executions.values() if f.fee is not None}


def movements_repeat(state, broker):
    """A longer look back returns the same movements under the same ids."""
    wider = broker.movements(state.since - timedelta(days=1))
    return wider.complete and state.movements == {r.id: r for r in wider.rows if r.at >= state.since}


def cash_exact(state, account):
    """The opening and every loaded row explain the cash of the account to the last digit."""
    expected, _ = balances(state)
    return bool(state.opening_cash and all(f.fee is not None for f in state.fills.values())
                and {k: v for k, v in expected.items() if v} == {k: v.total for k, v in account.cash.items() if v.total})
