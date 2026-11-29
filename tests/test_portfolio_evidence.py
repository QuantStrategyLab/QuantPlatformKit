from __future__ import annotations

from datetime import date, timedelta
import json
import math

import pytest

from quant_platform_kit.risk.portfolio_evidence import (
    PortfolioEvidenceError,
    evaluate_portfolio_evidence,
)

DATES = [date(2025, 1, 1) + timedelta(days=index) for index in range(252)]
WEIGHTS = {"QLD": 0.35, "QQQ": 0.10, "GLD": 0.20, "SHY": 0.35}
BETAS = {"QLD": 2.0, "QQQ": 1.0, "GLD": 0.0, "SHY": 0.0}


def _flat(count: int, value: float = 0.0) -> list[float]:
    return [value] * count


def _evaluate(
    portfolio_returns: list[float],
    benchmark_returns: list[float] | None = None,
    *,
    weights: dict[str, float] | None = None,
    betas: dict[str, float] | None = None,
):
    return evaluate_portfolio_evidence(
        dates=DATES[: len(portfolio_returns)],
        portfolio_returns=portfolio_returns,
        benchmark_returns=benchmark_returns
        if benchmark_returns is not None
        else [0.001 if index % 2 == 0 else -0.001 for index in range(len(portfolio_returns))],
        benchmark_name="SPY",
        weights=weights or WEIGHTS,
        equity_betas=betas or BETAS,
    )


def test_known_max_drawdown() -> None:
    returns = _flat(58) + [0.20, -0.25]
    report = _evaluate(returns)
    assert report.max_drawdown == pytest.approx(-0.25)
    assert report.total_return == pytest.approx(-0.10)


def test_concentration_and_exposure() -> None:
    report = _evaluate(
        _flat(60, 0.001),
        weights={"A": 0.5, "B": 0.3, "C": 0.2},
        betas={"A": 1.0, "B": 1.0, "C": 0.0},
    )
    assert report.hhi == pytest.approx(0.38)
    assert report.effective_holdings == pytest.approx(1 / 0.38)
    assert report.top1_weight == pytest.approx(0.5)
    assert report.top3_weight == pytest.approx(1.0)
    assert report.effective_equity_exposure == pytest.approx(0.8)


def test_effective_equity_exposure_uses_leverage_beta() -> None:
    report = _evaluate(_flat(60, 0.001))
    assert report.effective_equity_exposure == pytest.approx(0.8)


def test_volatility_matched_benchmark_matches_portfolio_volatility() -> None:
    portfolio = [0.01 if index % 2 == 0 else -0.01 for index in range(120)]
    benchmark = [0.005 if index % 2 == 0 else -0.005 for index in range(120)]
    report = _evaluate(portfolio, benchmark)
    assert report.matched_volatility == pytest.approx(report.annualized_volatility, rel=1e-9)
    assert report.benchmark_volatility == pytest.approx(report.annualized_volatility / 2, rel=1e-9)


def test_identical_benchmark_has_no_information_ratio() -> None:
    portfolio = [0.01 if index % 2 == 0 else -0.01 for index in range(120)]
    report = _evaluate(portfolio, portfolio)
    assert report.information_ratio is None
    assert report.excess_cagr == pytest.approx(0.0, abs=1e-12)


def test_report_is_json_serializable() -> None:
    report = _evaluate(_flat(60, 0.001))
    payload = json.loads(json.dumps(report.as_dict()))
    assert payload["start_date"] == "2025-01-01"
    assert payload["benchmark_name"] == "SPY"


def test_mismatched_lengths_are_rejected() -> None:
    with pytest.raises(PortfolioEvidenceError):
        _evaluate(_flat(60), _flat(59))


def test_unsorted_dates_are_rejected() -> None:
    dates = list(DATES[:60])
    dates[10], dates[11] = dates[11], dates[10]
    with pytest.raises(PortfolioEvidenceError):
        evaluate_portfolio_evidence(
            dates=dates,
            portfolio_returns=_flat(60, 0.001),
            benchmark_returns=_flat(60, 0.001),
            benchmark_name="SPY",
            weights=WEIGHTS,
            equity_betas=BETAS,
        )


def test_non_finite_return_is_rejected() -> None:
    returns = _flat(60, 0.001)
    returns[3] = float("nan")
    with pytest.raises(PortfolioEvidenceError):
        _evaluate(returns)


def test_weights_must_sum_to_one() -> None:
    with pytest.raises(PortfolioEvidenceError):
        _evaluate(_flat(60, 0.001), weights={"A": 0.5, "B": 0.4}, betas={"A": 1.0, "B": 1.0})


def test_negative_weight_is_rejected() -> None:
    with pytest.raises(PortfolioEvidenceError):
        _evaluate(_flat(60, 0.001), weights={"A": 1.1, "B": -0.1}, betas={"A": 1.0, "B": 1.0})


def test_missing_beta_is_rejected() -> None:
    with pytest.raises(PortfolioEvidenceError):
        _evaluate(_flat(60, 0.001), betas={"QLD": 2.0})


def test_zero_benchmark_volatility_is_rejected() -> None:
    with pytest.raises(PortfolioEvidenceError):
        _evaluate(_flat(60, 0.001), _flat(60, 0.0))


def test_minimum_observations_is_enforced() -> None:
    with pytest.raises(PortfolioEvidenceError):
        _evaluate(_flat(30, 0.001))


def test_constant_returns_have_no_sharpe() -> None:
    returns = [0.0] * 60
    report = _evaluate(returns)
    assert report.annualized_volatility == pytest.approx(0.0)
    assert report.sharpe is None
    assert math.isclose(report.cagr, 0.0, abs_tol=1e-12)


def test_constant_small_return_has_zero_volatility() -> None:
    returns = [0.000019] * 60
    report = _evaluate(returns)
    assert report.annualized_volatility == 0.0
    assert report.sharpe is None


def test_over_amplified_matched_benchmark_is_rejected() -> None:
    portfolio = [0.2 if index % 2 == 0 else -0.2 for index in range(60)]
    benchmark = [-0.001 if index % 2 == 0 else -0.0011 for index in range(60)]
    with pytest.raises(PortfolioEvidenceError):
        _evaluate(portfolio, benchmark)


def test_constant_benchmark_series_is_rejected_as_zero_volatility() -> None:
    portfolio = [0.01 if index % 2 == 0 else -0.01 for index in range(60)]
    with pytest.raises(PortfolioEvidenceError):
        _evaluate(portfolio, [0.000019] * 60)


def test_constant_tracking_difference_has_no_information_ratio() -> None:
    portfolio = [0.01 if index % 2 == 0 else -0.01 for index in range(120)]
    benchmark = [value - 0.0005 for value in portfolio]
    report = _evaluate(portfolio, benchmark)
    assert report.information_ratio is None
