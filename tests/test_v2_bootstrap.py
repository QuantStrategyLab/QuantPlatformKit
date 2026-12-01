from __future__ import annotations

import numpy as np
import pytest

from quant_platform_kit.research_stats.v2_bootstrap import (
    TaxAssumption,
    joint_block_indices,
    resample_joint_returns,
    simulate_fixed_weight_portfolio,
    simulate_v2_portfolio,
    _target_weights,
)
from quant_platform_kit.research_stats._validation import ResearchInputError
from quant_platform_kit.risk.v2_regime import (
    V2RegimePolicy,
    compute_v2_bucket_a_target_weights,
    compute_v2_portfolio_target_weights,
)

SYMBOLS = ("QLD", "QQQ", "GLD", "SPY", "XLK", "IEF", "SHY", "SCHD")


def _panel(length: int = 400) -> dict[str, list[float]]:
    rng = np.random.default_rng(11)
    drift = {"SPY": 0.0005, "QQQ": 0.0007, "QLD": 0.0012, "XLK": 0.0006, "IEF": 0.0002, "GLD": 0.0002, "SHY": 0.0001, "SCHD": 0.0004}
    return {symbol: list(rng.normal(drift[symbol], 0.006, length)) for symbol in SYMBOLS}


def _single_path_panel(length: int = 400) -> dict[str, list[float]]:
    t = np.arange(length)
    return {
        "SPY": list(0.0006 + 0.004 * np.sin(t / 9.0)),
        "QQQ": list(0.0008 + 0.006 * np.sin(t / 7.0)),
        "QLD": list(0.0016 + 0.012 * np.sin(t / 7.0)),
        "XLK": list(0.0007 + 0.005 * np.cos(t / 8.0)),
        "IEF": list(0.0002 + 0.002 * np.sin(t / 11.0)),
        "GLD": list(0.0001 + 0.003 * np.cos(t / 13.0)),
        "SHY": list(np.full(length, 0.0001)),
        "SCHD": list(0.0005 + 0.004 * np.sin(t / 10.0)),
    }


def test_joint_block_indices_are_deterministic_and_shared_across_assets() -> None:
    first = joint_block_indices(500, block_length=63, n_paths=4, n_sessions=200, seed=7)
    second = joint_block_indices(500, block_length=63, n_paths=4, n_sessions=200, seed=7)
    assert np.array_equal(first, second)
    assert first.shape == (4, 200)
    assert first.min() >= 0 and first.max() < 500
    assert not np.array_equal(first, joint_block_indices(500, block_length=63, n_paths=4, n_sessions=200, seed=8))

    panel = {"A": list(range(500)), "B": list(range(1000, 1500))}
    resampled = resample_joint_returns(panel, first)
    assert np.array_equal(resampled["A"], np.asarray(panel["A"])[first])
    assert np.array_equal(resampled["B"], np.asarray(panel["B"])[first])


def test_vectorised_target_weights_match_v2_regime() -> None:
    panel = _single_path_panel()
    matrices = np.stack([np.asarray(panel[s]) for s in SYMBOLS], axis=1)[None, :, :]
    log_cum = np.cumsum(np.log1p(matrices), axis=1)
    closes = np.exp(log_cum)
    t = 330
    cadence = 21
    weights, risk_on = _target_weights(
        np,
        log_cum=log_cum,
        closes=closes,
        t=t,
        symbols=SYMBOLS,
        policy=V2RegimePolicy(),
        prior_risk_on=np.zeros(1, dtype=bool),
        cadence=cadence,
        bucket_b_symbol="SCHD",
        bucket_b_weight=0.30,
        lambdas=np.asarray([1.0]),
    )
    monthly = {}
    for symbol in SYMBOLS:
        series = matrices[0, : t + 1, SYMBOLS.index(symbol)]
        monthly[symbol] = [
            float(np.prod(1.0 + series[-k * cadence : -((k - 1) * cadence) or None]) - 1.0) for k in range(12, 0, -1)
        ]
    bucket_a = compute_v2_bucket_a_target_weights(
        monthly_total_returns=monthly,
        spy_daily_closes=closes[0, : t + 1, SYMBOLS.index("SPY")].tolist(),
        prior_regime_risk_on=False,
    )
    assert bucket_a.is_valid
    portfolio = compute_v2_portfolio_target_weights(bucket_a=bucket_a, bucket_b_symbol="SCHD", bucket_b_weight=0.30)
    assert bool(risk_on[0]) == bucket_a.regime_risk_on
    for i, symbol in enumerate(SYMBOLS):
        assert weights[0, 0, i] == pytest.approx(portfolio.target_weights.get(symbol, 0.0), abs=1e-12)


