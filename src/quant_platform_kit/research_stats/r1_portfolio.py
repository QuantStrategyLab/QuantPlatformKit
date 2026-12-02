"""Whole-share R1 portfolio evaluation (research-only).

The R1 batch evaluates rule variants on a continuous, lump-sum portfolio:
month-end signals execute at the next open, positions are whole shares, cash
earns nothing, and one-way cost is charged on traded notional. The optional
tax preset applies dividend withholding every session and an annual
capital-gains charge on the positive change in NAV net of dividends, the same
approximation the V2 lambda calibration uses.

Nothing here reads an account, calls a broker, places an order, or writes
runtime policy. Callers supply aligned open/close price matrices and target
weights; the module only simulates the accounting.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

import numpy as np

from quant_platform_kit.research_stats._validation import ResearchInputError

TRADING_DAYS = 252.0


@dataclass(frozen=True)
class R1TaxPreset:
    """Public tax parameters; never a personal choice."""

    dividend_yields: Mapping[str, float]
    withholding: float = 0.0
    capital_gains: float = 0.0

    def __post_init__(self) -> None:
        for name, value in (("withholding", self.withholding), ("capital_gains", self.capital_gains)):
            if not 0.0 <= float(value) <= 1.0:
                raise ResearchInputError(f"{name} must lie in [0, 1]")
        for symbol, value in self.dividend_yields.items():
            if not symbol or not (0.0 <= float(value) <= 1.0):
                raise ResearchInputError("dividend yields must lie in [0, 1]")


def summarize_equity(equity: Sequence[float], *, initial: float | None = None) -> dict[str, float]:
    """CAGR, MaxDD, volatility and Sharpe from a daily equity path.

    ``initial`` is the capital committed before the first simulated close. Pass
    it whenever the path starts at the first close, so the entry cost and the
    first open-to-close return stay inside the metrics.
    """
    path = np.asarray(equity, dtype=np.float64)
    if initial is not None:
        if not np.isfinite(initial) or initial <= 0.0:
            raise ResearchInputError("initial must be finite and positive")
        path = np.concatenate([[float(initial)], path])
    if path.ndim != 1 or path.size < 2:
        raise ResearchInputError("equity must be a 1-D path with at least two points")
    if not bool(np.all(np.isfinite(path))) or bool(np.any(path <= 0.0)):
        raise ResearchInputError("equity must be finite and positive")
    ret = path[1:] / path[:-1] - 1.0
    n = ret.size
    cagr = float((path[-1] / path[0]) ** (TRADING_DAYS / n) - 1.0)
    drawdown = float((path / np.maximum.accumulate(path) - 1.0).min())
    vol = float(ret.std(ddof=1) * np.sqrt(TRADING_DAYS))
    sharpe = float(ret.mean() / ret.std(ddof=1) * np.sqrt(TRADING_DAYS)) if ret.std(ddof=1) > 0 else float("nan")
    return {"cagr": cagr, "maxdd": drawdown, "vol": vol, "sharpe": sharpe, "sessions": int(n), "final": float(path[-1])}


def _price_matrix(values: object, width: int, name: str) -> np.ndarray:
    matrix = np.asarray(values, dtype=np.float64)
    if matrix.ndim != 2 or matrix.shape[1] != width:
        raise ResearchInputError(f"{name} must be a 2-D matrix with one column per symbol")
    if matrix.shape[0] < 2:
        raise ResearchInputError(f"{name} must cover at least two sessions")
    if not bool(np.all(np.isfinite(matrix))) or bool(np.any(matrix <= 0.0)):
        raise ResearchInputError(f"{name} must be finite and positive")
    return matrix


def _weights(values: Sequence[float], width: int) -> np.ndarray:
    w = np.asarray(values, dtype=np.float64)
    if w.shape != (width,) or not bool(np.all(np.isfinite(w))) or bool(np.any(w < 0.0)):
        raise ResearchInputError("target weights must be one finite non-negative entry per symbol")
    if float(w.sum()) > 1.0 + 1e-9:
        raise ResearchInputError("target weights must not exceed 1.0")
    return w


def _tax_arrays(tax: R1TaxPreset | None, symbols: Sequence[str]) -> tuple[np.ndarray, float, float]:
    if tax is None:
        return np.zeros(len(symbols)), 0.0, 0.0
    yields = np.array([float(tax.dividend_yields.get(s, 0.0)) / TRADING_DAYS for s in symbols])
    return yields, float(tax.withholding), float(tax.capital_gains)


def _fund_cash(cash: float, shares: np.ndarray, prices: np.ndarray, need: float, cost: float) -> tuple[float, np.ndarray]:
    """Sell shares at ``prices`` until ``cash`` covers ``need``; never borrow."""
    if need <= cash + 1e-12:
        return cash, shares
    market = shares * prices
    total = float(market.sum())
    if total <= 0.0:
        raise ResearchInputError("no assets available to fund the cash charge")
    scale = min(1.0, (need - cash) / (total * (1.0 - cost)))
    sell = np.floor(shares * scale)
    proceeds = float((sell * prices).sum())
    cash += proceeds - proceeds * cost
    shares = shares - sell
    while need > cash + 1e-6 and shares.sum() > 0:
        largest = int(np.argmax(shares * prices))
        shares[largest] -= 1
        cash += prices[largest] * (1.0 - cost)
    return cash, shares


def simulate_whole_share_portfolio(
    open_px: object,
    close_px: object,
    targets: Mapping[int, Sequence[float]],
    *,
    initial_weights: Sequence[float],
    symbols: Sequence[str],
    notional: float = 50_000.0,
    cost_bps: float = 15.0,
    tax: R1TaxPreset | None = None,
    tax_year_end_positions: Sequence[int] = (),
) -> np.ndarray:
    """Simulate a whole-share, cash-account portfolio.

    ``open_px``/``close_px`` are ``(sessions, len(symbols))`` price matrices.
    ``targets`` maps a session position to the target weight vector executed at
    that session's open; other sessions hold drifted shares. The position at
    ``0`` is bought at the first open from ``initial_weights``.
    """
    width = len(symbols)
    opens = _price_matrix(open_px, width, "open_px")
    closes = _price_matrix(close_px, width, "close_px")
    if closes.shape != opens.shape:
        raise ResearchInputError("open_px and close_px must be equal 2-D matrices")
    sessions = opens.shape[0]
    if not np.isfinite(notional) or notional <= 0.0:
        raise ResearchInputError("notional must be positive")
    if not np.isfinite(cost_bps) or cost_bps < 0.0:
        raise ResearchInputError("cost_bps must be non-negative")
    cost = float(cost_bps) / 10_000.0

    exec_map = {int(pos): _weights(w, width) for pos, w in targets.items()}
    year_ends = {int(p) for p in tax_year_end_positions}
    if any(not 0 <= pos < sessions for pos in (*exec_map, *year_ends)):
        raise ResearchInputError("position outside the price matrix")

    yields, withholding, capital_gains = _tax_arrays(tax, symbols)
    cash = float(notional)
    budget = cash / (1.0 + cost)
    shares = np.floor(_weights(initial_weights, width) * budget / opens[0])
    spent = float((shares * opens[0]).sum())
    cash -= spent + spent * cost
    if cash < -1e-6:
        raise ResearchInputError("initial notional cannot cover one share of every target")

    equity = np.empty(sessions)
    year_start = cash + float((shares * opens[0]).sum())
    dividend_net = 0.0
    for pos in range(sessions):
        if pos in exec_map:
            target = exec_map[pos]
            nav_open = cash + float((shares * opens[pos]).sum())
            desired = np.floor(target * nav_open / opens[pos])
            while True:
                trade = desired - shares
                notional = float((trade * opens[pos]).sum())
                traded = float(np.abs(trade * opens[pos]).sum())
                if cash - notional - traded * cost >= -1e-9:
                    break
                buys = np.flatnonzero(trade > 0.0)
                if buys.size == 0:
                    raise ResearchInputError("rebalance cost exceeded available cash")
                # Rounding can oscillate between two share counts; step the
                # cheapest purchase down until the basket is affordable.
                desired[buys[np.argmin(opens[pos][buys])]] -= 1
                if desired.sum() <= 0.0:
                    raise ResearchInputError("rebalance cost exceeded available cash")
            trade = desired - shares
            cash -= float((trade * opens[pos]).sum()) + float(np.abs(trade * opens[pos]).sum()) * cost
            if cash < -1e-6:
                raise ResearchInputError("rebalance cost exceeded available cash")
            shares = desired
        if yields.any():
            dividend = float((shares * closes[pos] * yields).sum())
            due = withholding * dividend
            cash, shares = _fund_cash(cash, shares, closes[pos], due, cost)
            cash -= due
            dividend_net += dividend * (1.0 - withholding)
        nav = cash + float((shares * closes[pos]).sum())
        if pos in year_ends and capital_gains > 0.0:
            taxable = max(0.0, nav - year_start - dividend_net)
            charge = capital_gains * taxable
            cash, shares = _fund_cash(cash, shares, closes[pos], charge, cost)
            cash -= charge
            nav = cash + float((shares * closes[pos]).sum())
            year_start = nav
            dividend_net = 0.0
        equity[pos] = nav
    return equity


__all__ = ("R1TaxPreset", "simulate_whole_share_portfolio", "summarize_equity")
