"""Trend allocations, frozen book choices and mandatory sales."""

from dataclasses import dataclass, replace
from decimal import Decimal as D
import random

import pytest

from portfolio_book_support import (
    DAY, NOW, SCALING, SPEC, TABLE9, TREND, _approval, _book, _document, _snapshot, initial_signal, limits_for,
)
from quant_platform_kit.portfolio_book.automatic import mandatory, monthly, select_book, sized
from quant_platform_kit.portfolio_book.plan import PilotScalingState, V2Weights, _transfer, build_pilot_planner
from quant_platform_kit.portfolio_book.signal_state import _scheduled
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError


def _plan(core, *, full=None, fallback=False, off=False, book=None, limits=None):
    inputs = V2Weights(core if full is None else full, core, True, (), used_simplified_fallback=fallback)
    return build_pilot_planner(lambda *_: inputs, trend_off=off)(
        DAY, book or _book(), limits or limits_for(data=_document()), SCALING,
    )


@pytest.mark.parametrize("bps_floor", [1000, 1500])
def test_every_shy_basis_point(bps_floor):
    floor = D(bps_floor) / 10000
    for bps in range(10001):
        shy = D(bps) / 10000
        original = {"SHY": shy, "SCHD": 1 - shy}
        reference, result, debit = _transfer(original, original, False, floor)
        assert debit == D(min(1000, max(0, bps - bps_floor))) / 10000
        assert result == reference and result.get("DBMF", 0) == debit
        assert result["SHY"] == shy - debit >= min(shy, floor)
        assert sum(result.values()) == 1 and result["SCHD"] == 1 - shy
        assert original == {"SHY": shy, "SCHD": 1 - shy}


@pytest.mark.parametrize("bps,expected", [(1000, ".06"), (1500, ".01")])
def test_signed_floor_in_both_planners(bps, expected):
    _, terms = _approval(risk_tier="LOSS_LIMIT_40", lambda_ref=.90, trend=dict(TREND, shy_floor_bps=bps))
    core = {"SHY": D(".16"), "SCHD": D(".84")}
    for step in (terms, terms.lower_limits):
        plan = _plan(core, limits=step)
        assert plan.is_valid and plan.targets == {"SHY": D(bps) / 10000, "DBMF": D(expected), "SCHD": D(".84")}
        targets, eligible, proof = select_book(core, core, sized(_book(), step, None), step, False, None)
        assert eligible and proof["choice"] == "full" and targets == plan.targets


@pytest.mark.parametrize("qqq", ["QNDX", "QQQM"])
def test_independent_reference_rounding_and_subshare(qqq):
    table = TABLE9 | {"QQQ": qqq}
    limits = limits_for(data=_document(table=table))
    plan = _plan({"SHY": .22}, full={"SHY": .35, "QQQ": .5}, limits=limits, book=_book(price=200))
    assert plan.targets == {"SHY": D(".15"), "DBMF": D(".07")}
    assert plan.frozen_targets == {"SHY": D(".28"), "DBMF": D(".07"), qqq: D(".5")}
    assert plan.orders and all(o.symbol == "SHY" for o in plan.orders)
    core = {"SHY": .35, "SCHD": .35, "GLD": .3000000000000001}
    plan = _plan(core, limits=limits)
    assert plan.is_valid and sum(plan.targets.values()) == 1
    assert plan.targets["SHY"] == D(".2499999999999999") and plan.targets["DBMF"] == D(".10")
    assert _plan({"SCHD": .3}).targets == {"SCHD": D(".3")}


@pytest.mark.parametrize("fallback", [True, False])
def test_core_injection_excess_and_caps(fallback):
    core = {"SHY": .35}
    for bad in ({"DBMF": 0}, {"DBMF": .16}):
        with pytest.raises(PilotLimitError):
            _plan(core, full=bad, fallback=fallback)
        with pytest.raises(PilotLimitError):
            _plan(bad, full=core, fallback=fallback, off=True)
    assert not _plan({"SHY": 1.00000000001}, fallback=fallback).is_valid
    limits = limits_for(data=_document())
    for change in (dict(nominal_caps=dict(limits.nominal_caps) | {"DBMF": D(".09")}),
                   dict(total_effective_exposure_cap=D(".4"),
                        product_leverage_factors=dict(limits.product_leverage_factors) | {"DBMF": 2})):
        plan = _plan(core, fallback=fallback, limits=replace(limits, **change))
        assert not plan.is_valid and not plan.orders
    if fallback:
        cap = replace(limits, nominal_caps=dict(limits.nominal_caps) | {"SHY": D(".3")})
        assert not _plan(core, fallback=True, limits=cap).is_valid
    else:
        assert not _plan(core | {"SCHD": .2}, full=core | {"SCHD": .1}).is_valid
        assert _plan(core, full={"SHY": .24}).targets["DBMF"] == D(".09")


