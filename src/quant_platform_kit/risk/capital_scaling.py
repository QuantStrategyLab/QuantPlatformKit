"""OD-12 capital-scaled risk: drawdown budget, exposure ``λ`` and action table.

Pure rules from ``v2-risk-tier-design.md`` §1.2, §1.3 and §2.  Coefficients are
inputs; this module chooses none.  It never liquidates and places no orders.

Drawdowns are positive magnitudes.  ``λ`` is an integer index ``1..20`` on the
fixed grid ``0.05 .. 1.00``, so neighbouring points can never be lost to binary
rounding.  Invalid input raises ``ValueError``; callers must treat that as no
new risk.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType

LAMBDA_STEPS = 20
BLOCK_LENGTHS = (63, 126, 252)
NAV_MEAN_SESSIONS = 63
TIER2_MIN_NAV_USD = 15_000.0
BUCKET_D_MIN_NAV_USD = 50_000.0
BUCKET_D_MIN_WEIGHT = 0.05
BUCKET_D_MAX_WEIGHT = 0.20
# A drawdown this close to a threshold counts as having reached it.
_EPS = 1e-12


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def _positive(value: object, name: str) -> float:
    number = _number(value, name)
    if number <= 0.0:
        raise ValueError(f"{name} must be positive")
    return number


def _fraction(value: object, name: str) -> float:
    number = _positive(value, name)
    if number > 1.0:
        raise ValueError(f"{name} must not exceed 1")
    return number


def _flag(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a bool")
    return value


@dataclass(frozen=True)
class CapitalScalingConfig:
    """One risk tier's budget and the Owner's scaling preferences."""

    dd_budget: float
    nav_ref: float
    k: float
    f_min: float

    def __post_init__(self) -> None:
        _fraction(self.dd_budget, "dd_budget")
        _positive(self.nav_ref, "nav_ref")
        _fraction(self.f_min, "f_min")
        if _number(self.k, "k") < 0.0:
            raise ValueError("k must not be negative")

    def dd_eff(self, nav_s: float) -> float:
        """Effective drawdown budget for the smoothed NAV."""

        nav = _positive(nav_s, "nav_s")
        factor = 1.0 - self.k * math.log2(max(nav, self.nav_ref) / self.nav_ref)
        return self.dd_budget * min(1.0, max(self.f_min, factor))


def nav_s_from_mean(ledger_navs: Sequence[float]) -> float:
    """Mean of the last 63 session ledger NAVs (smoothing mode 1)."""

    if len(ledger_navs) != NAV_MEAN_SESSIONS:
        raise ValueError(f"exactly {NAV_MEAN_SESSIONS} session NAVs are required")
    return math.fsum(_positive(nav, "ledger NAV") for nav in ledger_navs) / NAV_MEAN_SESSIONS


def nav_s_from_net_deposits(flows: Sequence[float]) -> float:
    """Cumulative deposits minus withdrawals (smoothing mode 2)."""

    return _positive(math.fsum(_number(flow, "flow") for flow in flows), "net deposits")


def p80_drawdown(path_max_drawdowns: Sequence[float]) -> float:
    """P80 of ``|MaxDD|``: magnitudes are taken before the percentile."""

    paths = sorted(abs(_number(value, "MaxDD")) for value in path_max_drawdowns)
    if not paths:
        raise ValueError("at least one path is required")
    position = 0.8 * (len(paths) - 1)
    low = math.floor(position)
    high = min(low + 1, len(paths) - 1)
    return paths[low] + (paths[high] - paths[low]) * (position - low)


@dataclass(frozen=True)
class RiskCurve:
    """P80 drawdown magnitude for every grid point and every block length."""

    p80_by_block: Mapping[int, Sequence[float]]

    def __post_init__(self) -> None:
        if not isinstance(self.p80_by_block, Mapping) or set(self.p80_by_block) != set(BLOCK_LENGTHS):
            raise ValueError(f"block lengths must be exactly {BLOCK_LENGTHS}")
        copied = {}
        for block in BLOCK_LENGTHS:
            values = self.p80_by_block[block]
            if not isinstance(values, Sequence) or len(values) != LAMBDA_STEPS:
                raise ValueError(f"every block needs a sequence of {LAMBDA_STEPS} grid points")
            copied[block] = tuple(values)
            for value in values:
                if not 0.0 <= _number(value, "P80") <= 1.0:
                    raise ValueError("P80 must be a positive magnitude in [0, 1]")
        object.__setattr__(self, "p80_by_block", MappingProxyType(copied))

    def envelope(self, index: int) -> float:
        """Worst block, cumulative maximum over all grid points up to ``index``."""

        if type(index) is not int or not 1 <= index <= LAMBDA_STEPS:
            raise ValueError("lambda index must be in 1..20")
        return max(max(values[:index]) for values in self.p80_by_block.values())

    def select(self, dd_eff: float) -> int | None:
        """Largest feasible grid index, or ``None`` when even ``0.05`` fails."""

        _fraction(dd_eff, "dd_eff")
        feasible = [i for i in range(1, LAMBDA_STEPS + 1) if self.envelope(i) <= dd_eff]
        return max(feasible, default=None)


class RiskAction(Enum):
    NORMAL = "NORMAL"
    YELLOW = "YELLOW"
    PAUSE_NEW_MONEY = "PAUSE_NEW_MONEY"
    NO_NEW_RISK = "NO_NEW_RISK"


@dataclass(frozen=True)
class CapitalScalingState:
    """Carry-forward state of one risk tier's ledger."""

    peak_index: float
    dd_lock: float
    dd_act: float
    lambda_index: int | None  # last feasible value; None if there never was one
    hold: bool  # no new risk until the Owner confirms

    def __post_init__(self) -> None:
        _positive(self.peak_index, "peak_index")
        if not 0.0 < _number(self.dd_act, "dd_act") <= _fraction(self.dd_lock, "dd_lock"):
            raise ValueError("dd_act must be positive and not wider than dd_lock")
        if self.lambda_index is not None and (
            type(self.lambda_index) is not int or not 1 <= self.lambda_index <= LAMBDA_STEPS
        ):
            raise ValueError("lambda_index must be None or in 1..20")
        if type(self.hold) is not bool or (self.lambda_index is None and not self.hold):
            raise ValueError("a state without lambda must be on hold")


