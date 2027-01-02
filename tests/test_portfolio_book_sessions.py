"""Session admission and trade-day accounting with the synthetic broker."""

from dataclasses import replace
from datetime import date, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from portfolio_book_market import Job, START, calendar, offline
from quant_platform_kit.markets.sessions import resolve_market_session
from quant_platform_kit.portfolio_book import job, runner, sessions
from quant_platform_kit.portfolio_book.reconciliation import balances

FRIDAY = START.replace(day=11, hour=21)
SATURDAY = START.replace(day=12)
SUNDAY = START.replace(day=13, hour=19, minute=59)
MONDAY = date(2026, 12, 14)
TUESDAY = MONDAY + timedelta(days=1)
ALL = frozenset({"overnight", "pre_market", "regular", "post_market", "weekend"})


@pytest.fixture(autouse=True)
def market(monkeypatch):
    offline(monkeypatch)
    monkeypatch.setattr(sessions, "resolve_market_session", lambda **kw: (calendar().get(kw["now"].date()), None))


def configured(at, names=ALL):
    j = Job(at=at)
    j.cfg = replace(j.cfg, enabled_sessions=names)
    j.b.capabilities = replace(j.b.capabilities, supported_sessions=names)
    return j


def test_regular_only_defaults_and_explicit_settings_agree():
    j = Job(at=SATURDAY)
    assert j.cfg.enabled_sessions == j.b.capabilities.supported_sessions == frozenset({"regular"})
    blocked = j.run()
    j.cfg = replace(j.cfg, enabled_sessions=frozenset({"regular"}))
    assert j.run() == blocked and blocked["reason"] == "session_closed"
    assert j.j.head().sequence == 0 and not j.b.sent


@pytest.mark.parametrize("names", [frozenset(), frozenset({"regular", "other"}), "regular", None])
def test_reject_invalid_settings(names):
    with pytest.raises(ValueError, match="invalid_sessions"):
        runner.Settings("paper", enabled_sessions=names)


@pytest.mark.parametrize("at,phase,reason", [
    (FRIDAY, "weekend", "order_accepted"),
    (SATURDAY, "weekend", "order_accepted"),
    (SUNDAY, "weekend", "window_closed"),
    (SUNDAY.replace(hour=20, minute=30), "weekend", "session_closed"),
    (SUNDAY.replace(hour=21, minute=30), "weekend", "session_closed"),
    (SUNDAY.replace(hour=21, minute=30), "overnight", "order_accepted"),
    (START.replace(day=14, hour=3, minute=30), "overnight", "window_closed"),
    (START.replace(day=14, hour=4), "pre_market", "order_accepted"),
    (START.replace(day=14, hour=9), "pre_market", "window_closed"),
    (START.replace(day=14, hour=16), "post_market", "order_accepted"),
])
def test_only_the_current_window(at, phase, reason):
    j = configured(at, frozenset({phase}))
    asked = []
    j.closes = lambda day: asked.append(day) or j.b.prices
    result = j.run()
    assert result["reason"] == reason
    assert bool(j.b.sent) == (reason == "order_accepted")
    assert all(order.kind == "limit" for order, _ in j.b.sent)
    if reason != "session_closed":
        head = j.j.head()
        assert head.risk.trade_date == MONDAY
        assert head.signal["trade_date"] == MONDAY.isoformat()
        assert set(asked) == {FRIDAY.date()}


def test_monday_holiday_and_overnight_closure():
    saturday = SATURDAY.replace(year=2027, month=1, day=16)
    j = configured(saturday)
    asked = []
    j.closes = lambda day: asked.append(day) or j.b.prices
    assert j.run()["reason"] == "order_accepted"
    assert j.j.head().risk.trade_date == date(2027, 1, 19)
    j.b.instant = saturday.replace(day=17, hour=21)
    assert j.run()["reason"] == "session_closed"
    j.b.instant = saturday.replace(day=18)
    assert j.run()["reason"] == "session_closed"
    j.b.instant = saturday.replace(day=18, hour=21)
    assert j.run()["broker_reconciliation"] == "exact"
    assert set(asked) == {date(2027, 1, 15)}


