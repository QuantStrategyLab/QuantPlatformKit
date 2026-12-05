"""Phase 12 IDENTITY: multi-account/cross-broker NAV, transfer offset, and unified Layer 1 HWM.

Pure offline accounting library (zero broker, cloud, or network I/O). Composes
``flow_adjusted_hwm`` to aggregate heterogeneous broker accounts while strictly:
- Excluding Layer 0 emergency reserves and independent pockets (e.g. Bucket E)
  from the Layer 1 V2 investable NAV, HWM, and drawdown denominator.
- Offsetting balanced internal transfers between Layer 1 accounts to ``0.0``
  while failing closed on unbalanced or unknown-account transfer legs.
- Treating cross-boundary transfers (Layer 0 <-> Layer 1 or Pocket <-> Layer 1)
  as Layer 1 external flows so TWR and HWM never hallucinate gains or losses.
- Evaluating opt-in (default ``False``) US-situs estate-tax alert exposure.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import re

from quant_platform_kit.risk.flow_adjusted_hwm import (
    CorporateActionSplit,
    ExternalCashFlow,
    FlowAdjustedHwmState,
    FlowAdjustedHwmUpdate,
    advance_flow_adjusted_hwm,
)

LAYER_0_EMERGENCY = "layer_0_emergency"
LAYER_1_INVESTABLE = "layer_1_investable"
INDEPENDENT_POCKET = "independent_pocket"
BENCHMARK_ONLY = "benchmark_only"
_VALID_LAYERS = frozenset({
    LAYER_0_EMERGENCY, LAYER_1_INVESTABLE, INDEPENDENT_POCKET, BENCHMARK_ONLY,
})
_VALID_FLOW_KINDS = frozenset({"external_deposit", "external_withdrawal", "internal_transfer"})
_ACCOUNT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
_BROKER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
_GROUP_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_TOL = 1e-6


class MultiAccountIdentityError(ValueError):
    """Fail-closed validation error carrying a closed reason code."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


def _finite(value: object, *, non_negative: bool = False, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MultiAccountIdentityError("invalid_numeric_input")
    num = float(value)
    if not math.isfinite(num):
        raise MultiAccountIdentityError("invalid_numeric_input")
    if positive and num <= 0.0:
        raise MultiAccountIdentityError("invalid_numeric_input")
    if non_negative and num < 0.0:
        raise MultiAccountIdentityError("invalid_numeric_input")
    return num


def _parse_utc(value: object) -> datetime:
    if not isinstance(value, str) or not value:
        raise MultiAccountIdentityError("invalid_timestamp")
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise MultiAccountIdentityError("invalid_timestamp") from None
    if moment.tzinfo is None or moment.utcoffset() != timedelta(0):
        raise MultiAccountIdentityError("invalid_timestamp")
    return moment


@dataclass(frozen=True, slots=True)
class BrokerAccountSnapshot:
    """One opaque broker account valuation snapshot."""

    account_key: str
    broker: str
    layer: str
    equity_usd: float
    observed_at: str
    settled_cash_usd: float = 0.0
    us_situs_equity_usd: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.account_key, str) or not _ACCOUNT_KEY_RE.fullmatch(self.account_key):
            raise MultiAccountIdentityError("invalid_account_key")
        if not isinstance(self.broker, str) or not _BROKER_RE.fullmatch(self.broker):
            raise MultiAccountIdentityError("invalid_broker_name")
        if self.layer not in _VALID_LAYERS:
            raise MultiAccountIdentityError("invalid_account_layer")
        eq = _finite(self.equity_usd, non_negative=True)
        cash = _finite(self.settled_cash_usd)
        situs = _finite(self.us_situs_equity_usd, non_negative=True)
        if situs > eq + _TOL:
            raise MultiAccountIdentityError("us_situs_exceeds_equity")
        if self.layer == BENCHMARK_ONLY and (eq > 0.0 or situs > 0.0 or cash != 0.0):
            raise MultiAccountIdentityError("benchmark_account_must_have_zero_balance")
        _parse_utc(self.observed_at)
        object.__setattr__(self, "equity_usd", eq)
        object.__setattr__(self, "settled_cash_usd", cash)
        object.__setattr__(self, "us_situs_equity_usd", situs)


@dataclass(frozen=True, slots=True)
class CrossAccountCashFlow:
    """One external flow or internal transfer leg attributed to an account."""

    account_key: str
    amount_usd: float
    kind: str
    transfer_group_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.account_key, str) or not _ACCOUNT_KEY_RE.fullmatch(self.account_key):
            raise MultiAccountIdentityError("invalid_account_key")
        if self.kind not in _VALID_FLOW_KINDS:
            raise MultiAccountIdentityError("invalid_flow_kind")
        amt = _finite(self.amount_usd)
        if self.kind == "external_deposit":
            if amt <= 0.0 or self.transfer_group_id is not None:
                raise MultiAccountIdentityError("invalid_external_flow")
        elif self.kind == "external_withdrawal":
            if amt >= 0.0 or self.transfer_group_id is not None:
                raise MultiAccountIdentityError("invalid_external_flow")
        else:
            if abs(amt) <= _TOL or not isinstance(self.transfer_group_id, str) or not _GROUP_RE.fullmatch(self.transfer_group_id):
                raise MultiAccountIdentityError("invalid_internal_transfer")
        object.__setattr__(self, "amount_usd", amt)