@dataclass(frozen=True)
class CapitalScalingDecision:
    state: CapitalScalingState
    action: RiskAction
    nav_s: float
    dd_eff_current: float
    drawdown: float
    within_budget: bool  # the λ in force still fits DD_eff_current

    @property
    def lambda_eff(self) -> float | None:
        """Target exposure, or ``None`` while no new risk is allowed."""

        if self.action is RiskAction.NO_NEW_RISK or self.state.lambda_index is None:
            return None
        return self.state.lambda_index / LAMBDA_STEPS

    @property
    def new_money_to_risk(self) -> bool:
        return self.within_budget and self.action in (RiskAction.NORMAL, RiskAction.YELLOW)

    def card_amounts(self, nav: float) -> dict[str, float]:
        """Both dollar budgets for the decision card, from the current Layer 1 NAV."""

        value = _positive(nav, "nav")
        return {
            "nav_x_dd_eff_current": value * self.dd_eff_current,
            "nav_x_dd_act": value * self.state.dd_act,
        }


def advance_capital_scaling(
    state: CapitalScalingState | None,
    *,
    config: CapitalScalingConfig,
    curve: RiskCurve,
    nav_s: float,
    twr_index: float,
    rebalance: bool,
    owner_confirmed: bool = False,
    initial_peak_index: float | None = None,
    initial_peak_nav_s: float | None = None,
) -> CapitalScalingDecision:
    """Run one session's risk check; ``λ`` moves only when ``rebalance`` is true.

    ``twr_index`` is the flow-adjusted Layer 1 performance index
    (``FlowAdjustedHwmState.twr_index``), so deposits and withdrawals create
    neither highs nor drawdowns.  ``owner_confirmed`` lifts a hold only when the
    budget is feasible and the drawdown is inside ``DD_act``.  The first session
    needs the ledger's past peak (``FlowAdjustedHwmState.twr_peak_index``) and
    ``NAV_s`` at that peak, so an existing drawdown is never erased and its locked
    budget never widens.  If the budget tightens between
    rebalances, ``λ`` stays but no new money goes to risk.
    """

    _flag(rebalance, "rebalance")
    _flag(owner_confirmed, "owner_confirmed")

    current = config.dd_eff(nav_s)
    index = _positive(twr_index, "twr_index")
    if state is None:
        if not rebalance:
            raise ValueError("the first session must be a rebalance")
        start = _positive(initial_peak_index, "initial_peak_index")
        if start < index:
            raise ValueError("initial_peak_index must not be below twr_index")
        locked = config.dd_eff(initial_peak_nav_s)  # type: ignore[arg-type]
        state = CapitalScalingState(start, locked, min(locked, current), None, True)
        fresh = True
    else:
        fresh = False

    # Ratchet: within one drawdown the budget only tightens; a new high resets it.
    if index > state.peak_index:
        peak, dd_lock, dd_act = index, current, current
    else:
        peak, dd_lock = state.peak_index, state.dd_lock
        dd_act = min(state.dd_act, dd_lock, current)
    drawdown = 1.0 - index / peak

    def reached(numerator: int) -> bool:
        return drawdown >= dd_act * numerator / 3.0 - _EPS

    selected = curve.select(current)
    breached = selected is None or reached(3)
    hold = breached or (state.hold and not fresh and not owner_confirmed)

    lambda_index = state.lambda_index
    if rebalance and selected is not None:
        # In a drawdown, or while on hold, the last feasible value is a ceiling.
        capped = lambda_index is not None and (reached(1) or hold)
        lambda_index = min(lambda_index, selected) if capped else selected  # type: ignore[type-var]
    if lambda_index is None:
        hold = True

    if hold:
        action = RiskAction.NO_NEW_RISK
    elif reached(2):
        action = RiskAction.PAUSE_NEW_MONEY
    elif reached(1):
        action = RiskAction.YELLOW
    else:
        action = RiskAction.NORMAL
    return CapitalScalingDecision(
        CapitalScalingState(peak, dd_lock, dd_act, lambda_index, hold),
        action,
        float(nav_s),
        current,
        drawdown,
        lambda_index is not None and curve.envelope(lambda_index) <= current,
    )


