from __future__ import annotations

import pytest

from quant_platform_kit.risk import (
    BenchmarkDcaResult,
    DcaCashFlowPoint,
    MatchedCashflowDcaReport,
    SmaHysteresisRegimeConfig,
    evaluate_matched_cashflow_dca_benchmark,
    evaluate_sma_hysteresis_regime,
)


def test_matched_cashflow_dca_computes_exact_alpha_and_cost() -> None:
    observations = [
        DcaCashFlowPoint("2026-01-02", 1000.0, {"SPY": 100.0, "QQQ": 200.0}),
        DcaCashFlowPoint("2026-02-02", 500.0, {"SPY": 110.0, "QQQ": 250.0}),
        DcaCashFlowPoint("2026-03-02", 0.0, {"SPY": 121.0, "QQQ": 250.0}),
    ]
    report = evaluate_matched_cashflow_dca_benchmark(
        actual_ending_equity_usd=1900.0,
        observations=observations,
        benchmark_symbols=("SPY", "QQQ"),
        cost_bps_oneway=0.0,
        valuation_session_date="2026-03-02",
    )
    assert isinstance(report, MatchedCashflowDcaReport)
    assert report.valuation_session_date == "2026-03-02"
    assert report.total_deposits_usd == pytest.approx(1500.0)
    assert report.total_withdrawals_usd == pytest.approx(0.0)
    assert report.total_invested_usd == pytest.approx(1500.0)
    assert report.comparable is True
    # SPY shares: 1000/100 + 500/110 = 14.54545... -> *121 = 1760.0
    spy = report.benchmarks["SPY"]
    assert isinstance(spy, BenchmarkDcaResult)
    assert spy.ending_value_usd == pytest.approx(1760.0)
    assert spy.ending_multiple == pytest.approx(1760.0 / 1500.0)
    assert spy.alpha_vs_benchmark_usd == pytest.approx(140.0)
    assert spy.alpha_vs_benchmark_pct == pytest.approx(140.0 / 1760.0)
    assert spy.comparable is True
    # QQQ shares: 1000/200 + 500/250 = 7.0 -> *250 = 1750.0
    qqq = report.benchmarks["QQQ"]
    assert qqq.ending_value_usd == pytest.approx(1750.0)
    assert report.beats_all_benchmarks is True


def test_matched_cashflow_dca_applies_oneway_cost_and_withdrawals() -> None:
    observations = [
        DcaCashFlowPoint("2026-01-02", 1000.0, {"SPY": 100.0}),
        DcaCashFlowPoint("2026-02-02", -200.0, {"SPY": 100.0}),
    ]
    report = evaluate_matched_cashflow_dca_benchmark(
        actual_ending_equity_usd=790.0,
        observations=observations,
        benchmark_symbols=("SPY",),
        cost_bps_oneway=100.0,  # 1%
    )
    # Buy 1000 / 101 = 9.90099 shares; sell 200 / 99 = 2.020202 shares -> 7.880788 shares * 100
    assert report.total_deposits_usd == pytest.approx(1000.0)
    assert report.total_withdrawals_usd == pytest.approx(200.0)
    assert report.total_invested_usd == pytest.approx(800.0)
    assert report.benchmarks["SPY"].ending_value_usd == pytest.approx((1000.0 / 101.0 - 200.0 / 99.0) * 100.0)
    assert report.comparable is True
    assert report.beats_all_benchmarks is True


