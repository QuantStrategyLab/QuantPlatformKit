"""Offline reproductions of delayed broker evidence and authorization changes."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from io import BytesIO
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from portfolio_book_market import Job, START, approval, offline, runner
from portfolio_book_support import _approval, _document, limits_for, LIMITS
from quant_platform_kit.common import runtime_control_client as client
from quant_platform_kit.portfolio_book.broker import Order
from quant_platform_kit.portfolio_book.reconciliation import balances
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

NEXT = date(2026, 12, 9)
THIRD = date(2026, 12, 10)
JAN = date(2027, 1, 4)


@pytest.fixture(autouse=True)
def market(monkeypatch):
    offline(monkeypatch)


def stopped(**kw):
    job = Job(**kw)
    job.stop = replace(job.stop, enabled=False)
    return job


@pytest.mark.parametrize("status", ["cancelled", "working", "filled"])
def test_equal_manual_terms_are_not_ownership(status):
    j = Job(tested=status != "filled")
    b = j.b
    b.capabilities = replace(b.capabilities, echoes_tag=False)
    j.limits = replace(j.limits, max_daily_turnover_usd=D(100),
                       max_position_usd_by_symbol=dict.fromkeys(b.prices, D(100)))
    b.outcome = "error"
    j.run()
    hidden = b.order_log["market-0"]
    assert hidden.order.quantity == (1 if status == "filled" else 25)
    b.tick()
    manual = b.manual(hidden.order)
    del b.order_log[hidden.id]
    b.outcome = "working"
    if status == "filled":
        b.fill(manual)
    else:
        b.order_log[manual] = replace(b.order_log[manual], status=status)
    b.tick()
    assert j.run()["reason"] == "order_unknown"
    assert not b.cancelled and len(b.sent) == 1 and j.j.head().tested == (status != "filled")
    b.tick(NEXT)
    j.run()
    assert not b.cancelled and j.j.head().tested == (status != "filled")


def delay_probe(j, monkeypatch, action):
    store = j.j.store
    exists = store.exists

    def probe(path):
        present = exists(path)
        if not present and len(store.data) == 4:
            monkeypatch.setattr(store, "exists", exists)
            action()
        return present

    monkeypatch.setattr(store, "exists", probe)


def test_delayed_negative_probe_outlives_reservation(monkeypatch):
    j = Job()

    def successor():
        j.b.movement("fee", -20, "USD")
        assert j.run()["daily_locked"]
        j.b.instant += timedelta(seconds=61)

    delay_probe(j, monkeypatch, successor)
    result = j.run()
    assert not j.b.sent
    assert result == dict(state="blocked", reason="head_changed", lane="paper")
    assert j.j.head().risk.daily_latched_at


@pytest.mark.parametrize("delay", [2, 12])
def test_slow_head_read_precedes_authorization(monkeypatch, delay):
    j = Job()
    if delay == 2:
        j.limits = replace(j.limits, cap_record=replace(j.limits.cap_record, valid_until=START + timedelta(seconds=1)))

    def change():
        j.b.instant += timedelta(seconds=delay)
        if delay == 12:
            j.stop = replace(j.stop, enabled=False)

    delay_probe(j, monkeypatch, change)
    assert j.run()["reason"] == ("approval_expired" if delay == 2 else "manual_stop")
    assert not j.b.sent and not j.j.head().attempts


def test_console_uses_binding(monkeypatch):
    j = Job()
    j.cfg = runner.Settings("live")
    j.b.capabilities = replace(j.b.capabilities, simulated_account=False)
    monkeypatch.setenv(client.CONTROL_ACCOUNT_ENV, "other")
    monkeypatch.setenv(client.CONTROL_ENDPOINT_ENV, "https://example.invalid/config")
    monkeypatch.setenv(client.CONTROL_TOKEN_ENV, "synthetic")
    queried = []

    def response(req, timeout):
        account = parse_qs(urlsplit(req.full_url).query)["account"][0]
        queried.append(account)
        control = dict(found=True, observation_role="active", execution_mode="live", strategy_profile="synthetic",
                       trading_enabled=account == "other", risk_tier=j.limits.risk_tier, revision=1)
        return BytesIO(json.dumps(dict(ok=True, schema_version=client.EXPECTED_SCHEMA, control=control)).encode())

    monkeypatch.setattr(client.urllib.request, "build_opener", lambda *_: type("Fake", (), {"open": response}))
    assert j.run()["reason"] == "manual_stop"
    assert queried == [j.limits.cap_record.binding.account_key] and not j.b.sent


def on_refresh(j, monkeypatch, change):
    quotes = j.b.quotes
    count = 0

    def refresh(symbols):
        nonlocal count
        count += 1
        rows = quotes(symbols)
        if count == 2:
            change(rows)
        return rows

    monkeypatch.setattr(j.b, "quotes", refresh)


def test_spending_during_final_quotes(monkeypatch):
    j = Job(tested=True)
    b = j.b
    b.unsettled = D(900)
    on_refresh(j, monkeypatch, lambda _: b.fill(b.manual(Order("XLK", "buy", D(24), D(4), "limit"))))
    assert j.run()["reason"] == "account_changed"
    assert not b.sent and not j.j.head().attempts


def test_next_day_charges_have_funding():
    j = Job(prices=dict.fromkeys(approval().allowed_symbols, D(2)))
    b = j.b
    b.capabilities = replace(b.capabilities, fee_at="next_day", max_pending_fee=D(1))
    for _ in range(20):
        if j.run()["reason"] != "order_accepted":
            break
        key = next(reversed(b.fill_log))
        b.fill_log[key] = replace(b.fill_log[key], fee=None)
        b.tick()
    b.tick(NEXT)
    for key, fill in b.fill_log.items():
        b.fill_log[key] = replace(fill, fee=D(1))
        b.cash["USD"] -= 1
    assert len(b.fill_log) == 12 and b.cash["USD"] >= 0
    assert j.run()["broker_reconciliation"] == "exact"
    assert j.j.head().fees["USD"] == 12


@pytest.mark.parametrize("sale", [True, False])
def test_delayed_evidence_is_neutral(sale):
    j = stopped(cash=800, holdings={"XLK": D(50)})
    b = j.b
    j.run()
    if sale:
        b.fill(b.manual(Order("XLK", "sell", D(50), D(4), "limit")))
        orders, fills = b.order_log, b.fill_log
        b.order_log, b.fill_log = {}, {}
    else:
        row = b.movement("withdrawal", -100, "USD", visible=False)
    status = j.run()
    assert not status["daily_locked"] and not status["cumulative_locked"]
    if sale:
        b.order_log, b.fill_log = orders, fills
    else:
        b.cash_log[row.id] = row
    b.tick(NEXT)
    status = j.run()
    assert D(status["schedule"]["index"]) == 1 and not status["schedule"]["ended"]


def test_hidden_buy_across_open():
    j = Job(tested=True)
    b = j.b
    assert j.run()["reason"] == "order_accepted"
    orders, fills = b.order_log, b.fill_log
    b.order_log, b.fill_log = {}, {}
    assert j.run()["reason"] == "order_unknown"
    b.tick(NEXT)
    b.closed = None
    assert j.run()["reason"] == "order_unknown"
    state = j.j.head()
    assert not state.flows and not state.losses and state.risk.trade_date == START.date()
    b.order_log, b.fill_log = orders, fills
    status = j.run()
    assert status["reason"] == "no_order" and len(b.sent) == 1
    assert D(status["schedule"]["index"]) == 1 and not j.j.head().flows


def test_unrelated_postings_do_not_erase_booked_differences():
    j = stopped()
    b = j.b
    b.movement("deposit", 40, "USD", visible=False)
    j.run()
    b.tick(NEXT)
    j.run()
    b.movement("fee", -40, "USD", visible=False)
    j.run()
    b.tick(THIRD)
    j.run()
    assert j.j.head().credits == j.j.head().losses == {"USD": 40}
    b.tick(date(2026, 12, 11))
    b.movement("deposit", 60, "USD")
    b.movement("fee", -50, "USD")
    assert j.run()["schedule"]["breach"]["pnl"] == "-90" and j.j.head().losses == {"USD": 40}


def test_opposite_late_records_that_arrive_together():
    j = stopped()
    b = j.b
    rows = [b.movement("deposit", 12, "USD", visible=False)]
    j.run()
    b.tick(NEXT)
    j.run()
    rows.append(b.movement("withdrawal", -20, "USD", visible=False))
    j.run()
    b.tick(THIRD)
    j.run()
    head = j.j.head()
    assert (head.credits, head.losses) == ({"USD": 12}, {"USD": 20})
    b.cash_log.update((row.id, row) for row in rows)
    result, head = j.run(), j.j.head()
    assert result["broker_reconciliation"] == "exact" and not head.credits and not head.losses
    assert head.flows == {"USD": -8}


def test_split_beside_an_open_cash_difference():
    j = stopped(cash=900, holdings={"DBMF": D(25)})
    b = j.b
    j.run()
    row = b.movement("deposit", 30, "USD", visible=False)
    j.run()
    old = b.prices.copy()
    j.closes = lambda day: old if day == START.date() else b.prices
    b.tick(NEXT)
    b.positions["DBMF"] *= 2
    b.prices["DBMF"] /= 2
    result, head = j.run(), j.j.head()
    assert result["reason"] != "position_difference" and not head.share_gap and not head.losses
    b.cash_log[row.id] = row
    j.run()
    head = j.j.head()
    assert head.flows == {"USD": 30} and not head.credits and not head.losses


def test_reset_preserves_withdrawal():
    j = Job()
    b = j.b
    b.outcome = "working"
    j.run()
    b.order_log["market-0"] = replace(b.order_log["market-0"], status="unknown")
    b.movement("fee", -50, "USD")
    assert j.run()["cumulative_locked"]
    for day in (NEXT, THIRD, date(2026, 12, 11)):
        b.tick(day)
        if day == THIRD:
            b.movement("withdrawal", -100, "USD")
        result = j.run()
    assert "opening_reset" in result["notices"]
    assert j.j.head().flows == {"USD": -100} and not j.j.head().losses
    b.tick()
    result = j.run()
    assert result["cumulative_locked"] and not result["schedule"]["ended"]


@pytest.mark.parametrize("event", ["outage", "split", "dividend"])
def test_split_and_trend_total_return(event):
    j = stopped(cash=900, holdings={"DBMF": D(25)})
    b = j.b
    j.run()
    old = b.prices.copy()
    j.closes = lambda day: old if day == START.date() else b.prices
    b.tick(NEXT)
    if event == "dividend":
        b.prices["DBMF"] -= 1
        row = b.movement("dividend", 25, "USD")
        b.cash_log[row.id] = replace(row, symbol="DBMF")
    else:
        b.positions["DBMF"] *= 2
        b.prices["DBMF"] /= 2
    if event == "outage":
        b.tick(THIRD)
    for _ in range(2):
        h = j.run()["schedule"]
        assert not h.get("trend_ended") and not h["ended"]
        assert not j.j.head().flows and D(h["index"]) == 1
    assert D(h.get("units", 1)) == (1 if event == "dividend" else 2)
    assert D(h.get("income", 0)) == (1 if event == "dividend" else 0)


@pytest.mark.parametrize("bad", [dict(halted=True), dict(source="other"), dict(at=START - timedelta(days=7)),
                                 dict(ask=D(7))])
def test_outside_uses_close(monkeypatch, bad):
    j = stopped(cash=790, holdings={"OTHER": D(30)}, prices=dict.fromkeys(approval().allowed_symbols, D(4)) | {"OTHER": D(7)})
    quote = j.b.quotes

    def read(symbols):
        rows = quote(symbols)
        rows["OTHER"] = replace(rows["OTHER"], bid=D(1), ask=D(1))
        rows["OTHER"] = replace(rows["OTHER"], **bad)
        return rows

    monkeypatch.setattr(j.b, "quotes", read)
    result = j.run()
    assert result["values"]["OTHER"] == "210" and not result["cumulative_locked"]


def test_deviation_cannot_hide_final_loss(monkeypatch):
    j = Job(cash=840, holdings={"GLDM": D(40)})

    def change(rows):
        rows["GLDM"] = replace(rows["GLDM"], bid=D("3.5"), ask=D("3.5"))
        rows["DBMF"] = replace(rows["DBMF"], bid=D(5), ask=D(5))

    on_refresh(j, monkeypatch, change)
    result = j.run()
    assert result["daily_locked"] and j.j.head().risk.daily_latched_at
    assert j.run()["daily_locked"] and not j.b.sent


@pytest.mark.parametrize("bad", ["GLDM", "XLK", "outage"])
def test_bad_quotes_do_not_prevent_cancel(monkeypatch, bad):
    j = Job(cash=840, holdings={"GLDM": D(40)})
    b = j.b
    b.outcome = "working"
    j.run()
    b.tick()
    b.prices["GLDM"] = D("3.5")
    quote = b.quotes

    def read(symbols):
        rows = quote(symbols)
        rows[bad] = replace(rows[bad], at=START)
        return rows

    if bad == "outage":
        b.outage = "quotes"
    else:
        monkeypatch.setattr(b, "quotes", read)
    result = j.run()
    assert result["reason"] == "cancel_accepted" and b.cancelled == ["market-0"]
    assert result["daily_locked"] == (bad == "XLK")


def test_first_read_outage():
    j = Job()
    b = j.b
    b.outage = "account"
    assert j.run()["reason"] == "unavailable"
    b.outage = None
    b.movement("fee", -100, "USD")
    b.tick(NEXT)
    b.movement("interest", 100, "USD")
    result = j.run()
    assert result["schedule"]["ended"] and not b.sent
    assert D(result["schedule"]["index"]) == D(".9")


def test_only_same_loss_terms_can_renew():
    j = stopped()
    j.run()
    now = START + timedelta(minutes=5)
    j.b.instant = now
    cap, j.limits = _approval(now, replaces=j.limits.cap_record.digest)
    assert j.run()["reason"] == "manual_stop"
    raw = json.loads(cap)
    raw["steps"][0]["max_loss"], raw["steps"][1]["max_loss"] = "12", "10"
    raw["combined_max_loss"] = "22"
    record = parse_pilot_cap_record(json.dumps(raw))
    data = _document(LIMITS | dict(signed_at=raw["signed_at"], valid_until=raw["valid_until"],
                                    cap_record_digest=record.digest, books=["full", "simplified"]))
    data["lower_limits"] = data | dict(current_step=2, risk_tier="CAPITAL_PRESERVATION", lambda_ref=.35)
    j.limits = limits_for(cap=json.dumps(raw), data=data, now=now)
    j.stop = replace(j.stop, enabled=True)
    j.b.movement("fee", -15, "USD")
    assert j.run()["reason"] == "approval_changed" and not j.b.sent


def test_zero_opening_resumes():
    j = Job()
    b = j.b
    b.movement("withdrawal", -1000, "USD")
    b.cash["USD"] = D(0)
    j.run()
    b.tick(NEXT)
    b.movement("deposit", 1000, "USD")
    assert j.run()["reason"] == "no_order"
    b.tick(JAN)
    result = j.finish()
    assert b.sent and D(result["schedule"]["index"]) == 1 and D(result["schedule"]["flow"]) == 0


def test_outside_round_trip_transfer():
    j = stopped()
    b = j.b
    b.prices["OTHER"] = D(7)
    b.fill(b.manual(Order("OTHER", "buy", D(1), D(7), "limit")))
    del b.positions["OTHER"]
    assert j.run()["broker_reconciliation"] == "exact"
    assert j.j.head().flows == {"USD": -7} and balances(j.j.head()) == (b.cash, {})


def test_fractional_residual():
    j = Job(cash=998, holdings={"XLK": D(".5")})
    assert j.run()["reason"] == "order_accepted"
    j.finish()
    for day in (JAN, date(2027, 2, 1)):
        j.b.tick(day)
        result = j.finish()
        assert j.b.positions["XLK"] % 1 == D(".5")
        assert D(result["values"]["XLK"]) == 4 * j.b.positions["XLK"]
        assert D(result["schedule"]["index"]) == 1


def test_order_of_history_is_irrelevant(monkeypatch):
    j = Job()
    b = j.b
    for _ in range(2):
        b.movement("interest", 1, "USD")
    movements = b.movements

    def reorder(since):
        rows = movements(since)
        return replace(rows, rows=rows.rows[::-1]) if b.reads > 2 else rows

    monkeypatch.setattr(b, "movements", reorder)
    assert j.run()["reason"] == "order_accepted"


def test_reservation_write_uses_up_budget(monkeypatch):
    j = Job()
    append = j.j.append

    def slow(state):
        if state.attempts:
            j.b.instant += timedelta(seconds=61)
        return append(state)

    monkeypatch.setattr(j.j, "append", slow)
    assert j.run()["reason"] == "reservation_expired"
    assert not j.b.sent and not j.j.head().attempts


def test_answer_append_race_omits_stale_picture(monkeypatch):
    j = Job()
    submit = j.b.submit

    def send(order, tag):
        answer = submit(order, tag)
        assert j.j.append(j.j.head())
        return answer

    monkeypatch.setattr(j.b, "submit", send)
    assert j.run() == dict(state="blocked", reason="head_changed", lane="paper")
    assert len(j.b.sent) == 1


def test_unlisted_trade_books_only_net_value():
    j = stopped()
    b = j.b
    j.run()
    b.cash["USD"] -= 105
    b.positions["GLDM"] = D(25)
    assert j.run()["broker_reconciliation"] == "mismatch"
    b.tick(NEXT)
    result = j.run()
    assert result["broker_reconciliation"] == "exact"
    state = j.j.head()
    assert balances(state) == (b.cash, b.positions)
    assert not state.flows and not state.credits and state.losses == {"USD": 5}
    assert D(result["schedule"]["index"]) == D(".995")


def test_zero_opening_preserves_absolute_loss():
    j = stopped()
    b = j.b
    b.movement("withdrawal", -1000, "USD")
    b.cash["USD"] = D(0)
    j.run()
    b.tick(NEXT)
    b.movement("deposit", 1000, "USD")
    b.movement("fee", -100, "USD")
    result = j.run()
    assert result["schedule"]["ended"] and result["schedule"]["breach"]["day"] == NEXT.isoformat()
    b.tick(THIRD)
    assert D(j.run()["schedule"]["index"]) == 1


def test_deferred_roll_keeps_todays_daily_lock():
    j = Job(at=START.replace(day=31), cash=840, holdings={"GLDM": D(40)})
    b = j.b
    b.outcome = "lost"
    assert j.run()["reason"] == "order_unknown" or len(b.sent) == 1
    b.tick(JAN)
    b.closed = None
    b.prices["GLDM"] = D("3.5")
    assert j.run()["daily_locked"]
    b.tick()
    b.prices["GLDM"] = D(4)
    b.closed = date(2026, 12, 31)
    b.outcome = "filled"
    j.finish()
    assert j.j.head().risk.daily_latched_on == JAN and all(o.side == "sell" for o, _ in b.sent[1:])


def test_fraction_counts_against_the_cap():
    j = Job(cash=975, holdings={"DBMF": D("0.5")}, prices=dict.fromkeys(approval().allowed_symbols, D(50)))
    j.limits = replace(j.limits, max_position_usd_by_symbol=dict.fromkeys(j.b.prices, D(100)))
    for _ in range(12):
        j.run()
        j.b.tick()
    assert j.b.sent and all(n * 50 <= 100 for n in j.b.positions.values())


@pytest.mark.parametrize("early", [True, False])
def test_unlisted_sale_does_not_rewrite_an_earlier_close(early):
    j = Job(cash=200, holdings={"XLK": D(200)}, tested=True)
    j.stop = replace(j.stop, enabled=False)
    b = j.b
    j.run()
    j.closes = lambda day: b.prices | ({"XLK": D("3.5")} if day == START.date() else {})
    b.tick(NEXT)
    b.closed = START.date()
    b.fill(b.manual(Order("XLK", "sell", D(200), D(4), "limit")))
    orders, fills = b.order_log, b.fill_log
    b.order_log, b.fill_log = {}, {}
    j.run()
    b.tick(THIRD)
    b.closed = START.date()
    if early:
        b.order_log, b.fill_log = orders, fills
    j.run()
    b.tick()
    b.order_log, b.fill_log = orders, fills
    result = j.run()
    assert result["schedule"]["breach"]["day"] == "2026-12-08"
    assert D(result["schedule"]["index"]) == 1


def test_split_beside_an_unknown_order():
    j = Job(cash=800, holdings={"SHY": D(50)})
    b = j.b
    b.outcome = "lost"
    j.run()
    old = b.prices.copy()
    j.closes = lambda day: old if day == START.date() else b.prices
    b.tick(NEXT)
    b.closed = None
    b.positions["SHY"] *= 2
    b.prices["SHY"] /= 2
    assert not j.run()["cumulative_locked"]
    b.tick()
    b.closed = START.date()
    result = j.run()
    assert not result["schedule"]["ended"] and len(b.sent) == 1
    assert D(result["schedule"]["index"]) == 1 and not j.j.head().flows


def test_split_after_a_purchase_during_an_outage():
    j = stopped()
    b = j.b
    j.run()
    closes = {START.date(): D("3.99"), NEXT: D(4)}
    j.closes = lambda day: b.prices | {"XLK": closes.get(day, D(2))}
    b.tick(NEXT)
    b.fill(b.manual(Order("XLK", "buy", D(100), D(4), "limit")))
    b.tick(THIRD)
    b.positions["XLK"] *= 2
    b.prices["XLK"] /= 2
    h = j.run()["schedule"]
    assert D(h["peak"]) == D(h["index"]) == 1 and not h["ended"] and not j.j.head().flows


@pytest.mark.parametrize("last,ratio", [("4.2", 2), ("4.2", 3), ("3.7", 2), ("4", D("0.1"))])
def test_split_with_an_overnight_move(last, ratio):
    j = stopped(cash=800, holdings={"GLDM": D(50)})
    b = j.b
    j.run()
    j.closes = lambda day: b.prices | {"GLDM": D(last)}
    b.tick(NEXT)
    b.positions["GLDM"] *= ratio
    b.prices["GLDM"] = D(last) * D("1.04") / ratio
    j.run()
    risk = j.j.head().risk
    assert not j.j.head().flows and abs(D(risk.day_start_nav_usd) - 800 - 50 * D(last)) < D("0.01")


def test_doubled_holding_without_a_split_is_a_transfer():
    j = stopped(cash=800, holdings={"GLDM": D(50)})
    j.run()
    j.b.tick(NEXT)
    j.b.positions["GLDM"] *= 2
    assert not j.run()["cumulative_locked"] and j.j.head().flows == {"USD": 200}


@pytest.mark.parametrize("read", [True, False])
def test_dividend_uses_the_purchased_shares(read):
    j = Job(cash=996, holdings={"DBMF": D(1)}, tested=True)
    j.stop = replace(j.stop, enabled=False)
    b = j.b
    j.run()
    b.fill(b.manual(Order("DBMF", "buy", D(24), D(4), "limit")))
    if read:
        j.run()
    b.tick(THIRD)
    row = b.movement("dividend", D("2.5"), "USD")
    b.cash_log[row.id] = replace(row, symbol="DBMF")
    b.prices["DBMF"] = D("2.8")
    h = j.run()["schedule"]
    assert D(h["income"]) == D("0.1") and h["trend_ended"]
