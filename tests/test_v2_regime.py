from __future__ import annotations

import math

import pytest

from quant_platform_kit.risk import (
    V2RegimePolicy,
    compute_v2_bucket_a_target_weights,
    compute_v2_portfolio_target_weights,
)


POOL = ("QQQ", "SPY", "XLK", "IEF", "GLD")


def _returns(rates: dict[str, float], months: int = 12) -> dict[str, list[float]]:
    return {symbol: [rate] * months for symbol, rate in rates.items()}


def _spy_closes(last: float = 110.0) -> list[float]:
    return [100.0] * 199 + [last]


def _risk_on_returns() -> dict[str, list[float]]:
    return _returns(
        {
            "QQQ": 0.03,
            "SPY": 0.02,
            "XLK": 0.01,
            "IEF": 0.005,
            "GLD": 0.0,
            "SHY": 0.001,
        }
    )


def test_risk_on_selects_top_two_and_merges_qqq_core() -> None:
    result = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(110.0),
        prior_regime_risk_on=True,
    )

    assert result.is_valid is True
    assert result.regime_risk_on is True
    assert result.regime_reason == "ABOVE_UPPER_SMA_BAND"
    assert result.momentum_ranking == POOL
    assert result.selected_slots == ("QQQ", "SPY")
    assert result.defensive_slots == ()
    assert result.all_defensive is False
    assert result.target_weights == pytest.approx(
        {"QLD": 0.35, "QQQ": 0.275, "GLD": 0.20, "SPY": 0.175}
    )
    assert math.isclose(sum(result.target_weights.values()), 1.0, abs_tol=1e-12)


def test_six_month_gate_replaces_underperformer_with_cash() -> None:
    result = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_returns(
            {
                "QQQ": 0.03,
                "SPY": 0.015,
                "XLK": 0.01,
                "IEF": 0.005,
                "GLD": 0.0,
                "SHY": 0.02,
            }
        ),
        spy_daily_closes=_spy_closes(110.0),
        prior_regime_risk_on=True,
    )

    assert result.is_valid is True
    assert result.selected_slots == ("QQQ", "SPY")
    assert result.defensive_slots == ("SPY",)
    assert result.all_defensive is False
    assert result.target_weights == pytest.approx(
        {"QLD": 0.35, "QQQ": 0.275, "GLD": 0.20, "SHY": 0.175}
    )


def test_regime_off_routes_core_to_cash_and_keeps_equity_slot() -> None:
    result = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_returns(
            {
                "QQQ": 0.03,
                "SPY": 0.015,
                "XLK": 0.01,
                "IEF": 0.005,
                "GLD": 0.0,
                "SHY": 0.02,
            }
        ),
        spy_daily_closes=_spy_closes(90.0),
        prior_regime_risk_on=True,
    )

    assert result.is_valid is True
    assert result.regime_risk_on is False
    assert result.regime_reason == "BELOW_LOWER_SMA_BAND"
    assert result.defensive_slots == ("SPY",)
    assert result.all_defensive is False
    assert result.target_weights == pytest.approx(
        {"SHY": 0.625, "GLD": 0.20, "QQQ": 0.175}
    )


def test_all_defensive_uses_fixed_80_20() -> None:
    result = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_returns(
            {
                "QQQ": 0.03,
                "SPY": 0.02,
                "XLK": 0.01,
                "IEF": 0.005,
                "GLD": 0.0,
                "SHY": 0.05,
            }
        ),
        spy_daily_closes=_spy_closes(90.0),
        prior_regime_risk_on=True,
    )

    assert result.is_valid is True
    assert result.regime_risk_on is False
    assert result.defensive_slots == ("QQQ", "SPY")
    assert result.all_defensive is True
    assert result.target_weights == pytest.approx({"SHY": 0.80, "GLD": 0.20})


def test_inside_band_holds_prior_state() -> None:
    risk_on = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(100.0),
        prior_regime_risk_on=True,
    )
    risk_off = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(100.0),
        prior_regime_risk_on=False,
    )

    assert risk_on.is_valid is True
    assert risk_on.regime_risk_on is True
    assert risk_on.regime_reason == "INSIDE_HYSTERESIS_HOLD_PRIOR"
    assert risk_off.is_valid is True
    assert risk_off.regime_risk_on is False
    assert risk_off.regime_reason == "INSIDE_HYSTERESIS_HOLD_PRIOR"
    assert risk_off.target_weights == pytest.approx(
        {"SHY": 0.45, "GLD": 0.20, "QQQ": 0.175, "SPY": 0.175}
    )


def test_selected_gold_merges_with_fixed_gold_sleeve() -> None:
    result = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_returns(
            {
                "QQQ": 0.03,
                "SPY": 0.02,
                "XLK": 0.01,
                "IEF": 0.005,
                "GLD": 0.04,
                "SHY": 0.001,
            }
        ),
        spy_daily_closes=_spy_closes(110.0),
        prior_regime_risk_on=True,
    )

    assert result.is_valid is True
    assert result.selected_slots == ("GLD", "QQQ")
    assert result.target_weights == pytest.approx(
        {"QLD": 0.35, "GLD": 0.375, "QQQ": 0.275}
    )


def test_equal_scores_break_ties_alphabetically() -> None:
    result = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_returns(
            {
                "QQQ": 0.01,
                "SPY": 0.01,
                "XLK": 0.01,
                "IEF": 0.01,
                "GLD": 0.01,
                "SHY": 0.0,
            }
        ),
        spy_daily_closes=_spy_closes(110.0),
        prior_regime_risk_on=True,
    )

    assert result.is_valid is True
    assert result.momentum_ranking == ("GLD", "IEF", "QQQ", "SPY", "XLK")
    assert result.selected_slots == ("GLD", "IEF")
    assert result.target_weights == pytest.approx(
        {"QLD": 0.35, "QQQ": 0.10, "GLD": 0.375, "IEF": 0.175}
    )


