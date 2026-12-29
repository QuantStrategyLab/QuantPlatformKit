"""Immutable numbered snapshots. Each reader works on a private copy."""

import json
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal

from quant_platform_kit.cloud.ports import ObjectStore
from quant_platform_kit.risk.pilot_live_cap import _parse_state

from .broker import Fill, Movement, Order, OrderRecord

Amounts = dict[str, Decimal]


@dataclass
class Attempt:
    at: datetime
    order: Order
    broker_id: str | None = None
    matched: str | None = None
    absent: bool = False
    answer: str = "unknown"
    cancel: str | None = None
    smoke: bool = False
    bound: Decimal | None = None


@dataclass
class Risk:
    trade_date: date
    initial_nav_usd: Decimal
    day_start_nav_usd: Decimal
    max_daily_loss_usd: Decimal
    guard: str
    history: dict
    terms: dict
    daily_latched_at: datetime | None = None
    daily_latched_on: date | None = None

    @property
    def max_loss_latched_at(self):
        return _parse_state(self.guard).latched_at


@dataclass
class Gap:
    day: date
    amount: Decimal


@dataclass
class State:
    since: datetime
    opening_cash: Amounts
    opening_positions: Amounts
    sequence: int = -1
    attempts: dict[str, Attempt] = field(default_factory=dict)
    orders: dict[str, OrderRecord] = field(default_factory=dict)
    fills: dict[str, Fill] = field(default_factory=dict)
    movements: dict[str, Movement] = field(default_factory=dict)
    movement_since: datetime | None = None
    folded: dict[str, Amounts] = field(default_factory=dict)
    income: Amounts = field(default_factory=dict)
    fees: Amounts = field(default_factory=dict)
    flows: Amounts = field(default_factory=dict)
    gaps: dict[str, Gap] = field(default_factory=dict)
    share_gap: Amounts = field(default_factory=dict)
    prices: Amounts = field(default_factory=dict)
    credits: Amounts = field(default_factory=dict)
    losses: Amounts = field(default_factory=dict)
    adjusted: date | None = None
    early: dict[str, Amounts] = field(default_factory=dict)
    risk: Risk | None = None
    signal: dict | None = None
    tested: bool = False
    intended: Order | None = None
    conflicts: list[date] = field(default_factory=list)
    reopened: datetime | None = None


_TYPES = {cls.__name__: cls for cls in (State, Risk, Attempt, Gap, Order, OrderRecord, Fill, Movement)}
_SCALARS = {"Decimal": Decimal, "datetime": datetime.fromisoformat, "date": date.fromisoformat}


def _encode(value):
    if isinstance(value, datetime) and value.utcoffset() is None:
        raise ValueError("missing_offset")
    if isinstance(value, (Decimal, date)):
        data = str(value) if isinstance(value, Decimal) else value.isoformat()
    else:
        data = vars(value)
    return {"@": type(value).__name__, "data": data}


def _decode(row):
    kind = row.get("@")
    if not isinstance(kind, str):
        return row
    if kind in _SCALARS:
        return _SCALARS[kind](row["data"])
    return _TYPES[kind](**row["data"])


class Journal:
    def __init__(self, store: ObjectStore, root: str):
        self.store, self.root = store, root

    def path(self, n: int) -> str:
        return f"{self.root}/journal/{n:012d}.json"

    def head(self) -> State:
        low, high = 0, 1
        while self.store.exists(self.path(high)):
            low, high = high, high * 2
        while high - low > 1:
            mid = (low + high) // 2
            if self.store.exists(self.path(mid)):
                low = mid
            else:
                high = mid
        state = json.loads(self.store.read_text(self.path(low)), object_hook=_decode)
        if state.sequence != low or self.store.exists(self.path(low + 2)):
            raise ValueError("journal_gap")
        return state

    def append(self, state: State) -> State | None:
        """Only the creator gets the new step. A stale writer must reread."""
        step = replace(state, sequence=state.sequence + 1)
        data = json.dumps(step, default=_encode, allow_nan=False)
        created = self.store.create_text(self.path(step.sequence), data, "application/json")
        return step if created is True else None
