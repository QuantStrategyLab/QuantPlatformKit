"""Synthetic Stage A approvals, account snapshots and order limits."""

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D, localcontext
import json

import pytest

from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.risk.pilot_execution_limits import (
    PilotExposureFacts,
    PilotLimitError,
    PilotLossFacts,
    PilotQuote,
    PilotReservation,
    evaluate_pilot_losses,
    evaluate_pilot_targets,
    evaluate_symbol_exposure,
    order_notional_bound,
    parse_pilot_execution_limits,
    substitution_digest,
)
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding, parse_pilot_cap_record
from quant_platform_kit.risk.v2_policy import load_v2_policy
from quant_platform_kit.risk.v2_regime import compute_v2_bucket_a_target_weights, compute_v2_portfolio_target_weights

NOW = datetime(2026, 12, 8, 15, tzinfo=timezone.utc)
DAY = date(2026, 12, 8)
SPEC = load_v2_policy()
BINDING = PilotCapBinding("synthetic", SPEC.spec_digest, "broker-x", "opaque-a")
SIGNED = "2026-12-07T00:00:00Z"
EXPIRES = "2026-12-09T00:00:00Z"
CAP_RAW = json.dumps({
    **asdict(BINDING), "schema_version": "pilot-live-cap.v1", "signed_by": "owner",
    "signed_at": SIGNED, "valid_until": EXPIRES, "current_step": 1,
    "steps": [{"step": 1, "max_capital": "1000", "max_loss": "50"}],
})
CAP = parse_pilot_cap_record(CAP_RAW)
BUY = OrderIntent("QLD", "buy", 2, "limit", 50, "DAY")
SELL = replace(BUY, side="sell")
SIGNALS = ("QLD", "QQQ", "GLD", "SPY", "XLK", "IEF", "SHY", "SCHD")


def document(symbols=("QLD", "QQQ"), *, substitutions=None):
    table = {s: s for s in SIGNALS} | (substitutions or {})
    signals = {execution: signal for signal, execution in table.items()}
    return {
        **asdict(BINDING), "schema_version": "pilot-execution-limits.v1",
        "strategy_version": SPEC.spec["spec_version"], "target_id": "target-a", "stage": "A",
        "approval_id": "approval-a", "signed_at": SIGNED, "valid_until": EXPIRES,
        "cap_record_digest": CAP.digest, "current_step": 1,
        "risk_tier": "BALANCED_COMPOUNDING", "lambda_ref": 0.65, "initial_nav_usd": "1000",
        "max_order_notional_usd": "100", "max_daily_turnover_usd": "300",
        "max_daily_loss_usd": "20", "pnl_tolerance_usd": "0.01",
        "allowed_symbols": list(symbols), "max_position_usd_by_symbol": dict.fromkeys(symbols, "300"),
        "substitution_table": table, "substitution_digest": substitution_digest(table),
        "execution_universe": {
            symbol: {"signal_symbol": signals.get(symbol, symbol), "con_id": index, "primary_exchange": "TEST"}
            for index, symbol in enumerate(symbols, 1)
        },
        "nominal_caps": dict.fromkeys(symbols, 0.3),
        "product_leverage_factors": {s: 2 if s == "QLD" else 1 for s in symbols},
        "total_nominal_exposure_cap": 1, "total_effective_exposure_cap": 1.2, "max_positions": 2,
        "cash_reserve_usd": "2", "fee_buffer_usd": "1", "no_trade_band_bps": 0,
        "max_half_spread_bps": 25, "max_limit_deviation_bps": 50,
        "max_quote_age_seconds": 5, "max_clock_skew_seconds": 2, "max_clock_rtt_ms": 1000,
        "max_facts_age_seconds": 30, "max_fuse_age_seconds": 120,
        "daily_loss_recovery": "next-day-review", "max_loss_reapproval": "new-owner-step",
        "stop_recovery": "owner-review", "allowed_quote_sources": ["feed"],
        "fuse_source": "control", "calendar_version": "calendar-a", "risk_acceptance_ids": ["approval-b"],
    }


