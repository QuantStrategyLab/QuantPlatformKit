"""R1-H2 bull-market TQQQ leverage overlay and stress-window gate (research-only).

Implements the pre-registered ``H2a``, ``H2b``, and ``H2c`` (Amendment 1)
overlays and Section 3 item 5 stress-window gate from
``r1-research-preregistration.md``. Pure offline functions with zero external
or production-package dependencies; never touches V2 runtime policy or brokers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
import statistics
from typing import Literal, Mapping, Sequence

from quant_platform_kit.research_stats._validation import ResearchInputError

H2Variant = Literal["H2a", "H2b", "H2c"]
TRADING_DAYS = 252.0
RISK_BUDGET_RATIO = 2.0 / 3.0
DEFAULT_TQQQ_CAP = 0.10
DEFAULT_MAX_EXTRA_DRAWDOWN = 0.05
DEFAULT_MAX_TQQQ_NAV_LOSS = 0.08

H2_STRESS_WINDOWS: tuple[tuple[str, date, date], ...] = (
    ("2000-2002", date(2000, 1, 1), date(2002, 12, 31)),
    ("2008", date(2008, 1, 1), date(2008, 12, 31)),
    ("2020-02-03", date(2020, 2, 1), date(2020, 3, 31)),
    ("2022", date(2022, 1, 1), date(2022, 12, 31)),
)


@dataclass(frozen=True)
class StressWindowResult:
    name: str
    start: date
    end: date
    observations: int
    variant_max_drawdown: float
    baseline_max_drawdown: float
    extra_drawdown: float
    tqqq_max_nav_loss: float
    passed: bool


@dataclass(frozen=True)
class H2StressReport:
    windows: tuple[StressWindowResult, ...]
    passed: bool


def _require_finite(value: float, name: str) -> float:
    out = float(value)
    if not math.isfinite(out):
        raise ResearchInputError(f"{name} must be finite")
    return out


def design_period_vol_median(qqq_daily_returns: Sequence[float], *, window: int = 21) -> float:
    """Compute the frozen design-period median of rolling annualized volatility."""
    if isinstance(window, bool) or not isinstance(window, int) or window < 2:
        raise ResearchInputError("window must be an integer >= 2")
    values = [_require_finite(x, "qqq_daily_returns") for x in qqq_daily_returns]
    if len(values) < window:
        raise ResearchInputError(f"need at least {window} returns for rolling volatility")
    scale = math.sqrt(TRADING_DAYS)
    vols = [
        statistics.stdev(values[idx - window : idx]) * scale
        for idx in range(window, len(values) + 1)
    ]
    return float(statistics.median(vols))


def _overlay_triggered(
    *,
    variant: H2Variant,
    spy_above_sma200: bool,
    qqq_above_sma200: bool,
    qqq_vol_21d: float | None,
    design_median_vol_21d: float | None,
) -> bool:
    if not spy_above_sma200:
        return False
    if variant in ("H2b", "H2c") and not qqq_above_sma200:
        return False
    if variant in ("H2a", "H2b"):
        if qqq_vol_21d is None or design_median_vol_21d is None:
            raise ResearchInputError(f"{variant} requires qqq_vol_21d and design_median_vol_21d")
        vol = _require_finite(qqq_vol_21d, "qqq_vol_21d")
        median = _require_finite(design_median_vol_21d, "design_median_vol_21d")
        if vol < 0.0 or median <= 0.0:
            raise ResearchInputError("volatility inputs must be non-negative with positive median")
        return vol < median
    return True


def apply_h2_overlay(
    base_weights: Mapping[str, float],
    *,
    variant: H2Variant,
    spy_above_sma200: bool,
    qqq_above_sma200: bool = True,
    qqq_vol_21d: float | None = None,
    design_median_vol_21d: float | None = None,
    qld_symbol: str = "QLD",
    tqqq_symbol: str = "TQQQ",
    cash_symbol: str = "SHY",
    tqqq_cap: float = DEFAULT_TQQQ_CAP,
) -> dict[str, float]:
    """Replace the QLD sleeve with equal-risk-budget TQQQ when H2 conditions hold."""
    if variant not in ("H2a", "H2b", "H2c"):
        raise ResearchInputError(f"unsupported H2 variant: {variant}")
    cap = _require_finite(tqqq_cap, "tqqq_cap")
    if not 0.0 < cap <= 1.0:
        raise ResearchInputError("tqqq_cap must lie in (0, 1]")

    weights = {str(k): _require_finite(v, f"weight[{k}]") for k, v in base_weights.items()}
    if any(v < 0.0 for v in weights.values()):
        raise ResearchInputError("base_weights must be non-negative")
    if math.fsum(weights.values()) > 1.0 + 1e-9:
        raise ResearchInputError("base_weights cannot exceed 1.0")

    qld_weight = weights.get(qld_symbol, 0.0)
    if qld_weight <= 0.0 or not _overlay_triggered(
        variant=variant,
        spy_above_sma200=spy_above_sma200,
        qqq_above_sma200=qqq_above_sma200,
        qqq_vol_21d=qqq_vol_21d,
        design_median_vol_21d=design_median_vol_21d,
    ):
        return {k: v for k, v in sorted(weights.items()) if v > 0.0}

    target_tqqq = qld_weight * RISK_BUDGET_RATIO
    if variant in ("H2b", "H2c"):
        target_tqqq = min(target_tqqq, cap)
    replaced_qld = target_tqqq / RISK_BUDGET_RATIO
    remaining_qld = max(0.0, qld_weight - replaced_qld)
    freed_cash = replaced_qld - target_tqqq

    updated = dict(weights)
    updated[qld_symbol] = remaining_qld
    updated[tqqq_symbol] = updated.get(tqqq_symbol, 0.0) + target_tqqq
    updated[cash_symbol] = updated.get(cash_symbol, 0.0) + freed_cash
    return {k: v for k, v in sorted(updated.items()) if v > 1e-12}


def _max_drawdown(nav_series: Sequence[float]) -> float:
    peak = nav_series[0]
    worst = 0.0
    for nav in nav_series:
        if nav > peak:
            peak = nav
        dd = (peak - nav) / peak
        if dd > worst:
            worst = dd
    return worst


def _max_sleeve_nav_loss(pnl_fracs: Sequence[float]) -> float:
    """Worst peak-to-trough cumulative TQQQ sleeve loss as a fraction of portfolio NAV."""
    cumulative = 0.0
    peak = 0.0
    worst_loss = 0.0
    for daily_pnl in pnl_fracs:
        cumulative += daily_pnl
        if cumulative > peak:
            peak = cumulative
        loss = peak - cumulative
        if loss > worst_loss:
            worst_loss = loss
    return worst_loss


def evaluate_h2_stress_windows(
    dates: Sequence[date],
    variant_nav: Sequence[float],
    baseline_nav: Sequence[float],
    tqqq_daily_pnl_frac: Sequence[float],
    *,
    windows: Sequence[tuple[str, date, date]] = H2_STRESS_WINDOWS,
    max_extra_drawdown: float = DEFAULT_MAX_EXTRA_DRAWDOWN,
    max_tqqq_nav_loss: float = DEFAULT_MAX_TQQQ_NAV_LOSS,
) -> H2StressReport:
    """Evaluate Section 3 item 5 stress gates across pre-registered stress windows."""
    n = len(dates)
    if n == 0 or not (len(variant_nav) == len(baseline_nav) == len(tqqq_daily_pnl_frac) == n):
        raise ResearchInputError("dates, variant_nav, baseline_nav, and tqqq_daily_pnl_frac must match in length")
    for idx in range(n):
        if _require_finite(variant_nav[idx], "variant_nav") <= 0.0:
            raise ResearchInputError("variant_nav must be positive")
        if _require_finite(baseline_nav[idx], "baseline_nav") <= 0.0:
            raise ResearchInputError("baseline_nav must be positive")
        _require_finite(tqqq_daily_pnl_frac[idx], "tqqq_daily_pnl_frac")

    results: list[StressWindowResult] = []
    for name, start, end in windows:
        indices = [i for i, d in enumerate(dates) if start <= d <= end]
        if len(indices) < 2:
            raise ResearchInputError(f"stress window {name} has fewer than 2 observations")
        v_dd = _max_drawdown([variant_nav[i] for i in indices])
        b_dd = _max_drawdown([baseline_nav[i] for i in indices])
        extra_dd = max(0.0, v_dd - b_dd)
        tqqq_loss = _max_sleeve_nav_loss([tqqq_daily_pnl_frac[i] for i in indices])
        passed = (extra_dd <= max_extra_drawdown + 1e-12) and (tqqq_loss <= max_tqqq_nav_loss + 1e-12)
        results.append(
            StressWindowResult(
                name=name,
                start=start,
                end=end,
                observations=len(indices),
                variant_max_drawdown=v_dd,
                baseline_max_drawdown=b_dd,
                extra_drawdown=extra_dd,
                tqqq_max_nav_loss=tqqq_loss,
                passed=passed,
            )
        )
    return H2StressReport(windows=tuple(results), passed=all(r.passed for r in results))


__all__ = (
    "H2Variant",
    "H2_STRESS_WINDOWS",
    "StressWindowResult",
    "H2StressReport",
    "design_period_vol_median",
    "apply_h2_overlay",
    "evaluate_h2_stress_windows",
)
