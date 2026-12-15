"""Stop reasons of the Stage A reservation guard and the loss-lock sell rule.

A daily or cumulative LOSS lock stops new risk, which means buys. A plain
long-reducing sell within the verified sellable quantity stays allowed because
it only reduces risk. Every other stop (review, evidence, facts, observation
marker, projected loss limit, cap or capital problems) still blocks both sides.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ..risk.pilot_live_cap import MAX_LOSS_REACHED, PilotCapError, exact_decimal
from . import _pilot_observation_marker as _marker

if TYPE_CHECKING:
    from .pilot_reservations import PilotRiskFacts, PilotRiskState

_DAILY = "PILOT_DAILY_LOSS_LATCHED"
_REVIEW = "PILOT_RECONCILIATION_REQUIRED"
LOSS_LOCKS = frozenset({_DAILY, MAX_LOSS_REACHED})


def _reasons(state: PilotRiskState, *other: str) -> tuple[str, ...]:
    reasons = []
    if state.max_loss_latched_at:
        reasons.append(MAX_LOSS_REACHED)
    if state.daily_latched_at:
        reasons.append(_DAILY)
    if state.review_required:
        reasons.append(_REVIEW)
    if state.loss_evidence_reason:
        reasons.append(state.loss_evidence_reason)
    if _marker.is_blocked(state):
        reasons.append(_marker.OBSERVATION_UNRECORDED)
    return tuple(dict.fromkeys((*reasons, *other)))


def reducing_sell(order: Any, facts: PilotRiskFacts, others: Iterable[Any]) -> bool:
    """True only for a plain sell that cannot short or flip and fits the sellable quantity.

    ``others`` are the durable reservations of other orders. Those without a
    broker working order are not yet netted out of the reported sellable.
    Any malformed or missing figure answers False.
    """
    try:
        if order.side != "sell":
            return False
        symbol = order.symbol
        quantity = exact_decimal(order.quantity, "quantity")
        held = exact_decimal(facts.exposure.holdings.get(symbol, 0), "holdings")
        sellable = exact_decimal(facts.account.sellable.get(symbol, 0), "sellable")
        reserved = sum((_quantity(p) for p in others if _uncovered_sell(p, symbol)), Decimal(0))
        return 0 < quantity == quantity.to_integral_value() and quantity + reserved <= min(held, sellable)
    except (AttributeError, ArithmeticError, PilotCapError, TypeError, ValueError):
        return False


def _uncovered_sell(item: Any, symbol: str) -> bool:
    return item.working is None and item.order.side == "sell" and item.order.symbol == symbol


def _quantity(item: Any) -> Decimal:
    return exact_decimal(item.order.quantity, "quantity")


def blocking(reasons: Sequence[str], exempt: bool) -> tuple[str, ...]:
    """Reasons that stop the order. An exempt sell is not stopped by a loss lock alone."""
    if not exempt:
        return tuple(reasons)
    return tuple(code for code in reasons if code not in LOSS_LOCKS)
