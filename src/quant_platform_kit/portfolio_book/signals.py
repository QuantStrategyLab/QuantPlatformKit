"""Signal weights from one checkpoint and the frozen policy."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from functools import cached_property

from quant_platform_kit.risk import V2PolicySpec, load_v2_policy
from quant_platform_kit.risk.capital_scaling import CapitalScalingDecision
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError

from .models import PilotSnapshot
from .plan import V2Weights, scaling_decision, signal_prices
from .signal_inputs import signal_date_for
from .signal_state import SignalError, SignalState, portfolio
from .weights import build_v2_simplified_target_weights, compute_whole_share_deviation_pp


@dataclass(frozen=True)
class Checkpoint:
    state: SignalState
    key: str = field(repr=False)

    @cached_property
    def signal_date(self):
        return signal_date_for(self.state.trade_date)

    @cached_property
    def spec(self) -> V2PolicySpec:
        policy = load_v2_policy()
        policy.require_frozen()
        return policy

    @cached_property
    def target(self):
        return portfolio(self.state.trade_date, self.state.prior_regime_risk_on, self.spec, self.key)

    def read_weights(
        self, signal_date: date, scaling: CapitalScalingDecision, snapshot: PilotSnapshot,
        table: Mapping[str, str], today: date,
    ) -> V2Weights:
        day = snapshot.risk.exposure.trade_date
        try:
            if day != today or signal_date != self.signal_date:
                return V2Weights({}, {}, False, ("INVALID_SIGNAL_DATE",))
            state = self.state
            if state.trade_date != day or scaling_decision(state.scaling) != scaling:
                return V2Weights({}, {}, False, ("OD12_DECISION_CHANGED",))
            return _checkpoint_weights(self, snapshot, scaling, table)
        except SignalError as exc:
            return V2Weights({}, {}, False, exc.reasons)
        except PilotLimitError as exc:
            return V2Weights({}, {}, False, (exc.code,))
        except (ValueError, TypeError, ArithmeticError):
            return V2Weights({}, {}, False, ("V2_SIGNAL_EVALUATION_FAILED",))


def _weights(
    checkpoint: Checkpoint, scaling: CapitalScalingDecision,
    snapshot: PilotSnapshot, table: Mapping[str, str],
) -> V2Weights:
    state, spec, target = checkpoint.state, checkpoint.spec, checkpoint.target
    regime = target.bucket_a.regime_risk_on
    if regime != state.regime_risk_on or target.target_weights != state.weights:
        return V2Weights({}, {}, False, ("PILOT_SIGNAL_CHANGED",))
    fraction = scaling.lambda_eff
    if fraction is None or scaling.state.hold:
        return V2Weights({}, {}, True, ())
    cash = spec.policy.cash_proxy
    full = {s: fraction * float(w) for s, w in target.target_weights.items()}
    full[cash] = full.get(cash, 0.0) + round(1.0 - fraction, 12)  # 1 - 0.9 is not 0.1
    full = {s: w for s, w in sorted(full.items()) if w > 0.0}
    if snapshot.sizing_nav is not None:
        return V2Weights(full, full, True, ())
    required = set(full) | {spec.policy.core_equity[0][0], spec.bucket_b_symbol, cash}
    prices, reasons = signal_prices(snapshot, table, required)
    if reasons:
        return V2Weights(full, {}, False, reasons)
    nav = float(snapshot.risk.exposure.nav_usd)
    try:
        deviation = compute_whole_share_deviation_pp(nav, full, prices)
    except ValueError:
        return V2Weights(full, {}, False, ("WHOLE_SHARE_DEVIATION_FAILED",))
    if deviation <= spec.spec["whole_share_representability"]["max_deviation_pct_points"]:
        return V2Weights(full, full, True, ())
    try:
        effective = build_v2_simplified_target_weights(spec=spec, regime_risk_on=regime, lambda_eff=fraction)
        compute_whole_share_deviation_pp(nav, effective, prices)
    except ValueError:
        return V2Weights(full, {}, False, ("WHOLE_SHARE_SIMPLIFIED_FALLBACK_FAILED",))
    return V2Weights(full, effective, True, (), used_simplified_fallback=True)


def checkpoint_weights(
    state: SignalState, snapshot: PilotSnapshot, scaling: CapitalScalingDecision, table: Mapping[str, str], key: str,
) -> V2Weights:
    return _checkpoint_weights(Checkpoint(state, key), snapshot, scaling, table)


def _checkpoint_weights(checkpoint, snapshot, scaling, table) -> V2Weights:
    if checkpoint.state.initial_build is None and checkpoint.signal_date.month == checkpoint.state.trade_date.month:
        if snapshot.risk.exposure.working:
            return V2Weights({}, {}, False, ("working_orders_present",), rebalance=False)
        return V2Weights({}, {}, True, (), rebalance=False)
    return _weights(checkpoint, scaling, snapshot, table)