def test_configured_calendar_and_new_york_weekend_across_dst(monkeypatch):
    monkeypatch.setattr(sessions, "resolve_market_session", resolve_market_session)
    friday = FRIDAY.replace(year=2027, month=3, day=12, hour=20)
    j = configured(friday)
    j.b.instant = friday.astimezone(timezone.utc)
    assert j.run()["reason"] == "order_accepted"
    assert j.j.head().risk.trade_date == date(2027, 3, 15)
    j.b.instant = (friday + timedelta(days=2)).astimezone(timezone.utc)
    assert j.run()["reason"] == "session_closed"
    assert len(j.b.sent) == 1


@pytest.mark.parametrize("hour,minute,reason", [
    (12, 30, "window_closed"), (13, 0, "order_accepted"), (16, 30, "window_closed"), (17, 0, "session_closed"),
])
def test_early_close_and_short_post_market(hour, minute, reason):
    at = START.replace(day=24, hour=hour, minute=minute)
    j = configured(at)
    assert j.run()["reason"] == reason


@pytest.mark.parametrize("lane", ["shadow", "paper", "live"])
def test_unsupported_session_before_order_planning(lane, monkeypatch):
    j = Job(at=SATURDAY)
    j.cfg = replace(j.cfg, lane=lane, enabled_sessions=ALL)
    monkeypatch.setattr(runner, "_controls", lambda *args: None)
    assert j.run()["reason"] == "unsupported_session"
    assert not j.b.reads and not j.b.sent and not j.b.cancelled and j.j.head().sequence == 0


def test_calendar_failure_does_not_look_like_a_holiday(monkeypatch):
    j = configured(SATURDAY)
    j.cfg = replace(j.cfg, calendar="configured")

    def resolve(**kw):
        assert kw["calendar_name"] == j.cfg.calendar
        day = kw["now"].date()
        if day == MONDAY:
            return None, RuntimeError("unavailable")
        return calendar().get(day), None

    monkeypatch.setattr(sessions, "resolve_market_session", resolve)
    assert j.run()["reason"] == "calendar_unavailable"
    assert not j.b.reads and not j.b.sent and j.j.head().sequence == 0


def test_disagreement_about_the_last_official_close_blocks(monkeypatch):
    j = configured(SATURDAY)
    monkeypatch.setattr(sessions, "resolve_market_session", lambda **kw: (
        None if kw["now"].date() == FRIDAY.date() else calendar().get(kw["now"].date()), None))
    assert j.run()["reason"] == "calendar_unavailable"
    assert not j.b.sent and j.j.head().sequence == 0


@pytest.mark.parametrize("cancel", [False, True])
def test_cannot_cross_into_another_enabled_window(cancel):
    j = configured(START.replace(hour=8))
    if cancel:
        j.b.outcome = "working"
        assert j.run()["reason"] == "order_accepted"
        j.b.tick()
    read = j.read_halt

    def cross_boundary():
        j.b.instant = START.replace(hour=9, minute=30)
        return read()

    j.read_halt = cross_boundary
    assert j.run()["reason"] == "session_closed"
    assert len(j.b.sent) == int(cancel) and not j.b.cancelled


def test_lost_weekend_order_is_not_retired_on_monday():
    j = configured(SATURDAY)
    j.b.outcome = "lost"
    assert j.run()["state"] == "waiting_for_broker"
    j.b.tick(MONDAY)
    assert j.run()["reason"] == "order_unknown"
    assert len(j.b.sent) == len(j.j.head().attempts) == 1
    j.b.tick(TUESDAY)
    assert j.run()["reason"] == "no_order" and not j.j.head().attempts


def test_weekend_turnover_is_still_spent_on_monday():
    j = configured(SATURDAY)
    j.limits = replace(j.limits, max_daily_turnover_usd=next(iter(j.b.prices.values())))
    assert j.run()["reason"] == "order_accepted"
    j.b.tick(MONDAY)
    result = j.run()
    assert len(j.b.sent) == len(result["orders"]) == 1
    assert result["reason"] == "no_order"


