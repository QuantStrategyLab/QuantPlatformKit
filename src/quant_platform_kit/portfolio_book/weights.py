"""Whole-share representability and the frozen simplified allocation."""

from __future__ import annotations

from collections.abc import Mapping
import math

from quant_platform_kit.risk import V2PolicySpec, V2PolicySpecError
from quant_platform_kit.risk.whole_share import deviation_pp


def _is_finite_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _is_positive_finite_number(value: object) -> bool:
    return _is_finite_number(value) and float(value) > 0.0


def _is_non_negative_finite_number(value: object) -> bool:
    return _is_finite_number(value) and float(value) >= 0.0


def compute_whole_share_deviation_pp(
    equity_usd: float,
    target_weights: Mapping[str, float],
    prices_usd: Mapping[str, float],
) -> float:
    """Return whole-share L1 weight deviation in percentage points (``§4``)."""

    if not _is_positive_finite_number(equity_usd):
        raise ValueError("INVALID_EQUITY_USD")
    if not isinstance(target_weights, Mapping) or not target_weights:
        raise ValueError("INVALID_TARGET_WEIGHTS")
    if not isinstance(prices_usd, Mapping):
        raise ValueError("INVALID_PRICES_USD")

    for symbol, weight in target_weights.items():
        if not isinstance(symbol, str) or not symbol:
            raise ValueError("INVALID_TARGET_WEIGHT_SYMBOL")
        if not _is_non_negative_finite_number(weight):
            raise ValueError(f"INVALID_TARGET_WEIGHT_{symbol}")
        price = prices_usd.get(symbol)
        if not _is_positive_finite_number(price):
            raise ValueError(f"INVALID_PRICE_{symbol}")
    return deviation_pp(equity_usd, target_weights, prices_usd, legacy=True)


# The simplified book holds about three times as much of the 2x fund, so it falls nearly twice as far as the
# full book at the same exposure. Half the exposure keeps its modelled fall within every loss limit (15% to 40%).
SIMPLIFIED_EXPOSURE = 0.5
# Largest distance in points at which the full book is kept: shares round down, so it is 15% more cash, never more risk.
FULL_BOOK_DISTANCE = 30


def build_v2_simplified_target_weights(
    *,
    spec: V2PolicySpec,
    regime_risk_on: bool,
    lambda_eff: float,
) -> dict[str, float]:
    """Build the pre-registered ``core_two_sleeve_plus_cash`` fallback weights."""

    if not isinstance(spec, V2PolicySpec):
        raise V2PolicySpecError("V2_SPEC_INVALID: expected V2PolicySpec")
    if not isinstance(regime_risk_on, bool):
        raise ValueError("INVALID_REGIME_RISK_ON")
    if not _is_non_negative_finite_number(lambda_eff) or float(lambda_eff) > 1.0:
        raise ValueError("INVALID_LAMBDA_EFF")

    representability = spec.spec.get("whole_share_representability")
    if not isinstance(representability, Mapping):
        raise V2PolicySpecError("V2_SPEC_INVALID: whole_share_representability is required")
    fallback = representability.get("simplified_fallback")
    if not isinstance(fallback, Mapping):
        raise V2PolicySpecError("V2_SPEC_INVALID: simplified_fallback is required")
    if fallback.get("mode") != "core_two_sleeve_plus_cash":
        raise V2PolicySpecError("V2_SPEC_INVALID: unsupported simplified fallback mode")
    if fallback.get("bucket_a_proxy") != "QLD_OR_SHY_BY_REGIME":
        raise V2PolicySpecError("V2_SPEC_INVALID: unsupported bucket-A proxy")
    if not spec.policy.core_equity:
        raise V2PolicySpecError("V2_SPEC_INVALID: core_equity is required")

    bucket_a_symbol = spec.policy.core_equity[0][0]
    cash_proxy = spec.policy.cash_proxy
    bucket_b_symbol = spec.bucket_b_symbol
    bucket_b_weight = float(spec.bucket_b_weight)
    lambda_value = float(lambda_eff) * SIMPLIFIED_EXPOSURE

    weights: dict[str, float] = {}

    def _add(symbol: str, weight: float) -> None:
        if weight > 0.0:
            weights[symbol] = weights.get(symbol, 0.0) + weight

    _add(bucket_a_symbol if regime_risk_on else cash_proxy, (1.0 - bucket_b_weight) * lambda_value)
    _add(bucket_b_symbol, bucket_b_weight * lambda_value)
    _add(cash_proxy, round(1.0 - lambda_value, 12))
    return {symbol: weights[symbol] for symbol in sorted(weights)}
