"""Synthetic offline unit tests for R1-H2 TQQQ bull-market overlay and stress gates."""

from __future__ import annotations

from datetime import date
import math

import pytest

from quant_platform_kit.research_stats._validation import ResearchInputError
from quant_platform_kit.research_stats.r1_h2 import (
    apply_h2_overlay,
    design_period_vol_median,
    evaluate_h2_stress_windows,
)


def test_h2a_replaces_qld_with_equal_risk_budget_tqqq_and_cash() -> None:
    base = {"QLD": 0.18, "SCHD": 0.195, "SHY": 0.35, "QQQ": 0.275}
    out = apply_h2_overlay(
        base,
        variant="H2a",
        spy_above_sma200=True,
        qqq_vol_21d=0.14,
        design_median_vol_21d=0.20,
    )
    assert "QLD" not in out
    assert math.isclose(out["TQQQ"], 0.12, rel_tol=1e-9)
    assert math.isclose(out["SHY"], 0.41, rel_tol=1e-9)
    assert math.isclose(sum(out.values()), 1.0, abs_tol=1e-12)
    # Effective leverage preserved: 0.18 * 2 == 0.12 * 3.
    assert math.isclose(out["TQQQ"] * 3.0, base["QLD"] * 2.0, rel_tol=1e-9)


def test_h2a_returns_to_qld_when_vol_or_spy_fails() -> None:
    base = {"QLD": 0.18, "SHY": 0.82}
    high_vol = apply_h2_overlay(
        base, variant="H2a", spy_above_sma200=True, qqq_vol_21d=0.25, design_median_vol_21d=0.20
    )
    risk_off = apply_h2_overlay(
        base, variant="H2a", spy_above_sma200=False, qqq_vol_21d=0.10, design_median_vol_21d=0.20
    )
    assert high_vol == base
    assert risk_off == base


def test_h2b_and_h2c_require_qqq_above_sma200_and_cap_tqqq_at_10_pct() -> None:
    base = {"QLD": 0.21, "SCHD": 0.195, "SHY": 0.595}
    # QQQ <= SMA200 blocks both H2b and H2c.
    assert (
        apply_h2_overlay(
            base,
            variant="H2b",
            spy_above_sma200=True,
            qqq_above_sma200=False,
            qqq_vol_21d=0.12,
            design_median_vol_21d=0.20,
        )
        == base
    )
    assert apply_h2_overlay(base, variant="H2c", spy_above_sma200=True, qqq_above_sma200=False) == base

    # H2c drops the volatility filter and caps TQQQ at 10%, keeping excess risk in QLD.
    out = apply_h2_overlay(base, variant="H2c", spy_above_sma200=True, qqq_above_sma200=True)
    assert math.isclose(out["TQQQ"], 0.10, rel_tol=1e-9)
    assert math.isclose(out["QLD"], 0.06, rel_tol=1e-9)
    assert math.isclose(out["SHY"], 0.645, rel_tol=1e-9)
    assert math.isclose(sum(out.values()), 1.0, abs_tol=1e-12)
    assert math.isclose(out["TQQQ"] * 3.0 + out["QLD"] * 2.0, base["QLD"] * 2.0, rel_tol=1e-9)


def test_design_period_vol_median_computes_rolling_annualized_median() -> None:
    returns = [0.01, -0.01] * 25
    med = design_period_vol_median(returns, window=21)
    assert med > 0.10
    with pytest.raises(ResearchInputError):
        design_period_vol_median([0.01] * 10, window=21)


def test_h2_stress_windows_gate_passes_and_fails_deterministically() -> None:
    dates = [
        date(2000, 3, 1), date(2002, 10, 1),
        date(2008, 1, 2), date(2008, 11, 20),
        date(2020, 2, 19), date(2020, 3, 23),
        date(2022, 1, 3), date(2022, 10, 12),
    ]
    baseline = [100.0, 80.0, 100.0, 80.0, 100.0, 85.0, 100.0, 82.0]
    variant_ok = [100.0, 77.0, 100.0, 77.0, 100.0, 82.0, 100.0, 79.0]
    pnl_ok = [0.0, -0.05, 0.0, -0.04, 0.0, -0.06, 0.0, -0.03]

    passed_report = evaluate_h2_stress_windows(dates, variant_ok, baseline, pnl_ok)
    assert passed_report.passed is True
    assert len(passed_report.windows) == 4

    # Extra drawdown > 5 pp in 2022 fails gate.
    variant_bad_dd = list(variant_ok)
    variant_bad_dd[-1] = 75.0  # 25% dd vs 18% baseline => +7 pp
    failed_dd = evaluate_h2_stress_windows(dates, variant_bad_dd, baseline, pnl_ok)
    assert failed_dd.passed is False
    assert failed_dd.windows[-1].passed is False

    # TQQQ sleeve loss > 8% of NAV in 2020 fails gate even when total DD passes.
    pnl_bad = list(pnl_ok)
    pnl_bad[5] = -0.09
    failed_tqqq = evaluate_h2_stress_windows(dates, variant_ok, baseline, pnl_bad)
    assert failed_tqqq.passed is False
    assert failed_tqqq.windows[2].passed is False