def test_switch_only_reduces():
    for off in (True, False):
        with pytest.raises(PilotLimitError):
            _plan({"SHY": .35}, book=_snapshot(holdings={"DBMF": D(2)}), off=off)
        with pytest.raises(PilotLimitError):
            _plan({"SHY": .35}, limits=replace(limits_for(data=_document()), trend=None), off=off)
    plan = _plan({"SHY": .35}, off=True, book=_book(held=5))
    assert plan.targets == {"SHY": D(".35")}
    assert [(o.symbol, o.side, o.quantity) for o in plan.orders][:1] == [("DBMF", "sell", 5)]
    limits = replace(limits_for(data=_document()), no_trade_band_bps=D(201))
    assert any(o.symbol == "DBMF" for o in _plan({"SHY": .35}, off=True, book=_book(held=1), limits=limits).orders)


def test_core_intent():
    weights = {"QLD": .1}
    assert _plan(weights, limits=limits_for(), off=True) == _plan(weights, limits=limits_for())


def test_end_child_respects_turnover_left():
    _, limits = _approval()
    limits = replace(limits, max_order_notional_usd=D(600), max_daily_turnover_usd=D(300))
    book = _book(held=25)
    exposure = replace(book.risk.exposure, filled_turnover_usd=D(100))
    snapshot = replace(book, risk=replace(book.risk, exposure=exposure))
    sale, = mandatory(snapshot, limits, dict(ended=True), None).orders
    assert sale.quantity == 10


def test_book_after_transfer_frozen_choice_and_debt_sale():
    _, terms = _approval()
    book = _book(held=10)
    exposure = replace(book.risk.exposure, holdings={"SHY": D(3), "DBMF": D(10)})
    book = replace(book, risk=replace(book.risk, exposure=exposure), cash_usd=D(-22))
    book = sized(book, terms, dict(held_cash="100"))
    assert book.sizing_nav == 900
    sale, = mandatory(book, terms, dict(ended=False), None).orders
    assert (sale.side, sale.symbol, sale.quantity) == ("sell", "SHY", 2)
    assert mandatory(book, terms, dict(ended=True), None).orders[0].side == "sell"
    full = {"SHY": D(".25"), "QLD": D(".75")}
    simple = {"SHY": 1}
    targets, eligible, proof = select_book(full, simple, book, terms, False, None)
    assert eligible and targets["DBMF"] == D(".10")
    assert proof["choice"] == "full" and set(proof["scores"]) == {"full", "simplified"}
    changed = replace(book, sizing_nav=D(10))
    _, eligible, again = select_book(full, simple, changed, terms, False, proof)
    assert eligible and again == proof  # a price move after the choice does not stop the month
    _, eligible, small = select_book(full, simple, changed, terms, False, None)
    assert eligible and small["choice"] == "simplified" and D(small["scores"]["full"]) > 30


def test_signed_fallback_or_skip_and_permanent_sleeve_exit():
    from quant_platform_kit.common._pilot_schedule import trend

    _, terms = _approval()
    book = sized(_book(held=10, price=150), terms, None)
    simple = {"QLD": D(".9"), "SHY": D(".1")}
    full = {"SHY": D(".7"), "QLD": D(".3")}
    _, _, proof = select_book(full, simple, book, terms, False, None)
    assert proof["choice"] == "full" and D(proof["scores"]["full"]) == 20  # 10% idle cash is acceptable
    book = replace(book, sizing_nav=D(250))
    for allowed, choice in [(terms.books, "simplified"), ({"full"}, "skip")]:
        _, eligible, proof = select_book(full, simple, book, replace(terms, books=allowed), False, None)
        assert proof["choice"] == choice and eligible == (choice != "skip")
    @dataclass
    class State:
        trade_date: object
        history: dict

    state = State(book.risk.exposure.trade_date, {"step": 1})
    for price in (100, 75, 125):
        facts = _book(held=1, price=price).risk
        state = trend(state, facts, terms)
    assert state.history["trend_ended"]
    sale = mandatory(_book(held=1), terms, dict(state.history, ended=False), None)
    assert sale.mandatory and sale.orders and all(o.symbol == "DBMF" and o.side == "sell" for o in sale.orders)