def parse(data, **kwargs):
    args = dict(binding=BINDING, cap_record=CAP, spec=SPEC, now=NOW)
    return parse_pilot_execution_limits(json.dumps(data), **(args | kwargs))


def limits(**changes):
    return parse(document() | changes)


def test_only_active_frozen_symbols_are_eligible_and_approval_is_immutable():
    approved = parse(document(SIGNALS), now=CAP.signed_at)
    assert approved.allowed_symbols == frozenset(SIGNALS)
    assert approved.substitution_table == {s: s for s in SIGNALS}
    assert approved.cap_record is CAP
    with pytest.raises(TypeError):
        approved.nominal_caps["QLD"] = 1
    for candidate in ("QUAL", "AVUV", "OTHER"):
        with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
            parse(document((candidate,)))


@pytest.mark.parametrize("key", document())
def test_all_fields_required(key):
    data = document()
    del data[key]
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse(data)


@pytest.mark.parametrize("changes", [
    {"schema_version": "other"}, {"account_key": "other"}, {"strategy_version": "other"},
    {"strategy_id": "other"}, {"broker": "other"}, {"spec_digest": "other"}, {"stage": "B"},
    {"cap_record_digest": "other"}, {"signed_at": EXPIRES}, {"valid_until": SIGNED},
    {"current_step": True}, {"current_step": 2}, {"approval_id": " "}, {"target_id": None},
    {"risk_tier": "GROWTH_COMPOUNDING"}, {"risk_tier": "unconfigured"}, {"lambda_ref": 1},
    {"max_loss": "500"}, {"max_capital": "5000"}, {"drawdown_hold": False}, {"lambda_eff": 1},
    {"allowed_symbols": []}, {"allowed_symbols": ["QLD", "QLD"]},
    {"max_position_usd_by_symbol": {"QLD": "100"}}, {"nominal_caps": {"QLD": 1, "QQQ": 1.1}},
    {"product_leverage_factors": {"QQQ": 1}}, {"product_leverage_factors": {"QLD": 1, "QQQ": 1}},
    {"max_order_notional_usd": 1.5}, {"max_daily_loss_usd": None}, {"max_daily_turnover_usd": "-1"},
    {"initial_nav_usd": "0"}, {"fee_buffer_usd": "0.001"}, {"cash_reserve_usd": "Infinity"},
    {"max_positions": True}, {"max_positions": 1.5}, {"total_nominal_exposure_cap": 1.1},
    {"max_quote_age_seconds": False}, {"max_half_spread_bps": float("nan")},
    {"max_fuse_age_seconds": 0}, {"max_clock_rtt_ms": float("inf")}, {"allowed_quote_sources": []},
    {"risk_acceptance_ids": [None]}, {"pnl_tolerance_usd": "-0.1"},
])
def test_invalid_approval(changes):
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        limits(**changes)


@pytest.mark.parametrize("changes", [
    {"initial_nav_usd": "1000.01"}, {"max_order_notional_usd": "1000.01"},
    {"max_position_usd_by_symbol": {"QLD": "300", "QQQ": "1000.01"}},
])
def test_execution_amounts_cannot_exceed_signed_capital(changes):
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        limits(**changes)


def test_signed_capital_is_inclusive_for_initial_nav_order_and_position():
    cap = str(CAP.max_capital)
    limits(initial_nav_usd=cap, max_order_notional_usd=cap, max_position_usd_by_symbol={"QLD": cap, "QQQ": cap})


@pytest.mark.parametrize("kwargs", [
    {"binding": replace(BINDING, account_key="other")}, {"spec": replace(SPEC, status="retired")},
    {"spec": replace(SPEC, spec_digest="other")}, {"cap_record": None},
    {"now": NOW.replace(tzinfo=None)}, {"now": CAP.valid_until},
    {"now": CAP.signed_at - timedelta(seconds=1)},
])
def test_protected_inputs_must_agree(kwargs):
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse(document(), **kwargs)


def test_duplicate_json_key_rejected():
    raw = '{"stage":"B",' + json.dumps(document())[1:]
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse_pilot_execution_limits(raw, binding=BINDING, cap_record=CAP, spec=SPEC, now=NOW)


