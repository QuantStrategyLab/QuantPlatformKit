"""Runner approval changes and loss recovery across risk tiers."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from portfolio_book_market import Job, START, offline
from portfolio_book_support import TREND, _approval

NEXT = date(2026, 12, 9)
JAN = date(2027, 1, 4)


@pytest.fixture(autouse=True)
def market(monkeypatch):
    offline(monkeypatch)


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
