"""Portfolio-level evidence harness for V2 research.

The harness is intentionally narrow: it consumes a daily total-return series for
a portfolio and a benchmark, plus the target weights and equity betas used for
the period, and returns drawdown, risk, exposure, concentration, and a
volatility-matched benchmark comparison. It never fetches prices, connects to a
broker, places an order, or mutates a runtime switch.

Definitions are fixed so that two reports can be compared:

- ``max_drawdown`` is the minimum of ``nav / running_peak - 1`` on the daily
  index, so it is non-positive.
- ``cagr`` uses the calendar span between the first and last observation.
- ``annualized_volatility`` is the sample standard deviation of daily returns
  times ``sqrt(252)``.
- The matched benchmark scales benchmark daily returns by
  ``portfolio_volatility / benchmark_volatility``; it is a research reference,
  not an investable portfolio.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
import math

TRADING_DAYS_PER_YEAR = 252.0
DAYS_PER_YEAR = 365.25
DEFAULT_MIN_OBSERVATIONS = 60
_WEIGHT_TOLERANCE = 1e-9


class PortfolioEvidenceError(ValueError):
    """Raised when the evidence inputs violate the documented contract."""


@dataclass(frozen=True)
class PortfolioEvidenceReport:
    """Portfolio and matched-benchmark evidence for one evaluation window."""

    benchmark_name: str
    observations: int
    start_date: date
    end_date: date
    years: float
    total_return: float
    cagr: float
    annualized_volatility: float
    sharpe: float | None
    max_drawdown: float
    effective_equity_exposure: float
    hhi: float
    effective_holdings: float
    top1_weight: float
    top3_weight: float
    benchmark_cagr: float
    benchmark_volatility: float
    benchmark_max_drawdown: float
    matched_cagr: float
    matched_volatility: float
    matched_max_drawdown: float
    excess_cagr: float
    information_ratio: float | None

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-serializable report for artifacts and ledgers."""
        return {
            "benchmark_name": self.benchmark_name,
            "observations": self.observations,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "years": self.years,
            "total_return": self.total_return,
            "cagr": self.cagr,
            "annualized_volatility": self.annualized_volatility,
            "sharpe": self.sharpe,
            "max_drawdown": self.max_drawdown,
            "effective_equity_exposure": self.effective_equity_exposure,
            "hhi": self.hhi,
            "effective_holdings": self.effective_holdings,
            "top1_weight": self.top1_weight,
            "top3_weight": self.top3_weight,
            "benchmark_cagr": self.benchmark_cagr,
            "benchmark_volatility": self.benchmark_volatility,
            "benchmark_max_drawdown": self.benchmark_max_drawdown,
            "matched_cagr": self.matched_cagr,
            "matched_volatility": self.matched_volatility,
            "matched_max_drawdown": self.matched_max_drawdown,
            "excess_cagr": self.excess_cagr,
            "information_ratio": self.information_ratio,
        }


def _validate_dates(dates: Sequence[date]) -> None:
    if len(dates) < 2:
        raise PortfolioEvidenceError("at least two dates are required")
    previous: date | None = None
    for value in dates:
        if not isinstance(value, date):
            raise PortfolioEvidenceError("dates must contain date objects")
        if previous is not None and value <= previous:
            raise PortfolioEvidenceError("dates must be strictly increasing")
        previous = value


def _validate_returns(values: Sequence[float], label: str) -> None:
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PortfolioEvidenceError(f"{label} must contain numbers")
        number = float(value)
        if not math.isfinite(number):
            raise PortfolioEvidenceError(f"{label} must be finite")
        if number <= -1.0:
            raise PortfolioEvidenceError(f"{label} must be greater than -100%")


def _validate_weights(weights: Mapping[str, float]) -> None:
    if not weights:
        raise PortfolioEvidenceError("weights must not be empty")
    total = 0.0
    for symbol, weight in weights.items():
        if not isinstance(symbol, str) or not symbol or symbol != symbol.strip():
            raise PortfolioEvidenceError("weight symbols must be non-empty strings")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise PortfolioEvidenceError(f"weight for {symbol} must be a number")
        number = float(weight)
        if not math.isfinite(number) or number < 0.0:
            raise PortfolioEvidenceError(f"weight for {symbol} must be finite and non-negative")
        total += number
    if not math.isclose(total, 1.0, abs_tol=_WEIGHT_TOLERANCE):
        raise PortfolioEvidenceError("weights must sum to 1.0")


def _validate_betas(weights: Mapping[str, float], betas: Mapping[str, float]) -> None:
    missing = sorted(set(weights) - set(betas))
    if missing:
        raise PortfolioEvidenceError(f"equity betas missing for {missing}")
    for symbol in weights:
        beta = betas[symbol]
        if isinstance(beta, bool) or not isinstance(beta, (int, float)):
            raise PortfolioEvidenceError(f"beta for {symbol} must be a number")
        number = float(beta)
        if not math.isfinite(number) or number < 0.0:
            raise PortfolioEvidenceError(f"beta for {symbol} must be finite and non-negative")


def _nav_index(returns: Sequence[float]) -> list[float]:
    nav = 1.0
    curve: list[float] = [nav]
    for value in returns:
        nav *= 1.0 + float(value)
        curve.append(nav)
    return curve


def _max_drawdown(curve: Sequence[float]) -> float:
    peak = curve[0]
    worst = 0.0
    for value in curve:
        if value > peak:
            peak = value
        drawdown = value / peak - 1.0
        if drawdown < worst:
            worst = drawdown
    return worst


