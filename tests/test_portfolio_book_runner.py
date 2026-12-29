"""Run the account job from the immutable head on every call."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from threading import Barrier

import pandas_market_calendars
import pytest

from portfolio_book_market import Job, START, approval, offline, runner
from portfolio_book_simulator import Crash
from portfolio_book_support import TREND, _approval
from quant_platform_kit.common.runtime_control_client import RuntimeControlDecision
from quant_platform_kit.portfolio_book.broker import Answer, Order
from quant_platform_kit.portfolio_book.reconciliation import balances

NEXT = date(2026, 12, 9)
JAN = date(2027, 1, 4)


@pytest.fixture(autouse=True)
def market(monkeypatch):
    offline(monkeypatch)


def test_build_smoke_monthly_and_manual_exit():
    j = Job()
    b = j.b
    assert j.run()["reason"] == "order_accepted"
    assert b.sent[0][0].quantity == 1 and not j.j.head().tested
    assert j.run()["reason"] == "order_accepted"
    assert j.j.head().tested and b.sent[1][0].quantity > 1
    final = j.finish()
    assert len(b.sent) > 5 and final["schedule"]["book"] == "full"
    assert sum(o.quantity * o.limit for o, tag in b.sent) <= 1000
    before = b.positions.copy()
    b.tick(NEXT)
    b.movement("deposit", 200, "USD")
    assert not j.run()["orders"]
    assert before == b.positions
    for s, n in before.items():
        b.fill(b.manual(Order(s, "sell", n, b.prices[s], "limit")))
    assert j.run()["reason"] == "no_order" and not b.positions
    b.movement("withdrawal", -250, "USD")
    assert j.run()["reason"] == "no_order"
    b.tick(JAN)
    result = j.finish()
    assert b.positions and b.positions != before
    assert result["broker_reconciliation"] == "exact"
    assert D(result["schedule"]["flow"]) == -50
    assert D(result["schedule"]["index"]) == 1
    assert balances(j.j.head()) == (b.cash, b.positions)


def test_deposit_waits_for_month_open_and_monthly_sells_first():
    j = Job(cash=800)
    j.limits = replace(j.limits, initial_nav_usd=D(800))
    j.finish()
    b = j.b
    old = b.positions.copy()
    b.movement("deposit", 200, "USD")
    assert j.run()["reason"] == "no_order"
    b.tick(NEXT)
    assert j.run()["reason"] == "no_order" and b.positions == old
    assert D(j.j.head().signal["funds"]["held_cash"]) == 200
    b.tick(JAN)
    result = j.finish()
    assert D(j.j.head().signal["funds"]["held_cash"]) == 0
    sides = [r["side"] for r in result["orders"]]
    assert "buy" in sides and "sell" in sides
    assert sides == sorted(sides, reverse=True)
    assert b.cash["USD"] < 30


def test_shadow_has_no_attempt_and_records_order():
    j = Job()
    j.cfg = runner.Settings("shadow")
    result = j.run()
    assert result["reason"] == "shadow"
    assert int(result["intended"]["quantity"]) == j.j.head().intended.quantity > 1
    assert not j.j.head().attempts and not j.b.sent and not j.b.cancelled
    assert "account-key" not in json.dumps(result)


@pytest.mark.parametrize("fault", ["frozen", "unsettled", "missing", "cap", "order", "daily", "source",
                                   "unknown_lane", "real_paper", "unsellable", "market_closed", "cutoff"])
def test_admission(fault, monkeypatch):
    j = Job()
    b = j.b
    if fault == "frozen":
        b.frozen = D(999)
    elif fault == "unsettled":
        b.unsettled = D(1000)
    elif fault == "missing":
        b.cash.clear()
    elif fault == "cap":
        j.limits = replace(j.limits, max_position_usd_by_symbol=dict.fromkeys(b.prices, D(1)))
    elif fault == "order":
        j.limits = replace(j.limits, max_order_notional_usd=D(1))
    elif fault == "daily":
        j.limits = replace(j.limits, max_daily_turnover_usd=D(1))
    elif fault == "source":
        j.limits = replace(j.limits, allowed_quote_sources=frozenset({"other"}))
    elif fault == "unknown_lane":
        j.cfg = runner.Settings("invalid")
        b.capabilities = replace(b.capabilities, simulated_account=False)
    elif fault == "real_paper":
        b.capabilities = replace(b.capabilities, simulated_account=False)
    elif fault == "unsellable":
        j = Job(cash=0, holdings={"XLK": D(250)})
        read = j.b.account

        def locked():
            a = read()
            a.positions["XLK"] = replace(a.positions["XLK"], sellable=D(0))
            return a

        monkeypatch.setattr(j.b, "account", locked)
    elif fault == "cutoff":
        b.instant = b.instant.replace(hour=15, minute=30)
    else:
        b.instant = b.instant.replace(hour=16)
    j.run()
    assert not j.b.sent


def _change_settlement(broker, monkeypatch):
    original = broker.account

    def account():
        if broker.reads == 2:
            broker.unsettled = D(1000)
        return original()

    monkeypatch.setattr(broker, "account", account)


@pytest.mark.parametrize("fault", ["off", "missing", "unreadable", "revision", "generation", "console_off",
                                   "console_changed", "console_missing", "halt", "halt_missing", "late", "stale",
                                   "bad_spread", "deviation", "halted", "quote_error", "head", "account", "limit"])
def test_last_check_after_reserving(fault, monkeypatch):
    j = Job()
    b = j.b
    events = []
    console = RuntimeControlDecision(True, True, True, "active", "live", "synthetic", True, j.limits.risk_tier, 7, "ok")
    j.cfg = replace(j.cfg, lane="live")
    b.capabilities = replace(b.capabilities, simulated_account=False)

    def stop():
        events.append("stop")
        if len(events) == 1:
            return j.stop
        if fault == "unreadable":
            raise OSError("private detail")
        return {"off": runner.Stop(False, 1, 1), "missing": None, "revision": runner.Stop(True, 2, 1),
                "generation": runner.Stop(True, 1, 2)}.get(fault, j.stop)

    def control(**kwargs):
        events.append("console")
        if events.count("console") == 1:
            return console
        return {"console_off": replace(console, trading_enabled=False), "console_missing": None,
                "console_changed": replace(console, revision=8)}.get(fault, console)

    j.read_stop = stop
    monkeypatch.setattr(runner, "fetch_runtime_control_config", control)
    halt, quote = j.read_halt, b.quotes

    def marker():
        events.append("halt")
        if fault == "late":
            b.instant = b.instant.replace(hour=16)
        return None if fault == "halt_missing" else halt()

    def quotes(symbols):
        events.append("quotes")
        data = quote(symbols)
        if events.count("quotes") == 1:
            return data
        attempt, = j.j.head().attempts.values()
        s = attempt.order.symbol
        if fault == "head":
            stored = j.j.append(j.j.head())
            assert stored
        if fault == "quote_error":
            raise TimeoutError("private detail")
        changes = {"stale": dict(at=b.now - timedelta(seconds=11)), "bad_spread": dict(bid=D(3)),
                   "halted": dict(halted=True), "deviation": dict(ask=D(5), bid=D(5)),
                   "limit": dict(ask=D("4.007"))}
        data[s] = replace(data[s], **changes.get(fault, {}))
        return data

    if fault == "account":
        _change_settlement(b, monkeypatch)
    j.halted = fault == "halt"
    j.read_halt = marker
    monkeypatch.setattr(b, "quotes", quotes)
    result = j.run()
    assert not b.sent and not b.cancelled
    assert "private" not in json.dumps(result)
    assert len(j.j.store.data) >= 4
    if fault in {"stale", "bad_spread", "deviation", "halted", "limit"}:
        assert events[-4:] == ["quotes", "stop", "console", "halt"]
        assert result["reason"] == {"stale": "quote_age", "bad_spread": "spread", "deviation": "price_deviation",
                                    "halted": "quote_invalid", "limit": "order_changed"}[fault]


def test_unknown_answer_slow_fills_and_rejection():
    j = Job()
    b = j.b
    b.outcome = "error"
    assert j.run()["state"] == "waiting_for_broker"
    b.tick()
    assert j.run()["reason"] == "cancel_accepted"
    assert len(b.sent) == 1
    b.outcome = "rejected"
    assert j.run()["reason"] == "order_rejected"
    b.outcome = "filled"
    assert j.run()["reason"] == "order_accepted"
    assert all(o.quantity == 1 for o, _ in b.sent)
    b.slow = True
    assert j.run()["reason"] == "incomplete_evidence" and not j.j.head().tested
    b.slow = False
    assert j.run()["reason"] == "order_accepted" and j.j.head().tested
    assert len({tag for _, tag in b.sent}) == len(b.sent)


def test_absent_after_closed_session():
    j = Job()
    j.b.outcome = "lost"
    assert j.run()["state"] == "waiting_for_broker"
    for _ in range(3):
        assert j.run()["reason"] == "order_unknown"
    assert len(j.b.sent) == 1
    j.b.tick(NEXT)
    assert j.run()["reason"] == "no_order"
    assert not j.j.head().attempts and not j.j.head().tested


def test_partial_cancel_and_new_prices():
    j = Job(tested=True)
    b = j.b
    b.outcome = "working"
    assert j.run()["reason"] == "order_accepted"
    first = b.sent[0][0]
    b.fill("market-0", 2)
    assert j.run()["reason"] == "working"
    for i in range(4):
        b.tick()
        assert j.run()["reason"] == "cancel_accepted"
        b.prices[first.symbol] += D(".01")
        j.run()
    orders = [o for o, _ in b.sent if o.symbol == first.symbol]
    assert len(orders) == len(set(o.limit for o in orders)) == 4
    assert orders[1].quantity <= first.quantity - 2
    assert len(b.cancelled) == 4


def test_foreign_orders_never_cancel_or_consume_turnover():
    j = Job()
    b = j.b
    key = b.manual(Order("XLK", "buy", D(200), D(4), "limit"))
    b.frozen = D(1000)
    result = j.run()
    assert result["working_orders"] == 1 and result["pilot_working_orders"] == 0
    assert result["notices"] == ["manual_order_open"]
    assert result["reason"] == "no_order" and not b.cancelled and not b.sent
    b.frozen = D(0)
    b.fill(key)
    j.limits = replace(j.limits, max_daily_turnover_usd=D(40))
    assert j.run()["reason"] == "order_accepted"
    assert b.sent[0][0].quantity == 10
    assert j.run()["reason"] == "no_order"


def test_changed_loss_limit_with_same_dollar_limits_requires_a_new_run():
    first = _approval(risk_tier="LOSS_LIMIT_40", lambda_ref=.90)[1]
    j = Job(limits=first)
    j.stop = replace(j.stop, enabled=False)
    assert j.run()["reason"] == "manual_stop"
    head = j.j.head()
    assert head.risk.terms["risk_tiers"] == ["LOSS_LIMIT_40", "LOSS_LIMIT_15"]
    j.limits = _approval(risk_tier="LOSS_LIMIT_20", lambda_ref=.45)[1]
    j.stop = replace(j.stop, enabled=True)
    assert j.run()["reason"] == "approval_changed" and not j.b.sent
    assert j.j.head() == head
    j.limits = first
    assert j.run()["reason"] == "order_accepted" and len(j.b.sent) == 1


def test_named_tier_resumes_with_original_journal_terms():
    j = Job()
    j.stop = replace(j.stop, enabled=False)
    assert j.run()["reason"] == "manual_stop"
    assert j.j.head().risk.terms == dict(
        binding=vars(j.limits.cap_record.binding), step=1, nav=D(1000),
        steps=[[D(50), D(20), ["full", "simplified"]], [D(40), D(20), ["full", "simplified"]]],
    )
    j.stop = replace(j.stop, enabled=True)
    assert j.run()["reason"] == "order_accepted"


def test_named_tier_change_still_latches_a_loss_and_cancels_the_buy():
    j = Job(limits=_approval(risk_tier="GROWTH_COMPOUNDING", lambda_ref=1.)[1])
    j.b.outcome = "working"
    assert j.run()["reason"] == "order_accepted" and j.b.sent[-1][0].side == "buy"
    j.b.movement("fee", -90, "USD")
    j.limits = _approval(risk_tier="BALANCED_COMPOUNDING", lambda_ref=.65)[1]
    result = j.run()
    assert result["daily_locked"] and result["cumulative_locked"]
    assert result["reason"] == "cancel_accepted" and len(j.b.cancelled) == len(j.b.sent) == 1
    assert j.run()["cumulative_locked"]


@pytest.mark.parametrize("tier,reference,floor", [
    ("BALANCED_COMPOUNDING", .65, 1500), ("LOSS_LIMIT_15", .35, 1000), ("LOSS_LIMIT_20", .45, 1000),
    ("LOSS_LIMIT_25", .55, 1000), ("LOSS_LIMIT_30", .65, 1000),
    ("LOSS_LIMIT_35", .75, 1000), ("LOSS_LIMIT_40", .90, 1000),
])
def test_daily_loss_clears_only_on_roll_maximum_waits_for_month_and_can_end(tier, reference, floor):
    _, limits = _approval(START - timedelta(hours=1), max_daily_turnover_usd="2000", no_trade_band_bps=25,
                          risk_tier=tier, lambda_ref=reference, trend=dict(TREND, shy_floor_bps=floor))
    j = Job(limits=limits)
    j.finish()
    b = j.b
    signal = j.j.head().signal
    assert signal["risk_tier"] == tier and signal["book"]["choice"] == "full"
    assert signal["scaling"]["state"]["lambda_index"] == round(reference * 20)
    assert b.sent and b.positions and all(order.side == "buy" for order, _ in b.sent)
    assert ("DBMF" in b.positions) == (reference < .90)
    b.tick(NEXT)
    b.movement("fee", -20, "USD")
    assert j.run()["daily_locked"]
    b.movement("interest", 10, "USD")
    assert j.run()["daily_locked"]
    b.tick(date(2026, 12, 10))
    assert not j.run()["daily_locked"]
    b.movement("fee", -40, "USD")
    breach = j.run()
    assert breach["cumulative_locked"] and breach["schedule"]["step"] == 1
    b.tick(date(2026, 12, 11))
    assert j.run()["cumulative_locked"]
    b.tick(JAN)
    lower = j.run()
    assert lower["schedule"]["step"] == 2 and not lower["cumulative_locked"]
    assert D(lower["schedule"]["floor"]) == -90
    expected = "LOSS_LIMIT_15" if tier.startswith("LOSS_LIMIT_") else "CAPITAL_PRESERVATION"
    assert j.j.head().signal["risk_tier"] == expected
    assert j.j.head().signal["scaling"]["state"]["lambda_index"] == 7 <= round(reference * 20)
    assert lower["schedule"]["dd_eff_current"] == .15
    b.movement("fee", -40, "USD")
    count = len(b.sent)
    ended = j.finish()
    assert ended["state"] == "maximum_loss" and ended["schedule"]["ended"]
    assert not b.positions and all(o.side == "sell" for o, _ in b.sent[count:])
    b.movement("interest", 200, "USD")
    b.tick(date(2027, 2, 1))
    assert j.run()["state"] == "maximum_loss" and not b.positions


@pytest.mark.parametrize("reason", ["expired", "daily", "unexplained"])
def test_sales_without_buys(reason):
    j = Job(cash=200, holdings={"XLK": D(200)})
    b = j.b
    if reason == "expired":
        j.limits = replace(j.limits, cap_record=replace(j.limits.cap_record, valid_until=b.now))
    elif reason == "daily":
        b.movement("fee", -20, "USD")
    else:
        b.cash["USD"] += 30
    result = j.finish()
    assert b.sent and all(o.side == "sell" for o, _ in b.sent)
    if reason == "expired":
        assert result["state"] == "approval_expired"
    elif reason == "daily":
        assert result["daily_locked"]
    else:
        assert result["broker_reconciliation"] == "mismatch"
        b.tick(NEXT)
        assert j.run()["broker_reconciliation"] == "exact"
        assert j.j.head().credits["USD"] == 30


def test_trend_exit_and_no_repurchase():
    j = Job()
    j.finish()
    b = j.b
    assert b.positions["DBMF"]
    b.tick(NEXT)
    b.prices["DBMF"] = D(3)
    result = j.finish()
    assert result["schedule"]["trend_ended"]
    assert "DBMF" not in b.positions
    b.prices["DBMF"] = D(5)
    b.tick(JAN)
    j.finish()
    assert "DBMF" not in b.positions


@pytest.mark.parametrize("delta", [60, -60])
def test_bad_records_reopen_only_on_consecutive_complete_sessions(delta):
    j = Job()
    b = j.b
    j.finish()
    state = j.j.head()
    peak = state.signal["hwm"]["governed_hwm_usd"]
    b.cash["USD"] += delta
    b.fill_log.clear()
    assert j.run()["reason"] == "incomplete_evidence"
    for day in (9, 10, 11, 14, 15, 16, 17):
        b.tick(date(2026, 12, day))
        b.incomplete = "orders" if day == 10 else None
        b.outage = "account" if day == 14 else None
        result = j.run()
        assert result["state"] == "waiting_for_broker"
        assert ("opening_reset" in result["notices"]) == (day == 17)
    head = j.j.head()
    assert not head.attempts and head.tested and head.reopened
    assert balances(head) == (b.cash, b.positions)
    assert head.risk == state.risk
    b.tick()
    recovered = j.run()
    assert recovered["broker_reconciliation"] == "exact"
    assert j.j.head().signal["hwm"]["governed_hwm_usd"] >= peak
    assert recovered["cumulative_locked"] == (delta < 0)
    assert D(recovered["schedule"]["index"]) <= 1


def test_overlap_and_superseded_reservation(monkeypatch):
    j = Job()
    j.b.outcome = "working"
    barrier = Barrier(2)
    original = j.j.append

    def compete(state):
        if state.sequence == 0:
            barrier.wait(timeout=10)
        return original(state)

    monkeypatch.setattr(j.j, "append", compete)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: j.run()["reason"], range(2)))
    assert sorted(results) == ["head_changed", "order_accepted"]
    assert len(j.b.sent) == 1


def _trace(monkeypatch, job, cut=None):
    events = []

    def wrap(obj, name):
        method = getattr(obj, name)

        def invoke(*args, **kwargs):
            events.append(("before", name))
            if cut == len(events):
                raise Crash
            result = method(*args, **kwargs)
            events.append(("after", name))
            if cut == len(events):
                raise Crash
            return result

        monkeypatch.setattr(obj, name, invoke)

    for name in ("account", "orders", "fills", "movements", "quotes", "submit", "cancel"):
        wrap(job.b, name)
    wrap(job.j.store, "create_text")
    return events


def _working_job(cancel):
    j = Job()
    j.b.outcome = "working"
    if cancel:
        assert j.run()["reason"] == "order_accepted"
        j.b.tick()
    return j


@pytest.mark.parametrize("cancel", [False, True])
def test_crash_matrix(monkeypatch, cancel):
    baseline = _working_job(cancel)
    events = _trace(monkeypatch, baseline)
    assert baseline.run()["reason"] == ("cancel_accepted" if cancel else "order_accepted")
    for index in range(1, len(events) + 1):
        j = _working_job(cancel)
        trace = _trace(monkeypatch, j, index)
        with pytest.raises(Crash):
            j.run()
        assert trace == events[:index]
        j.run()
        assert len({tag for _, tag in j.b.sent}) == len(j.b.sent)
        if not cancel:
            assert len(j.b.sent) <= 1
        assert len(j.b.cancelled) <= 1
        j.b.tick(NEXT)
        assert j.run()["reason"] != "order_unknown"


def test_live_controls_and_stop_during_cancel(monkeypatch):
    j = Job()
    b = j.b
    b.capabilities = replace(b.capabilities, simulated_account=False)
    j.cfg = runner.Settings("live")
    b.outcome = "working"
    ctrl = RuntimeControlDecision(True, True, True, "active", "live", "synthetic", True, j.limits.risk_tier, 1, "ok")
    monkeypatch.setattr(runner, "fetch_runtime_control_config", lambda **kw: ctrl)
    assert j.run()["reason"] == "order_accepted"
    b.tick()
    stops = iter([j.stop, replace(j.stop, enabled=False)])
    j.read_stop = lambda: next(stops)
    assert j.run()["state"] == "manual_stop" and not b.cancelled
    j.read_stop = lambda: j.stop
    assert j.run()["reason"] == "cancel_accepted" and len(b.cancelled) == 1


@pytest.mark.parametrize("failure", ["expiry", "facts", "trend", "fee", "price"])
def test_late_refusals(failure, monkeypatch):
    j = Job()
    b = j.b
    b.instant = START
    if failure == "expiry":
        cap = replace(j.limits.cap_record, valid_until=b.now + timedelta(seconds=1))
        j.limits = replace(j.limits, cap_record=cap)
    if failure == "fee":
        j.limits = replace(j.limits, fee_buffer_usd=D(20))
    marker = j.read_halt

    def halt():
        if failure == "expiry":
            b.instant += timedelta(seconds=1)
        return marker()

    j.read_halt = halt
    original = b.quotes

    account = b.account

    def slow():
        if failure == "facts" and j.j.head().attempts:
            b.instant += timedelta(seconds=16)
        return account()

    monkeypatch.setattr(b, "account", slow)

    def change(symbols):
        if j.j.head().attempts:
            if failure == "trend":
                b.prices["DBMF"] = D("4.01")
            if failure == "price":
                b.prices["GLDM"] = D(-1)
        return original(symbols)

    monkeypatch.setattr(b, "quotes", change)
    expected = dict(expiry="approval_expired", facts="facts_age", trend="risk_changed",
                    fee="buy_blocked", price="quote_invalid")
    assert j.run()["reason"] == expected[failure] and not b.sent


def test_manual_standing_order_does_not_hold_up_the_book():
    j = Job()
    j.b.manual(Order("XLK", "buy", D(10), D(1), "limit"))
    j.b.frozen = D(10)
    j.finish()
    assert len(j.b.sent) > 5 and not j.b.cancelled


def test_unanswered_cancel_is_tried_again(monkeypatch):
    j = _working_job(True)
    cancel = j.b.cancel
    monkeypatch.setattr(j.b, "cancel", lambda key: Answer("unknown"))
    assert j.run()["reason"] == "cancel_unknown"
    monkeypatch.setattr(j.b, "cancel", cancel)
    j.b.tick()
    assert j.run()["reason"] == "cancel_accepted" and len(j.b.sent) == 1


@pytest.mark.parametrize("quote", [None, {"halted": True}, {"bid": D(0)}, {"source": "other"}])
def test_other_holding_without_a_good_quote_does_not_hold_up_the_book(monkeypatch, quote):
    prices = dict.fromkeys(approval().allowed_symbols, D(4)) | {"OTHER": D(7)}
    j = Job(holdings={"OTHER": D(3)}, prices=prices)
    quotes = j.b.quotes

    def read(symbols):
        rows = quotes(symbols)
        other = rows.pop("OTHER")
        return rows if quote is None else rows | {"OTHER": replace(other, **quote)}

    monkeypatch.setattr(j.b, "quotes", read)
    result = j.finish()
    assert len(j.b.sent) > 5 and result["values"]["OTHER"] == "21"


def test_one_failed_read_does_not_delay_recovery():
    j = Job()
    b = j.b
    j.finish()
    b.cash["USD"] += 60
    b.fill_log.clear()
    for day in (9, 10, 11):
        b.tick(date(2026, 12, day))
        result = j.run()
        b.outage = "quotes"
        assert j.run()["reason"] == "unavailable"
        b.outage = None
    assert "opening_reset" in result["notices"]


def test_closed_list_retires_missing_acknowledged_id():
    j = Job()
    j.b.outcome = "working"
    j.run()
    j.b.order_log.clear()
    assert j.run()["reason"] == "order_unknown"
    j.b.tick(NEXT)
    assert j.run()["reason"] == "no_order" and not j.j.head().attempts


def test_unanswered_order_does_not_hide_a_loss():
    j = Job()
    j.b.outcome = "lost"
    j.run()
    j.b.movement("fee", -60, "USD")
    result = j.run()
    assert result["cumulative_locked"] and result["daily_locked"]
    assert result["reason"] == "order_unknown" and len(j.b.sent) == 1


def test_closed_unknown_heals_without_erasing_the_loss_lock():
    j = Job()
    b = j.b
    b.outcome = "working"
    assert j.run()["reason"] == "order_accepted"
    b.order_log["market-0"] = replace(b.order_log["market-0"], status="unknown")
    b.movement("fee", -50, "USD")
    assert j.run()["cumulative_locked"]
    for day in (9, 10, 11):
        b.tick(date(2026, 12, day))
        result = j.run()
        assert result["reason"] == "incomplete_evidence"
    assert "opening_reset" in result["notices"]
    b.tick()
    assert j.run()["cumulative_locked"]
    assert len(b.sent) == 1 and not j.j.head().tested and not j.j.head().attempts
