"""Joint-underlying multi-block bootstrap for the V2 regime portfolio (research-only).

The sampler draws contiguous, calendar-synchronised blocks from a joint daily
return panel, so cross-asset dependence inside a block survives resampling.
The strategy layer re-runs the documented V2 regime rules on every resampled
path at a fixed ``21``-session cadence with a ``t+1`` fill convention and a
one-way cost, using the constants and fail-closed semantics of
:mod:`quant_platform_kit.risk.v2_regime`.

The resampled panel carries daily closes, not opens. A target computed from
close ``t`` therefore earns the next session's close-to-close return, with the
prior close standing in for the open. This is the documented approximation of
the continuous engine's ``t+1 Open`` fill; attributing the overnight gap to
the new weights is the residual modelling error, and it is why these curves are
calibration evidence rather than an execution replay.

The per-path weight math is vectorised for speed. The module deliberately does
not import ``quant_platform_kit.risk.v2_regime``: ``research_stats`` is kept
free of intra-package imports by ``tests/test_research_stats_import_boundary``.
Callers pass the ``V2RegimePolicy`` object in (duck-typed), and an equivalence
test pins this implementation to
:func:`quant_platform_kit.risk.v2_regime.compute_v2_bucket_a_target_weights` on
the same inputs, including the all-defensive branch. Nothing here reads an
account, calls a broker, places an order, or writes runtime policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from quant_platform_kit.research_stats._validation import ResearchInputError, positive_int
from quant_platform_kit.research_stats.bootstrap import _numpy
from quant_platform_kit.research_stats.sharpe_inference import (
    STATUS_COMPUTED,
    STATUS_UNCOMPUTABLE,
)

METHOD = "joint_underlying_multi_block_bootstrap"
DEFAULT_CADENCE = 21


@dataclass(frozen=True)
class TaxAssumption:
    """Public, caller-supplied tax parameters; never a personal choice."""

    dividend_yields: Mapping[str, float]
    dividend_withholding_rate: float = 0.0
    capital_gains_rate: float = 0.0
    realization_sessions: int = 252

    def __post_init__(self) -> None:
        for name, value in (
            ("dividend_withholding_rate", self.dividend_withholding_rate),
            ("capital_gains_rate", self.capital_gains_rate),
        ):
            if not (0.0 <= float(value) <= 1.0):
                raise ResearchInputError(f"{name} must lie in [0, 1]")
        if int(self.realization_sessions) < 1:
            raise ResearchInputError("realization_sessions must be >= 1")
        for symbol, value in self.dividend_yields.items():
            if not symbol or not (0.0 <= float(value) <= 1.0):
                raise ResearchInputError("dividend yields must lie in [0, 1]")


@dataclass(frozen=True)
class V2BootstrapResult:
    status: str
    method: str
    seed: int
    block_length: int
    n_paths: int
    path_sessions: int
    warmup_sessions: int
    cadence: int
    lambdas: tuple[float, ...]
    max_drawdown: Any  # (n_lambdas, n_paths) signed, <= 0
    cagr: Any  # (n_lambdas, n_paths)
    reason_code: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "method": self.method,
            "seed": self.seed,
            "block_length": self.block_length,
            "n_paths": self.n_paths,
            "path_sessions": self.path_sessions,
            "warmup_sessions": self.warmup_sessions,
            "cadence": self.cadence,
            "lambdas": list(self.lambdas),
            "reason_code": self.reason_code,
        }

    def summary(self, *, quantile: float = 0.80) -> dict[str, list[float]]:
        """Per-``lambda`` median MaxDD, requested P-quantile, median CAGR."""
        np = _numpy()
        if not 0.0 < quantile < 1.0:
            raise ResearchInputError("quantile must be in (0, 1)")
        absolute = np.abs(self.max_drawdown)
        percentile = int(round(quantile * 100))
        return {
            "lambda": [float(v) for v in self.lambdas],
            "median_max_drawdown": [float(np.median(row)) for row in self.max_drawdown],
            f"p{percentile}_abs_max_drawdown": [float(np.quantile(row, quantile)) for row in absolute],
            "p95_abs_max_drawdown": [float(np.quantile(row, 0.95)) for row in absolute],
            "median_cagr": [float(np.median(row)) for row in self.cagr],
            "p5_cagr": [float(np.quantile(row, 0.05)) for row in self.cagr],
        }


def joint_block_indices(
    n_observations: object,
    *,
    block_length: object,
    n_paths: object,
    n_sessions: object,
    seed: object,
) -> Any:
    """Draw ``(n_paths, n_sessions)`` row indices in contiguous joint blocks."""
    np = _numpy()
    observations = positive_int(n_observations, "n_observations", minimum=2)
    block = positive_int(block_length, "block_length", minimum=1)
    paths = positive_int(n_paths, "n_paths", minimum=1)
    sessions = positive_int(n_sessions, "n_sessions", minimum=1)
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ResearchInputError("seed must be an explicit non-negative integer")
    if block > observations:
        raise ResearchInputError("block_length must not exceed n_observations")
    blocks = int(np.ceil(sessions / block))
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, observations - block + 1, size=(paths, blocks))
    offsets = np.arange(block)
    return (starts[:, :, None] + offsets[None, None, :]).reshape(paths, -1)[:, :sessions]


def resample_joint_returns(returns_by_symbol: Mapping[str, Sequence[float]], indices: Any) -> dict[str, Any]:
    np = _numpy()
    if not isinstance(returns_by_symbol, Mapping) or not returns_by_symbol:
        raise ResearchInputError("returns_by_symbol must be a non-empty mapping")
    panel: dict[str, Any] = {}
    length = None
    for symbol, values in returns_by_symbol.items():
        series = np.asarray(list(values), dtype=np.float64)
        if series.ndim != 1 or series.size < 2:
            raise ResearchInputError(f"{symbol} returns must be a 1-D sequence")
        if not bool(np.all(np.isfinite(series))) or bool(np.any(series <= -1.0)):
            raise ResearchInputError(f"{symbol} returns must be finite and greater than -1")
        if length is None:
            length = series.size
        elif series.size != length:
            raise ResearchInputError("all return series must have the same length")
        panel[symbol] = series
    return {symbol: series[indices] for symbol, series in panel.items()}


def _window_return(np: Any, log_cum: Any, t: int, window: int, column: int) -> Any:
    start = t - window
    if start < 0:
        return None
    return np.exp(log_cum[:, t, column] - log_cum[:, start, column]) - 1.0


def _target_weights(
    np: Any,
    *,
    log_cum: Any,
    closes: Any,
    t: int,
    symbols: Sequence[str],
    policy: Any,
    prior_risk_on: Any,
    cadence: int,
    bucket_b_symbol: str,
    bucket_b_weight: float,
    lambdas: Any,
) -> tuple[Any, Any]:
    """Vectorised target weights for every path at signal index ``t``."""
    pool = policy.momentum_pool
    index = {symbol: i for i, symbol in enumerate(symbols)}
    scores = np.zeros((log_cum.shape[0], len(pool)))
    six_month = {}
    for j, symbol in enumerate(pool):
        column = index[symbol]
        window_returns = [
            _window_return(np, log_cum, t, lookback * cadence, column) for lookback in policy.momentum_lookbacks
        ]
        if any(value is None for value in window_returns):
            raise ResearchInputError("insufficient warmup for momentum lookbacks")
        scores[:, j] = np.mean(np.stack(window_returns, axis=1), axis=1)
        six_month[symbol] = window_returns[policy.momentum_lookbacks.index(6)]
    cash_six = _window_return(np, log_cum, t, 6 * cadence, index[policy.cash_proxy])
    if cash_six is None:
        raise ResearchInputError("insufficient warmup for the six-month cash gate")

    # Match _score_bucket_a: descending score, then ascending symbol.
    pool_symbols = np.broadcast_to(np.asarray(pool), scores.shape)
    order = np.lexsort((pool_symbols, -scores), axis=1)
    selected = order[:, : policy.momentum_slots]
    defensive = np.stack([six_month[pool[j]] < cash_six for j in range(len(pool))], axis=1)
    selected_defensive = np.take_along_axis(defensive, selected, axis=1)
    both_defensive = selected_defensive.all(axis=1)

    spy_column = index["SPY"]
    sma = closes[:, t - policy.sma_window + 1 : t + 1, spy_column].mean(axis=1)
    close = closes[:, t, spy_column]
    risk_on = np.where(
        close > sma * (1.0 + policy.hysteresis_band),
        True,
        np.where(close < sma * (1.0 - policy.hysteresis_band), False, prior_risk_on),
    )

    paths = log_cum.shape[0]
    target = np.zeros((paths, len(symbols)))
    all_defensive = (~risk_on) & both_defensive
    core_total = float(sum(weight for _, weight in policy.core_equity))
    target[~all_defensive & ~risk_on, index[policy.cash_proxy]] += core_total
    for symbol, weight in policy.core_equity:
        target[~all_defensive & risk_on, index[symbol]] += float(weight)
    target[~all_defensive, index[policy.gold_symbol]] += float(policy.gold_weight)
    slot_weight = float(policy.momentum_weight) / float(policy.momentum_slots)
    for slot in range(policy.momentum_slots):
        chosen = selected[:, slot]
        flags = selected_defensive[:, slot]
        for j, symbol in enumerate(pool):
            mask = (~all_defensive) & (chosen == j) & ~flags
            target[mask, index[symbol]] += slot_weight
            mask_cash = (~all_defensive) & (chosen == j) & flags
            target[mask_cash, index[policy.cash_proxy]] += slot_weight
    target[all_defensive, index[policy.cash_proxy]] = float(policy.all_defensive_cash_weight)
    target[all_defensive, index[policy.gold_symbol]] = float(policy.all_defensive_gold_weight)

    if bucket_b_weight > 0.0:
        target = target * (1.0 - bucket_b_weight)
        target[:, index[bucket_b_symbol]] += bucket_b_weight
    base = target[None, :, :]
    scaled = lambdas[:, None, None] * base
    scaled[:, :, index[policy.cash_proxy]] += (1.0 - lambdas)[:, None]
    return scaled, risk_on


def _tax_setup(np: Any, symbols: Sequence[str], tax: TaxAssumption | None) -> tuple[Any, float, float]:
    if tax is None:
        return np.zeros(len(symbols)), 0.0, 0.0
    yields = np.array([float(tax.dividend_yields.get(symbol, 0.0)) / 252.0 for symbol in symbols])
    return yields, float(tax.dividend_withholding_rate), float(tax.capital_gains_rate)


def _apply_year_tax(
    np: Any,
    *,
    equity: Any,
    year_start: Any,
    dividend_net: Any,
    capital_gains_rate: float,
) -> Any:
    gain = equity - year_start
    taxable = np.maximum(0.0, gain - dividend_net)
    return equity - capital_gains_rate * taxable


def simulate_v2_portfolio(
    returns_by_symbol: Mapping[str, Sequence[float]],
    indices: Any,
    *,
    lambdas: Iterable[float] = (1.0,),
    bucket_b_symbol: str = "SCHD",
    bucket_b_weight: float = 0.0,
    cadence: int = DEFAULT_CADENCE,
    warmup_sessions: int = 252,
    cost_bps: float = 15.0,
    seed: int | None = None,
    block_length: int | None = None,
    policy: Any | None = None,
    tax: TaxAssumption | None = None,
) -> V2BootstrapResult:
    """Re-run the V2 regime rules on every resampled path and return path stats."""
    np = _numpy()
    if policy is None:
        raise ResearchInputError("policy is required; pass a quant_platform_kit.risk.v2_regime policy object")
    cfg = policy
    bucket_b = float(bucket_b_weight)
    symbols = tuple(
        dict.fromkeys(
            (
                *(symbol for symbol, _ in cfg.core_equity),
                cfg.gold_symbol,
                *cfg.momentum_pool,
                cfg.cash_proxy,
                *((bucket_b_symbol,) if bucket_b > 0.0 else ()),
            )
        )
    )
    if "SPY" not in symbols:
        raise ResearchInputError("the SPY regime gate requires a SPY series")
    panel = resample_joint_returns(returns_by_symbol, indices)
    missing = [s for s in symbols if s not in panel]
    if missing:
        raise ResearchInputError(f"missing joint return series: {missing}")
    matrices = np.stack([panel[s] for s in symbols], axis=2)
    if not bool(np.all(np.isfinite(matrices))) or bool(np.any(matrices <= -1.0)):
        raise ResearchInputError("resampled returns must be finite and greater than -1")
    lambda_values = tuple(float(v) for v in lambdas)
    if not lambda_values or any(not (0.0 <= v <= 1.0) for v in lambda_values):
        raise ResearchInputError("lambdas must be a non-empty sequence inside [0, 1]")
    if not 0.0 <= bucket_b < 1.0:
        raise ResearchInputError("bucket_b_weight must lie in [0, 1)")

    paths, sessions, _ = matrices.shape
    if warmup_sessions < max(cfg.momentum_lookbacks) * cadence:
        raise ResearchInputError("warmup_sessions is too short for the momentum lookbacks")
    if warmup_sessions < cfg.sma_window:
        raise ResearchInputError("warmup_sessions is too short for the SMA window")
    if sessions <= warmup_sessions + 1:
        raise ResearchInputError("path_sessions must include an invested session after warmup")
    log_cum = np.cumsum(np.log1p(matrices), axis=1)
    closes = np.exp(log_cum)
    cost = float(cost_bps) / 10_000.0
    lambda_array = np.asarray(lambda_values, dtype=np.float64)
    dividend_yields, withholding, capital_gains = _tax_setup(np, symbols, tax)
    realization = int(tax.realization_sessions) if tax is not None else 252

    weights = np.zeros((len(lambda_values), paths, len(symbols)))
    equity = np.ones((len(lambda_values), paths))
    peak = np.ones_like(equity)
    max_drawdown = np.zeros_like(equity)
    year_start = np.ones_like(equity)
    dividend_net = np.zeros_like(equity)
    prior_risk_on = np.zeros(paths, dtype=bool)

    for t in range(1, sessions):
        gross = np.einsum("lps,ps->lp", weights, matrices[:, t, :])
        growth = gross
        if tax is not None:
            dividend = np.einsum("lps,s->lp", weights, dividend_yields)
            growth = gross - withholding * dividend
            dividend_net += dividend * (1.0 - withholding) * equity
        equity *= 1.0 + growth
        weights = weights * (1.0 + matrices[:, t, :])[None, :, :] / (1.0 + gross)[:, :, None]
        if t >= warmup_sessions and (t - warmup_sessions) % cadence == 0:
            target, risk_on = _target_weights(
                np,
                log_cum=log_cum,
                closes=closes,
                t=t,
                symbols=symbols,
                policy=cfg,
                prior_risk_on=prior_risk_on,
                cadence=cadence,
                bucket_b_symbol=bucket_b_symbol,
                bucket_b_weight=bucket_b,
                lambdas=lambda_array,
            )
            turnover = np.abs(target - weights).sum(axis=2)
            equity *= 1.0 - cost * turnover
            weights = target
            prior_risk_on = risk_on
        if tax is not None and t > warmup_sessions and (t - warmup_sessions) % realization == 0:
            equity = _apply_year_tax(
                np,
                equity=equity,
                year_start=year_start,
                dividend_net=dividend_net,
                capital_gains_rate=capital_gains,
            )
            year_start = equity.copy()
            dividend_net = np.zeros_like(equity)
        peak = np.maximum(peak, equity)
        max_drawdown = np.minimum(max_drawdown, equity / peak - 1.0)

    # The first target is installed after session ``warmup_sessions``, so its
    # returns start on the following session.
    invested = sessions - warmup_sessions - 1
    cagr = np.where(equity > 0.0, equity ** (252.0 / invested) - 1.0, np.nan)
    status = STATUS_COMPUTED if bool(np.all(np.isfinite(cagr))) else STATUS_UNCOMPUTABLE
    return V2BootstrapResult(
        status=status,
        method=METHOD,
        seed=int(seed) if seed is not None else -1,
        block_length=int(block_length) if block_length is not None else -1,
        n_paths=paths,
        path_sessions=sessions,
        warmup_sessions=warmup_sessions,
        cadence=cadence,
        lambdas=lambda_values,
        max_drawdown=max_drawdown,
        cagr=cagr,
    )


def simulate_fixed_weight_portfolio(
    returns_by_symbol: Mapping[str, Sequence[float]],
    indices: Any,
    *,
    lambdas: Iterable[float] = (1.0,),
    risk_symbol: str = "QQQ",
    cash_symbol: str = "SHY",
    cadence: int = DEFAULT_CADENCE,
    warmup_sessions: int = 252,
    cost_bps: float = 15.0,
    seed: int | None = None,
    block_length: int | None = None,
    tax: TaxAssumption | None = None,
) -> V2BootstrapResult:
    """Passive ``lambda * risk_symbol + (1 - lambda) * cash_symbol`` comparator."""
    np = _numpy()
    panel = resample_joint_returns(returns_by_symbol, indices)
    missing = [s for s in (risk_symbol, cash_symbol) if s not in panel]
    if missing:
        raise ResearchInputError(f"missing joint return series: {missing}")
    symbols = (risk_symbol, cash_symbol)
    matrices = np.stack([panel[s] for s in symbols], axis=2)
    lambda_values = tuple(float(v) for v in lambdas)
    if not lambda_values or any(not (0.0 <= v <= 1.0) for v in lambda_values):
        raise ResearchInputError("lambdas must be a non-empty sequence inside [0, 1]")
    paths, sessions, _ = matrices.shape
    if sessions <= warmup_sessions + 1:
        raise ResearchInputError("path_sessions must include an invested session after warmup")
    cost = float(cost_bps) / 10_000.0
    lambda_array = np.asarray(lambda_values, dtype=np.float64)
    dividend_yields, withholding, capital_gains = _tax_setup(np, symbols, tax)
    realization = int(tax.realization_sessions) if tax is not None else 252

    weights = np.zeros((len(lambda_values), paths, 2))
    equity = np.ones((len(lambda_values), paths))
    peak = np.ones_like(equity)
    max_drawdown = np.zeros_like(equity)
    year_start = np.ones_like(equity)
    dividend_net = np.zeros_like(equity)

    for t in range(1, sessions):
        gross = np.einsum("lps,ps->lp", weights, matrices[:, t, :])
        growth = gross
        if tax is not None:
            dividend = np.einsum("lps,s->lp", weights, dividend_yields)
            growth = gross - withholding * dividend
            dividend_net += dividend * (1.0 - withholding) * equity
        equity *= 1.0 + growth
        weights = weights * (1.0 + matrices[:, t, :])[None, :, :] / (1.0 + gross)[:, :, None]
        if t >= warmup_sessions and (t - warmup_sessions) % cadence == 0:
            target = np.stack(
                [
                    np.full((paths,), 1.0, dtype=np.float64) * lambda_array[:, None],
                    np.full((paths,), 1.0, dtype=np.float64) * (1.0 - lambda_array)[:, None],
                ],
                axis=2,
            )
            turnover = np.abs(target - weights).sum(axis=2)
            equity *= 1.0 - cost * turnover
            weights = target
        if tax is not None and t > warmup_sessions and (t - warmup_sessions) % realization == 0:
            equity = _apply_year_tax(
                np,
                equity=equity,
                year_start=year_start,
                dividend_net=dividend_net,
                capital_gains_rate=capital_gains,
            )
            year_start = equity.copy()
            dividend_net = np.zeros_like(equity)
        peak = np.maximum(peak, equity)
        max_drawdown = np.minimum(max_drawdown, equity / peak - 1.0)

    # The first target is installed after session ``warmup_sessions``, so its
    # returns start on the following session.
    invested = sessions - warmup_sessions - 1
    cagr = np.where(equity > 0.0, equity ** (252.0 / invested) - 1.0, np.nan)
    status = STATUS_COMPUTED if bool(np.all(np.isfinite(cagr))) else STATUS_UNCOMPUTABLE
    return V2BootstrapResult(
        status=status,
        method="joint_underlying_fixed_weight_bootstrap",
        seed=int(seed) if seed is not None else -1,
        block_length=int(block_length) if block_length is not None else -1,
        n_paths=paths,
        path_sessions=sessions,
        warmup_sessions=warmup_sessions,
        cadence=cadence,
        lambdas=lambda_values,
        max_drawdown=max_drawdown,
        cagr=cagr,
    )


__all__ = (
    "METHOD",
    "TaxAssumption",
    "V2BootstrapResult",
    "joint_block_indices",
    "resample_joint_returns",
    "simulate_fixed_weight_portfolio",
    "simulate_v2_portfolio",
)
