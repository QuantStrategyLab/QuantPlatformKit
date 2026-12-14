"""Loss inputs retained so a cap read failure cannot hide a provable loss."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from ..risk.pilot_live_cap import exact_decimal

if TYPE_CHECKING:
    from ._pilot_reservation_types import PilotRiskFacts

_FACTS = "PILOT_FACTS_INCOMPLETE"
_EVIDENCE = "PILOT_LOSS_EVIDENCE_STOP"


@dataclass(frozen=True)
class _LossBasis:
    """Retain the inputs needed to recompute losses after a cap read failure."""

    start: Decimal | None
    first_day: bool | None
    day_flow: Decimal | None
    pilot_flow: Decimal | None
    nav: Decimal | None
    pnl: Decimal | None

    @classmethod
    def from_facts(cls, facts: PilotRiskFacts):
        loss, account = facts.loss, facts.account
        first_day = loss.first_day if type(loss.first_day) is bool else None
        try:
            start = exact_decimal(loss.day_start_nav_usd, "day_start_nav")
        except (ValueError, ArithmeticError):
            start = None

        def flow(value):
            try:
                return exact_decimal(value, "flow")
            except (ValueError, ArithmeticError):
                return None

        # For a common baseline and flows the lowest valid NAV and P&L
        # independently give the largest losses. Duplicate feeds must agree.
        navs, components = [], []
        for value in (facts.exposure.nav_usd, loss.nav_usd):
            try:
                navs.append(exact_decimal(value, "nav"))
            except (ValueError, ArithmeticError):
                continue
        for realized, unrealized in (
            (loss.realized_pnl_since_start, loss.unrealized_pnl_since_start),
            (account.realized_pnl, account.unrealized_pnl),
        ):
            try:
                components.append(exact_decimal(realized, "realized") + exact_decimal(unrealized, "unrealized"))
            except (ValueError, ArithmeticError):
                continue
        basis = cls(start, first_day, flow(loss.day_net_flow_usd), flow(loss.pilot_net_flow_usd),
                    min(navs, default=None), min(components, default=None))
        if len(navs) != 2 or len(components) != 2:
            return basis, (_FACTS, _EVIDENCE)
        if (navs[0] != navs[1] or account.realized_pnl != loss.realized_pnl_since_start
                or account.unrealized_pnl != loss.unrealized_pnl_since_start):
            return basis, (_EVIDENCE,)
        return basis, ()

    def measure(self, initial, start, first_day):
        daily, cumulative = [], []
        if self.nav is not None:
            if start is not None and self.day_flow is not None:
                daily.append(start - self.nav + self.day_flow)
            if self.pilot_flow is not None:
                cumulative.append(initial - self.nav + self.pilot_flow)
        if self.pnl is not None:
            cumulative.append(-self.pnl)
            if first_day is True:
                daily.append(-self.pnl)
            elif (first_day is False and start is not None
                  and self.day_flow is not None and self.pilot_flow is not None):
                prior = start - initial - (self.pilot_flow - self.day_flow)
                daily.append(prior - self.pnl)
        if not daily and not cumulative:
            return None
        return (max(Decimal(0), *daily) if daily else None,
                max(Decimal(0), *cumulative) if cumulative else None)

    def conflicts(self, start, first_day, initial, tolerance):
        if (self.start is None or self.start <= 0 or self.start != start or self.first_day is not first_day
                or self.first_day is None or self.nav is None or self.nav <= 0 or self.pnl is None
                or self.day_flow is None or self.pilot_flow is None):
            return True
        if first_day and (start != initial or self.day_flow != self.pilot_flow):
            return True
        return abs(self.nav - initial - self.pilot_flow - self.pnl) > tolerance