@dataclass(frozen=True, slots=True)
class EstateTaxAlertConfig:
    """Opt-in non-US US-situs estate-tax exposure alert configuration."""

    enabled: bool = False
    threshold_usd: float = 60_000.0
    alert_ratio: float = 0.80

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise MultiAccountIdentityError("invalid_estate_tax_config")
        threshold = _finite(self.threshold_usd, positive=True)
        ratio = _finite(self.alert_ratio, positive=True)
        if ratio > 1.0:
            raise MultiAccountIdentityError("invalid_estate_tax_config")
        object.__setattr__(self, "threshold_usd", threshold)
        object.__setattr__(self, "alert_ratio", ratio)


@dataclass(frozen=True, slots=True)
class UnifiedIdentityReport:
    """Consolidated cross-broker identity valuation and Layer 1 HWM advance."""

    layer0_emergency_usd: float
    layer1_investable_nav_usd: float
    layer1_settled_cash_usd: float
    independent_pockets_nav_usd: float
    total_net_worth_usd: float
    layer1_account_keys: tuple[str, ...]
    independent_pocket_keys: tuple[str, ...]
    internal_transfer_groups_offset: int
    layer1_net_external_flow_usd: float
    layer1_cumulative_net_deposits_usd: float
    layer1_raw_net_deposits_usd: float
    hwm_update: FlowAdjustedHwmUpdate
    total_us_situs_usd: float
    estate_tax_alert_enabled: bool
    estate_tax_alert_triggered: bool
    estate_tax_headroom_usd: float | None
    snapshot_skew_hours: float


def _index_snapshots(
    snapshots: Sequence[BrokerAccountSnapshot], max_skew_hours: float
) -> tuple[dict[str, BrokerAccountSnapshot], float]:
    if isinstance(snapshots, (str, bytes)) or not isinstance(snapshots, Sequence) or not snapshots:
        raise MultiAccountIdentityError("empty_snapshots")
    by_key: dict[str, BrokerAccountSnapshot] = {}
    timestamps: list[datetime] = []
    for snap in snapshots:
        if not isinstance(snap, BrokerAccountSnapshot):
            raise MultiAccountIdentityError("invalid_snapshot")
        if snap.account_key in by_key:
            raise MultiAccountIdentityError("duplicate_account_key")
        by_key[snap.account_key] = snap
        timestamps.append(_parse_utc(snap.observed_at))
    skew_hours = (max(timestamps) - min(timestamps)).total_seconds() / 3600.0
    if skew_hours > max_skew_hours + 1e-9:
        raise MultiAccountIdentityError("stale_account_snapshot_skew")
    return by_key, skew_hours


def _resolve_layer1_flows(
    flows: Sequence[CrossAccountCashFlow], by_key: dict[str, BrokerAccountSnapshot]
) -> tuple[float, int]:
    if isinstance(flows, (str, bytes)) or not isinstance(flows, Sequence):
        raise MultiAccountIdentityError("invalid_flow_entry")
    transfer_groups: dict[str, list[CrossAccountCashFlow]] = defaultdict(list)
    layer1_flow_legs: list[float] = []
    for flow in flows:
        if not isinstance(flow, CrossAccountCashFlow):
            raise MultiAccountIdentityError("invalid_flow_entry")
        target = by_key.get(flow.account_key)
        if target is None:
            raise MultiAccountIdentityError("unknown_flow_account")
        if target.layer == BENCHMARK_ONLY:
            raise MultiAccountIdentityError("benchmark_account_cannot_carry_flows")
        if flow.kind == "internal_transfer":
            transfer_groups[flow.transfer_group_id or ""].append(flow)
        if target.layer == LAYER_1_INVESTABLE:
            layer1_flow_legs.append(flow.amount_usd)
    for legs in transfer_groups.values():
        if len(legs) < 2 or len({leg.account_key for leg in legs}) != len(legs):
            raise MultiAccountIdentityError("invalid_internal_transfer_group")
        if abs(math.fsum(leg.amount_usd for leg in legs)) > _TOL:
            raise MultiAccountIdentityError("unbalanced_internal_transfer")
    net = math.fsum(layer1_flow_legs)
    return (0.0 if abs(net) <= _TOL else net), len(transfer_groups)


