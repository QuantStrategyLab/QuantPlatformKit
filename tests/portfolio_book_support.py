"""Synthetic approval documents and reconciled snapshots for planner tests."""

from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal as D
import json

from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotAccountFacts
from quant_platform_kit.common.pilot_reservations import PilotRiskFacts
from quant_platform_kit.portfolio_book.models import PilotSnapshot
from quant_platform_kit.portfolio_book.plan import PilotScalingState
from quant_platform_kit.portfolio_book.signal_state import SignalState
from quant_platform_kit.risk import FlowAdjustedHwmState, load_v2_policy
from quant_platform_kit.risk.pilot_execution_limits import (
    PilotExposureFacts, PilotLossFacts, PilotQuote, PilotReservation,
    parse_pilot_execution_limits, substitution_digest,
)
from quant_platform_kit.risk.pilot_live_cap import PilotCapBinding, parse_pilot_cap_record
from quant_platform_kit.risk.capital_scaling import (
    BLOCK_LENGTHS,
    CapitalScalingConfig,
    CapitalScalingDecision,
    CapitalScalingState,
    RiskCurve,
    advance_capital_scaling,
)

NOW = datetime(2026, 12, 8, 15, tzinfo=timezone.utc)
SPEC = load_v2_policy()
DAY = NOW.date()
BINDING = PilotCapBinding("synthetic", SPEC.spec_digest, "ibkr", "account-key")
COMMON = {
    **asdict(BINDING), "signed_at": "2026-12-07T00:00:00Z",
    "valid_until": "2026-12-09T00:00:00Z", "current_step": 1,
}
CAP = json.dumps({
    **COMMON, "schema_version": "pilot-live-cap.v1", "signed_by": "owner",
    "steps": [{"step": 1, "max_capital": "1000", "max_loss": "50"}],
})
TABLE = {
    "SHY": "SHY", "QLD": "QLD", "QQQ": "QNDX", "GLD": "GLDM",
    "SPY": "SPYM", "IEF": "IEF", "XLK": "XLK", "SCHD": "SCHD",
}
PRODUCTS = {
    "substitution_table": TABLE, "substitution_digest": substitution_digest(TABLE),
    "execution_universe": {"QLD": {"signal_symbol": "QLD", "con_id": 123, "primary_exchange": "TEST"}},
}
LIMITS = {
    **PRODUCTS,
    **COMMON, "schema_version": "pilot-execution-limits.v1", "stage": "A",
    "strategy_version": SPEC.spec["spec_version"], "target_id": "test-target",
    "approval_id": "approval-a", "cap_record_digest": parse_pilot_cap_record(CAP).digest,
    "risk_tier": "BALANCED_COMPOUNDING", "lambda_ref": 0.65, "initial_nav_usd": "1000",
    "max_order_notional_usd": "100", "max_daily_turnover_usd": "300",
    "max_daily_loss_usd": "20", "pnl_tolerance_usd": "0.01",
    "allowed_symbols": ["QLD"], "max_position_usd_by_symbol": {"QLD": "300"},
    "nominal_caps": {"QLD": 0.3}, "product_leverage_factors": {"QLD": 2},
    "total_nominal_exposure_cap": 1, "total_effective_exposure_cap": 1.2, "max_positions": 1,
    "cash_reserve_usd": "2", "fee_buffer_usd": "1", "no_trade_band_bps": 0,
    "max_half_spread_bps": 10, "max_limit_deviation_bps": 50,
    "max_quote_age_seconds": 10, "max_clock_skew_seconds": 2, "max_clock_rtt_ms": 1000,
    "max_facts_age_seconds": 30, "max_fuse_age_seconds": 120,
    "daily_loss_recovery": "next-day-review", "max_loss_reapproval": "owner",
    "stop_recovery": "owner-review", "allowed_quote_sources": ["feed"],
    "fuse_source": "control", "calendar_version": "calendar-a", "risk_acceptance_ids": [],
}


def limits_for(*, cap=CAP, data=LIMITS, now=NOW):
    return parse_pilot_execution_limits(
        json.dumps(data), binding=BINDING, cap_record=parse_pilot_cap_record(cap), spec=SPEC, now=now,
    )


def _scaling_config(dd_budget: float = 0.30) -> CapitalScalingConfig:
    return CapitalScalingConfig(dd_budget=dd_budget, nav_ref=100_000.0, k=0.0, f_min=0.5)


def _curve(value: float = 0.05) -> RiskCurve:
    return RiskCurve({block: tuple([value] * 20) for block in BLOCK_LENGTHS})


def _scaling_state() -> CapitalScalingState:
    return CapitalScalingState(
        peak_index=1.0,
        dd_lock=0.30,
        dd_act=0.30,
        lambda_index=20,
        hold=False,
    )