def test_momentum_tie_break_matches_the_reference_composer() -> None:
    length = 400
    panel = {symbol: [0.001] * length for symbol in SYMBOLS}
    panel["SHY"] = [0.0001] * length
    matrices = np.stack([np.asarray(panel[s]) for s in SYMBOLS], axis=1)[None, :, :]
    log_cum = np.cumsum(np.log1p(matrices), axis=1)
    closes = np.exp(log_cum)
    t = 330
    weights, risk_on = _target_weights(
        np,
        log_cum=log_cum,
        closes=closes,
        t=t,
        symbols=SYMBOLS,
        policy=V2RegimePolicy(),
        prior_risk_on=np.zeros(1, dtype=bool),
        cadence=21,
        bucket_b_symbol="SCHD",
        bucket_b_weight=0.30,
        lambdas=np.asarray([1.0]),
    )
    monthly = {}
    for symbol in SYMBOLS:
        series = matrices[0, : t + 1, SYMBOLS.index(symbol)]
        monthly[symbol] = [
            float(np.prod(1.0 + series[-k * 21 : -((k - 1) * 21) or None]) - 1.0) for k in range(12, 0, -1)
        ]
    bucket_a = compute_v2_bucket_a_target_weights(
        monthly_total_returns=monthly,
        spy_daily_closes=closes[0, : t + 1, SYMBOLS.index("SPY")].tolist(),
        prior_regime_risk_on=False,
    )
    assert bucket_a.is_valid
    # Equal scores must resolve by symbol, as in v2_regime._score_bucket_a.
    assert set(bucket_a.selected_slots) == {"GLD", "IEF"}
    portfolio = compute_v2_portfolio_target_weights(bucket_a=bucket_a, bucket_b_symbol="SCHD", bucket_b_weight=0.30)
    assert bool(risk_on[0]) == bucket_a.regime_risk_on
    for i, symbol in enumerate(SYMBOLS):
        assert weights[0, 0, i] == pytest.approx(portfolio.target_weights.get(symbol, 0.0), abs=1e-12)


def test_short_post_warmup_window_is_accepted() -> None:
    returns = {symbol: [0.001] * 280 for symbol in SYMBOLS}
    returns["SHY"] = [0.0001] * 280
    indices = np.tile(np.arange(280), (1, 1))
    result = simulate_v2_portfolio(
        returns,
        indices,
        lambdas=(0.5,),
        bucket_b_weight=0.30,
        warmup_sessions=252,
        seed=1,
        block_length=63,
        policy=V2RegimePolicy(),
    )
    assert result.status == "COMPUTED"
    assert result.cagr.shape == (1, 1)


def test_cagr_counts_only_sessions_that_earn_returns() -> None:
    returns = {symbol: [0.001] * 254 for symbol in SYMBOLS}
    indices = np.tile(np.arange(254), (1, 1))
    result = simulate_v2_portfolio(
        returns,
        indices,
        lambdas=(1.0,),
        bucket_b_weight=0.0,
        warmup_sessions=252,
        seed=1,
        block_length=63,
        cost_bps=0.0,
        policy=V2RegimePolicy(),
    )
    # The target is installed after session 252 and earns only session 253.
    assert result.cagr[0, 0] == pytest.approx(1.001**252 - 1.0, rel=1e-12)


def test_summary_labels_the_requested_quantile() -> None:
    returns = {symbol: [0.001] * 300 for symbol in SYMBOLS}
    indices = np.tile(np.arange(300), (2, 1))
    result = simulate_v2_portfolio(
        returns,
        indices,
        lambdas=(0.5,),
        bucket_b_weight=0.0,
        warmup_sessions=252,
        seed=1,
        block_length=63,
        cost_bps=0.0,
        policy=V2RegimePolicy(),
    )
    summary = result.summary(quantile=0.50)
    assert "p50_abs_max_drawdown" in summary
    assert "p80_abs_max_drawdown" not in summary