def test_matched_cashflow_dca_zero_cashflow_is_not_comparable_or_false_win() -> None:
    zero_report = evaluate_matched_cashflow_dca_benchmark(
        actual_ending_equity_usd=100.0,
        observations=[DcaCashFlowPoint("2026-01-02", 0.0, {"SPY": 100.0})],
        benchmark_symbols=("SPY",),
    )
    assert zero_report.comparable is False
    assert zero_report.beats_all_benchmarks is False
    spy = zero_report.benchmarks["SPY"]
    assert spy.ending_value_usd == pytest.approx(0.0)
    assert spy.ending_multiple is None
    assert spy.alpha_vs_benchmark_pct is None
    assert spy.comparable is False

    # Full withdrawal with floating-point rounding dust must zero out and not report a false win
    full_wd = evaluate_matched_cashflow_dca_benchmark(
        actual_ending_equity_usd=1.0,
        observations=[
            DcaCashFlowPoint("2026-01-02", 103.0, {"SPY": 100.0}),
            DcaCashFlowPoint("2026-01-05", 200.0, {"SPY": 100.0}),
            DcaCashFlowPoint("2026-01-06", -303.0, {"SPY": 100.0}),
        ],
        benchmark_symbols=("SPY",),
        cost_bps_oneway=0.0,
    )
    assert full_wd.comparable is False
    assert full_wd.beats_all_benchmarks is False
    assert full_wd.benchmarks["SPY"].ending_value_usd == pytest.approx(0.0)
    assert full_wd.benchmarks["SPY"].alpha_vs_benchmark_pct is None

    # Zero net invested (0.10 + 0.20 - 0.30) after price doubling: ending_multiple is None, still comparable
    zero_net = evaluate_matched_cashflow_dca_benchmark(
        actual_ending_equity_usd=0.35,
        observations=[
            DcaCashFlowPoint("2026-01-02", 0.10, {"SPY": 100.0}),
            DcaCashFlowPoint("2026-01-05", 0.20, {"SPY": 100.0}),
            DcaCashFlowPoint("2026-01-06", -0.30, {"SPY": 200.0}),
        ],
        benchmark_symbols=("SPY",),
        cost_bps_oneway=0.0,
    )
    assert zero_net.total_invested_usd == pytest.approx(0.0)
    assert zero_net.comparable is True
    assert zero_net.benchmarks["SPY"].ending_multiple is None
    assert zero_net.benchmarks["SPY"].ending_value_usd == pytest.approx(0.30)
    assert zero_net.beats_all_benchmarks is True


def test_matched_cashflow_dca_fails_closed_on_bad_inputs() -> None:
    with pytest.raises(ValueError, match="observations must not be empty"):
        evaluate_matched_cashflow_dca_benchmark(actual_ending_equity_usd=1000.0, observations=[])

    with pytest.raises(ValueError, match="missing benchmark price"):
        evaluate_matched_cashflow_dca_benchmark(
            actual_ending_equity_usd=1000.0,
            observations=[DcaCashFlowPoint("2026-01-02", 1000.0, {"SPY": 100.0})],
            benchmark_symbols=("SPY", "QQQ"),
        )

    with pytest.raises(ValueError, match="strictly positive"):
        evaluate_matched_cashflow_dca_benchmark(
            actual_ending_equity_usd=1000.0,
            observations=[DcaCashFlowPoint("2026-01-02", 1000.0, {"SPY": 0.0})],
            benchmark_symbols=("SPY",),
        )

    with pytest.raises(ValueError, match="strictly increasing by session_date"):
        evaluate_matched_cashflow_dca_benchmark(
            actual_ending_equity_usd=1000.0,
            observations=[
                DcaCashFlowPoint("2026-02-02", 0.0, {"SPY": 200.0}),
                DcaCashFlowPoint("2026-01-02", 100.0, {"SPY": 100.0}),
            ],
            benchmark_symbols=("SPY",),
        )

    with pytest.raises(ValueError, match="exceeds available"):
        evaluate_matched_cashflow_dca_benchmark(
            actual_ending_equity_usd=0.0,
            observations=[
                DcaCashFlowPoint("2026-01-02", 100.0, {"SPY": 100.0}),
                DcaCashFlowPoint("2026-02-02", -200.0, {"SPY": 100.0}),
            ],
            benchmark_symbols=("SPY",),
        )

    with pytest.raises(ValueError, match="must match final observation date"):
        evaluate_matched_cashflow_dca_benchmark(
            actual_ending_equity_usd=100.0,
            observations=[DcaCashFlowPoint("2026-01-02", 100.0, {"SPY": 100.0})],
            benchmark_symbols=("SPY",),
            valuation_session_date="2026-01-05",
        )


