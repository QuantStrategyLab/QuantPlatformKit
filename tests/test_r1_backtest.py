from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from quant_platform_kit.research_stats._validation import ResearchInputError
from quant_platform_kit.research_stats.r1_backtest import continuous_bucket_a, share_targets


def _frames(sessions: int = 420) -> dict[str, pd.DataFrame]:
    index = pd.bdate_range("2000-01-03", periods=sessions)
    rng = np.random.default_rng(7)
    frames = {}
    for symbol, drift in (("SPY", 0.0004), ("AAA", 0.0003), ("BBB", 0.0002), ("SHY", 0.0001)):
        returns = rng.normal(drift, 0.004, sessions)
        close = 100.0 * np.cumprod(1.0 + returns)
        open_ = np.concatenate([[100.0], close[:-1]]) * (1.0 + rng.normal(0.0, 0.0005, sessions))
        frames[symbol] = pd.DataFrame({"adjOpen": open_, "adjClose": close}, index=index)
    return frames


def _builder(me, monthly, spy_closes, prior):
    return {"SPY": 0.5, "AAA": 0.3, "BBB": 0.2}, True


def test_continuous_bucket_a_runs_and_pays_entry_cost() -> None:
    path = continuous_bucket_a(
        _frames(), start="2001-02-01", end="2001-09-01", symbols=("SPY", "AAA", "BBB", "SHY"),
        cash_symbol="SHY", target_builder=_builder,
    )
    assert path.iloc[0] < 1.0
    assert np.all(np.isfinite(path))
    assert path.iloc[-1] > 0.0


def test_share_targets_includes_initial_capital() -> None:
    opens = np.tile([10.0, 20.0], (3, 1))
    closes = opens.copy()
    path = share_targets(opens, closes, {0: np.array([0.5, 0.5])}, symbols=("AAA", "BBB"), notional=1000.0, cost_bps=0.0)
    assert path[0] == pytest.approx(1000.0)
    assert len(path) == 4


def test_share_targets_requires_position_zero() -> None:
    opens = np.tile([10.0, 20.0], (3, 1))
    with pytest.raises(ResearchInputError):
        share_targets(opens, opens, {1: np.array([0.5, 0.5])}, symbols=("AAA", "BBB"))