@pytest.mark.parametrize("eligible,hold,expired", [
    (True, False, False), (False, False, False), (True, True, False), (True, False, True),
])
def test_monthly_sell_only(eligible, hold, expired):
    _, limits = _approval()
    book = sized(_book(held=2), limits, None)
    if expired:
        exposure = replace(book.risk.exposure, observed_at=limits.cap_record.valid_until)
        book = replace(book, risk=replace(book.risk, exposure=exposure))
    scaling = replace(SCALING, state=replace(SCALING.state, hold=hold))
    plan = monthly(book, limits, scaling, {"SHY": D(".10")}, eligible, None)
    assert [o.side for o in plan.orders] == ["sell"] + ["buy"] * (eligible and not hold and not expired)


def _grid_check(prior, decision, session, month):
    expected = prior.scaling.state.lambda_index
    if session == 3:
        valid = [i for i in range(1, 21) if SPEC.lambda_curve.envelope(i) <= decision.state.dd_act]
        expected = min(expected, max(valid)) if month == 5 else max(valid)
    assert decision.state.lambda_index == expected


def _calendar():
    # Four synthetic trading sessions per month. The intervening days are closed.
    rng = random.Random(94)
    for month in range(24):
        for session in range(4):
            i = NOW.month - 1 + month
            yield month, session, NOW.replace(year=NOW.year + i // 12, month=i % 12 + 1, day=8 + session * 4 + rng.randint(0, 2))


def test_two_years_of_scheduled_scaling():
    rng = random.Random(381)
    _, limits = _approval()
    signal = initial_signal()
    nav, flow, index, peak = D(1000), D(0), D(1), D(1)
    changes = {(1, 2): 5, (1, 3): -5, (2, 1): -20, (5, 1): -15, (5, 2): -15}
    changes.update({(19, i): -10 for i in range(4)})
    # Consume the original six sale-month draws before sampling cash flows.
    rng.sample(range(12), 6)
    high = nav
    for month, session, _ in list(_calendar())[:-1]:
        credit = rng.randint(10, 24)
        debit = -rng.randint(49, 54) if month in (0, 3) else -rng.randint(4, 9)
        value = (credit, debit, 5, 0)[session]
        flow += value
        delta = changes.get((month, session), 0)
        index *= 1 + D(delta) / nav
        peak = max(index, peak)
        nav += value + delta
        high = max(high, nav, nav - value)
        step = 1 if (month, session) < (5, 3) else 2
        terms = limits if step == 1 else limits.lower_limits
        history = dict(step=step, flow=str(flow), index=str(index), lower_peak=str(index), lower_budget=".15")
        hwm, d, funds = _scheduled(signal, nav, flow, history, terms, SPEC, session == 3)
        assert hwm.twr_index == pytest.approx(float(index)) and d.nav_s == 1000 + flow
        assert hwm.governed_hwm_usd == high
        assert hwm.bankroll_twr_peak_index == pytest.approx(float(peak))
        _grid_check(signal, d, session, month)
        scaling = PilotScalingState(d.state, d.action, d.nav_s, d.dd_eff_current, d.drawdown, d.within_budget)
        signal = replace(signal, scaling=scaling, hwm=hwm, risk_tier=terms.risk_tier, funds=funds)


def test_outside_holdings_and_new_cash_are_excluded_from_sizing():
    _, limits = _approval()
    book = _book(held=5)
    loss = replace(book.risk.loss, day_net_flow_usd=D(20))
    book = replace(book, outside=True, cash_usd=D(300), risk=replace(book.risk, loss=loss))
    result = sized(book, limits, dict(held_cash="100"))
    assert result.held_cash == 120
    assert result.sizing_nav == D("279.95")
    assert result.available_settled_cash_usd == book.available_settled_cash_usd - 120
