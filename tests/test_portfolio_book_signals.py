"""Offline month-end signals, registration and daily checkpoint rolls."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from unittest.mock import Mock

import pytest
import requests

from portfolio_book_support import (
    DAY, PLAN_LIMITS as LIMITS, TABLE, TABLE9, TREND, _book as trend_book, _document,
    _snapshot, _working, initial_signal, limits_for,
)
from quant_platform_kit.common.jsonio import canonical_json_bytes
from quant_platform_kit.portfolio_book import signal_inputs as history, signal_state as signals
from quant_platform_kit.portfolio_book.plan import build_pilot_planner, scaling_decision
from quant_platform_kit.portfolio_book.signals import Checkpoint, checkpoint_weights
from quant_platform_kit.risk import load_v2_policy
from quant_platform_kit.risk.capital_scaling import RiskAction
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError
from quant_platform_kit.risk.v2_policy import V2PolicySpecError

pytest.importorskip("pandas_market_calendars")

KEY = "synthetic"
OPEN = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
SIGNAL = date(2026, 11, 30)


def _history(monkeypatch, close=110.0):
    history.signal_inputs.cache_clear()
    days = history.sessions(OPEN.date())

    def get(url, *, params, headers, timeout, allow_redirects):
        assert not allow_redirects and timeout == 15 and headers == {"Authorization": "Token synthetic"}
        assert params == {"startDate": "2025-11-28", "endDate": SIGNAL.isoformat(), "format": "json"}
        symbol = url.split("/")[-2]
        rows = [
            {"date": d.isoformat(), "adjClose": close if d == SIGNAL and symbol == "SPY" else 100.0}
            for d in days if params["startDate"] <= d.isoformat() <= params["endDate"]
        ]
        return Mock(status_code=200, json=lambda: rows)

    mock = Mock(side_effect=get)
    monkeypatch.setattr(requests, "get", mock)
    return mock


def _advance(state, day, nav, *, ending_equity_usd):
    return signals.advance(
        state, day, history.signal_date_for(day), day_start_nav_usd=Decimal(nav),
        flow=Decimal(0), ending_equity_usd=ending_equity_usd, key=KEY,
    )


def _read(state, book, key=KEY):
    return Checkpoint(state, key).read_weights(
        history.signal_date_for(state.trade_date), scaling_decision(state.scaling), book, TABLE, state.trade_date,
    )


def _plan(state, book, key=KEY):
    planner = build_pilot_planner(lambda *_: _read(state, book, key))
    return planner(history.signal_date_for(state.trade_date), book, LIMITS, scaling_decision(state.scaling))


def _book(nav, price, *, shares=None, cash=990):
    holdings = {TABLE[s]: Decimal(n) for s, n in (shares or {}).items()}
    available = Decimal(cash) - LIMITS.cash_reserve_usd - LIMITS.fee_buffer_usd
    snapshot = _snapshot(holdings=holdings, settled=str(cash), available=str(available))
    exposure = snapshot.risk.exposure
    ask = Decimal(str(price))
    quotes = {s: replace(q, bid=ask - 1, ask=ask) for s, q in exposure.quotes.items()}
    exposure = replace(exposure, trade_date=OPEN.date(), observed_at=OPEN, nav_usd=Decimal(str(nav)), quotes=quotes)
    return replace(snapshot, risk=replace(snapshot.risk, exposure=exposure))


@pytest.mark.parametrize("peak,nav,extra,cash,before,after", [
    (1.249, 9983.60, {"SHY": 70}, 1800, RiskAction.YELLOW, RiskAction.PAUSE_NEW_MONEY),
    (1.428, 9987.20, {"GLD": 34}, 3600, RiskAction.PAUSE_NEW_MONEY, RiskAction.NO_NEW_RISK),
])
def test_current_equity_crosses_od12_threshold_before_rebalance(monkeypatch, peak, nav, extra, cash, before, after):
    _history(monkeypatch, 100)
    old = initial_signal(SIGNAL, 10000.0, peak_index=peak)
    assert old.scaling.action is before
    shares = {"QLD": 31, "QQQ": 9, "IEF": 15, "SCHD": 39} | extra
    state = _advance(old, OPEN.date(), 10000, ending_equity_usd=nav)
    assert state.hwm.equity_usd == nav
    assert state.scaling.action is after
    weights = _read(state, _book(nav, 49.90, shares=shares, cash=cash))
    assert weights.is_valid and not weights.reason_codes
    assert bool(weights.full_target_weights) is (after is RiskAction.PAUSE_NEW_MONEY)


def test_non_rebalance_hold_survives_equity_recovery_at_month_open(monkeypatch):
    _history(monkeypatch, 100)
    old = initial_signal(date(2026, 11, 27), 10000.0, peak_index=1.428)
    held = _advance(old, SIGNAL, 10000, ending_equity_usd=9987.20)
    assert held.scaling.state.hold
    state = _advance(held, OPEN.date(), 10000, ending_equity_usd=10000)
    assert state.scaling.state.hold and state.scaling.drawdown < 0.30
    weights = _read(state, _book(10000, 50, cash=3600))
    assert weights.is_valid and not weights.full_target_weights and not weights.effective_target_weights


# Exact outputs of the original paper service on the synthetic price history.
RISK_ON = {"QLD": 0.15924999999999997, "QQQ": 0.0455, "SHY": 0.35}
SIMPLE = {True: {"QLD": 0.22749999999999998, "SCHD": 0.0975, "SHY": 0.675},
          False: {"SCHD": 0.0975, "SHY": 0.9025000000000001}}


@pytest.mark.parametrize("prior,close,regime", [
    (True, 100, True), (False, 100, False), (True, 90, False), (False, 110, True),
])
@pytest.mark.parametrize("nav,price,fallback", [(50000, 10, False), (1000, 500, True)])
def test_rebalance_equivalence(monkeypatch, prior, close, regime, nav, price, fallback):
    get = _history(monkeypatch, close)
    old = initial_signal(SIGNAL, float(nav), prior)
    state = _advance(old, OPEN.date(), nav - 1, ending_equity_usd=nav)
    assert state.regime_risk_on is regime and state.last_rebalance_signal_date == SIGNAL
    before = state.dump("example")
    get.reset_mock()
    history.signal_inputs.cache_clear()
    actual = _read(state, _book(nav, price))
    full = {"GLD": 0.17062499999999997, "SCHD": 0.195, "SPY" if close > 100 else "IEF": 0.07962499999999999}
    full.update(RISK_ON if regime else {"SHY": 0.55475})
    assert actual.is_valid and not actual.reason_codes
    assert actual.full_target_weights == full
    assert actual.used_simplified_fallback is fallback
    assert actual.effective_target_weights == (SIMPLE[regime] if fallback else full)
    assert sorted(c.args[0].split("/")[-2] for c in get.call_args_list) == sorted(TABLE)
    assert state.dump("example") == before


def test_missing_execution_ask_preserves_signal_symbol_reason(monkeypatch):
    _history(monkeypatch)
    old = initial_signal(SIGNAL)
    state = _advance(old, OPEN.date(), 999, ending_equity_usd=1000)
    book = _book(1000, 10)
    quotes = dict(book.risk.exposure.quotes)
    quotes.pop("GLDM")
    book = replace(book, risk=replace(book.risk, exposure=replace(book.risk.exposure, quotes=quotes)))
    actual = _read(state, book)
    assert not actual.is_valid and actual.reason_codes == ("INVALID_PRICE_GLD",)


@pytest.mark.parametrize("working", [False, True])
def test_non_rebalance_zero_order_day_and_daily_risk(monkeypatch, working):
    get = _history(monkeypatch)
    old = _advance(initial_signal(SIGNAL), OPEN.date(), 999, ending_equity_usd=1000)
    day = OPEN.date() + timedelta(days=1)
    get.reset_mock()
    state = _advance(old, day, 1000, ending_equity_usd=990)
    assert state.weights == old.weights and state.regime_risk_on == old.regime_risk_on
    assert state.last_rebalance_signal_date == SIGNAL and state.hwm.equity_usd == 990
    snapshot = _snapshot(holdings={"QLD": Decimal(5)}, working=(_working("buy", 1),) if working else ())
    snapshot = replace(snapshot, risk=replace(snapshot.risk, exposure=replace(snapshot.risk.exposure, trade_date=day)))
    weights = _read(state, snapshot)
    plan = _plan(state, snapshot)
    assert plan.is_valid == weights.is_valid == (not working)
    assert weights.reason_codes == plan.reason_codes == (("working_orders_present",) if working else ())
    assert not plan.orders and not plan.targets and not plan.frozen_targets
    if not working:
        assert not plan.rebalance
    get.assert_not_called()


@pytest.mark.parametrize("fault", ["key", "blank", "timeout", "redirect", "partial", "duplicate", "bool", "nan", "spy"])
def test_bad_history_never_reuses_the_rolls_weights(monkeypatch, fault):
    get = _history(monkeypatch)
    state = _advance(initial_signal(SIGNAL), OPEN.date(), 999, ending_equity_usd=1000)
    original = get.side_effect

    def fail(url, **kwargs):
        response = original(url, **kwargs)
        rows = response.json()
        if fault == "timeout":
            raise TimeoutError
        if fault == "redirect":
            response.status_code = 302
        if fault == "partial":
            rows.pop()
        if fault == "duplicate":
            rows.append(rows[-1])
        if fault in ("bool", "nan"):
            rows[-1]["adjClose"] = True if fault == "bool" else float("nan")
        if fault == "spy" and "/SPY/" in url:
            rows.pop(-2)
        return response

    get.side_effect = fail
    history.signal_inputs.cache_clear()
    key = {"key": "", "blank": " "}.get(fault, KEY)
    plan = _plan(state, _book(1000, 20), key)
    assert not plan.is_valid and plan.reason_codes == ("PILOT_SIGNAL_HISTORY_UNAVAILABLE",)
    assert not plan.orders


def test_signal_follows_xnys_holiday_and_weekend():
    assert history.signal_date_for(date(2027, 1, 4)) == date(2026, 12, 31)


def test_changed_month_end_cannot_replace_the_checkpoint_during_planning(monkeypatch):
    _history(monkeypatch, close=90)
    old = initial_signal(SIGNAL)
    state = _advance(old, OPEN.date(), 999, ending_equity_usd=1000)
    before = state.dump("example")
    _history(monkeypatch, close=110)
    plan = _plan(state, _book(1000, 5))
    assert not plan.is_valid and not plan.orders and plan.reason_codes == ("PILOT_SIGNAL_CHANGED",)
    assert state.dump("example") == before


def test_fallback_uses_snapshot_nav_and_asks_and_keeps_pilot_limits(monkeypatch):
    _history(monkeypatch)
    old = initial_signal(SIGNAL)
    state = _advance(old, OPEN.date(), 1000, ending_equity_usd=1100)
    snapshot = _book(1000, 55)
    assert not _read(state, _book(1100, 55)).used_simplified_fallback
    assert not _read(state, _book(1000, 45)).used_simplified_fallback
    assert _read(state, snapshot).effective_target_weights == SIMPLE[True]
    plan = _plan(state, snapshot)
    assert plan.targets == {TABLE[s]: Decimal(str(v)) for s, v in SIMPLE[True].items()}
    assert not plan.orders and not plan.is_valid and plan.reason_codes


@pytest.mark.parametrize("spy_close, expected_symbols", [
    (110.0, {"GLDM", "QLD", "QNDX", "SCHD", "SHY", "SPYM"}),
    (80.0, {"GLDM", "IEF", "SCHD", "SHY"}),
])
def test_full_book_is_kept_at_2000_usd_and_real_etf_prices_within_signed_caps(
    monkeypatch, spy_close, expected_symbols,
):
    _history(monkeypatch, close=spy_close)
    old = initial_signal(SIGNAL)
    state = _advance(old, OPEN.date(), 2000, ending_equity_usd=2000)
    real_asks = {
        "GLDM": Decimal("72.12"), "SPYM": Decimal("85.55"), "QNDX": Decimal("22.97"),
        "QLD": Decimal("77.10"), "SCHD": Decimal("34.19"), "XLK": Decimal("168.27"),
        "IEF": Decimal("90.95"), "SHY": Decimal("81.11"),
    }
    limits = replace(
        LIMITS,
        cap_record=replace(
            LIMITS.cap_record,
            signed_at=datetime(2026, 11, 30, 0, tzinfo=timezone.utc),
            valid_until=datetime(2027, 2, 28, 0, tzinfo=timezone.utc),
        ),
        initial_nav_usd=Decimal("2000.00"),
        max_order_notional_usd=Decimal("600.00"),
        max_daily_turnover_usd=Decimal("2000.00"),
        max_position_usd_by_symbol={
            "GLDM": Decimal("900"), "IEF": Decimal("600"), "QLD": Decimal("1000"),
            "QNDX": Decimal("700"), "SCHD": Decimal("800"), "SHY": Decimal("2000"),
            "SPYM": Decimal("600"), "XLK": Decimal("600"),
        },
        nominal_caps={
            "GLDM": Decimal("0.45"), "IEF": Decimal("0.30"), "QLD": Decimal("0.50"),
            "QNDX": Decimal("0.35"), "SCHD": Decimal("0.40"), "SHY": Decimal("1.00"),
            "SPYM": Decimal("0.30"), "XLK": Decimal("0.30"),
        },
        product_leverage_factors={
            "GLDM": 1, "IEF": 1, "QLD": 2, "QNDX": 1, "SCHD": 1, "SHY": 1, "SPYM": 1, "XLK": 1,
        },
        total_nominal_exposure_cap=Decimal("1.0"),
        total_effective_exposure_cap=Decimal("1.5"),
        max_positions=8,
        cash_reserve_usd=Decimal("20.00"),
        fee_buffer_usd=Decimal("5.00"),
        no_trade_band_bps=Decimal("25"),
    )
    base_snapshot = _snapshot(settled="2000", available="1975")
    quotes = {
        s: replace(base_snapshot.risk.exposure.quotes[s], bid=ask - Decimal("0.01"), ask=ask)
        for s, ask in real_asks.items()
    }
    exposure = replace(
        base_snapshot.risk.exposure,
        trade_date=OPEN.date(),
        observed_at=OPEN,
        nav_usd=Decimal("2000"),
        quotes=quotes,
    )
    snapshot = replace(base_snapshot, risk=replace(base_snapshot.risk, exposure=exposure))
    scaling = scaling_decision(state.scaling)
    weights = _read(state, snapshot)
    assert weights.used_simplified_fallback is False
    plan = build_pilot_planner(lambda *_: weights)(SIGNAL, snapshot, limits, scaling)
    assert plan.is_valid and not plan.reason_codes
    assert set(plan.targets) == expected_symbols
    assert plan.frozen_targets == plan.targets
    assert plan.orders
    assert all(order.symbol in expected_symbols for order in plan.orders)
    assert all(order.quantity * real_asks[order.symbol] <= Decimal("600.00") for order in plan.orders)


PRICES = dict(GLDM=68.20, SPYM=79.62, QNDX=22.73, QLD=77.10, SCHD=34.19, XLK=168.27, IEF=90.95, SHY=81.11)


def test_core_alone_selects_fallback(monkeypatch):
    _history(monkeypatch)
    state = _advance(initial_signal(SIGNAL, 1000), OPEN.date(), 1000, ending_equity_usd=1000)
    scaling = scaling_decision(state.scaling)
    limits = limits_for(data=_document())
    for cents, fallback in ((79.62, False), (79.63, True)):
        for price in (20, 500):
            snapshot = trend_book(price=price)
            exposure = snapshot.risk.exposure
            quotes = dict(exposure.quotes)
            for s, value in (PRICES | {"SPYM": cents}).items():
                quotes[s] = replace(quotes[s], ask=Decimal(str(value)), bid=Decimal(str(value)) - Decimal(".01"))
            book = replace(snapshot, risk=replace(snapshot.risk, exposure=replace(
                exposure, quotes=quotes, nav_usd=Decimal(1000),
            )))
            weights = checkpoint_weights(state, book, scaling, TABLE9, KEY)
            assert weights.used_simplified_fallback is fallback
            plan = build_pilot_planner(Mock(return_value=weights))(DAY, book, limits, scaling)
            assert plan.is_valid and plan.targets == plan.frozen_targets
            assert plan.targets["DBMF"] == Decimal(".1")
            assert ("SPYM" not in plan.targets) is fallback
            assert any(o.symbol == "DBMF" for o in plan.orders) is (price == 20)


ANCHOR = date(2026, 9, 30)


@pytest.fixture
def prices(monkeypatch):
    history.signal_inputs.cache_clear()
    days = history.sessions(OPEN.date()) + history.sessions(date(2027, 1, 4))
    data = {symbol: dict.fromkeys(days, 100.) for symbol in history.SYMBOLS}

    def get(url, *, params, **kwargs):
        symbol = url.split("/")[-2]
        rows = [{"date": d.isoformat(), "adjClose": px} for d, px in data[symbol].items()
                if params["startDate"] <= d.isoformat()]
        return Mock(status_code=200, json=lambda: rows)

    monkeypatch.setattr(requests, "get", get)
    yield data
    history.signal_inputs.cache_clear()


def _fresh(day=DAY):
    return signals.fresh_start(day, replace(LIMITS, initial_nav_usd=Decimal(2000)), KEY)


@pytest.mark.parametrize("tier", ["LOSS_LIMIT_50", "LOSS_LIMIT_33", "LOSS_LIMIT_035", "loss_limit_30", ""])
def test_unknown_tier_refused_by_policy_approval_and_checkpoint(tier):
    with pytest.raises(V2PolicySpecError):
        load_v2_policy().capital_scaling_config(tier)
    with pytest.raises(PilotLimitError):
        limits_for(data=dict(_document(), risk_tier=tier))
    with pytest.raises(ValueError):
        signals.SignalState.decode(dict(initial_signal().encode(), risk_tier=tier))


@pytest.mark.parametrize("tier,reference,floor", [
    ("CAPITAL_PRESERVATION", .35, 1500), ("BALANCED_COMPOUNDING", .65, 1500),
    ("GROWTH_COMPOUNDING", 1., 1500),
    ("LOSS_LIMIT_15", .35, 1000), ("LOSS_LIMIT_20", .45, 1000),
    ("LOSS_LIMIT_25", .55, 1000), ("LOSS_LIMIT_30", .65, 1000),
    ("LOSS_LIMIT_35", .75, 1000), ("LOSS_LIMIT_40", .90, 1000),
])
def test_registered_risk_on_full_book(prices, tier, reference, floor):
    prices["SPY"][ANCHOR] = 110.
    data = dict(_document(), risk_tier=tier, lambda_ref=reference, trend=dict(TREND, shy_floor_bps=floor))
    with pytest.raises(PilotLimitError):
        limits_for(data=dict(data, lambda_ref=.50))
    limits = limits_for(data=data)
    state = signals.fresh_start(DAY, limits, KEY)
    assert signals.parse_signal(state.dump("example"), "example", tier) == state
    scaling = scaling_decision(state.scaling)
    assert state.regime_risk_on and scaling.lambda_eff == reference
    book = replace(trend_book(), sizing_nav=Decimal(1000))
    weights = checkpoint_weights(state, book, scaling, TABLE9, KEY)
    assert not weights.used_simplified_fallback
    plan = build_pilot_planner(lambda *_: weights)(SIGNAL, book, limits, scaling)
    assert plan.is_valid and plan.orders and plan.targets == plan.frozen_targets
    assert weights.full_target_weights.get("SHY", 0) == round(1 - reference, 12)
    debit = min(.10, max(0., 1 - reference - floor / 10_000))
    assert float(plan.targets.get("DBMF", 0)) == pytest.approx(debit)
    assert float(plan.targets.get("SHY", 0)) == pytest.approx(1 - reference - debit)
    assert float(plan.targets["SCHD"]) == pytest.approx(.30 * reference)


@pytest.mark.parametrize("risk_on", [False, True])
def test_first_session_uses_last_decisive_month_then_holds(monkeypatch, prices, risk_on):
    # October and November are in-band. An opposite intra-month move must not set the prior.
    prices["SPY"][ANCHOR] = 110. if risk_on else 90.
    prices["SPY"][date(2026, 10, 15)] = 80. if risk_on else 120.
    expected = signals.portfolio(OPEN.date(), risk_on, load_v2_policy(), KEY)
    for series in prices.values():
        series[date(2026, 12, 7)] = 10. if risk_on else 300.
    state = _fresh()
    assert state.prior_regime_risk_on is state.regime_risk_on is risk_on
    assert state.weights == expected.target_weights and state.last_rebalance_signal_date == SIGNAL
    for series in prices.values():
        series[date(2026, 12, 7)] = 400. if risk_on else 1.
    assert _fresh() == state


def test_delayed_first_execution_and_next_month(prices):
    prices["SPY"][ANCHOR] = 90.
    state = _fresh(date(2026, 12, 30))
    close = date(2026, 12, 31)
    rolled = _advance(state, close, 2000, ending_equity_usd=2000.)
    assert rolled.initial_build == "pending" and rolled.regime_risk_on is False
    built = replace(rolled, initial_build=close.isoformat())
    prices["SPY"][close] = 110.
    next_day = date(2027, 1, 4)
    opened = _advance(built, next_day, 2000, ending_equity_usd=1999.)
    assert opened.initial_build is None and opened.last_rebalance_signal_date == close
    assert opened.prior_regime_risk_on is False and opened.regime_risk_on is True
    assert opened.hwm.underwater_sessions == 1
    assert opened == _advance(replace(built, initial_build=None), next_day, 2000,
                              ending_equity_usd=1999.)


@pytest.mark.parametrize("fault", ["undetermined", "missing_prior", "missing_month_end", "stale", "invalid"])
def test_bad_registration_history_refuses(prices, fault):
    if fault != "undetermined":
        prices["SPY"][ANCHOR] = 110.
    if fault == "missing_prior":
        del prices["SPY"][date(2025, 12, 31)]
    if fault == "missing_month_end":
        del prices["GLD"][date(2026, 10, 30)]
    if fault == "stale":
        del prices["SPY"][SIGNAL]
    if fault == "invalid":
        prices["SPY"][ANCHOR] = float("nan")
    with pytest.raises(signals.SignalError, match="PILOT_SIGNAL_HISTORY_UNAVAILABLE"):
        _fresh()


def test_only_successful_immutable_history_is_memoized_per_day(monkeypatch):
    history.signal_inputs.cache_clear()
    first, second = date(2026, 12, 1), date(2027, 1, 4)
    prices = dict.fromkeys(history.sessions(first) + history.sessions(second), 100.0)
    fetch = Mock(side_effect=[TimeoutError(), *([prices] * 16)])
    monkeypatch.setattr(history, "_prices", fetch)
    try:
        with pytest.raises(TimeoutError):
            history.signal_inputs(first, KEY)
        for day in (first, second):
            monthly, spy = history.signal_inputs(day, KEY)
            with pytest.raises(TypeError):
                monthly["SPY"] = ()
            with pytest.raises(TypeError):
                monthly["SPY"][0] = 2
            with pytest.raises(TypeError):
                spy[0] = 3
            assert history.signal_inputs(day, KEY) == (monthly, spy)
        assert fetch.call_count == 17
    finally:
        history.signal_inputs.cache_clear()


@pytest.mark.parametrize("fault", ["duplicate", "schema", "whitespace", "type", "tier", "registration"])
def test_bad_checkpoint_stops_before_a_plan(fault):
    state = initial_signal()
    text = state.dump("example")
    assert signals.parse_signal(text, "example", state.risk_tier) == state
    assert signals.SignalState.decode(state.encode()).dump("example") == text
    data = json.loads(text)
    if fault == "registration":
        data["registration_sha256"] = "other"
    if fault == "schema":
        data["schema_version"] = "other"
    if fault == "type":
        data["regime_risk_on"] = 1
    if fault == "tier":
        data["risk_tier"] = "GROWTH_COMPOUNDING"
    body = canonical_json_bytes(data).decode()
    if fault == "whitespace":
        body += " "
    if fault == "duplicate":
        body = '{"weights":{},' + body[1:]
    with pytest.raises(ValueError):
        signals.parse_signal(body, "example", state.risk_tier)


def test_checkpoint_rejects_stale_signal_day_or_changed_scaling_before_history(monkeypatch):
    get = _history(monkeypatch)
    state = _advance(initial_signal(SIGNAL), OPEN.date(), 999, ending_equity_usd=1000)
    get.reset_mock()
    history.signal_inputs.cache_clear()
    checkpoint = Checkpoint(state, KEY)
    book = _book(1000, 20)
    scaling = scaling_decision(state.scaling)
    for signal, today in [(SIGNAL - timedelta(days=1), OPEN.date()), (SIGNAL, DAY)]:
        result = checkpoint.read_weights(signal, scaling, book, TABLE, today)
        assert not result.is_valid and result.reason_codes == ("INVALID_SIGNAL_DATE",)
    changed = replace(scaling, nav_s=scaling.nav_s + 1)
    result = checkpoint.read_weights(SIGNAL, changed, book, TABLE, OPEN.date())
    assert not result.is_valid and result.reason_codes == ("OD12_DECISION_CHANGED",)
    get.assert_not_called()
