"""Definitions shared by the pilot cap port and the pilot reservation guard.

Leaf module: it imports neither of them, so they do not import each other at
module level.  The port module keeps importing these names, so existing import paths work.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

_CAS_ATTEMPTS = 3


class PilotCapRejected(RuntimeError):
    """The order was refused before the delegate was called."""

    def __init__(self, *reasons: str) -> None:
        super().__init__(", ".join(reasons))
        self.reasons: tuple[str, ...] = reasons


class PilotCapStateStore(Protocol):
    def load(self) -> tuple[str | None, Any]:
        """Return ``(document, version)``; ``None`` only if never written."""

    def compare_and_set(self, document: str, version: Any) -> bool:
        """Write atomically if ``version`` is still current, else return False."""


@dataclass(frozen=True)
class PilotAccountFacts:
    """One broker snapshot of the pilot account.

    ``deployed_capital`` includes the notional of working buy orders, and
    ``sellable`` is net of working sell orders.
    """

    observed_at: datetime
    deployed_capital: float | Decimal
    realized_pnl: float | Decimal
    unrealized_pnl: float | Decimal
    sellable: Mapping[str, float | Decimal]


def _aware(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("timestamp must carry a timezone")
    return parsed
