from __future__ import annotations

import numpy as np
import pytest

from quant_platform_kit.research_stats._validation import ResearchInputError
from quant_platform_kit.research_stats.r1_portfolio import (
    R1TaxPreset,
    simulate_whole_share_portfolio,
    summarize_equity,
)

SYMBOLS = ("AAA", "BBB")


def _flat(prices: tuple[float, float], sessions: int = 3) -> np.ndarray:
    return np.tile(np.asarray(prices), (sessions, 1))


def test_initial_buy_rounds_down_and_charges_cost() -> None:
    opens = _flat((10.0, 20.0))
    closes = _flat((10.0, 20.0))
    equity = simulate_whole_share_portfolio(
        opens, closes, {}, initial_weights=(0.5, 0.5), symbols=SYMBOLS, notional=1000.0, cost_bps=0.0
    )
    assert equity[0] == pytest.approx(1000.0)
    assert equity[-1] == pytest.approx(1000.0)


def test_rebalance_spends_cash_and_tracks_nav() -> None:
    opens = np.array([[10.0, 20.0], [20.0, 10.0], [20.0, 10.0]])
    closes = opens.copy()
    equity = simulate_whole_share_portfolio(
        opens,
        closes,
        {1: np.array([0.0, 1.0])},
        initial_weights=(1.0, 0.0),
        symbols=SYMBOLS,
        notional=1000.0,
        cost_bps=0.0,
    )
    # 100 shares of AAA at 10; sell at 20 to buy 200 BBB at 10.
    assert equity[0] == pytest.approx(1000.0)
    assert equity[1] == pytest.approx(2000.0)


def test_dividend_withholding_lowers_the_path() -> None:
    opens = _flat((10.0, 10.0), 5)
    closes = opens.copy()
    plain = simulate_whole_share_portfolio(opens, closes, {}, initial_weights=(1.0, 0.0), symbols=SYMBOLS,
                                           notional=1000.0, cost_bps=0.0)
    taxed = simulate_whole_share_portfolio(
        opens, closes, {}, initial_weights=(1.0, 0.0), symbols=SYMBOLS, notional=1000.0, cost_bps=0.0,
        tax=R1TaxPreset({"AAA": 0.04, "BBB": 0.0}, withholding=0.30),
    )
    assert taxed[-1] < plain[-1]


def test_capital_gains_charge_applies_at_the_year_end() -> None:
    opens = np.array([[10.0, 10.0], [20.0, 10.0], [20.0, 10.0]])
    closes = opens.copy()
    base = simulate_whole_share_portfolio(opens, closes, {}, initial_weights=(1.0, 0.0), symbols=SYMBOLS,
                                          notional=1000.0, cost_bps=0.0)
    taxed = simulate_whole_share_portfolio(
        opens, closes, {}, initial_weights=(1.0, 0.0), symbols=SYMBOLS, notional=1000.0, cost_bps=0.0,
        tax=R1TaxPreset({"AAA": 0.0, "BBB": 0.0}, capital_gains=0.20), tax_year_end_positions=(2,),
    )
    assert taxed[-1] == pytest.approx(base[-1] - 0.20 * (base[-1] - base[0]))


def test_rebalance_reserves_transaction_costs() -> None:
    opens = np.array([[10.0, 10.0], [10.0, 10.0], [10.0, 10.0]])
    closes = opens.copy()
    equity = simulate_whole_share_portfolio(
        opens, closes, {1: np.array([0.0, 1.0])}, initial_weights=(1.0, 0.0), symbols=SYMBOLS,
        notional=1000.0, cost_bps=100.0,
    )
    assert np.all(np.isfinite(equity))
    assert equity[-1] > 0.0


def test_first_session_gain_is_in_the_initial_tax_basis() -> None:
    opens = np.array([[10.0, 10.0], [10.0, 10.0]])
    closes = np.array([[20.0, 10.0], [20.0, 10.0]])
    taxed = simulate_whole_share_portfolio(
        opens, closes, {}, initial_weights=(1.0, 0.0), symbols=SYMBOLS, notional=1000.0, cost_bps=0.0,
        tax=R1TaxPreset({"AAA": 0.0, "BBB": 0.0}, capital_gains=0.20), tax_year_end_positions=(1,),
    )
    assert taxed[-1] == pytest.approx(2000.0 - 0.20 * (2000.0 - 1000.0))