def test_json_weight_limits_keep_exact_decimal_boundaries():
    raw = json.dumps(document()).replace('"QLD": 0.3', '"QLD": 0.29999999999999999')
    approval = parse_pilot_execution_limits(raw, binding=BINDING, cap_record=CAP, spec=SPEC, now=NOW)
    assert approval.nominal_caps["QLD"] == D("0.29999999999999999")
    assert check(approval=approval, holdings={"QLD": 4}).reasons == ("PILOT_POSITION_LIMIT",)
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse_pilot_execution_limits(raw.replace("0.29999999999999999", "1.00000000000000001"),
                                     binding=BINDING, cap_record=CAP, spec=SPEC, now=NOW)


def batch(**changes):
    args = dict(limits=limits(), target_id="target-a", risk_tier="BALANCED_COMPOUNDING", now=NOW,
                targets={"QLD": D(".1")}, frozen_targets={"QLD": D(".1")}, is_valid=True, reason_codes=())
    return evaluate_pilot_targets(**(args | changes))


def test_reject_entire_batch_on_conflict_or_dynamic_downshift_override():
    assert batch().allowed
    for change in ({"now": CAP.valid_until}, {"target_id": "other"}, {"risk_tier": "GROWTH_COMPOUNDING"},
                   {"frozen_targets": {"QLD": D(".1"), "SHY": D(".2")}},
                   {"targets": {"QQQ": D(".05")}}, {"targets": {"QLD": D(".11")}},
                   {"targets": {"QLD": True}}, {"frozen_targets": None}, {"is_valid": False},
                   {"is_valid": 1}, {"reason_codes": None}, {"reason_codes": ("INVALID",)}):
        assert not batch(**change).allowed


def test_invalid_v2_result_cannot_be_treated_as_zero_risk():
    bucket = compute_v2_bucket_a_target_weights(
        monthly_total_returns={}, spy_daily_closes=[], prior_regime_risk_on=False, policy=SPEC.policy,
    )
    result = compute_v2_portfolio_target_weights(bucket_a=bucket, bucket_b_symbol=SPEC.bucket_b_symbol)
    assert not result.is_valid and result.reason_codes and not result.target_weights
    for zero_risk in (False, True):
        decision = batch(targets={}, frozen_targets=result.target_weights, is_valid=result.is_valid,
                         reason_codes=result.reason_codes, zero_risk=zero_risk)
        assert decision.reasons == ("PILOT_TARGET_INVALID",)


@pytest.mark.parametrize("zero", [{}, {"QLD": D(0)}])
def test_zero_risk_requires_explicit_matching_valid_targets(zero):
    assert not batch(targets=zero).allowed
    assert not batch(targets=zero, zero_risk=True).allowed
    assert not batch(targets=zero, frozen_targets=zero).allowed
    assert not batch(targets=zero, frozen_targets=zero, zero_risk=1).allowed
    assert batch(targets=zero, frozen_targets=zero, zero_risk=True).allowed
    assert not batch(zero_risk=True).allowed


def quote(symbol="QLD", **changes):
    return replace(PilotQuote(symbol, D("49.9"), D(50), "USD", "feed", NOW), **changes)


def facts(**changes):
    return replace(PilotExposureFacts(
        BINDING.account_key, "account-a", DAY, NOW, D(1000), {"QLD": D(2)},
        {"QLD": quote(), "QQQ": quote("QQQ")}, (), D(0), True,
    ), **changes)


def reservation(key, **changes):
    item = PilotReservation(key, BINDING.account_key, DAY, "QLD", "buy", D(1), D(50), D(50))
    return replace(item, **changes)


def check(order=BUY, *, pending=(), upper=None, approval=None, now=NOW, **changes):
    return evaluate_symbol_exposure(
        order=order, facts=facts(**changes), pending=pending, limits=approval or limits(),
        execution_price_upper_bound=upper, now=now,
    )


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_strategy_approval_and_defensive_list_never_override_either_side(side):
    metadata = {"decision": "APPROVE", "allowed_symbols": ["SHY"], "defensive_symbols": ["SHY"],
                "max_order_notional_usd": 1000, "execution_price_upper_bound": 50}
    order = replace(BUY, symbol="SHY", side=side, metadata=metadata)
    assert check(order, upper=D(50)).reasons == ("PILOT_SYMBOL_NOT_ALLOWED",)
    order = replace(order, symbol="QLD", quantity=3)
    assert check(order, upper=D(50)).reasons == ("PILOT_ORDER_LIMIT",)
    if side == "sell":
        assert check(order).reasons == ("PILOT_ORDER_LIMIT",)


