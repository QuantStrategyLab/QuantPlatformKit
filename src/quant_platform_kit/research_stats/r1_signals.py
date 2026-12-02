"""R1 sleeve weighting and exposure helpers (research-only).

The R1 H1 variants scale bucket-A sleeves by inverse realised volatility and
optionally target portfolio volatility. These helpers only turn supplied return
series into weights and exposures; they do not read data, call a broker, or
write policy.
"""

from __future__ import annotations

import math
from typing import Mapping, Sequence

import numpy as np

from quant_platform_kit.research_stats._validation import ResearchInputError

TRADING_DAYS = 252.0


def _return_series(values: Sequence[float], name: str, minimum: int) -> np.ndarray:
    series = np.asarray(values, dtype=np.float64)
    if series.ndim != 1 or series.size < minimum:
        raise ResearchInputError(f"{name} must be a 1-D series with at least {minimum} observations")
    if not bool(np.all(np.isfinite(series))):
        raise ResearchInputError(f"{name} must be finite")
    return series


def annualized_volatility(returns: Sequence[float], *, window: int) -> float:
    """Annualised sample volatility over the last ``window`` observations."""
    if isinstance(window, bool) or not isinstance(window, int) or window < 2:
        raise ResearchInputError("window must be an integer >= 2")
    series = _return_series(returns, "returns", window)
    tail = series[-window:]
    return float(np.std(tail, ddof=1) * math.sqrt(TRADING_DAYS))


def inverse_volatility_weights(
    returns_by_sleeve: Mapping[str, Sequence[float]], *, window: int
) -> dict[str, float]:
    """Weights proportional to the inverse of each sleeve's 63-day volatility."""
    if not isinstance(returns_by_sleeve, Mapping) or len(returns_by_sleeve) < 2:
        raise ResearchInputError("at least two sleeves are required")
    inverse: dict[str, float] = {}
    for name, values in returns_by_sleeve.items():
        vol = annualized_volatility(values, window=window)
        if vol <= 0.0:
            raise ResearchInputError(f"{name} volatility must be positive")
        inverse[str(name)] = 1.0 / vol
    total = math.fsum(inverse.values())
    return {name: value / total for name, value in inverse.items()}


def volatility_target_lambda(
    portfolio_returns: Sequence[float],
    *,
    window: int,
    target_volatility: float,
    exposure_cap: float = 1.0,
) -> float:
    """Exposure that scales the trailing volatility to ``target_volatility``."""
    if not np.isfinite(target_volatility) or target_volatility <= 0.0:
        raise ResearchInputError("target_volatility must be finite and positive")
    if not np.isfinite(exposure_cap) or not 0.0 < exposure_cap <= 1.0:
        raise ResearchInputError("exposure_cap must lie in (0, 1]")
    vol = annualized_volatility(portfolio_returns, window=window)
    if vol <= 0.0:
        return float(exposure_cap)
    return float(min(exposure_cap, target_volatility / vol))


def blend_exposure(
    weights: Mapping[str, float],
    *,
    exposure: float,
    cash_symbol: str = "SHY",
    bucket_b_symbol: str | None = None,
    bucket_b_weight: float = 0.0,
) -> dict[str, float]:
    """Apply an optional bucket-B sleeve and an exposure scale, with cash residual."""
    if not np.isfinite(exposure) or not 0.0 <= exposure <= 1.0:
        raise ResearchInputError("exposure must lie in [0, 1]")
    if not 0.0 <= bucket_b_weight < 1.0:
        raise ResearchInputError("bucket_b_weight must lie in [0, 1)")
    if bucket_b_weight and not bucket_b_symbol:
        raise ResearchInputError("bucket_b_symbol is required when bucket_b_weight is positive")
    values = {str(k): float(v) for k, v in weights.items()}
    if any(not np.isfinite(v) or v < 0.0 for v in values.values()):
        raise ResearchInputError("weights must be finite and non-negative")
    total = math.fsum(values.values())
    if not math.isclose(total, 1.0, abs_tol=1e-9):
        raise ResearchInputError("weights must sum to 1.0")
    scaled = {k: v for k, v in values.items() if v > 0.0}
    if bucket_b_weight:
        scaled = {k: v * (1.0 - bucket_b_weight) for k, v in scaled.items()}
        scaled[str(bucket_b_symbol)] = scaled.get(str(bucket_b_symbol), 0.0) + bucket_b_weight
    if exposure < 1.0:
        scaled = {k: v * exposure for k, v in scaled.items()}
        scaled[cash_symbol] = scaled.get(cash_symbol, 0.0) + (1.0 - exposure)
    return {k: v for k, v in sorted(scaled.items()) if v > 0.0}


__all__ = (
    "annualized_volatility",
    "inverse_volatility_weights",
    "volatility_target_lambda",
    "blend_exposure",
)