def review_gate(
    active: bool, *, quarterly_review: bool, investable_nav: float, threshold: float
) -> bool:
    """Eligibility: enter at the threshold, leave below 90% of it.

    It changes only at a quarterly review.

    ``investable_nav`` is the current Layer 1 investable NAV, never ``NAV_s``.
    """

    _flag(active, "active")
    nav = _number(investable_nav, "investable_nav")
    limit = _positive(threshold, "threshold")
    if not _flag(quarterly_review, "quarterly_review"):
        return active
    return nav * 10.0 >= limit * 9.0 if active else nav >= limit


def bucket_d_recheck_due(
    previous: CapitalScalingDecision,
    current: CapitalScalingDecision,
    *,
    d_changed: bool,
    quarterly_review: bool,
) -> bool:
    """Whether the full A+B+D check must be rerun before D may add risk."""

    return (
        _flag(d_changed, "d_changed")
        or _flag(quarterly_review, "quarterly_review")
        or previous.lambda_eff != current.lambda_eff
        or previous.dd_eff_current != current.dd_eff_current
    )


def bucket_d_allowed(
    previous_frozen: bool,
    *,
    weight: float,
    combined_p80_by_block: Mapping[int, Sequence[float]] | None,
    decision: CapitalScalingDecision,
    owner_reviewed: bool = False,
) -> bool:
    """Whether bucket D may add risk; ``False`` freezes D without selling it.

    ``combined_p80_by_block`` is the bootstrap of the full A+B+D portfolio at the
    proposed D weight.  Budget and ``λ`` come only from ``decision``.  Missing or
    invalid results fail.  Rerun it whenever ``bucket_d_recheck_due`` is true.
    """

    _flag(previous_frozen, "previous_frozen")
    _flag(owner_reviewed, "owner_reviewed")
    if decision.lambda_eff is None or not decision.new_money_to_risk:
        return False
    if previous_frozen and not owner_reviewed:
        return False
    try:
        share = _number(weight, "weight")
        curve = RiskCurve(combined_p80_by_block)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if not BUCKET_D_MIN_WEIGHT <= share <= BUCKET_D_MAX_WEIGHT:
        return False
    index = decision.state.lambda_index
    return index is not None and curve.envelope(index) <= decision.dd_eff_current


__all__ = (
    "BUCKET_D_MIN_NAV_USD",
    "TIER2_MIN_NAV_USD",
    "CapitalScalingConfig",
    "CapitalScalingDecision",
    "CapitalScalingState",
    "RiskAction",
    "RiskCurve",
    "advance_capital_scaling",
    "bucket_d_allowed",
    "bucket_d_recheck_due",
    "nav_s_from_mean",
    "nav_s_from_net_deposits",
    "p80_drawdown",
    "review_gate",
)