@pytest.mark.parametrize("changes", [
    {"quantity": True}, {"quantity": 0}, {"quantity": -1}, {"quantity": 1.5}, {"quantity": D("NaN")},
    {"limit_price": None}, {"limit_price": float("inf")}, {"side": "short"}, {"order_type": "market"},
    {"time_in_force": "GTC"}, {"metadata": {"notional_usd": 10}}, {"metadata": {"outside_rth": True}},
    {"metadata": {"security_type": "OPT"}}, {"metadata": {"currency": "EUR"}}, {"account_id": "other"},
])
def test_invalid_order(changes):
    assert not check(replace(BUY, **changes)).allowed


def test_final_price_rounds_once_and_sell_uses_higher_of_ask_and_limit():
    with localcontext() as ctx:
        ctx.prec = 3
        result = check(replace(BUY, limit_price=50.001))
        assert result.notional_bound == D("100.01")
        assert result.reasons == ("PILOT_ORDER_LIMIT",)
        assert check(BUY).allowed
    for upper in (None, D(200), D("49.99")):
        result = check(replace(SELL, limit_price=49), upper=upper)
        assert result.allowed and result.notional_bound == result.projected_turnover_usd == 100
    assert order_notional_bound(replace(SELL, limit_price=51), quote=quote()) == 102
    result = check(SELL, quotes={"QLD": quote(ask=D("50.001"))})
    assert result.notional_bound == D("100.01") and result.reasons == ("PILOT_ORDER_LIMIT",)


@pytest.mark.parametrize("order", [BUY, SELL])
def test_missing_quote_blocks_both_sides(order):
    result = check(order, quotes={})
    assert not result.allowed and result.reasons == ("PILOT_QUOTE_INVALID",)
    assert result.notional_bound is None


@pytest.mark.parametrize("order", [BUY, SELL])
@pytest.mark.parametrize("bid", [D("49.90"), D("50.02")])
def test_missing_ask_cannot_authorize_turnover_at_the_limit(order, bid):
    market = quote(bid=bid, ask=None)
    with pytest.raises(PilotLimitError, match="PILOT_QUOTE_INVALID"):
        order_notional_bound(order, quote=market)
    result = check(order, quotes={"QLD": market}, filled_turnover_usd=D(200))
    assert not result.allowed and result.reasons == ("PILOT_QUOTE_INVALID",)
    assert result.notional_bound is result.projected_turnover_usd is None


@pytest.mark.parametrize("source", ["working", "pending"])
def test_outstanding_sell_requires_its_own_ask_before_counting_turnover(source):
    sell = reservation("sell", side="sell", symbol="QQQ")
    quotes = {"QLD": quote(), "QQQ": quote("QQQ", bid=D("50.02"), ask=None)}
    result = check(quotes=quotes, holdings={"QQQ": 1}, filled_turnover_usd=D(150), **{source: (sell,)})
    assert result.reasons == ("PILOT_QUOTE_INVALID",)
    assert result.projected_turnover_usd is None


def test_sell_limit_does_not_replace_ask_in_position_valuation():
    order = replace(SELL, quantity=1)
    quotes = {"QLD": quote(bid=D("50.01"), ask=D("50.02"))}
    result = check(order, holdings={"QLD": 6}, quotes=quotes)
    assert result.reasons == ("PILOT_POSITION_LIMIT",)
    assert result.notional_bound == result.projected_turnover_usd == D("50.02")
    at_cap = check(replace(order, limit_price=51), holdings={"QLD": 6})
    assert at_cap.allowed and at_cap.notional_bound == D(51)


