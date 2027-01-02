"""Normalized broker evidence. Adapters must surface pagination failures."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Generic, Literal, Protocol, TypeVar

T = TypeVar("T")
REGULAR = frozenset({"regular"})


@dataclass(frozen=True)
class Capabilities:
    echoes_tag: bool
    fee_at: Literal["fill", "next_day"]
    quantity_step: Decimal
    order_kinds: frozenset[str]
    movement_kinds: frozenset[str]
    simulated_account: bool
    # Largest charge per fill that can already be in the cash before the broker lists it.
    max_pending_fee: Decimal = Decimal(0)
    supported_sessions: frozenset[str] = REGULAR


@dataclass(frozen=True)
class Cash:
    total: Decimal
    settled: Decimal
    frozen: Decimal


@dataclass(frozen=True)
class Position:
    quantity: Decimal
    sellable: Decimal


@dataclass(frozen=True)
class Account:
    cash: dict[str, Cash]
    positions: dict[str, Position]


@dataclass(frozen=True)
class Order:
    symbol: str
    side: Literal["buy", "sell"]
    quantity: Decimal
    limit: Decimal | None
    kind: str


@dataclass(frozen=True)
class OrderRecord:
    id: str
    at: datetime
    order: Order
    currency: str
    status: Literal["working", "filled", "cancelled", "expired", "rejected", "unknown"]
    filled: Decimal
    tag: str | None = None


@dataclass(frozen=True)
class Fill:
    id: str
    at: datetime
    order_id: str
    quantity: Decimal
    price: Decimal
    fee: Decimal | None


@dataclass(frozen=True)
class Movement:
    id: str
    at: datetime
    currency: str
    amount: Decimal
    kind: Literal["deposit", "withdrawal", "conversion", "dividend", "tax", "interest", "fee", "other"]
    symbol: str | None = None


@dataclass(frozen=True)
class History(Generic[T]):
    rows: tuple[T, ...]
    complete: bool
    closed_through: date | None = None


@dataclass(frozen=True)
class Quote:
    bid: Decimal
    ask: Decimal
    bid_size: Decimal
    ask_size: Decimal
    at: datetime
    source: str
    halted: bool


@dataclass(frozen=True)
class Answer:
    status: Literal["accepted", "rejected", "unknown"]
    id: str | None = None


class Broker(Protocol):
    capabilities: Capabilities

    def account(self) -> Account: ...
    def orders(self, since: datetime) -> History[OrderRecord]: ...
    def fills(self, since: datetime) -> History[Fill]: ...
    def movements(self, since: datetime) -> History[Movement]: ...
    def quotes(self, symbols: list[str]) -> dict[str, Quote]: ...
    def submit(self, order: Order, tag: str) -> Answer: ...
    def cancel(self, id: str) -> Answer: ...
