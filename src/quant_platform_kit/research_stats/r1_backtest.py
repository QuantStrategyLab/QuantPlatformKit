"""R1 continuous bucket-A and share-target backtests (research-only).

``continuous_bucket_a`` is the ``L-059`` month-end signal / ``t+1`` open engine
with the target builder injected by the caller, so this module stays free of
intra-package risk imports. ``share_targets`` maps position-keyed targets onto
the whole-share accounting helper.

No data files, accounts, brokers or runtime policy are touched here.
"""

from __future__ import annotations

from typing import Callable, Mapping, Sequence

import numpy as np
import pandas as pd

from quant_platform_kit.research_stats._validation import ResearchInputError
from quant_platform_kit.research_stats.r1_portfolio import (
    R1TaxPreset,
    simulate_whole_share_portfolio,
)

TRADING_DAYS = 252.0
TargetBuilder = Callable[[pd.Timestamp, Mapping[str, list[float]], list[float], bool], tuple[Mapping[str, float], bool]]


def _month_ends(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    positions = pd.Series(range(len(index)), index=index).groupby([index.year, index.month]).max()
    return index[positions.to_numpy()]


def _collect_targets(
    frames: Mapping[str, pd.DataFrame],
    month_ends: pd.DatetimeIndex,
    names: Sequence[str],
    target_builder: TargetBuilder,
) -> dict[pd.Timestamp, dict[str, float]]:
    month_closes = {s: frames[s]["adjClose"].reindex(month_ends).ffill() for s in names}
    targets: dict[pd.Timestamp, dict[str, float]] = {}
    prior = False
    for pos, me in enumerate(month_ends):
        if pos < 12:
            continue
        monthly: dict[str, list[float]] = {}
        ok = True
        for symbol in names:
            closes = month_closes[symbol].iloc[: pos + 1].dropna()
            if len(closes) < 13:
                ok = False
                break
            monthly[symbol] = (closes / closes.shift(1) - 1.0).dropna().tolist()
        if not ok:
            continue
        weights, prior = target_builder(me, monthly, frames["SPY"]["adjClose"].loc[:me].tolist(), prior)
        unknown = set(weights) - set(names)
        if unknown:
            raise ResearchInputError(f"target symbols outside the traded universe: {sorted(unknown)}")
        values = [float(v) for v in weights.values()]
        if any(not np.isfinite(v) or v < 0.0 for v in values):
            raise ResearchInputError(f"target weights must be finite and non-negative at {me.date()}")
        total = float(sum(values))
        if total > 1.0 + 1e-9:
            raise ResearchInputError(f"invalid target weights at {me.date()}")
        targets[me] = {str(k): float(v) for k, v in weights.items() if v > 0.0}
    return targets


def continuous_bucket_a(
    frames: Mapping[str, pd.DataFrame],
    *,
    start: str,
    end: str,
    symbols: Sequence[str],
    cash_symbol: str,
    target_builder: TargetBuilder,
    cost_bps: float = 15.0,
) -> pd.Series:
    """Month-end signal, ``t+1`` open fill, one-way cost, day-0 invested.

    ``frames`` must provide ``adjOpen`` and ``adjClose`` for every symbol.
    ``target_builder(month_end, monthly_returns, spy_closes, prior_risk_on)``
    returns ``(weights, risk_on)``; weights must sum to at most 1.
    """
    if not np.isfinite(cost_bps) or cost_bps < 0.0:
        raise ResearchInputError("cost_bps must be non-negative")
    names = list(symbols)
    if cash_symbol not in names:
        raise ResearchInputError("cash_symbol must be one of the traded symbols")
    sessions = frames["SPY"].loc[start:end].index
    if len(sessions) < 2:
        raise ResearchInputError("not enough sessions in the window")
    month_ends = _month_ends(frames["SPY"].loc[:end].index)
    targets = _collect_targets(frames, month_ends, names, target_builder)
    cost = float(cost_bps) / 10_000.0

    signals = sorted(targets)
    start_ts = pd.Timestamp(start)
    if getattr(sessions, "tz", None) is not None and start_ts.tzinfo is None:
        start_ts = start_ts.tz_localize(sessions.tz)
    before = [d for d in signals if d < start_ts]
    if not before:
        raise ResearchInputError("no causal signal before the start date")
    weights = np.array([targets[before[-1]].get(s, 0.0) for s in names])
    equity = 1.0 - cost * float(np.abs(weights).sum())
    path: list[float] = []
    for i, day in enumerate(sessions):
        opens = np.array([frames[s]["adjOpen"].loc[day] for s in names], dtype=float)
        closes = np.array([frames[s]["adjClose"].loc[day] for s in names], dtype=float)
        if i > 0:
            prev_closes = np.array([frames[s]["adjClose"].shift(1).loc[day] for s in names], dtype=float)
            overnight = opens / prev_closes - 1.0
            port = float(np.dot(weights, overnight))
            equity *= 1.0 + port
            if (1.0 + port) != 0.0:
                weights = weights * (1.0 + overnight) / (1.0 + port)
        if i > 0 and sessions[i - 1] in targets:
            target = np.array([targets[sessions[i - 1]].get(s, 0.0) for s in names])
            equity -= cost * float(np.abs(target - weights).sum()) * equity
            weights = target
        intraday = closes / opens - 1.0
        port = float(np.dot(weights, intraday))
        equity *= 1.0 + port
        if (1.0 + port) != 0.0:
            weights = weights * (1.0 + intraday) / (1.0 + port)
        path.append(equity)
    return pd.Series(path, index=sessions)


def share_targets(
    open_px: object,
    close_px: object,
    targets: Mapping[int, Sequence[float]],
    *,
    symbols: Sequence[str],
    notional: float = 50_000.0,
    cost_bps: float = 15.0,
    tax: R1TaxPreset | None = None,
    tax_year_end_positions: Sequence[int] = (),
) -> np.ndarray:
    """Whole-share path including the committed capital as its first point."""
    positions = sorted(int(p) for p in targets)
    if not positions or positions[0] != 0:
        raise ResearchInputError("targets must include position 0 for the initial basket")
    return simulate_whole_share_portfolio(
        open_px,
        close_px,
        targets,
        initial_weights=targets[0],
        symbols=symbols,
        notional=notional,
        cost_bps=cost_bps,
        tax=tax,
        tax_year_end_positions=tax_year_end_positions,
        include_initial=True,
    )


__all__ = ("continuous_bucket_a", "share_targets")