@pytest.mark.parametrize("changes", [
    {"bid": D(0)}, {"bid": D("-1")}, {"bid": D("NaN")}, {"currency": "EUR"},
    {"source": "delayed"}, {"as_of": NOW - timedelta(seconds=6)},
])
def test_sell_requires_a_valid_two_sided_quote(changes):
    result = check(SELL, quotes={"QLD": quote(**changes)})
    assert result.reasons == ("PILOT_QUOTE_INVALID",)


@pytest.mark.parametrize("changes", [
    {"quotes": {"QLD": quote("QQQ")}}, {"quotes": {"QLD": quote(bid=D(51))}},
    {"quotes": {"QLD": quote(source="delayed")}}, {"quotes": {"QLD": quote(as_of=NOW - timedelta(seconds=6))}},
    {"observed_at": NOW - timedelta(seconds=31)}, {"observed_at": NOW + timedelta(seconds=1)},
    {"account_key": "other"}, {"nav_usd": None}, {"holdings": None}, {"holdings": {"QQQ": D("-1")}},
    {"filled_turnover_usd": None}, {"filled_turnover_usd": -1}, {"working": None}, {"reconciled": False},
])
def test_missing_stale_or_inconsistent_facts_stop_both_sides(changes):
    assert not check(**changes).allowed
    assert not check(SELL, upper=D(50), **changes).allowed


def test_expiry_and_account_boundaries_apply_even_after_parsing():
    assert check(now=CAP.valid_until).reasons == ("PILOT_APPROVAL_INVALID",)
    other = reservation("other", account_key="other")
    assert check(pending=(other,)).reasons == ("PILOT_RECONCILIATION_REQUIRED",)
    assert check(working=(other,)).reasons == ("PILOT_RECONCILIATION_REQUIRED",)


def test_snapshot_is_independent_of_the_callers_mutable_maps():
    shares = {"QLD": D(2)}
    quotes = {"QLD": quote()}
    snapshot = facts(holdings=shares, quotes=quotes)
    shares.clear()
    quotes.clear()
    assert snapshot.holdings["QLD"] == 2 and snapshot.quotes["QLD"] == quote()


def test_turnover_uses_gross_fills_remaining_work_uncovered_pending_and_new_bound():
    working = reservation("work", side="sell", notional_bound=D(51))
    local = reservation("local")
    args = dict(working=(working,), pending=(working, local), filled_turnover_usd=D(99))
    decision = check(**args)
    assert decision.allowed and decision.projected_turnover_usd == D(300)
    over = check(**(args | {"filled_turnover_usd": D("99.01")}))
    assert over.reasons == ("PILOT_DAILY_TURNOVER_LIMIT",)
    assert check(SELL, upper=D(50), filled_turnover_usd=D(201)).reasons == over.reasons
    unknown = check(**args, reconciled=False)
    assert unknown.projected_turnover_usd == D(300) and not unknown.allowed
    assert not check(working=(working,), pending=(replace(working, side="buy"),)).allowed
    assert not check(pending=(replace(local, trade_date=DAY - timedelta(days=1)),)).allowed
    assert not check(pending=(replace(local, notional_bound=D(49)),)).allowed


@pytest.mark.parametrize("source", ["working", "pending"])
def test_outstanding_sell_bound_must_still_cover_the_ask_and_limit(source):
    sell = reservation("sell", side="sell", limit_price=D("49.80"), notional_bound=D("49.80"))
    result = check(filled_turnover_usd=D("150.15"), **{source: (sell,)})
    assert result.reasons == ("PILOT_RECONCILIATION_REQUIRED",)
    assert result.projected_turnover_usd is None
    covered = replace(sell, notional_bound=D(50))
    assert check(filled_turnover_usd=D(150), **{source: (covered,)}).allowed
    for conflict in (replace(covered, notional_bound=D("49.99")), replace(covered, limit_price=D("50.01"))):
        assert not check(**{source: (conflict,)}).allowed


