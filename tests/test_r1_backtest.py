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


def test_monthly_returns_are_month_end_returns() -> None:
    lengths: list[int] = []

    def builder(me, monthly, spy_closes, prior):
        lengths.append(len(monthly["SPY"]))
        return {"SPY": 1.0}, True

    continuous_bucket_a(
        _frames(), start="2001-02-01", end="2001-09-01", symbols=("SPY", "AAA", "BBB", "SHY"),
        cash_symbol="SHY", target_builder=builder,
    )
    assert lengths and min(lengths) == 12


def test_first_session_does_not_earn_the_pre_purchase_gap() -> None:
    frames = _frames()
    index = frames["SPY"].index
    day = index[index.get_loc(pd.Timestamp("2001-02-01"))]
    for frame in frames.values():
        frame.loc[day, "adjOpen"] = 110.0
        frame.loc[day, "adjClose"] = 110.0
    path = continuous_bucket_a(
        frames, start="2001-02-01", end="2001-02-02", symbols=("SPY", "AAA", "BBB", "SHY"),
        cash_symbol="SHY", target_builder=lambda me, m, s, p: ({"SPY": 1.0}, True),
    )
    assert path.iloc[0] == pytest.approx(1.0 - 15.0 / 10_000.0)


def test_unknown_target_symbol_fails_closed() -> None:
    with pytest.raises(ResearchInputError):
        continuous_bucket_a(
            _frames(), start="2001-02-01", end="2001-09-01", symbols=("SPY", "AAA", "SHY"),
            cash_symbol="SHY", target_builder=lambda me, m, s, p: ({"NOPE": 1.0}, True),
        )


def test_non_finite_target_weight_fails_closed() -> None:
    with pytest.raises(ResearchInputError):
        continuous_bucket_a(
            _frames(), start="2001-02-01", end="2001-09-01", symbols=("SPY", "AAA", "SHY"),
            cash_symbol="SHY", target_builder=lambda me, m, s, p: ({"SPY": float("nan")}, True),
        )


def test_timezone_is_preserved() -> None:
    frames = _frames()
    for frame in frames.values():
        frame.index = frame.index.tz_localize("UTC")
    seen: list[object] = []

    def builder(me, monthly, spy_closes, prior):
        seen.append(me.tzinfo)
        return {"SPY": 1.0}, True

    continuous_bucket_a(
        frames, start="2001-02-01", end="2001-04-01", symbols=("SPY", "AAA", "BBB", "SHY"),
        cash_symbol="SHY", target_builder=builder,
    )
    assert seen and all(tz is not None for tz in seen)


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
