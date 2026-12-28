"""Planner inputs, child quantities and order intents."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.pilot_reservations import PilotRiskFacts
from quant_platform_kit.risk.pilot_execution_limits import PilotQuote
from quant_platform_kit.risk.pilot_live_cap import exact_decimal

from .pricing import DELAYED, limit_price

_ZERO = Decimal(0)


@dataclass(frozen=True)
class PilotChild:
    seq: int = 1
    # The first prepare freezes the full delta. Later children inherit only the unused shares.
    remaining: int | None = None

    def size(self, order: OrderIntent, delta: Decimal, quote: PilotQuote, cap: Decimal) -> int:
        price = exact_decimal(order.limit_price, "price")
        if quote.source == DELAYED:
            price = limit_price(quote)
        elif order.side == "sell":
            price = max(price, limit_price(quote))
        room = delta if self.remaining is None else self.remaining
        return int(min(delta, room, cap // price))


ChildLookup = Callable[[str, str, Mapping[str, Decimal]], PilotChild | None]


@dataclass(frozen=True)
class PilotPlan:
    """Output of the protected frozen planner, including its original validity."""
    frozen_targets: Mapping[str, Decimal]
    targets: Mapping[str, Decimal]
    is_valid: bool
    reason_codes: tuple[str, ...]
    orders: tuple[OrderIntent, ...]
    rebalance: bool = True
    mandatory: bool = False


@dataclass(frozen=True)
class PilotSnapshot:
    risk: PilotRiskFacts
    cash_usd: Decimal
    settled_cash_usd: Decimal
    # Deduct any uncovered local reservations before sizing a new buy.
    available_settled_cash_usd: Decimal
    cash_event_reason: str | None
    # Executions still lacking a commission report; the caller may wait and read again before using the facts.
    unreported: tuple[str, ...] = ()
    costs: Mapping[str, Decimal] = field(default_factory=dict)

    sizing_nav: Decimal | None = None
    outside: bool = False
    held_cash: Decimal = _ZERO
    preview_history: dict | None = None

    def with_quotes(self, quotes: Mapping[str, PilotQuote]) -> PilotSnapshot:
        exposure = replace(self.risk.exposure, quotes=quotes)
        capital = _capital(exposure.holdings, self.costs, quotes)
        buys = sum((p.notional_bound for p in exposure.working if p.side == "buy"), _ZERO)
        account = replace(self.risk.account, deployed_capital=capital + buys)
        return replace(self, risk=replace(self.risk, account=account, exposure=exposure))


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("PILOT_FACTS_INCOMPLETE")


def _number(value: Any) -> Decimal:
    return exact_decimal(Decimal(value) if isinstance(value, str) else value, "pilot_fact")


def _capital(
    holdings: Mapping[str, Decimal], costs: Mapping[str, Decimal], quotes: Mapping[str, PilotQuote],
) -> Decimal:
    capital = _ZERO
    for symbol, qty in holdings.items():
        quote = quotes[symbol]
        price = _number(limit_price(quote))
        _require(quote.symbol == symbol and quote.currency == "USD" and price > 0)
        capital += qty * max(costs[symbol], price)
    return capital