@pytest.mark.parametrize("broker_dated", [False, True])
def test_saturday_buy_monday_reconciliation_and_settlement(broker_dated):
    j = configured(SATURDAY)
    b, currency = j.b, j.cfg.currency
    assert j.run()["reason"] == "order_accepted"
    order, _ = b.sent[0]
    assert order.side == "buy" and order.quantity == 1
    stamp = SATURDAY.replace(day=14, hour=0) if broker_dated else SATURDAY
    b.fill_log["fill-0"] = replace(b.fill_log["fill-0"], at=stamp, fee=D("0.25"))
    b.cash[currency] -= D("0.25")
    b.movement("deposit", 30, currency)
    b.tick(MONDAY)
    # The broker reports the unsettled amount through Monday, the fill's trade date.
    b.unsettled = b.cash[currency] - D(2)
    for _ in range(2):
        result = j.run()
        head = j.j.head()
        assert result["broker_reconciliation"] == "exact" and result["reason"] == "no_order"
        assert D(result["cash"]["settled"]) == 2 and len(b.sent) == 1
        assert len(result["orders"]) == len(head.fills) == 1
        assert head.risk.trade_date == MONDAY and head.risk.day_start_nav_usd == j.limits.initial_nav_usd
        assert head.flows == b.flows and head.fees == {currency: D("0.25")}
        assert balances(head) == (b.cash, b.positions)
    b.tick(TUESDAY)
    b.unsettled = D(0)
    result = j.run()
    head = j.j.head()
    assert D(result["cash"]["settled"]) == j.limits.initial_nav_usd - order.limit + 30 - D("0.25")
    assert not head.fills and head.fees == {currency: D("0.25")} and head.flows == b.flows
    assert head.risk.day_start_nav_usd == j.limits.initial_nav_usd + 30 - D("0.25")
    assert D(head.risk.history["flow"]) == 30 and balances(head) == (b.cash, b.positions)


def test_friday_roll_excludes_after_hours_postings_and_uses_month_end_close():
    friday = START.replace(year=2027, month=4, day=30)
    j = configured(friday)
    b, currency = j.b, j.cfg.currency
    prices = b.prices.copy()
    asked = []
    j.closes = lambda day: asked.append(day) or prices
    assert j.run()["reason"] == "order_accepted"
    b.instant = friday.replace(hour=20)
    b.movement("deposit", 25, currency)
    b.movement("fee", -1, currency)
    b.fill(b.manual(b.sent[0][0]))
    b.fill_log["fill-1"] = replace(b.fill_log["fill-1"], fee=D("0.50"))
    b.cash[currency] -= D("0.50")
    b.prices[b.sent[0][0].symbol] += 1
    j.stop = replace(j.stop, enabled=False)
    assert j.run()["reason"] == "manual_stop"
    head = j.j.head()
    assert head.risk.trade_date == date(2027, 5, 3)
    assert head.risk.day_start_nav_usd == j.limits.initial_nav_usd
    assert D(head.risk.history["flow"]) == 0 and head.flows == {currency: 25}
    assert head.fees == {currency: D("1.50")} and balances(head) == (b.cash, b.positions)
    assert head.signal["last_rebalance_signal_date"] == friday.date().isoformat()
    assert asked[-1] == friday.date()


def test_daily_loss_stays_latched_through_monday():
    j = configured(SATURDAY)
    b, currency = j.b, j.cfg.currency
    assert j.run()["reason"] == "order_accepted"
    b.movement("fee", -j.limits.max_daily_loss_usd, currency)
    assert j.run()["daily_locked"]
    b.movement("interest", j.limits.max_daily_loss_usd, currency)
    for at in (SUNDAY, SUNDAY.replace(hour=21), START.replace(day=14)):
        b.instant = at
        assert j.run()["daily_locked"]
        assert j.j.head().risk.daily_latched_on == MONDAY and len(b.sent) == 1
    b.tick(TUESDAY)
    assert not j.run()["daily_locked"]