def test_outstanding_sell_uses_its_own_quote_and_rounds_remaining_quantity_up():
    sell = reservation("sell", side="sell", symbol="QQQ", quantity=D(2), notional_bound=D("100.00"))
    args = dict(holdings={"QQQ": 2}, quotes={"QLD": quote(), "QQQ": quote("QQQ", ask=D("50.001"))})
    assert check(working=(sell,), **args).reasons == ("PILOT_RECONCILIATION_REQUIRED",)
    assert check(working=(replace(sell, notional_bound=D("100.01")),), **args).allowed


def test_buys_use_highest_ask_or_limit_and_both_symbol_caps():
    args = dict(working=(reservation("a"),), pending=(reservation("b"),))
    assert check(**args).allowed  # (2 + 1 + 1 + 2) * 50 = 300
    assert not check(**args, nav_usd=D(999)).allowed
    assert not check(**args, approval=limits(max_position_usd_by_symbol={"QLD": "299", "QQQ": "300"})).allowed
    assert not check(**args, quotes={"QLD": quote(ask=D("50.01"))}).allowed
    high = reservation("high", limit_price=D(51), notional_bound=D(51))
    assert not check(working=(high,), pending=args["pending"]).allowed
    assert not check(working=args["working"], pending=(high,)).allowed
    assert not check(replace(BUY, quantity=1, limit_price=51), holdings={"QLD": 5}).allowed


def test_no_credit_for_unfilled_orders_and_no_overselling():
    sell = reservation("s", side="sell")
    buy = reservation("b")
    assert not check(holdings={"QLD": 5}, working=(sell,)).allowed
    assert not check(SELL, upper=D(50), working=(sell,), pending=(buy,)).allowed
    assert not check(SELL, upper=D(50), working=(buy,), pending=(sell,)).allowed
    assert check(SELL, upper=D(50), holdings={"QLD": 3}, pending=(sell,)).allowed


def test_total_exposures_include_other_symbols_and_product_leverage():
    args = dict(holdings={"QLD": 2, "QQQ": 2})
    assert check(**args, approval=limits(total_nominal_exposure_cap=.3, total_effective_exposure_cap=.5)).allowed
    for change in ({"total_nominal_exposure_cap": .299}, {"total_effective_exposure_cap": .499},
                   {"max_positions": 1}):
        assert check(**args, approval=limits(**change)).reasons == ("PILOT_POSITION_LIMIT",)
    assert not check(**args, quotes={"QLD": quote()}).allowed


def losses(**changes):
    snapshot = PilotLossFacts(
        account_key=BINDING.account_key, currency="USD", observed_at=NOW, first_day=True,
        day_start_nav_usd=D(1000), nav_usd=D(1000), day_net_flow_usd=D(0), pilot_net_flow_usd=D(0),
        realized_pnl_since_start=D(0), unrealized_pnl_since_start=D(0),
        pending_costs_usd=D(0), new_costs_usd=D(0), reconciled=True,
    )
    return evaluate_pilot_losses(facts=replace(snapshot, **changes), limits=limits(), now=NOW)


@pytest.mark.parametrize("flow", [D(100), D(-100), D(0)])
def test_deposits_and_withdrawals_are_not_profit_or_loss(flow):
    received = losses(nav_usd=D(1005) + flow, day_net_flow_usd=flow, pilot_net_flow_usd=flow,
                      realized_pnl_since_start=D(5))
    assert received.allowed and received.daily_loss_usd == received.pilot_loss_usd == 0
    spent = losses(nav_usd=D(980) + flow, day_net_flow_usd=flow, pilot_net_flow_usd=flow,
                   realized_pnl_since_start=D(-7), unrealized_pnl_since_start=D(-13))
    assert spent.reasons == ("PILOT_DAILY_LOSS_LATCHED",)
    assert spent.daily_loss_usd == spent.pilot_loss_usd == 20


def test_known_costs_refuse_at_threshold_without_inflating_observed_loss():
    args = dict(nav_usd=D(981), realized_pnl_since_start=D(-19), pending_costs_usd=D(".6"))
    assert losses(**args, new_costs_usd=D(".39")).allowed
    blocked = losses(**args, new_costs_usd=D(".40"))
    assert blocked.reasons == ("PILOT_DAILY_LOSS_LIMIT",)
    assert blocked.daily_loss_usd == blocked.pilot_loss_usd == 19