def _decision_at_drawdown(
    drawdown: float,
    *,
    curve_value: float = 0.05,
    rebalance: bool = False,
    owner_confirmed: bool = False,
) -> CapitalScalingDecision:
    return advance_capital_scaling(
        _scaling_state(),
        config=_scaling_config(),
        curve=_curve(curve_value),
        nav_s=100_000.0,
        twr_index=1.0 - drawdown,
        rebalance=rebalance,
        owner_confirmed=owner_confirmed,
    )


def _normal_decision() -> CapitalScalingDecision:
    return _decision_at_drawdown(0.0)


def _yellow_decision() -> CapitalScalingDecision:
    return _decision_at_drawdown(0.10)


def _pause_decision() -> CapitalScalingDecision:
    return _decision_at_drawdown(0.20)


def _no_new_risk_decision() -> CapitalScalingDecision:
    return _decision_at_drawdown(0.30)


SYMBOLS = frozenset(TABLE.values())
PLAN_LIMITS = replace(limits_for(), allowed_symbols=SYMBOLS)
SCALING = _normal_decision()


def _snapshot(*, holdings=None, working=(), settled="990", available="987", quotes=None):
    key, nav, zero = BINDING.account_key, D(1000), D(0)
    account = PilotAccountFacts(NOW, zero, zero, zero, {})
    loss = PilotLossFacts(key, "USD", NOW, True, nav, nav, zero, zero, zero, zero, zero, zero, True)
    if quotes is None:
        quotes = {
            symbol: PilotQuote(symbol, D("19.99"), D(20), "USD", "feed", NOW)
            for symbol in SYMBOLS
        }
    exposure = PilotExposureFacts(key, "example", DAY, NOW, nav, holdings or {}, quotes, working, zero, True)
    risk = PilotRiskFacts(account, exposure, loss, (), NOW)
    return PilotSnapshot(risk, nav, D(settled), D(available), None)


def _working(side, quantity):
    return PilotReservation(
        "key", BINDING.account_key, DAY, "QNDX", side, D(quantity), D(20), D(quantity * 20)
    )


TREND = dict(symbol="DBMF", base_bps=1000, max_bps=1000, shy_floor_bps=1500)
TABLE9 = TABLE | {"DBMF": "DBMF"}


def _document(data=LIMITS, table=TABLE9):
    return data | dict(
        trend=data.get("trend", TREND), allowed_symbols=list(table.values()), max_positions=9,
        substitution_table=table, substitution_digest=substitution_digest(table),
        execution_universe={s: dict(signal_symbol=t, con_id=i, primary_exchange="TEST")
                            for i, (t, s) in enumerate(table.items(), 1)},
        nominal_caps=dict.fromkeys(table.values(), 1),
        max_position_usd_by_symbol=dict.fromkeys(table.values(), data["initial_nav_usd"]),
        product_leverage_factors={s: 2 if s == "QLD" else 1 for s in table.values()},
        total_effective_exposure_cap=2,
    )


def _book(held=0, price=20):
    snapshot = _snapshot(holdings={"DBMF": D(held)} if held else {})
    exposure = snapshot.risk.exposure
    quote = replace(exposure.quotes["SHY"], symbol="DBMF", ask=D(price), bid=D(price) - D(".01"))
    exposure = replace(exposure, quotes=dict(exposure.quotes) | {"DBMF": quote})
    return replace(snapshot, risk=replace(snapshot.risk, exposure=exposure))


def _approval(start=NOW, replaces=None, **terms):
    raw = json.loads(CAP)
    raw["steps"].append(dict(step=2, max_capital="1000", max_loss="40"))
    if replaces:
        raw["replaces"] = replaces
    window = dict(signed_at=start.isoformat(), valid_until=start.replace(year=start.year + 1).isoformat())
    cap = json.dumps(raw | window | dict(automatic="monthly-step-down-cash-reduce-after-expiry.v1",
                                         combined_max_loss="90"))
    data = _document(LIMITS | window | terms | dict(cap_record_digest=parse_pilot_cap_record(cap).digest,
                                           books=["full", "simplified"]))
    lowest = "LOSS_LIMIT_15" if data["risk_tier"].startswith("LOSS_LIMIT_") else "CAPITAL_PRESERVATION"
    data["lower_limits"] = data | dict(current_step=2, risk_tier=lowest, lambda_ref=.35)
    return cap, limits_for(cap=cap, data=data, now=start)


def initial_signal(day=DAY, nav=1000.0, regime=True, *, peak_index=1.0):
    spec = load_v2_policy()
    assert spec.lambda_curve is not None
    tier = LIMITS["risk_tier"]
    d = advance_capital_scaling(
        None, config=spec.capital_scaling_config(tier), curve=spec.lambda_curve, nav_s=nav,
        twr_index=1.0, rebalance=True, initial_peak_index=peak_index, initial_peak_nav_s=nav,
    )
    scaling = PilotScalingState(d.state, d.action, d.nav_s, d.dd_eff_current, d.drawdown, d.within_budget)
    hwm = FlowAdjustedHwmState(nav, nav * peak_index, twr_peak_index=peak_index, bankroll_twr_peak_index=peak_index)
    return SignalState(day, tier, hwm, scaling, regime, regime, None, {})