def test_late_answer_across_the_rollover_keeps_the_new_day_without_buys():
    friday = START.replace(year=2027, month=4, day=30)
    j = configured(friday)
    b, currency = j.b, j.cfg.currency
    b.outcome = "lost"
    assert j.run()["state"] == "waiting_for_broker"
    b.movement("interest", 10, currency)  # The gain of Friday hides a part of the later loss.
    b.instant = friday.replace(hour=20, minute=5)
    b.movement("fee", -j.limits.max_daily_loss_usd, currency)
    assert j.run()["daily_locked"] and len(b.sent) == 1
    b.movement("interest", j.limits.max_daily_loss_usd, currency)
    b.outcome = "filled"
    history = b.orders
    b.orders = lambda since: replace(history(since), closed_through=friday.date())
    for hour in (21, 22):
        b.instant = friday.replace(hour=hour, minute=30)
        assert j.run()["daily_locked"] and len(b.sent) == 1
        head = j.j.head()
        assert head.risk.trade_date == head.risk.daily_latched_on == date(2027, 5, 3) and not head.attempts
    b.orders = history
    b.tick(date(2027, 5, 4))
    assert not j.run()["daily_locked"]


@pytest.mark.parametrize("names", [runner.REGULAR, ALL])
def test_lock_survives_the_catch_up_over_several_days(names):
    j = configured(START.replace(year=2027, month=4, day=28), names)
    b, currency = j.b, j.cfg.currency
    b.outcome = "lost"
    assert j.run()["state"] == "waiting_for_broker"
    monday = date(2027, 5, 3)
    b.instant = START.replace(year=2027, month=5, day=3)
    b.movement("fee", -j.limits.max_daily_loss_usd, currency)
    assert j.run()["daily_locked"]
    b.movement("interest", j.limits.max_daily_loss_usd, currency)
    b.outcome = "filled"
    history = b.orders
    b.orders = lambda since: replace(history(since), closed_through=date(2027, 4, 30))
    for _ in range(2):
        b.tick()
        assert j.run()["daily_locked"] and len(b.sent) == 1
        risk = j.j.head().risk
        assert risk.trade_date == risk.daily_latched_on == monday
    b.orders = history
    b.tick(date(2027, 5, 4))
    assert not j.run()["daily_locked"]


@pytest.mark.parametrize("fold", [0, 1])
def test_fills_in_the_repeated_hour_stay_reconciled(fold):
    sunday = START.replace(year=2027, month=11, day=7, hour=1, minute=15, fold=fold)
    j = configured(START.replace(year=2027, month=10, day=29))
    b = j.b
    b.instant = sunday
    assert j.run()["reason"] == "order_accepted"
    j.stop = replace(j.stop, enabled=False)  # Later runs only read.
    for at in (sunday.replace(minute=20), sunday.replace(hour=12), START.replace(year=2027, month=11, day=8)):
        b.instant = at
        assert j.run()["broker_reconciliation"] == "exact"
        assert len(j.j.head().fills) == len(b.fill_log) and not j.j.head().conflicts


def test_job_uses_parsed_adapter_sessions_and_an_aware_utc_clock(monkeypatch):
    j = configured(SATURDAY)
    adapter = SimpleNamespace(currency=j.cfg.currency, calendar=j.cfg.calendar, timezone=j.cfg.timezone)
    cfg = SimpleNamespace(lane="shadow", journal=lambda store: j.j, history_secret="history")
    platform = SimpleNamespace(connect=lambda *args: j.b, closes=lambda *args: j.b.prices)
    monkeypatch.setattr(job, "now", lambda: j.b.now.astimezone(timezone.utc))
    monkeypatch.setattr(job, "secret", lambda ref: "synthetic")
    monkeypatch.setattr(job, "_approval", lambda *args: j.limits)
    for enabled, reason in [(None, "session_closed"), (frozenset(), "invalid_sessions"), (ALL, "shadow")]:
        if enabled is not None:
            adapter.enabled_sessions = enabled
        assert job._observe(platform, cfg, adapter, j.j.store, job.now())["reason"] == reason
    assert j.j.head().intended and not j.b.sent