def aggregate_multi_account_identity(
    *,
    snapshots: Sequence[BrokerAccountSnapshot],
    prior_hwm_state: FlowAdjustedHwmState,
    prior_cumulative_net_deposits_usd: float,
    flows: Sequence[CrossAccountCashFlow] = (),
    splits: Sequence[CorporateActionSplit] = (),
    tier_loss_budget_d: float = 0.30,
    max_snapshot_skew_hours: float = 24.0,
    estate_tax: EstateTaxAlertConfig | None = None,
) -> UnifiedIdentityReport:
    """Aggregate cross-broker accounts, offset internal transfers, and advance Layer 1 HWM."""
    if not isinstance(prior_hwm_state, FlowAdjustedHwmState):
        raise MultiAccountIdentityError("invalid_prior_hwm_state")
    if float(prior_hwm_state.external_reserve_h_usd) != 0.0:
        raise MultiAccountIdentityError("external_reserve_h_must_be_zero")
    if isinstance(splits, (str, bytes)) or not isinstance(splits, Sequence):
        raise MultiAccountIdentityError("invalid_splits_input")
    prior_deposits = _finite(prior_cumulative_net_deposits_usd, non_negative=True)
    max_skew = _finite(max_snapshot_skew_hours, positive=True)
    tax_cfg = EstateTaxAlertConfig() if estate_tax is None else estate_tax
    if not isinstance(tax_cfg, EstateTaxAlertConfig):
        raise MultiAccountIdentityError("invalid_estate_tax_config")

    by_key, skew_hours = _index_snapshots(snapshots, max_skew)
    layer1_net_flow, groups_offset = _resolve_layer1_flows(flows, by_key)

    layer0_usd = math.fsum(s.equity_usd for s in snapshots if s.layer == LAYER_0_EMERGENCY)
    layer1_snaps = [s for s in snapshots if s.layer == LAYER_1_INVESTABLE]
    pocket_snaps = [s for s in snapshots if s.layer == INDEPENDENT_POCKET]
    if not layer1_snaps:
        raise MultiAccountIdentityError("layer1_accounts_required")
    layer1_nav = math.fsum(s.equity_usd for s in layer1_snaps)
    if layer1_nav <= 0.0:
        raise MultiAccountIdentityError("layer1_nav_must_be_positive")
    layer1_cash = math.fsum(s.settled_cash_usd for s in layer1_snaps)
    pocket_nav = math.fsum(s.equity_usd for s in pocket_snaps)
    total_us_situs = math.fsum(s.us_situs_equity_usd for s in snapshots)

    hwm_flows = (ExternalCashFlow(amount_usd=layer1_net_flow, is_end_of_session=True),) if layer1_net_flow != 0.0 else ()
    hwm_update = advance_flow_adjusted_hwm(
        prior_hwm_state,
        ending_equity_usd=layer1_nav,
        flows=hwm_flows,
        splits=splits,
        tier_loss_budget_d=tier_loss_budget_d,
    )
    if not hwm_update.ok:
        raise MultiAccountIdentityError("hwm_advance_failed")

    raw_deposits = prior_deposits + layer1_net_flow
    alert_triggered = bool(tax_cfg.enabled and total_us_situs >= tax_cfg.threshold_usd * tax_cfg.alert_ratio)
    headroom = max(0.0, tax_cfg.threshold_usd - total_us_situs) if tax_cfg.enabled else None
    return UnifiedIdentityReport(
        layer0_emergency_usd=layer0_usd,
        layer1_investable_nav_usd=layer1_nav,
        layer1_settled_cash_usd=layer1_cash,
        independent_pockets_nav_usd=pocket_nav,
        total_net_worth_usd=layer0_usd + layer1_nav + pocket_nav,
        layer1_account_keys=tuple(sorted(s.account_key for s in layer1_snaps)),
        independent_pocket_keys=tuple(sorted(s.account_key for s in pocket_snaps)),
        internal_transfer_groups_offset=groups_offset,
        layer1_net_external_flow_usd=layer1_net_flow,
        layer1_cumulative_net_deposits_usd=max(0.0, raw_deposits),
        layer1_raw_net_deposits_usd=raw_deposits,
        hwm_update=hwm_update,
        total_us_situs_usd=total_us_situs,
        estate_tax_alert_enabled=tax_cfg.enabled,
        estate_tax_alert_triggered=alert_triggered,
        estate_tax_headroom_usd=headroom,
        snapshot_skew_hours=skew_hours,
    )


__all__ = [
    "BENCHMARK_ONLY",
    "BrokerAccountSnapshot",
    "CrossAccountCashFlow",
    "EstateTaxAlertConfig",
    "INDEPENDENT_POCKET",
    "LAYER_0_EMERGENCY",
    "LAYER_1_INVESTABLE",
    "MultiAccountIdentityError",
    "UnifiedIdentityReport",
    "aggregate_multi_account_identity",
]
