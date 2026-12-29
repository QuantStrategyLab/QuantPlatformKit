"""One approved signal checkpoint per session, published before the baseline."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal
import math
from typing import Any

from quant_platform_kit.common.jsonio import canonical_json_bytes, strict_json_loads
from quant_platform_kit.risk import (
    FlowAdjustedHwmState, SmaHysteresisRegimeConfig, V2PolicySpec, V2PortfolioTarget, advance_flow_adjusted_hwm,
    compute_v2_bucket_a_target_weights, compute_v2_portfolio_target_weights, load_v2_policy,
)
from quant_platform_kit.risk.capital_scaling import (
    CapitalScalingState, RiskAction, advance_capital_scaling, nav_s_from_net_deposits,
)
from quant_platform_kit.risk._loss_limits import V2_PILOT_TIERS
from quant_platform_kit.risk.pilot_execution_limits import PilotExecutionLimits

from .plan import PilotScalingState, scaling_decision
from .signal_inputs import SYMBOLS, month_end_for, registration_inputs, signal_date_for, signal_inputs


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("PILOT_BASELINE_OWNER_REVIEW_REQUIRED")


class SignalError(ValueError):
    def __init__(self, *reasons: str):
        super().__init__(*reasons)
        self.reasons = reasons


def portfolio(day: date, prior: bool, spec: V2PolicySpec, key: str) -> V2PortfolioTarget:
    try:
        monthly, spy = signal_inputs(day, key)
    except Exception:
        raise SignalError("PILOT_SIGNAL_HISTORY_UNAVAILABLE") from None
    return _portfolio(monthly, spy, prior, spec)


def _portfolio(monthly, spy, prior: bool, spec: V2PolicySpec) -> V2PortfolioTarget:
    try:
        bucket = compute_v2_bucket_a_target_weights(
            monthly_total_returns=monthly, spy_daily_closes=spy,
            prior_regime_risk_on=prior, policy=spec.policy,
        )
    except (TypeError, ValueError):
        raise SignalError("V2_SIGNAL_EVALUATION_FAILED") from None
    if not bucket.is_valid:
        raise SignalError(*bucket.reason_codes)
    try:
        target = compute_v2_portfolio_target_weights(
            bucket_a=bucket, bucket_b_symbol=spec.bucket_b_symbol, bucket_b_weight=spec.bucket_b_weight,
        )
    except (TypeError, ValueError):
        raise SignalError("V2_PORTFOLIO_EVALUATION_FAILED") from None
    if not target.is_valid:
        raise SignalError(*target.reason_codes)
    return target


@dataclass(frozen=True, repr=False)
class SignalState:
    """The two regime flags bracket the last rebalance. Weights precede OD-12."""

    trade_date: date
    risk_tier: str
    hwm: FlowAdjustedHwmState
    scaling: PilotScalingState
    prior_regime_risk_on: bool
    regime_risk_on: bool
    last_rebalance_signal_date: date | None
    weights: dict[str, float]
    # Pending until the first execution plan, then eligible only on that session.
    initial_build: str | None = None
    book: dict | None = None
    funds: dict | None = None

    def encode(self) -> dict[str, Any]:
        last = self.last_rebalance_signal_date
        data = asdict(self)
        for key in ("book", "funds"):
            if data[key] is None:
                del data[key]
        if self.initial_build is None:
            del data["initial_build"]
        return {
            **data, "trade_date": self.trade_date.isoformat(),
            "last_rebalance_signal_date": last and last.isoformat(),
            "scaling": {**asdict(self.scaling), "action": self.scaling.action.value},
        }

    @classmethod
    def decode(cls, data: dict[str, Any]) -> SignalState:
        row = data["scaling"]
        scaling = PilotScalingState(**{
            **row, "state": CapitalScalingState(**row["state"]), "action": RiskAction(row["action"]),
        })
        last = data["last_rebalance_signal_date"]
        state = cls(
            date.fromisoformat(data["trade_date"]), data["risk_tier"],
            FlowAdjustedHwmState(**data["hwm"]), scaling, data["prior_regime_risk_on"],
            data["regime_risk_on"], None if last is None else date.fromisoformat(last), data["weights"],
            data.get("initial_build"), data.get("book"), data.get("funds"),
        )
        _require(state.encode() == data)
        state.validate()
        return state

    def validate(self) -> None:
        _require(self.risk_tier in V2_PILOT_TIERS)
        h = self.hwm
        _require(type(h.underwater_sessions) is int and h.underwater_sessions >= 0)
        _require(type(h.external_reserve_h_usd) in (int, float) and h.external_reserve_h_usd == 0)
        _require(all(type(x) in (int, float) and math.isfinite(x) and x > 0 for x in (
            h.equity_usd, h.governed_hwm_usd, h.twr_index, h.twr_peak_index,
            h.bankroll_twr_index, h.bankroll_twr_peak_index,
        )))
        _require(h.twr_index <= h.twr_peak_index and h.bankroll_twr_index <= h.bankroll_twr_peak_index)
        scaling_decision(self.scaling)
        _require(type(self.prior_regime_risk_on) is bool and type(self.regime_risk_on) is bool)
        _require(isinstance(self.weights, dict) and self.weights.keys() <= set(SYMBOLS))
        _require(all(type(x) in (int, float) and 0 <= x <= 1 for x in self.weights.values()))
        signal = signal_date_for(self.trade_date)
        last = self.last_rebalance_signal_date
        if self.initial_build is not None:
            _require(self.initial_build in ("pending", self.trade_date.isoformat()))
            _require(last == month_end_for(self.trade_date))
        if signal.month != self.trade_date.month:
            _require(last == signal)
        if last is None:
            _require(not self.weights and self.prior_regime_risk_on == self.regime_risk_on)
        else:
            _require(last <= signal and math.isclose(math.fsum(self.weights.values()), 1, abs_tol=1e-12))

    def dump(self, registration: str) -> str:
        return canonical_json_bytes(dict(
            schema_version="pilot-signal-state.v1", registration_sha256=registration, **self.encode(),
        )).decode()


def fresh_start(day: date, limits: PilotExecutionLimits, key: str) -> SignalState:
    spec = load_v2_policy()
    spec.require_frozen()
    if spec.lambda_curve is None:
        raise ValueError("NAV_S_UNAVAILABLE")
    nav = float(limits.initial_nav_usd)
    tier = limits.risk_tier
    decision = advance_capital_scaling(
        None, config=spec.capital_scaling_config(tier), curve=spec.lambda_curve,
        nav_s=nav, twr_index=1.0, rebalance=True, initial_peak_index=1.0, initial_peak_nav_s=nav,
    )
    scaling = PilotScalingState(
        decision.state, decision.action, decision.nav_s, decision.dd_eff_current,
        decision.drawdown, decision.within_budget,
    )
    policy = spec.policy
    config = SmaHysteresisRegimeConfig(sma_window=policy.sma_window, hysteresis_band=policy.hysteresis_band)
    try:
        monthly, spy, prior = registration_inputs(day, config, key)
    except Exception:
        raise SignalError("PILOT_SIGNAL_HISTORY_UNAVAILABLE") from None
    target = _portfolio(monthly, spy, prior, spec)
    return SignalState(
        day, tier, FlowAdjustedHwmState(nav, nav), scaling, prior, target.bucket_a.regime_risk_on,
        month_end_for(day), target.target_weights, "pending",
    )


def _scheduled(state, day_start_nav_usd, flow, history, limits, spec, rebalance):
    h = state.hwm
    nav = float(day_start_nav_usd)
    previous = state.funds or {"flow": "0", "held_cash": "0"}
    change = flow - Decimal(previous["flow"])
    index = float(history["index"])
    _require(Decimal(history["flow"]) == flow)
    peak = max(h.twr_peak_index, index)
    high = max(nav, float(day_start_nav_usd - change), h.governed_hwm_usd)
    updated = FlowAdjustedHwmState(nav, high, 0., index, peak, index, peak,
                                   0 if index >= h.twr_peak_index else h.underwater_sessions + 1)
    prior = state.scaling.state
    switching = history["step"] != previous.get("step", 1)
    if switching:
        _require(history["step"] == 2 and rebalance)
        prior = CapitalScalingState(float(history["lower_peak"]), float(history["lower_budget"]),
                                    float(history["lower_budget"]), prior.lambda_index, prior.lambda_index is None)
    deposits = limits.initial_nav_usd + flow
    decision = advance_capital_scaling(
        prior, config=spec.capital_scaling_config(limits.risk_tier), curve=spec.lambda_curve,
        nav_s=max(1., float(deposits)), twr_index=index, rebalance=rebalance,
    )
    if rebalance and decision.state.lambda_index:
        ceiling = spec.lambda_curve.select(decision.state.dd_act)
        if switching and prior.lambda_index:
            ceiling = min(ceiling, prior.lambda_index)
        capped = min(ceiling, decision.state.lambda_index)
        decision = replace(decision, state=replace(decision.state, lambda_index=capped))
    held = max(Decimal(0), Decimal(previous["held_cash"]) + change)
    if rebalance and decision.action == RiskAction.NORMAL:
        held = Decimal(0)
    funds = dict(flow=str(flow), held_cash=str(held), net_deposits=str(deposits), step=history["step"])
    return updated, decision, funds


def advance(
    state: SignalState, day: date, previous_session: date, *, day_start_nav_usd: Decimal,
    flow: Decimal, ending_equity_usd: float, key: str, history=None, limits=None,
) -> SignalState:
    """Advance daily risk using the broker equity observed during this roll."""
    signal = signal_date_for(day)
    _require(state.trade_date == previous_session == signal)
    spec = load_v2_policy()
    spec.require_frozen()
    cfg = spec.capital_scaling_config(state.risk_tier)
    if spec.lambda_curve is None or spec.spec["capital_scaling"]["smoothing_mode"] != "net_deposits":
        raise ValueError("NAV_S_UNAVAILABLE")
    rebalance = signal.month != day.month
    if history:
        hwm, decision, funds = _scheduled(state, day_start_nav_usd, flow, history, limits, spec, rebalance)
        state = replace(state, risk_tier=limits.risk_tier, funds=funds, book=None)
    else:
        hwm, decision = _legacy_advance(state, ending_equity_usd, cfg, spec, rebalance)
    scaling = PilotScalingState(
        decision.state, decision.action, decision.nav_s, decision.dd_eff_current,
        decision.drawdown, decision.within_budget,
    )
    updated = replace(
        state, trade_date=day, hwm=hwm, scaling=scaling,
        initial_build="pending" if state.initial_build == "pending" else None,
    )
    if not rebalance:
        return updated
    target = portfolio(day, state.regime_risk_on, spec, key)
    return replace(
        updated, prior_regime_risk_on=state.regime_risk_on, regime_risk_on=target.bucket_a.regime_risk_on,
        last_rebalance_signal_date=signal, weights=target.target_weights,
    )


def _legacy_advance(state, ending_equity_usd, cfg, spec, rebalance):
    update = advance_flow_adjusted_hwm(
        state.hwm, ending_equity_usd=ending_equity_usd, tier_loss_budget_d=cfg.dd_budget,
    )
    _require(update.ok)
    # Pilot reconciliation excludes external flows, so net deposits carry forward.
    decision = advance_capital_scaling(
        state.scaling.state, config=cfg, curve=spec.lambda_curve,
        nav_s=nav_s_from_net_deposits([state.scaling.nav_s]),
        twr_index=update.next_state.twr_index, rebalance=rebalance,
    )
    return update.next_state, decision


def parse_signal(text: str | None, registration: str, tier: str) -> SignalState:
    if text is None or not registration:
        raise ValueError("PILOT_SIGNAL_STATE_UNAVAILABLE")
    data = strict_json_loads(text)
    _require(data.pop("schema_version") == "pilot-signal-state.v1" and data.pop("registration_sha256") == registration)
    state = SignalState.decode(data)
    _require(state.risk_tier == tier and state.dump(registration) == text)
    return state