def test_all_defensive_branch_holds_eighty_cash_twenty_gold() -> None:
    length = 420
    panel = _single_path_panel(length)
    # SPY below its 200-day mean and every pool asset underperforming SHY.
    panel["SPY"] = list(np.full(length, -0.001))
    for symbol in ("QQQ", "QLD", "XLK", "IEF", "GLD", "SCHD"):
        panel[symbol] = list(np.full(length, -0.0005))
    panel["SHY"] = list(np.full(length, 0.0004))
    matrices = np.stack([np.asarray(panel[s]) for s in SYMBOLS], axis=1)[None, :, :]
    log_cum = np.cumsum(np.log1p(matrices), axis=1)
    closes = np.exp(log_cum)
    weights, risk_on = _target_weights(
        np,
        log_cum=log_cum,
        closes=closes,
        t=400,
        symbols=SYMBOLS,
        policy=V2RegimePolicy(),
        prior_risk_on=np.zeros(1, dtype=bool),
        cadence=21,
        bucket_b_symbol="SCHD",
        bucket_b_weight=0.0,
        lambdas=np.asarray([1.0]),
    )
    assert not bool(risk_on[0])
    assert weights[0, 0, SYMBOLS.index("SHY")] == pytest.approx(0.80)
    assert weights[0, 0, SYMBOLS.index("GLD")] == pytest.approx(0.20)


def test_simulation_reports_zero_drawdown_for_a_monotone_path() -> None:
    returns = {symbol: [0.001] * 700 for symbol in SYMBOLS}
    indices = np.tile(np.arange(700), (3, 1))
    result = simulate_v2_portfolio(
        returns,
        indices,
        lambdas=(0.5,),
        bucket_b_weight=0.0,
        warmup_sessions=300,
        seed=1,
        block_length=63,
        cost_bps=0.0,
        policy=V2RegimePolicy(),
    )
    assert result.status == "COMPUTED"
    assert np.allclose(result.max_drawdown, 0.0)
    assert np.all(result.cagr > 0.0)


def test_tax_assumption_lowers_cagr() -> None:
    returns = _panel(700)
    indices = np.tile(np.arange(700), (2, 1))
    plain = simulate_v2_portfolio(
        returns,
        indices,
        lambdas=(1.0,),
        bucket_b_weight=0.30,
        warmup_sessions=300,
        seed=1,
        block_length=63,
        policy=V2RegimePolicy(),
    )
    taxed = simulate_v2_portfolio(
        returns,
        indices,
        lambdas=(1.0,),
        bucket_b_weight=0.30,
        warmup_sessions=300,
        seed=1,
        block_length=63,
        tax=TaxAssumption({"SPY": 0.013, "SCHD": 0.035, "SHY": 0.04, "GLD": 0.0}, 0.30, 0.20),
        policy=V2RegimePolicy(),
    )
    assert np.median(taxed.cagr) < np.median(plain.cagr)


def test_fixed_weight_comparator_tracks_the_lambda_split() -> None:
    returns = {"QQQ": [0.001] * 400, "SHY": [0.0001] * 400}
    indices = np.tile(np.arange(400), (2, 1))
    result = simulate_fixed_weight_portfolio(
        returns, indices, lambdas=(0.6,), warmup_sessions=300, seed=1, block_length=63
    )
    assert result.status == "COMPUTED"
    assert result.cagr.shape == (1, 2)
    assert np.all(result.cagr > 0.0)


def test_invalid_inputs_fail_closed() -> None:
    with pytest.raises(ResearchInputError):
        joint_block_indices(100, block_length=101, n_paths=1, n_sessions=10, seed=1)
    returns = _panel(400)
    indices = np.tile(np.arange(400), (1, 1))
    with pytest.raises(ResearchInputError):
        simulate_v2_portfolio(returns, indices, lambdas=(1.5,), warmup_sessions=300, policy=V2RegimePolicy())
    with pytest.raises(ResearchInputError):
        simulate_v2_portfolio(
            {k: v for k, v in returns.items() if k != "SPY"},
            indices,
            lambdas=(1.0,),
            warmup_sessions=300,
            policy=V2RegimePolicy(),
        )