def _annualized_volatility(returns: Sequence[float]) -> float:
    count = len(returns)
    if count < 2:
        return 0.0
    first = float(returns[0])
    if all(float(value) == first for value in returns):
        return 0.0
    mean = math.fsum(float(value) for value in returns) / count
    variance = math.fsum((float(value) - mean) ** 2 for value in returns) / (count - 1)
    return math.sqrt(variance) * math.sqrt(TRADING_DAYS_PER_YEAR)


def _cagr(curve: Sequence[float], years: float) -> float:
    if years <= 0.0:
        raise PortfolioEvidenceError("observation span must be positive")
    return float(curve[-1]) ** (1.0 / years) - 1.0


def _concentration(weights: Mapping[str, float]) -> tuple[float, float, float, float]:
    values = sorted((float(weight) for weight in weights.values()), reverse=True)
    hhi = math.fsum(value * value for value in values)
    return hhi, 1.0 / hhi, values[0], math.fsum(values[:3])


def evaluate_portfolio_evidence(
    *,
    dates: Sequence[date],
    portfolio_returns: Sequence[float],
    benchmark_returns: Sequence[float],
    benchmark_name: str,
    weights: Mapping[str, float],
    equity_betas: Mapping[str, float],
    risk_free_rate: float = 0.0,
    min_observations: int = DEFAULT_MIN_OBSERVATIONS,
) -> PortfolioEvidenceReport:
    """Evaluate one portfolio window against a volatility-matched benchmark.

    ``portfolio_returns`` and ``benchmark_returns`` must be daily total returns
    aligned to ``dates``. ``weights`` and ``equity_betas`` describe the target
    composition used for the window; ``sum(weight * beta)`` is the effective
    equity exposure. The matched benchmark scales benchmark returns to the
    portfolio's realized volatility.
    """
    _validate_dates(dates)
    if len(portfolio_returns) != len(dates) or len(benchmark_returns) != len(dates):
        raise PortfolioEvidenceError("dates, portfolio returns, and benchmark returns must align")
    if len(dates) < min_observations:
        raise PortfolioEvidenceError(f"at least {min_observations} observations are required")
    if not isinstance(benchmark_name, str) or not benchmark_name:
        raise PortfolioEvidenceError("benchmark_name must be a non-empty string")
    if isinstance(risk_free_rate, bool) or not isinstance(risk_free_rate, (int, float)):
        raise PortfolioEvidenceError("risk_free_rate must be a number")
    risk_free = float(risk_free_rate)
    if not math.isfinite(risk_free):
        raise PortfolioEvidenceError("risk_free_rate must be finite")

    _validate_returns(portfolio_returns, "portfolio_returns")
    _validate_returns(benchmark_returns, "benchmark_returns")
    _validate_weights(weights)
    _validate_betas(weights, equity_betas)

    years = (dates[-1] - dates[0]).days / DAYS_PER_YEAR
    portfolio_curve = _nav_index(portfolio_returns)
    benchmark_curve = _nav_index(benchmark_returns)
    portfolio_volatility = _annualized_volatility(portfolio_returns)
    benchmark_volatility = _annualized_volatility(benchmark_returns)
    if benchmark_volatility <= 0.0:
        raise PortfolioEvidenceError("benchmark volatility must be positive to match risk")

    portfolio_cagr = _cagr(portfolio_curve, years)
    benchmark_cagr = _cagr(benchmark_curve, years)
    scale = portfolio_volatility / benchmark_volatility
    matched_returns = [float(value) * scale for value in benchmark_returns]
    _validate_returns(matched_returns, "matched_benchmark_returns")
    matched_curve = _nav_index(matched_returns)
    matched_cagr = _cagr(matched_curve, years)

    differences = [float(left) - right for left, right in zip(portfolio_returns, matched_returns, strict=True)]
    difference_mean = math.fsum(differences) / len(differences)
    first_difference = differences[0]
    if all(value == first_difference for value in differences):
        difference_std = 0.0
    else:
        difference_variance = math.fsum((value - difference_mean) ** 2 for value in differences) / (
            len(differences) - 1
        )
        difference_std = math.sqrt(difference_variance)
    information_ratio = (
        difference_mean / difference_std * math.sqrt(TRADING_DAYS_PER_YEAR) if difference_std > 0.0 else None
    )

    hhi, effective_holdings, top1, top3 = _concentration(weights)
    effective_equity_exposure = math.fsum(float(weight) * float(equity_betas[symbol]) for symbol, weight in weights.items())

    return PortfolioEvidenceReport(
        benchmark_name=benchmark_name,
        observations=len(dates),
        start_date=dates[0],
        end_date=dates[-1],
        years=years,
        total_return=portfolio_curve[-1] - 1.0,
        cagr=portfolio_cagr,
        annualized_volatility=portfolio_volatility,
        sharpe=(portfolio_cagr - risk_free) / portfolio_volatility if portfolio_volatility > 0.0 else None,
        max_drawdown=_max_drawdown(portfolio_curve),
        effective_equity_exposure=effective_equity_exposure,
        hhi=hhi,
        effective_holdings=effective_holdings,
        top1_weight=top1,
        top3_weight=top3,
        benchmark_cagr=benchmark_cagr,
        benchmark_volatility=benchmark_volatility,
        benchmark_max_drawdown=_max_drawdown(benchmark_curve),
        matched_cagr=matched_cagr,
        matched_volatility=_annualized_volatility(matched_returns),
        matched_max_drawdown=_max_drawdown(matched_curve),
        excess_cagr=portfolio_cagr - matched_cagr,
        information_ratio=information_ratio,
    )


__all__ = (
    "DEFAULT_MIN_OBSERVATIONS",
    "PortfolioEvidenceError",
    "PortfolioEvidenceReport",
    "evaluate_portfolio_evidence",
)
