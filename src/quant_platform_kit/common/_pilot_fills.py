"""Preserve broker fill coverage during disputes and Owner re-authorization."""

from dataclasses import replace
from decimal import Decimal

from ._pilot_cap_shared import PilotCapRejected
from ._pilot_loss_lock import _REVIEW


def _check_unchanged_fills(state, facts, fills, reported):
    if not (
        facts.exposure.reconciled is True and facts.exposure.trade_date == state.trade_date
        and {item.order_key: item for item in facts.exposure.working}
        == {p.working.order_key: p.working for p in state.pending if p.working}
        and fills == {item.execution_id: item for item in state.fills}
        and reported == state.filled_turnover_usd
    ):
        raise PilotCapRejected(_REVIEW)


def _retain_disputed_fills(original, fills, amounts, reported):
    # Keep gross occupancy, never release a reservation or advance
    # the successful observation watermark on conflicting evidence.
    retained = {item.execution_id: item for item in original.fills}
    for key, fill in fills.items():
        if key not in retained or fill.notional_usd > retained[key].notional_usd:
            retained[key] = fill
    by_order = {}
    for fill in retained.values():
        by_order[fill.order_key] = by_order.get(fill.order_key, 0) + fill.notional_usd
    for key, amount in amounts.items():
        by_order[key] = max(by_order.get(key, 0), amount)
    # A larger disputed amount increases occupancy without rewriting history.
    retained.update((item.execution_id, item) for item in original.fills)
    return replace(original, fills=tuple(retained.values()),
                   filled_turnover_usd=max(original.filled_turnover_usd, reported,
                                           sum(by_order.values(), Decimal(0))))