def test_rounded_rebalance_stays_affordable() -> None:
    opens = np.array([[10.0, 10.0], [10.0, 10.0]])
    closes = opens.copy()
    equity = simulate_whole_share_portfolio(
        opens, closes, {1: np.array([0.0, 1.0])}, initial_weights=(1.0, 0.0), symbols=SYMBOLS,
        notional=673.0, cost_bps=15.0,
    )
    assert np.all(np.isfinite(equity))
    assert equity[-1] > 0.0


def test_all_cash_after_a_costly_round_trip_is_allowed() -> None:
    opens = np.array([[49900.0, 49900.0], [49900.0, 49900.0]])
    closes = opens.copy()
    equity = simulate_whole_share_portfolio(
        opens, closes, {1: np.array([0.0, 1.0])}, initial_weights=(1.0, 0.0), symbols=SYMBOLS,
        notional=50000.0, cost_bps=15.0, include_initial=True,
    )
    assert equity[0] == pytest.approx(50000.0)
    assert equity[-1] == pytest.approx(49850.30, abs=0.01)


def test_year_end_tax_is_funded_by_selling_assets() -> None:
    opens = np.array([[10.0, 10.0], [20.0, 10.0]])
    closes = np.array([[10.0, 10.0], [20.0, 10.0]])
    taxed = simulate_whole_share_portfolio(
        opens, closes, {}, initial_weights=(1.0, 0.0), symbols=SYMBOLS, notional=1000.0, cost_bps=0.0,
        tax=R1TaxPreset({"AAA": 0.0, "BBB": 0.0}, capital_gains=0.50), tax_year_end_positions=(1,),
    )
    assert taxed[-1] == pytest.approx(1500.0)


def test_dividend_withholding_cannot_overdraw_cash() -> None:
    opens = np.array([[10.0, 10.0], [10.0, 10.0], [10.0, 10.0]])
    closes = opens.copy()
    equity = simulate_whole_share_portfolio(
        opens, closes, {}, initial_weights=(1.0, 0.0), symbols=SYMBOLS, notional=1000.0, cost_bps=0.0,
        tax=R1TaxPreset({"AAA": 1.0, "BBB": 0.0}, withholding=1.0),
    )
    assert np.all(equity > 0.0)
    assert equity[-1] < 1000.0


def test_initial_capital_includes_entry_cost_and_first_session() -> None:
    opens = np.array([[10.0, 10.0], [20.0, 20.0]])
    closes = np.array([[20.0, 10.0], [20.0, 10.0]])
    equity = simulate_whole_share_portfolio(
        opens, closes, {}, initial_weights=(1.0, 0.0), symbols=SYMBOLS, notional=1000.0, cost_bps=0.0
    )
    assert equity[0] == pytest.approx(2000.0)
    summary = summarize_equity(equity, initial=1000.0)
    assert summary["final"] / 1000.0 - 1.0 == pytest.approx(1.0)


def test_summary_reports_drawdown_and_cagr() -> None:
    summary = summarize_equity([100.0, 50.0, 100.0])
    assert summary["maxdd"] == pytest.approx(-0.5)
    assert summary["sessions"] == 2


def test_invalid_inputs_fail_closed() -> None:
    opens = _flat((10.0, 10.0))
    closes = opens.copy()
    with pytest.raises(ResearchInputError):
        simulate_whole_share_portfolio(opens, closes, {}, initial_weights=(0.8, 0.8), symbols=SYMBOLS)
    with pytest.raises(ResearchInputError):
        simulate_whole_share_portfolio(opens, closes, {5: np.array([1.0, 0.0])}, initial_weights=(1.0, 0.0), symbols=SYMBOLS)
    with pytest.raises(ResearchInputError):
        R1TaxPreset({"AAA": 0.01}, withholding=1.5)
