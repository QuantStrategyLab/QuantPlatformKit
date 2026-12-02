from __future__ import annotations

import numpy as np
import pytest

from quant_platform_kit.research_stats._validation import ResearchInputError
from quant_platform_kit.research_stats.r1_signals import (
    annualized_volatility,
    blend_exposure,
    inverse_volatility_weights,
    volatility_target_lambda,
)


def test_inverse_volatility_weights_favour_the_low_vol_sleeve() -> None:
    rng = np.random.default_rng(3)
    low = rng.normal(0.0, 0.005, 80)
    high = rng.normal(0.0, 0.010, 80)
    weights = inverse_volatility_weights({"LOW": low, "HIGH": high}, window=63)
    assert weights["LOW"] > weights["HIGH"]
    assert sum(weights.values()) == pytest.approx(1.0)


def test_volatility_target_scales_and_caps() -> None:
    rng = np.random.default_rng(4)
    returns = list(rng.normal(0.0, 0.02, 120))
    lam = volatility_target_lambda(returns, window=63, target_volatility=0.10)
    assert 0.0 < lam < 1.0
    high = volatility_target_lambda([0.0] * 63, window=63, target_volatility=0.10)
    assert high == pytest.approx(1.0)


def test_blend_exposure_adds_bucket_b_and_cash() -> None:
    blended = blend_exposure({"QLD": 0.7, "QQQ": 0.3}, exposure=0.6, bucket_b_symbol="SCHD", bucket_b_weight=0.3)
    assert sum(blended.values()) == pytest.approx(1.0)
    assert blended["SHY"] == pytest.approx(0.4)
    assert blended["SCHD"] == pytest.approx(0.18)


def test_blend_rejects_negative_weights() -> None:
    with pytest.raises(ResearchInputError):
        blend_exposure({"AAA": 1.2, "BBB": -0.2}, exposure=1.0)


def test_invalid_inputs_fail_closed() -> None:
    with pytest.raises(ResearchInputError):
        inverse_volatility_weights({"ONLY": [0.01] * 70}, window=63)
    with pytest.raises(ResearchInputError):
        annualized_volatility([0.1], window=2)
    with pytest.raises(ResearchInputError):
        blend_exposure({"AAA": 0.5}, exposure=0.5)