def test_missing_or_short_returns_fail_closed() -> None:
    missing = _risk_on_returns()
    missing.pop("SHY")
    missing_result = compute_v2_bucket_a_target_weights(
        monthly_total_returns=missing,
        spy_daily_closes=_spy_closes(110.0),
        prior_regime_risk_on=True,
    )
    short = _risk_on_returns()
    short["QQQ"] = short["QQQ"][:6]
    short_result = compute_v2_bucket_a_target_weights(
        monthly_total_returns=short,
        spy_daily_closes=_spy_closes(110.0),
        prior_regime_risk_on=True,
    )
    bad = _risk_on_returns()
    bad["QQQ"] = [math.nan] * 12
    bad_result = compute_v2_bucket_a_target_weights(
        monthly_total_returns=bad,
        spy_daily_closes=_spy_closes(110.0),
        prior_regime_risk_on=True,
    )

    assert missing_result.is_valid is False
    assert missing_result.target_weights == {}
    assert missing_result.reason_codes == ("MISSING_MONTHLY_RETURNS_SHY",)
    assert short_result.is_valid is False
    assert short_result.reason_codes == ("INSUFFICIENT_MONTHLY_RETURNS_QQQ",)
    assert bad_result.is_valid is False
    assert bad_result.reason_codes == ("INVALID_MONTHLY_RETURNS_QQQ",)


def test_invalid_spy_history_fails_closed() -> None:
    short = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=[100.0] * 10,
        prior_regime_risk_on=True,
    )
    invalid = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=[100.0] * 199 + [math.nan],
        prior_regime_risk_on=True,
    )

    assert short.is_valid is False
    assert short.reason_codes == ("REGIME_INSUFFICIENT_HISTORY_FAIL_CLOSED",)
    assert invalid.is_valid is False
    assert invalid.reason_codes == ("INVALID_SPY_CLOSES",)


def test_portfolio_wrapper_adds_bucket_b_and_merges_duplicates() -> None:
    bucket_a = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(110.0),
        prior_regime_risk_on=True,
    )
    portfolio = compute_v2_portfolio_target_weights(
        bucket_a=bucket_a,
        bucket_b_symbol="SCHD",
        bucket_b_weight=0.30,
    )
    duplicate = compute_v2_portfolio_target_weights(
        bucket_a=bucket_a,
        bucket_b_symbol="GLD",
        bucket_b_weight=0.30,
    )

    assert portfolio.is_valid is True
    assert portfolio.target_weights == pytest.approx(
        {"QLD": 0.245, "QQQ": 0.1925, "GLD": 0.14, "SPY": 0.1225, "SCHD": 0.30}
    )
    assert duplicate.is_valid is True
    assert duplicate.target_weights == pytest.approx(
        {"QLD": 0.245, "QQQ": 0.1925, "GLD": 0.44, "SPY": 0.1225}
    )


def test_portfolio_uses_the_policy_bucket_b_weight_by_default() -> None:
    policy = V2RegimePolicy(bucket_b_weight=0.10)
    bucket_a = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(110.0),
        prior_regime_risk_on=True,
        policy=policy,
    )
    portfolio = compute_v2_portfolio_target_weights(
        bucket_a=bucket_a,
        bucket_b_symbol="SCHD",
    )

    assert bucket_a.bucket_b_weight == pytest.approx(0.10)
    assert portfolio.bucket_b_weight == pytest.approx(0.10)
    assert portfolio.target_weights == pytest.approx(
        {"QLD": 0.315, "QQQ": 0.2475, "GLD": 0.18, "SPY": 0.1575, "SCHD": 0.10}
    )


def test_invalid_bucket_a_propagates_to_portfolio() -> None:
    invalid = compute_v2_bucket_a_target_weights(
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=[100.0] * 10,
        prior_regime_risk_on=True,
    )
    portfolio = compute_v2_portfolio_target_weights(
        bucket_a=invalid,
        bucket_b_symbol="SCHD",
        bucket_b_weight=0.30,
    )

    assert portfolio.is_valid is False
    assert portfolio.target_weights == {}
    assert portfolio.reason_codes == invalid.reason_codes


def test_policy_validation_rejects_inconsistent_or_ambiguous_spec() -> None:
    with pytest.raises(ValueError, match="must sum to 1.0"):
        V2RegimePolicy(momentum_weight=0.30)
    with pytest.raises(ValueError, match="must be unique"):
        V2RegimePolicy(momentum_pool=("QQQ", "QQQ", "XLK", "IEF", "GLD"))
    with pytest.raises(ValueError, match="cash_proxy must not appear"):
        V2RegimePolicy(cash_proxy="QQQ")
    with pytest.raises(ValueError, match="must include 6"):
        V2RegimePolicy(momentum_lookbacks=(1, 3, 12))
    with pytest.raises(ValueError, match="hysteresis_band"):
        V2RegimePolicy(hysteresis_band=0.5)


def test_default_policy_digest_is_stable() -> None:
    first = V2RegimePolicy()
    second = V2RegimePolicy()

    assert first.as_spec()["policy_id"] == "v2_regime_mod135_v1"
    assert first.policy_digest() == second.policy_digest()
    assert len(first.policy_digest()) == 64
