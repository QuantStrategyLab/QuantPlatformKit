"""Whole-share score and fallback weights."""

import pytest

from quant_platform_kit.portfolio_book.weights import (
    build_v2_simplified_target_weights, compute_whole_share_deviation_pp,
)
from quant_platform_kit.risk import load_v2_policy


@pytest.fixture
def frozen_spec():
    return load_v2_policy()


def test_whole_share_deviation_matches_documented_formula() -> None:
    prices = {"QLD": 105.0, "SCHD": 28.0, "SHY": 82.0}
    weights = {"QLD": 0.2275, "SCHD": 0.0975, "SHY": 0.675}
    shares = {symbol: int((1500.0 * weight) // prices[symbol]) for symbol, weight in weights.items()}
    invested = sum(shares[symbol] * prices[symbol] for symbol in weights)
    idle = max(0.0, 1500.0 - invested) / 1500.0
    expected = (
        sum(
            abs((shares[symbol] * prices[symbol]) / 1500.0 - weight)
            for symbol, weight in weights.items()
        )
        + idle
    ) * 100.0
    assert compute_whole_share_deviation_pp(1500.0, weights, prices) == pytest.approx(
        expected
    )


def test_whole_share_deviation_uses_decimal_floor() -> None:
    # 100.0 * 0.29 is 28.999999999999996 in binary float, which floors to zero
    # shares at a $29 price; Decimal keeps the exact 29 and buys one share.
    assert compute_whole_share_deviation_pp(
        100.0, {"X": 0.29}, {"X": 29.0}
    ) == pytest.approx(71.0)


@pytest.mark.parametrize(
    ("equity", "weights", "prices"),
    [
        (0.0, {"X": 1.0}, {"X": 1.0}),
        (100.0, {}, {"X": 1.0}),
        (100.0, {"X": 1.0}, {}),
        (100.0, {"X": -0.1}, {"X": 1.0}),
    ],
)
def test_whole_share_deviation_rejects_invalid_inputs(
    equity: float,
    weights: dict[str, float],
    prices: dict[str, float],
) -> None:
    with pytest.raises(ValueError):
        compute_whole_share_deviation_pp(equity, weights, prices)


def test_simplified_target_weights_merge_cash_proxy(frozen_spec) -> None:
    risk_on = build_v2_simplified_target_weights(
        spec=frozen_spec,
        regime_risk_on=True,
        lambda_eff=0.65,
    )
    assert risk_on == pytest.approx(
        {"QLD": 0.2275, "SCHD": 0.0975, "SHY": 0.675}
    )

    risk_off = build_v2_simplified_target_weights(
        spec=frozen_spec,
        regime_risk_on=False,
        lambda_eff=0.65,
    )
    assert risk_off == pytest.approx({"SCHD": 0.0975, "SHY": 0.9025})

    assert build_v2_simplified_target_weights(
        spec=frozen_spec,
        regime_risk_on=True,
        lambda_eff=0.0,
    ) == pytest.approx({"SHY": 1.0})


def test_simplified_target_weights_reject_invalid_lambda(frozen_spec) -> None:
    with pytest.raises(ValueError):
        build_v2_simplified_target_weights(
            spec=frozen_spec,
            regime_risk_on=True,
            lambda_eff=1.5,
        )
