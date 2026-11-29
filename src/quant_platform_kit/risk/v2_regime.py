"""Offline V2 ``Regime_SPYSMA200_Mod135`` bucket-A target-weight composer.

Pure research/reporting module (zero broker I/O, zero order side effects).
The V2 blueprint freezes Bucket A as ``35% QLD + 10% QQQ + 20% GLD + 35%
DualMom`` with an SPY ``SMA200 +/- 2%`` hysteresis gate and a six-month
absolute-momentum gate against ``SHY``. This module turns the documented
monthly signal into target weights; it does not size whole shares, place
orders, or mutate a runtime.

Fail-closed contract: invalid or insufficient inputs return ``is_valid=False``
with empty target weights. Callers must treat that as zero exposure, matching
the Layer 3 ``is_valid=False -> 0.0`` rule.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
import math

from quant_platform_kit.common.jsonio import canonical_json_bytes
from quant_platform_kit.risk.benchmark_dca_and_regime import (
    SmaHysteresisRegimeConfig,
    evaluate_sma_hysteresis_regime,
)


V2_POLICY_ID = "v2_regime_mod135_v1"
V2_CORE_EQUITY: tuple[tuple[str, float], ...] = (("QLD", 0.35), ("QQQ", 0.10))
V2_GOLD_SYMBOL = "GLD"
V2_GOLD_WEIGHT = 0.20
V2_DUAL_MOMENTUM_POOL: tuple[str, ...] = ("QQQ", "SPY", "XLK", "IEF", "GLD")
V2_DUAL_MOMENTUM_LOOKBACKS: tuple[int, ...] = (1, 3, 6, 12)
V2_DUAL_MOMENTUM_SLOTS = 2
V2_DUAL_MOMENTUM_WEIGHT = 0.35
V2_CASH_PROXY = "SHY"
V2_ALL_DEFENSIVE_CASH_WEIGHT = 0.80
V2_ALL_DEFENSIVE_GOLD_WEIGHT = 0.20
V2_SMA_WINDOW = 200
V2_HYSTERESIS_BAND = 0.02
V2_BUCKET_B_WEIGHT = 0.30


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _validate_symbol(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{label} must be a non-empty string without surrounding whitespace")
    return value


@dataclass(frozen=True)
class V2RegimePolicy:
    """Frozen V2 bucket-A weights, momentum pool, and regime constants."""

    policy_id: str = V2_POLICY_ID
    core_equity: tuple[tuple[str, float], ...] = V2_CORE_EQUITY
    gold_symbol: str = V2_GOLD_SYMBOL
    gold_weight: float = V2_GOLD_WEIGHT
    momentum_pool: tuple[str, ...] = V2_DUAL_MOMENTUM_POOL
    momentum_lookbacks: tuple[int, ...] = V2_DUAL_MOMENTUM_LOOKBACKS
    momentum_slots: int = V2_DUAL_MOMENTUM_SLOTS
    momentum_weight: float = V2_DUAL_MOMENTUM_WEIGHT
    cash_proxy: str = V2_CASH_PROXY
    sma_window: int = V2_SMA_WINDOW
    hysteresis_band: float = V2_HYSTERESIS_BAND
    all_defensive_cash_weight: float = V2_ALL_DEFENSIVE_CASH_WEIGHT
    all_defensive_gold_weight: float = V2_ALL_DEFENSIVE_GOLD_WEIGHT
    bucket_b_weight: float = V2_BUCKET_B_WEIGHT

    def __post_init__(self) -> None:
        _validate_symbol(self.policy_id, "policy_id")
        _validate_symbol(self.gold_symbol, "gold_symbol")
        _validate_symbol(self.cash_proxy, "cash_proxy")
        if self.cash_proxy == self.gold_symbol:
            raise ValueError("cash_proxy and gold_symbol must differ")
        _validate_policy_weights(self)
        _validate_policy_pool(self)
        _validate_policy_lookbacks(self)
        _validate_policy_regime(self)
        _validate_policy_bucket_b(self)

    def as_spec(self) -> dict[str, object]:
        """Return a JSON-serializable, digest-stable representation of the policy."""
        return {
            "policy_id": self.policy_id,
            "core_equity": {symbol: float(weight) for symbol, weight in self.core_equity},
            "gold_symbol": self.gold_symbol,
            "gold_weight": float(self.gold_weight),
            "momentum_pool": list(self.momentum_pool),
            "momentum_lookbacks": list(self.momentum_lookbacks),
            "momentum_slots": self.momentum_slots,
            "momentum_weight": float(self.momentum_weight),
            "cash_proxy": self.cash_proxy,
            "sma_window": self.sma_window,
            "hysteresis_band": float(self.hysteresis_band),
            "all_defensive_cash_weight": float(self.all_defensive_cash_weight),
            "all_defensive_gold_weight": float(self.all_defensive_gold_weight),
            "bucket_b_weight": float(self.bucket_b_weight),
        }

    def policy_digest(self) -> str:
        """SHA-256 of the canonical policy spec, for ledger/config pinning."""
        return hashlib.sha256(canonical_json_bytes(self.as_spec())).hexdigest()


def _validate_policy_weights(policy: V2RegimePolicy) -> None:
    if not isinstance(policy.core_equity, tuple) or not policy.core_equity:
        raise ValueError("core_equity must be a non-empty tuple of (symbol, weight) pairs")
    core_symbols: set[str] = set()
    core_total = 0.0
    for pair in policy.core_equity:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ValueError("core_equity entries must be (symbol, weight) pairs")
        symbol = _validate_symbol(pair[0], "core_equity symbol")
        weight = pair[1]
        if not _is_finite_number(weight) or float(weight) <= 0.0:
            raise ValueError("core_equity weights must be finite and strictly positive")
        if symbol in core_symbols:
            raise ValueError("core_equity symbols must be unique")
        core_symbols.add(symbol)
        core_total += float(weight)

    for field_name, value in (
        ("gold_weight", policy.gold_weight),
        ("momentum_weight", policy.momentum_weight),
    ):
        if not _is_finite_number(value) or float(value) <= 0.0:
            raise ValueError(f"{field_name} must be finite and strictly positive")

    total = core_total + float(policy.gold_weight) + float(policy.momentum_weight)
    if not math.isclose(total, 1.0, abs_tol=1e-9):
        raise ValueError("core_equity + gold_weight + momentum_weight must sum to 1.0")

    if (
        not _is_finite_number(policy.all_defensive_cash_weight)
        or not _is_finite_number(policy.all_defensive_gold_weight)
        or float(policy.all_defensive_cash_weight) <= 0.0
        or float(policy.all_defensive_gold_weight) <= 0.0
    ):
        raise ValueError("all-defensive weights must be finite and strictly positive")
    if not math.isclose(
        float(policy.all_defensive_cash_weight) + float(policy.all_defensive_gold_weight),
        1.0,
        abs_tol=1e-9,
    ):
        raise ValueError("all-defensive cash and gold weights must sum to 1.0")


def _validate_policy_pool(policy: V2RegimePolicy) -> None:
    if not isinstance(policy.momentum_pool, tuple) or not policy.momentum_pool:
        raise ValueError("momentum_pool must be a non-empty tuple")
    normalized_pool = tuple(_validate_symbol(s, "momentum_pool symbol") for s in policy.momentum_pool)
    if len(set(normalized_pool)) != len(normalized_pool):
        raise ValueError("momentum_pool symbols must be unique")
    if policy.cash_proxy in normalized_pool:
        raise ValueError("cash_proxy must not appear in momentum_pool")
    if isinstance(policy.momentum_slots, bool) or not isinstance(policy.momentum_slots, int):
        raise ValueError("momentum_slots must be an integer")
    if not 1 <= policy.momentum_slots <= len(normalized_pool):
        raise ValueError("momentum_slots must lie in [1, len(momentum_pool)]")


def _validate_policy_lookbacks(policy: V2RegimePolicy) -> None:
    if not isinstance(policy.momentum_lookbacks, tuple) or not policy.momentum_lookbacks:
        raise ValueError("momentum_lookbacks must be a non-empty tuple")
    if any(isinstance(lb, bool) or not isinstance(lb, int) or lb <= 0 for lb in policy.momentum_lookbacks):
        raise ValueError("momentum_lookbacks must be positive integers")
    if tuple(sorted(set(policy.momentum_lookbacks))) != policy.momentum_lookbacks:
        raise ValueError("momentum_lookbacks must be strictly increasing and unique")
    if 6 not in policy.momentum_lookbacks:
        raise ValueError("momentum_lookbacks must include 6 for the SHY gate")


def _validate_policy_regime(policy: V2RegimePolicy) -> None:
    if isinstance(policy.sma_window, bool) or not isinstance(policy.sma_window, int) or policy.sma_window < 2:
        raise ValueError("sma_window must be an integer >= 2")
    if not _is_finite_number(policy.hysteresis_band):
        raise ValueError("hysteresis_band must be finite")
    if not 0.0 <= float(policy.hysteresis_band) < 0.50:
        raise ValueError("hysteresis_band must lie in [0.0, 0.50)")


def _validate_policy_bucket_b(policy: V2RegimePolicy) -> None:
    if not _is_finite_number(policy.bucket_b_weight) or not 0.0 <= float(policy.bucket_b_weight) < 1.0:
        raise ValueError("bucket_b_weight must lie in [0.0, 1.0)")


@dataclass(frozen=True)
class V2BucketATarget:
    """Bucket-A target weights plus the signal evidence used to produce them."""

    policy_id: str
    target_weights: dict[str, float]
    regime_risk_on: bool
    regime_reason: str
    momentum_ranking: tuple[str, ...]
    momentum_scores: dict[str, float]
    selected_slots: tuple[str, ...]
    defensive_slots: tuple[str, ...]
    all_defensive: bool
    bucket_b_weight: float
    is_valid: bool = True
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class V2PortfolioTarget:
    """Layer-1 target weights after adding the fixed bucket-B sleeve."""

    policy_id: str
    bucket_a: V2BucketATarget
    bucket_b_symbol: str
    bucket_b_weight: float
    target_weights: dict[str, float]
    is_valid: bool
    reason_codes: tuple[str, ...] = ()


def _invalid_bucket_a(
    *,
    policy: V2RegimePolicy,
    reason: str,
    regime_reason: str = "",
    momentum_ranking: tuple[str, ...] = (),
    momentum_scores: Mapping[str, float] | None = None,
    selected_slots: tuple[str, ...] = (),
    defensive_slots: tuple[str, ...] = (),
) -> V2BucketATarget:
    return V2BucketATarget(
        policy_id=policy.policy_id,
        target_weights={},
        regime_risk_on=False,
        regime_reason=regime_reason,
        momentum_ranking=momentum_ranking,
        momentum_scores=dict(momentum_scores or {}),
        selected_slots=selected_slots,
        defensive_slots=defensive_slots,
        all_defensive=False,
        bucket_b_weight=float(policy.bucket_b_weight),
        is_valid=False,
        reason_codes=(reason,),
    )


def _coerce_returns(value: object, symbol: str, min_length: int) -> tuple[list[float] | None, str | None]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        return None, f"INVALID_MONTHLY_RETURNS_{symbol}"
    returns: list[float] = []
    try:
        for raw in value:
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return None, f"INVALID_MONTHLY_RETURNS_{symbol}"
            item = float(raw)
            if not math.isfinite(item) or item <= -1.0:
                return None, f"INVALID_MONTHLY_RETURNS_{symbol}"
            returns.append(item)
    except TypeError:
        return None, f"INVALID_MONTHLY_RETURNS_{symbol}"
    if len(returns) < min_length:
        return None, f"INSUFFICIENT_MONTHLY_RETURNS_{symbol}"
    return returns, None


def _compound_window(returns: list[float], window: int) -> float:
    product = 1.0
    for item in returns[-window:]:
        product *= 1.0 + item
    return product - 1.0


def _momentum_score(returns: list[float], lookbacks: tuple[int, ...]) -> float:
    return math.fsum(_compound_window(returns, window) for window in lookbacks) / float(len(lookbacks))


def _prepare_monthly_returns(
    monthly_total_returns: object,
    cfg: V2RegimePolicy,
) -> tuple[dict[str, list[float]] | None, str | None]:
    if not isinstance(monthly_total_returns, Mapping):
        return None, "MONTHLY_RETURNS_MUST_BE_MAPPING"
    max_lookback = max(cfg.momentum_lookbacks)
    returns_by_symbol: dict[str, list[float]] = {}
    for symbol in (*cfg.momentum_pool, cfg.cash_proxy):
        if symbol not in monthly_total_returns:
            return None, f"MISSING_MONTHLY_RETURNS_{symbol}"
        returns, error = _coerce_returns(monthly_total_returns[symbol], symbol, max_lookback)
        if error is not None:
            return None, error
        returns_by_symbol[symbol] = returns
    return returns_by_symbol, None


def _prepare_spy_closes(spy_daily_closes: object) -> tuple[list[float] | None, str | None]:
    if isinstance(spy_daily_closes, (str, bytes)) or not isinstance(spy_daily_closes, Iterable):
        return None, "SPY_CLOSES_MUST_BE_ITERABLE"
    closes: list[float] = []
    try:
        for value in spy_daily_closes:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None, "INVALID_SPY_CLOSES"
            close = float(value)
            if not math.isfinite(close) or close <= 0.0:
                return None, "INVALID_SPY_CLOSES"
            closes.append(close)
    except TypeError:
        return None, "INVALID_SPY_CLOSES"
    return closes, None


def _score_bucket_a(
    returns_by_symbol: Mapping[str, list[float]],
    cfg: V2RegimePolicy,
) -> tuple[dict[str, float], tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    scores = {
        symbol: _momentum_score(returns_by_symbol[symbol], cfg.momentum_lookbacks)
        for symbol in cfg.momentum_pool
    }
    ranking = tuple(sorted(cfg.momentum_pool, key=lambda symbol: (-scores[symbol], symbol)))
    selected = ranking[: cfg.momentum_slots]
    cash_six_month = _compound_window(returns_by_symbol[cfg.cash_proxy], 6)
    defensive = tuple(
        symbol for symbol in selected if _compound_window(returns_by_symbol[symbol], 6) < cash_six_month
    )
    defensive_set = set(defensive)
    slot_symbols = tuple(cfg.cash_proxy if symbol in defensive_set else symbol for symbol in selected)
    return scores, ranking, selected, defensive, slot_symbols


def _build_target_weights(
    *,
    cfg: V2RegimePolicy,
    regime_risk_on: bool,
    slot_symbols: tuple[str, ...],
    all_defensive: bool,
) -> dict[str, float] | None:
    if all_defensive:
        weights = {
            cfg.cash_proxy: float(cfg.all_defensive_cash_weight),
            cfg.gold_symbol: float(cfg.all_defensive_gold_weight),
        }
    else:
        weights: dict[str, float] = {}

        def _add(symbol: str, weight: float) -> None:
            if weight <= 0.0:
                return
            weights[symbol] = weights.get(symbol, 0.0) + float(weight)

        if regime_risk_on:
            for symbol, weight in cfg.core_equity:
                _add(symbol, weight)
        else:
            _add(cfg.cash_proxy, math.fsum(weight for _, weight in cfg.core_equity))
        _add(cfg.gold_symbol, cfg.gold_weight)
        slot_weight = float(cfg.momentum_weight) / float(cfg.momentum_slots)
        for symbol in slot_symbols:
            _add(symbol, slot_weight)

    normalized_weights = {symbol: weights[symbol] for symbol in sorted(weights) if weights[symbol] > 0.0}
    if not math.isclose(math.fsum(normalized_weights.values()), 1.0, abs_tol=1e-9):
        return None
    return normalized_weights


def compute_v2_bucket_a_target_weights(
    *,
    monthly_total_returns: Mapping[str, Iterable[float]],
    spy_daily_closes: Iterable[float],
    prior_regime_risk_on: bool,
    policy: V2RegimePolicy | None = None,
) -> V2BucketATarget:
    """Compute bucket-A target weights from month-end total returns and SPY closes.

    ``monthly_total_returns`` is keyed by symbol and ordered oldest to newest;
    each required series must contain at least the longest momentum lookback.
    ``spy_daily_closes`` is the daily SPY close history ending at the signal
    date; the last ``sma_window`` values feed the causal hysteresis gate.
    """
    cfg = policy or V2RegimePolicy()
    if not isinstance(prior_regime_risk_on, bool):
        raise ValueError("prior_regime_risk_on must be a boolean")

    returns_by_symbol, error = _prepare_monthly_returns(monthly_total_returns, cfg)
    if error is not None:
        return _invalid_bucket_a(policy=cfg, reason=error)
    closes, error = _prepare_spy_closes(spy_daily_closes)
    if error is not None:
        return _invalid_bucket_a(policy=cfg, reason=error)

    regime = evaluate_sma_hysteresis_regime(
        closes=closes,
        prior_risk_on=prior_regime_risk_on,
        config=SmaHysteresisRegimeConfig(
            sma_window=cfg.sma_window,
            hysteresis_band=cfg.hysteresis_band,
        ),
    )
    if not regime.is_valid:
        return _invalid_bucket_a(
            policy=cfg,
            reason=f"REGIME_{regime.reason_code}",
            regime_reason=regime.reason_code,
        )

    scores, ranking, selected, defensive, slot_symbols = _score_bucket_a(returns_by_symbol, cfg)
    all_defensive = (not regime.risk_on) and len(defensive) == len(selected)
    weights = _build_target_weights(
        cfg=cfg,
        regime_risk_on=bool(regime.risk_on),
        slot_symbols=slot_symbols,
        all_defensive=all_defensive,
    )
    if weights is None:
        return _invalid_bucket_a(
            policy=cfg,
            reason="TARGET_WEIGHTS_DO_NOT_SUM_TO_ONE",
            regime_reason=regime.reason_code,
            momentum_ranking=ranking,
            momentum_scores=scores,
            selected_slots=selected,
            defensive_slots=defensive,
        )

    return V2BucketATarget(
        policy_id=cfg.policy_id,
        target_weights=weights,
        regime_risk_on=bool(regime.risk_on),
        regime_reason=regime.reason_code,
        momentum_ranking=ranking,
        momentum_scores=scores,
        selected_slots=selected,
        defensive_slots=defensive,
        all_defensive=all_defensive,
        bucket_b_weight=float(cfg.bucket_b_weight),
        is_valid=True,
    )


def compute_v2_portfolio_target_weights(
    *,
    bucket_a: V2BucketATarget,
    bucket_b_symbol: str,
    bucket_b_weight: float | None = None,
) -> V2PortfolioTarget:
    """Combine a valid bucket-A target with the fixed bucket-B sleeve.

    When ``bucket_b_weight`` is omitted, the policy weight carried on
    ``bucket_a`` is used. An explicit value overrides it for a specific
    composition.
    """
    if not isinstance(bucket_a, V2BucketATarget):
        raise ValueError("bucket_a must be a V2BucketATarget")
    symbol = _validate_symbol(bucket_b_symbol, "bucket_b_symbol")
    resolved_weight = bucket_a.bucket_b_weight if bucket_b_weight is None else bucket_b_weight
    if not _is_finite_number(resolved_weight) or not 0.0 <= float(resolved_weight) < 1.0:
        raise ValueError("bucket_b_weight must lie in [0.0, 1.0)")

    if not bucket_a.is_valid:
        return V2PortfolioTarget(
            policy_id=bucket_a.policy_id,
            bucket_a=bucket_a,
            bucket_b_symbol=symbol,
            bucket_b_weight=float(resolved_weight),
            target_weights={},
            is_valid=False,
            reason_codes=bucket_a.reason_codes,
        )

    b_weight = float(resolved_weight)
    a_weight = 1.0 - b_weight
    weights = {ticker: weight * a_weight for ticker, weight in bucket_a.target_weights.items()}
    if b_weight > 0.0:
        weights[symbol] = weights.get(symbol, 0.0) + b_weight
    normalized_weights = {ticker: weights[ticker] for ticker in sorted(weights) if weights[ticker] > 1e-15}
    if not math.isclose(math.fsum(normalized_weights.values()), 1.0, abs_tol=1e-9):
        return V2PortfolioTarget(
            policy_id=bucket_a.policy_id,
            bucket_a=bucket_a,
            bucket_b_symbol=symbol,
            bucket_b_weight=b_weight,
            target_weights={},
            is_valid=False,
            reason_codes=("PORTFOLIO_WEIGHTS_DO_NOT_SUM_TO_ONE",),
        )

    return V2PortfolioTarget(
        policy_id=bucket_a.policy_id,
        bucket_a=bucket_a,
        bucket_b_symbol=symbol,
        bucket_b_weight=b_weight,
        target_weights=normalized_weights,
        is_valid=True,
    )


__all__ = (
    "V2_POLICY_ID",
    "V2RegimePolicy",
    "V2BucketATarget",
    "V2PortfolioTarget",
    "compute_v2_bucket_a_target_weights",
    "compute_v2_portfolio_target_weights",
)