@pytest.mark.parametrize("nav, realized", [("951", "-48.99"), ("951.01", "-49")])
def test_known_costs_check_both_cumulative_views_without_latching(nav, realized):
    args = dict(first_day=False, day_start_nav_usd=D(nav), nav_usd=D(nav),
                realized_pnl_since_start=D(realized), pending_costs_usd=D(".60"))
    assert losses(**args, new_costs_usd=D(".39")).allowed
    for cost in (D(".40"), D("1.40")):
        result = losses(**args, new_costs_usd=cost)
        assert result.reasons == ("PILOT_MAX_LOSS_LIMIT",)
        assert result.daily_loss_usd == 0 and result.pilot_loss_usd == D(1000) - D(nav)


@pytest.mark.parametrize("start, nav", [(1000, 0), (1000, -1), (0, -20), (-1, -21)])
def test_nonpositive_nav_preserves_actual_loss_latches(start, nav):
    result = losses(first_day=start == 1000, day_start_nav_usd=D(start), nav_usd=D(nav),
                    realized_pnl_since_start=D(nav - 1000))
    assert result.reasons == ("PILOT_DAILY_LOSS_LATCHED", "MAX_LOSS_REACHED")
    assert result.daily_loss_usd == start - nav and result.pilot_loss_usd == 1000 - nav


def test_nonpositive_baseline_cannot_authorize_orders_even_after_nav_recovers():
    result = losses(first_day=False, day_start_nav_usd=D(0))
    assert result.reasons == ("PILOT_RECONCILIATION_REQUIRED",)


@pytest.mark.parametrize("field", ["new_costs_usd", "pending_costs_usd"])
@pytest.mark.parametrize("invalid", [None, D("-0.01"), D("NaN")])
def test_bad_estimated_costs_do_not_mask_actual_loss_latches(field, invalid):
    result = losses(nav_usd=D(950), realized_pnl_since_start=D(-50), **{field: invalid})
    assert result.daily_loss_usd == result.pilot_loss_usd == 50
    assert result.reasons == ("PILOT_DAILY_LOSS_LATCHED", "MAX_LOSS_REACHED", "PILOT_FACTS_INCOMPLETE")


def test_cumulative_limit_uses_both_reconciled_views_independently_of_day_loss():
    args = dict(first_day=False, day_start_nav_usd=D(970), nav_usd=D(960), pilot_net_flow_usd=D(10),
                realized_pnl_since_start=D(-30), unrealized_pnl_since_start=D(-20))
    result = losses(**args)
    assert result.reasons == ("MAX_LOSS_REACHED",)
    assert result.daily_loss_usd == 10 and result.pilot_loss_usd == 50
    assert losses(**(args | {"day_start_nav_usd": D(980)})).reasons == (
        "PILOT_DAILY_LOSS_LATCHED", "MAX_LOSS_REACHED",
    )
    assert losses(**(args | {"nav_usd": D("960.01")})).reasons == ("MAX_LOSS_REACHED",)
    assert losses(**(args | {"realized_pnl_since_start": D("-29.99")})).reasons == ("MAX_LOSS_REACHED",)
    assert losses(**(args | {"nav_usd": D("960.01"), "realized_pnl_since_start": D("-29.99")})).allowed
    mismatch = losses(**(args | {"unrealized_pnl_since_start": D("-19.98")}))
    assert mismatch.reasons == ("PILOT_RECONCILIATION_REQUIRED", "MAX_LOSS_REACHED")


@pytest.mark.parametrize("changes", [
    {"day_net_flow_usd": None}, {"pilot_net_flow_usd": None}, {"pilot_net_flow_usd": 1},
    {"nav_usd": D("Infinity")}, {"first_day": 1}, {"day_start_nav_usd": 999},
    {"realized_pnl_since_start": True}, {"unrealized_pnl_since_start": None}, {"pending_costs_usd": -1},
    {"new_costs_usd": None}, {"account_key": "other"}, {"reconciled": False}, {"currency": "EUR"},
    {"observed_at": NOW - timedelta(seconds=31)},
])
def test_loss_requires_complete_matching_facts(changes):
    assert not losses(**changes).allowed