def test_sma_hysteresis_regime_state_transitions() -> None:
    cfg = SmaHysteresisRegimeConfig(
        sma_window=5,
        hysteresis_band=0.02,
        risk_on_multiplier=1.0,
        risk_off_multiplier=0.0,
    )
    # 4 values of 100 + last close 99 -> SMA = 99.8, lower = 97.804 -> holds prior state
    inside_closes = [100.0, 100.0, 100.0, 100.0, 99.0]
    hold_on = evaluate_sma_hysteresis_regime(closes=inside_closes, prior_risk_on=True, config=cfg)
    assert hold_on.risk_on is True
    assert hold_on.exposure_multiplier == pytest.approx(1.0)
    assert hold_on.reason_code == "INSIDE_HYSTERESIS_HOLD_PRIOR"

    hold_off = evaluate_sma_hysteresis_regime(closes=inside_closes, prior_risk_on=False, config=cfg)
    assert hold_off.risk_on is False
    assert hold_off.exposure_multiplier == pytest.approx(0.0)
    assert hold_off.reason_code == "INSIDE_HYSTERESIS_HOLD_PRIOR"

    # Break below -2% band -> switches risk_on to False
    bear_closes = [100.0, 100.0, 100.0, 100.0, 95.0]
    switched_off = evaluate_sma_hysteresis_regime(closes=bear_closes, prior_risk_on=True, config=cfg)
    assert switched_off.risk_on is False
    assert switched_off.exposure_multiplier == pytest.approx(0.0)
    assert switched_off.reason_code == "BELOW_LOWER_SMA_BAND"

    # Break above +2% band -> restores risk_on to True
    bull_closes = [100.0, 100.0, 100.0, 100.0, 105.0]
    switched_on = evaluate_sma_hysteresis_regime(closes=bull_closes, prior_risk_on=False, config=cfg)
    assert switched_on.risk_on is True
    assert switched_on.exposure_multiplier == pytest.approx(1.0)
    assert switched_on.reason_code == "ABOVE_UPPER_SMA_BAND"


def test_sma_hysteresis_regime_enforces_multiplier_cap_and_fail_closed() -> None:
    with pytest.raises(ValueError, match="<= 1.0"):
        SmaHysteresisRegimeConfig(risk_on_multiplier=1.25)

    with pytest.raises(ValueError, match="integer >= 2"):
        SmaHysteresisRegimeConfig(sma_window=200.0)  # type: ignore[arg-type]

    short_dec = evaluate_sma_hysteresis_regime(
        closes=[100.0, 101.0],
        prior_risk_on=True,
        config=SmaHysteresisRegimeConfig(sma_window=5, risk_off_multiplier=0.25),
    )
    assert short_dec.risk_on is False
    assert short_dec.is_valid is False
    assert short_dec.exposure_multiplier == pytest.approx(0.0)
    assert short_dec.reason_code == "INSUFFICIENT_HISTORY_FAIL_CLOSED"

    bad_dec = evaluate_sma_hysteresis_regime(
        closes=[100.0, 100.0, float("nan"), 100.0, 100.0],
        prior_risk_on=True,
        config=SmaHysteresisRegimeConfig(sma_window=5, risk_off_multiplier=0.25),
    )
    assert bad_dec.risk_on is False
    assert bad_dec.is_valid is False
    assert bad_dec.exposure_multiplier == pytest.approx(0.0)
    assert bad_dec.reason_code == "INVALID_PRICE_FAIL_CLOSED"

    valid_bear = evaluate_sma_hysteresis_regime(
        closes=[100.0, 100.0, 100.0, 100.0, 95.0],
        prior_risk_on=True,
        config=SmaHysteresisRegimeConfig(sma_window=5, risk_off_multiplier=0.25),
    )
    assert valid_bear.risk_on is False
    assert valid_bear.is_valid is True
    assert valid_bear.exposure_multiplier == pytest.approx(0.25)
    assert valid_bear.reason_code == "BELOW_LOWER_SMA_BAND"
