"""Frozen V2 policy specification and read-only shadow candidate records.

The module turns the documented V2 policy into a machine-readable spec with a
stable digest, and lets a caller build a *candidate* shadow record without
touching a ledger, a broker, or a runtime switch. It cannot start a clock: the
candidate always carries ``clock_started=false`` and ``orders_placed=0``, and
``V2PolicySpec.require_frozen`` refuses a draft spec.

This is the V2-S0/S2 skeleton. The append-only chain, OpenTimestamps anchoring,
and replay live in ``ShadowResearch``; this module only produces the immutable
candidate payload that such a chain would append.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import copy
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import math
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any

from quant_platform_kit.common.jsonio import canonical_json_bytes, strict_json_loads
from quant_platform_kit.risk.capital_scaling import (
    BLOCK_LENGTHS,
    BUCKET_D_MAX_WEIGHT,
    BUCKET_D_MIN_NAV_USD,
    BUCKET_D_MIN_WEIGHT,
    LAMBDA_STEPS,
    TIER2_MIN_NAV_USD,
    CapitalScalingConfig,
    RiskCurve,
)
from quant_platform_kit.risk.v2_regime import (
    V2BucketATarget,
    V2PortfolioTarget,
    V2RegimePolicy,
    compute_v2_bucket_a_target_weights,
    compute_v2_portfolio_target_weights,
)

V2_POLICY_SCHEMA = "qsl.v2_policy.v1"
V2_SHADOW_CANDIDATE_SCHEMA = "qsl.v2_shadow_candidate.v1"
V2_SHADOW_ENVELOPE_SCHEMA = "qsl.v2_shadow_envelope.v1"
V2_SPEC_STATUSES = frozenset({"draft_pending_owner_freeze", "frozen", "retired"})
V2_SPEC_FROZEN = "frozen"
DEFAULT_V2_POLICY_PATH = Path(__file__).with_name("v2_policy_v1.json")
GENESIS_PREV_RECORD_SHA256 = "0" * 64
_UNSTARTED_CHAIN_ID = "shadow-v2-unstarted"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SIGNAL_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


class V2PolicySpecError(ValueError):
    """Raised when a V2 spec or candidate payload violates its contract."""


class V2SpecNotFrozenError(V2PolicySpecError):
    """Raised when a caller tries to use a spec before the owner freezes it."""


def _require_mapping(value: object, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise V2PolicySpecError(f"{field_name} must be a mapping")
    return value


def _require_sequence(value: object, field_name: str) -> Sequence[Any]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise V2PolicySpecError(f"{field_name} must be a sequence")
    return value


def _require_symbol(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise V2PolicySpecError(f"{field_name} must be a non-empty symbol without whitespace")
    return value


def _require_finite(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise V2PolicySpecError(f"{field_name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise V2PolicySpecError(f"{field_name} must be finite")
    return number


def _require_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise V2PolicySpecError(f"{field_name} must be an integer")
    return value


def _require_optional_hex64(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise V2PolicySpecError(f"{field_name} must be a 64-character lowercase hex digest")
    return value


def _build_policy(spec: Mapping[str, Any]) -> tuple[V2RegimePolicy, str, float]:
    bucket_a = _require_mapping(spec.get("bucket_a"), "bucket_a")
    core_pairs = _require_sequence(bucket_a.get("core_equity"), "bucket_a.core_equity")
    core_equity: list[tuple[str, float]] = []
    for index, pair in enumerate(core_pairs):
        pair_values = _require_sequence(pair, f"bucket_a.core_equity[{index}]")
        if len(pair_values) != 2:
            raise V2PolicySpecError(f"bucket_a.core_equity[{index}] must be [symbol, weight]")
        core_equity.append(
            (
                _require_symbol(pair_values[0], f"bucket_a.core_equity[{index}].symbol"),
                _require_finite(pair_values[1], f"bucket_a.core_equity[{index}].weight"),
            )
        )

    gold = _require_mapping(bucket_a.get("gold"), "bucket_a.gold")
    momentum = _require_mapping(bucket_a.get("momentum"), "bucket_a.momentum")
    all_defensive = _require_mapping(bucket_a.get("all_defensive"), "bucket_a.all_defensive")
    regime = _require_mapping(bucket_a.get("regime"), "bucket_a.regime")

    pool = _require_sequence(momentum.get("pool"), "bucket_a.momentum.pool")
    lookbacks = _require_sequence(momentum.get("lookbacks_months"), "bucket_a.momentum.lookbacks_months")
    absolute_gate = _require_int(
        momentum.get("absolute_gate_months"), "bucket_a.momentum.absolute_gate_months"
    )
    if absolute_gate != 6:
        raise V2PolicySpecError(
            "bucket_a.momentum.absolute_gate_months must be 6; the implementation hardcodes it"
        )

    bucket_b = _require_mapping(spec.get("bucket_b"), "bucket_b")
    bucket_b_symbol = _require_symbol(bucket_b.get("symbol"), "bucket_b.symbol")
    bucket_b_weight = _require_finite(bucket_b.get("weight"), "bucket_b.weight")

    policy = V2RegimePolicy(
        policy_id=_require_symbol(spec.get("policy_id"), "policy_id"),
        core_equity=tuple(core_equity),
        gold_symbol=_require_symbol(gold.get("symbol"), "bucket_a.gold.symbol"),
        gold_weight=_require_finite(gold.get("weight"), "bucket_a.gold.weight"),
        momentum_pool=tuple(_require_symbol(symbol, "bucket_a.momentum.pool symbol") for symbol in pool),
        momentum_lookbacks=tuple(
            _require_int(lookback, "bucket_a.momentum.lookbacks_months value") for lookback in lookbacks
        ),
        momentum_slots=_require_int(momentum.get("slots"), "bucket_a.momentum.slots"),
        momentum_weight=_require_finite(momentum.get("weight"), "bucket_a.momentum.weight"),
        cash_proxy=_require_symbol(momentum.get("cash_proxy"), "bucket_a.momentum.cash_proxy"),
        sma_window=_require_int(regime.get("sma_window"), "bucket_a.regime.sma_window"),
        hysteresis_band=_require_finite(regime.get("hysteresis_band"), "bucket_a.regime.hysteresis_band"),
        all_defensive_cash_weight=_require_finite(
            all_defensive.get("cash_weight"), "bucket_a.all_defensive.cash_weight"
        ),
        all_defensive_gold_weight=_require_finite(
            all_defensive.get("gold_weight"), "bucket_a.all_defensive.gold_weight"
        ),
        bucket_b_weight=bucket_b_weight,
    )
    if policy.policy_id != spec.get("policy_id"):
        raise V2PolicySpecError("policy_id normalization changed the declared id")
    return policy, bucket_b_symbol, bucket_b_weight


_V2_RISK_TIERS = ("CAPITAL_PRESERVATION", "BALANCED_COMPOUNDING", "GROWTH_COMPOUNDING")
LOSS_LIMIT_BUDGETS = MappingProxyType({f"LOSS_LIMIT_{p}": p / 100 for p in (15, 20, 25, 30, 35, 40)})
V2_PILOT_TIERS = (*_V2_RISK_TIERS, *LOSS_LIMIT_BUDGETS)
_EXPECTED_TIER_DD_BUDGETS: dict[str, Decimal] = {
    "CAPITAL_PRESERVATION": Decimal("0.15"),
    "BALANCED_COMPOUNDING": Decimal("0.30"),
    "GROWTH_COMPOUNDING": Decimal("0.50"),
}
_SMOOTHING_MODES = frozenset({"net_deposits", "mean_63_sessions"})
_BLOCK_KEY_SET = frozenset(str(b) for b in BLOCK_LENGTHS)
_EXPECTED_RECHECK_TRIGGERS = frozenset(
    {"d_changed", "lambda_eff_changed", "dd_eff_current_changed", "quarterly_review"}
)
_EXPECTED_TAX_KEYS = frozenset({"default_enabled", "schema_fields", "presets"})
_EXPECTED_TAX_SCHEMA_FIELDS = (
    "enabled",
    "residency",
    "overrides",
    "base_currency",
    "dividend_withholding_rate",
    "home_dividend_tax_rate",
    "home_capital_gains_tax_rate",
    "foreign_tax_credit",
    "capital_gains_realization",
    "estate_tax_situs_threshold_usd",
    "estate_tax_alert_ratio",
)
_EXPECTED_TAX_PRESETS: dict[str, dict[str, Any]] = {
    "NONE": {
        "dividend_withholding_rate": 0.3,
        "home_dividend_tax_rate": 0.0,
        "home_capital_gains_tax_rate": 0.0,
        "foreign_tax_credit": False,
        "capital_gains_realization": "none",
        "estate_tax_situs_threshold_usd": None,
        "estate_tax_alert_ratio": None,
    },
    "CN": {
        "dividend_withholding_rate": 0.1,
        "home_dividend_tax_rate": 0.2,
        "home_capital_gains_tax_rate": 0.2,
        "foreign_tax_credit": True,
        "capital_gains_realization": "annual_realized",
        "estate_tax_situs_threshold_usd": 60000,
        "estate_tax_alert_ratio": 0.8,
    },
}
_EXPECTED_ACTION_ROWS: dict[str, dict[str, Any]] = {
    "one_third": {
        "numerator": 1,
        "denominator": 3,
        "action": "YELLOW",
        "auto_liquidate": False,
        "sticky_hold": False,
        "recovery": "auto_below_one_third_daily_check_lambda_bidirectional_next_rebalance",
    },
    "two_thirds": {
        "numerator": 2,
        "denominator": 3,
        "action": "PAUSE_NEW_MONEY",
        "auto_liquidate": False,
        "sticky_hold": False,
        "new_money_destination": "SHY",
    },
    "full": {
        "numerator": 3,
        "denominator": 3,
        "action": "NO_NEW_RISK",
        "auto_liquidate": False,
        "sticky_hold": True,
        "recovery": "owner_confirmed_with_feasible_budget_and_dd_below_dd_act",
    },
}
_LEGACY_DRAFT_VERSIONS = frozenset({"v2-s0-draft-2026-11-30"})


def _require_exact_equal(actual: object, expected: object, field_name: str) -> None:
    if type(actual) is bool or type(expected) is bool:
        if actual is not expected:
            raise V2PolicySpecError(f"{field_name} must be {expected!r}")
        return
    if actual != expected:
        raise V2PolicySpecError(f"{field_name} must be {expected!r}")


def _parse_lambda_curve(spec: Mapping[str, Any]) -> RiskCurve:
    section = _require_mapping(spec.get("lambda_curve"), "lambda_curve")
    _require_exact_equal(section.get("sign_convention"), "positive_magnitude", "lambda_curve.sign_convention")
    if _require_int(section.get("grid_steps"), "lambda_curve.grid_steps") != LAMBDA_STEPS:
        raise V2PolicySpecError(f"lambda_curve.grid_steps must be {LAMBDA_STEPS}")
    if Decimal(str(_require_finite(section.get("grid_step"), "lambda_curve.grid_step"))) != Decimal("0.05"):
        raise V2PolicySpecError("lambda_curve.grid_step must be 0.05")
    raw_blocks = _require_mapping(section.get("p80_by_block"), "lambda_curve.p80_by_block")
    if set(raw_blocks.keys()) != _BLOCK_KEY_SET:
        raise V2PolicySpecError(f"lambda_curve.p80_by_block keys must be exactly {sorted(_BLOCK_KEY_SET)}")
    p80_by_block: dict[int, tuple[float, ...]] = {}
    for block in BLOCK_LENGTHS:
        raw_vals = _require_sequence(raw_blocks.get(str(block)), f"lambda_curve.p80_by_block.{block}")
        p80_by_block[block] = tuple(
            _require_finite(val, f"lambda_curve.p80_by_block.{block}[{idx}]")
            for idx, val in enumerate(raw_vals)
        )
    try:
        return RiskCurve(p80_by_block)
    except ValueError as exc:
        raise V2PolicySpecError(f"invalid lambda_curve: {exc}") from exc


def _validate_scaling_invariants(scaling: Mapping[str, Any]) -> tuple[float, float, float]:
    mode = scaling.get("smoothing_mode")
    if not isinstance(mode, str) or mode not in _SMOOTHING_MODES:
        raise V2PolicySpecError(f"capital_scaling.smoothing_mode must be one of {sorted(_SMOOTHING_MODES)}")
    allowed_modes = _require_sequence(scaling.get("allowed_smoothing_modes"), "capital_scaling.allowed_smoothing_modes")
    if not all(isinstance(m, str) for m in allowed_modes) or set(allowed_modes) != _SMOOTHING_MODES:
        raise V2PolicySpecError("capital_scaling.allowed_smoothing_modes must match supported modes")
    if Decimal(str(_require_finite(scaling.get("lambda_grid_step"), "capital_scaling.lambda_grid_step"))) != Decimal("0.05"):
        raise V2PolicySpecError("capital_scaling.lambda_grid_step must be 0.05")
    if _require_int(scaling.get("deadband_grid_steps"), "capital_scaling.deadband_grid_steps") != 1:
        raise V2PolicySpecError("capital_scaling.deadband_grid_steps must be 1")
    _require_exact_equal(scaling.get("drawdown_sign_convention"), "positive_magnitude", "capital_scaling.drawdown_sign_convention")
    _require_exact_equal(
        scaling.get("ratchet_rule"),
        "min_prev_dd_act_dd_lock_dd_eff_current_reset_new_hwm",
        "capital_scaling.ratchet_rule",
    )
    _require_exact_equal(scaling.get("infeasible_curve_action"), "NO_NEW_RISK", "capital_scaling.infeasible_curve_action")
    _require_exact_equal(
        scaling.get("drawdown_lambda_direction"),
        "non_increasing_at_or_above_one_third",
        "capital_scaling.drawdown_lambda_direction",
    )
    card_fields = _require_sequence(scaling.get("decision_card_budget_fields"), "capital_scaling.decision_card_budget_fields")
    if list(card_fields) != ["nav_x_dd_eff_current", "nav_x_dd_act"]:
        raise V2PolicySpecError("capital_scaling.decision_card_budget_fields must include both budget fields")

    nav_ref = _require_finite(scaling.get("nav_ref_usd"), "capital_scaling.nav_ref_usd")
    k_val = _require_finite(scaling.get("k"), "capital_scaling.k")
    f_min = _require_finite(scaling.get("f_min"), "capital_scaling.f_min")
    if nav_ref <= 0.0 or k_val < 0.0 or not (0.0 < f_min <= 1.0):
        raise V2PolicySpecError("capital_scaling requires nav_ref_usd > 0, k >= 0, and 0 < f_min <= 1")
    return nav_ref, k_val, f_min


def _validate_gates_and_bucket_d(scaling: Mapping[str, Any]) -> None:
    gates = _require_mapping(scaling.get("discrete_gates"), "capital_scaling.discrete_gates")
    if _require_finite(gates.get("tier2_min_nav_usd"), "discrete_gates.tier2_min_nav_usd") != TIER2_MIN_NAV_USD:
        raise V2PolicySpecError("discrete_gates.tier2_min_nav_usd must match TIER2_MIN_NAV_USD")
    if _require_finite(gates.get("bucket_d_min_nav_usd"), "discrete_gates.bucket_d_min_nav_usd") != BUCKET_D_MIN_NAV_USD:
        raise V2PolicySpecError("discrete_gates.bucket_d_min_nav_usd must match BUCKET_D_MIN_NAV_USD")
    if Decimal(str(_require_finite(gates.get("exit_hysteresis_ratio"), "discrete_gates.exit_hysteresis_ratio"))) != Decimal("0.9"):
        raise V2PolicySpecError("discrete_gates.exit_hysteresis_ratio must be 0.9")
    _require_exact_equal(gates.get("evaluation_cadence"), "quarterly_review", "discrete_gates.evaluation_cadence")
    _require_exact_equal(gates.get("nav_basis"), "current_layer1_investable_nav", "discrete_gates.nav_basis")

    d_limits = _require_mapping(scaling.get("bucket_d_limits"), "capital_scaling.bucket_d_limits")
    if Decimal(str(_require_finite(d_limits.get("min_weight"), "bucket_d_limits.min_weight"))) != Decimal(str(BUCKET_D_MIN_WEIGHT)):
        raise V2PolicySpecError("bucket_d_limits.min_weight must match BUCKET_D_MIN_WEIGHT")
    if Decimal(str(_require_finite(d_limits.get("max_weight"), "bucket_d_limits.max_weight"))) != Decimal(str(BUCKET_D_MAX_WEIGHT)):
        raise V2PolicySpecError("bucket_d_limits.max_weight must match BUCKET_D_MAX_WEIGHT")
    triggers = _require_sequence(d_limits.get("recheck_triggers"), "bucket_d_limits.recheck_triggers")
    if not all(isinstance(t, str) for t in triggers) or set(triggers) != _EXPECTED_RECHECK_TRIGGERS:
        raise V2PolicySpecError("bucket_d_limits.recheck_triggers must include all four required triggers")
    _require_exact_equal(d_limits.get("failure_action"), "FREEZE_D_NO_NEW_RISK", "bucket_d_limits.failure_action")


def _validate_risk_tiers_and_scaling(
    spec: Mapping[str, Any], curve: RiskCurve
) -> dict[str, CapitalScalingConfig]:
    tiers = _require_mapping(spec.get("risk_tiers"), "risk_tiers")
    if set(tiers.keys()) != set(_V2_RISK_TIERS):
        raise V2PolicySpecError(f"risk_tiers keys must be exactly {list(_V2_RISK_TIERS)}")
    scaling = _require_mapping(spec.get("capital_scaling"), "capital_scaling")
    nav_ref, k_val, f_min = _validate_scaling_invariants(scaling)
    _validate_gates_and_bucket_d(scaling)

    configs: dict[str, CapitalScalingConfig] = {}
    for tier_name in _V2_RISK_TIERS:
        tier = _require_mapping(tiers.get(tier_name), f"risk_tiers.{tier_name}")
        dd_budget = _require_finite(tier.get("dd_budget"), f"risk_tiers.{tier_name}.dd_budget")
        if Decimal(str(dd_budget)) != _EXPECTED_TIER_DD_BUDGETS[tier_name]:
            raise V2PolicySpecError(
                f"risk_tiers.{tier_name}.dd_budget must be {_EXPECTED_TIER_DD_BUDGETS[tier_name]}"
            )
        lambda_ref = _require_finite(tier.get("lambda_ref"), f"risk_tiers.{tier_name}.lambda_ref")
        selected = curve.select(dd_budget)
        if selected is None or Decimal(str(lambda_ref)) != Decimal(selected) / Decimal(LAMBDA_STEPS):
            raise V2PolicySpecError(f"risk_tiers.{tier_name}.lambda_ref does not match lambda_curve.select(dd_budget)")
        try:
            configs[tier_name] = CapitalScalingConfig(dd_budget=dd_budget, nav_ref=nav_ref, k=k_val, f_min=f_min)
        except ValueError as exc:
            raise V2PolicySpecError(f"invalid capital_scaling for {tier_name}: {exc}") from exc
    return configs


def _validate_action_table_and_representability(spec: Mapping[str, Any], bucket_b_symbol: str) -> None:
    actions = _require_mapping(spec.get("drawdown_action_table"), "drawdown_action_table")
    if set(actions.keys()) != set(_EXPECTED_ACTION_ROWS):
        raise V2PolicySpecError("drawdown_action_table must define one_third, two_thirds, and full")
    for row_key, expected_row in _EXPECTED_ACTION_ROWS.items():
        entry = _require_mapping(actions.get(row_key), f"drawdown_action_table.{row_key}")
        if set(entry.keys()) != set(expected_row.keys()):
            raise V2PolicySpecError(f"drawdown_action_table.{row_key} fields mismatch")
        for field_k, expected_v in expected_row.items():
            _require_exact_equal(entry.get(field_k), expected_v, f"drawdown_action_table.{row_key}.{field_k}")

    rep = _require_mapping(spec.get("whole_share_representability"), "whole_share_representability")
    _require_exact_equal(rep.get("metric"), "sum_abs_weight_deviation", "whole_share_representability.metric")
    if Decimal(str(_require_finite(rep.get("max_deviation_pct_points"), "whole_share_representability.max_deviation_pct_points"))) != Decimal("10.0"):
        raise V2PolicySpecError("whole_share_representability.max_deviation_pct_points must be 10.0")
    fb = _require_mapping(rep.get("simplified_fallback"), "whole_share_representability.simplified_fallback")
    _require_exact_equal(fb.get("mode"), "core_two_sleeve_plus_cash", "simplified_fallback.mode")
    _require_exact_equal(fb.get("bucket_a_proxy"), "QLD_OR_SHY_BY_REGIME", "simplified_fallback.bucket_a_proxy")
    _require_exact_equal(fb.get("bucket_b_symbol"), bucket_b_symbol, "simplified_fallback.bucket_b_symbol")
    _require_exact_equal(fb.get("cash_proxy"), "SHY", "simplified_fallback.cash_proxy")
    _require_exact_equal(fb.get("emit_console_notice"), True, "simplified_fallback.emit_console_notice")


def _validate_tax_and_admission(spec: Mapping[str, Any]) -> None:
    tax = _require_mapping(spec.get("tax_config"), "tax_config")
    if set(tax.keys()) != _EXPECTED_TAX_KEYS:
        raise V2PolicySpecError("public tax_config must contain only default_enabled, schema_fields, and presets")
    _require_exact_equal(tax.get("default_enabled"), False, "tax_config.default_enabled")
    fields = _require_sequence(tax.get("schema_fields"), "tax_config.schema_fields")
    if tuple(fields) != _EXPECTED_TAX_SCHEMA_FIELDS:
        raise V2PolicySpecError("tax_config.schema_fields does not match public schema")
    presets = _require_mapping(tax.get("presets"), "tax_config.presets")
    if set(presets.keys()) != set(_EXPECTED_TAX_PRESETS):
        raise V2PolicySpecError("tax_config.presets must define NONE and CN")
    for preset_name, expected_preset in _EXPECTED_TAX_PRESETS.items():
        actual_preset = _require_mapping(presets.get(preset_name), f"tax_config.presets.{preset_name}")
        if set(actual_preset.keys()) != set(expected_preset.keys()):
            raise V2PolicySpecError(f"tax_config.presets.{preset_name} keys mismatch")
        for field_k, expected_v in expected_preset.items():
            _require_exact_equal(actual_preset.get(field_k), expected_v, f"tax_config.presets.{preset_name}.{field_k}")

    adm = _require_mapping(spec.get("admission_criteria"), "admission_criteria")
    if _require_int(adm.get("observation_sessions"), "admission_criteria.observation_sessions") != 250:
        raise V2PolicySpecError("admission_criteria.observation_sessions must be 250")
    _require_exact_equal(adm.get("implementation_fidelity_required"), True, "admission_criteria.implementation_fidelity_required")
    _require_exact_equal(adm.get("max_drawdown_rule"), "abs_maxdd_lte_tier_dd_budget", "admission_criteria.max_drawdown_rule")
    _require_exact_equal(adm.get("relative_performance_basis"), "net_twr_after_tax_when_enabled", "admission_criteria.relative_performance_basis")
    if Decimal(str(_require_finite(adm.get("relative_performance_max_lag_pp"), "admission_criteria.relative_performance_max_lag_pp"))) != Decimal("3.0"):
        raise V2PolicySpecError("admission_criteria.relative_performance_max_lag_pp must be 3.0")
    if _require_int(adm.get("review_trigger_consecutive_quarters"), "admission_criteria.review_trigger_consecutive_quarters") != 3:
        raise V2PolicySpecError("admission_criteria.review_trigger_consecutive_quarters must be 3")
    bm = _require_mapping(adm.get("risk_matched_benchmark"), "admission_criteria.risk_matched_benchmark")
    _require_exact_equal(bm.get("risk_symbol"), "QQQ", "risk_matched_benchmark.risk_symbol")
    _require_exact_equal(bm.get("cash_symbol"), "SHY", "risk_matched_benchmark.cash_symbol")
    _require_exact_equal(bm.get("calibration_method"), "same_p80_envelope_rule", "risk_matched_benchmark.calibration_method")


def _validate_optional_v2_s0_sections(
    spec: Mapping[str, Any], *, bucket_b_symbol: str, status: str
) -> tuple[RiskCurve | None, dict[str, CapitalScalingConfig]]:
    section_keys = (
        "risk_tiers",
        "lambda_curve",
        "capital_scaling",
        "drawdown_action_table",
        "whole_share_representability",
        "tax_config",
        "admission_criteria",
    )
    present = [key for key in section_keys if key in spec]
    is_legacy_draft = spec.get("spec_version") in _LEGACY_DRAFT_VERSIONS and status != V2_SPEC_FROZEN
    if not present:
        if is_legacy_draft:
            return None, {}
        raise V2PolicySpecError("V2-S0 freeze package sections are required")
    if len(present) != len(section_keys):
        missing = sorted(set(section_keys) - set(present))
        raise V2PolicySpecError(f"incomplete V2-S0 freeze sections; missing: {missing}")
    curve = _parse_lambda_curve(spec)
    configs = _validate_risk_tiers_and_scaling(spec, curve)
    _validate_action_table_and_representability(spec, bucket_b_symbol)
    _validate_tax_and_admission(spec)
    return curve, configs


def _freeze_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_json_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json_value(v) for v in value)
    return value


@dataclass(frozen=True)
class V2PolicySpec:
    """A validated V2 policy document plus its canonical digest."""

    spec: Mapping[str, Any]
    spec_digest: str
    policy: V2RegimePolicy
    bucket_b_symbol: str
    bucket_b_weight: float
    status: str
    clock_started: bool
    lambda_curve: RiskCurve | None = None
    tier_scaling_configs: Mapping[str, CapitalScalingConfig] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        object.__setattr__(self, "spec", _freeze_json_value(self.spec))
        configs = {} if self.tier_scaling_configs is None else dict(self.tier_scaling_configs)
        object.__setattr__(self, "tier_scaling_configs", MappingProxyType(configs))

    def require_frozen(self) -> None:
        """Raise unless the owner has frozen both the spec and bucket B."""
        if self.status != V2_SPEC_FROZEN:
            raise V2SpecNotFrozenError(
                f"V2 spec status is {self.status!r}; owner freeze is required before a clock can start"
            )
        bucket_b = self.spec.get("bucket_b")
        bucket_b_status = bucket_b.get("status") if isinstance(bucket_b, Mapping) else None
        if bucket_b_status != V2_SPEC_FROZEN:
            raise V2SpecNotFrozenError(
                f"V2 bucket_b.status is {bucket_b_status!r}; bucket B must be frozen before a clock can start"
            )
        if self.lambda_curve is None or not self.tier_scaling_configs:
            raise V2PolicySpecError("frozen V2 spec must include validated lambda_curve and tier_scaling_configs")

    def require_clock_stopped(self) -> None:
        """Raise if the spec claims a started clock; this skeleton never starts one."""
        if self.clock_started:
            raise V2PolicySpecError("clock_started must remain false until V2-S2 authorization")

    def capital_scaling_config(self, tier_name: str) -> CapitalScalingConfig:
        """Named tiers scale with deposits. A loss limit is the user's own budget and never does."""
        if tier_name in LOSS_LIMIT_BUDGETS and self.tier_scaling_configs:
            base = self.tier_scaling_configs["CAPITAL_PRESERVATION"]
            return replace(base, dd_budget=LOSS_LIMIT_BUDGETS[tier_name], k=0.0)
        if tier_name not in self.tier_scaling_configs:
            raise V2PolicySpecError(f"unknown or unconfigured risk tier: {tier_name!r}")
        return self.tier_scaling_configs[tier_name]

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable view for reporting."""
        return {
            "status": self.status,
            "spec_digest": self.spec_digest,
            "policy_id": self.policy.policy_id,
            "bucket_b_symbol": self.bucket_b_symbol,
            "bucket_b_weight": self.bucket_b_weight,
            "clock_started": self.clock_started,
        }


def load_v2_policy(path: str | Path | None = None) -> V2PolicySpec:
    """Load and validate a V2 policy JSON document (default: packaged draft)."""
    spec_path = Path(path) if path is not None else DEFAULT_V2_POLICY_PATH
    payload = strict_json_loads(spec_path.read_text(encoding="utf-8"))
    spec = _require_mapping(payload, "root")
    if spec.get("schema") != V2_POLICY_SCHEMA:
        raise V2PolicySpecError(f"schema must be {V2_POLICY_SCHEMA!r}")
    spec_version = spec.get("spec_version")
    if not isinstance(spec_version, str) or not spec_version.strip():
        raise V2PolicySpecError("spec_version must be a non-empty string")
    status = spec.get("status")
    if status not in V2_SPEC_STATUSES:
        raise V2PolicySpecError(f"status must be one of {sorted(V2_SPEC_STATUSES)}")
    clock = _require_mapping(spec.get("clock"), "clock")
    clock_started = clock.get("started")
    if not isinstance(clock_started, bool):
        raise V2PolicySpecError("clock.started must be a boolean")
    policy, bucket_b_symbol, bucket_b_weight = _build_policy(spec)
    curve, tier_configs = _validate_optional_v2_s0_sections(
        spec, bucket_b_symbol=bucket_b_symbol, status=str(status)
    )
    digest = hashlib.sha256(canonical_json_bytes(dict(spec))).hexdigest()
    return V2PolicySpec(
        spec=dict(spec),
        spec_digest=digest,
        policy=policy,
        bucket_b_symbol=bucket_b_symbol,
        bucket_b_weight=bucket_b_weight,
        status=str(status),
        clock_started=clock_started,
        lambda_curve=curve,
        tier_scaling_configs=tier_configs,
    )


@dataclass(frozen=True)
class V2ShadowCandidate:
    """An immutable, read-only shadow record candidate with its own digest."""

    record: Mapping[str, Any]
    record_sha256: str

    def as_dict(self) -> dict[str, Any]:
        """Return a deep copy so a caller cannot mutate the stored payload."""
        return copy.deepcopy(dict(self.record))

    def to_ledger_envelope(self) -> V2ShadowEnvelope:
        """Build a no-float envelope for an append-only ledger body.

        The envelope keeps decimal-string weights (``ShadowResearch`` forbids
        floats in canonical bodies) and references the original float payload
        by ``payload_sha256``, so the detached payload can be verified with the
        V2 canonical form without changing the envelope digest.
        """
        verify_v2_shadow_candidate(self.record)
        record = self.record
        envelope: dict[str, Any] = {
            "schema": V2_SHADOW_ENVELOPE_SCHEMA,
            "payload_schema": V2_SHADOW_CANDIDATE_SCHEMA,
            "payload_sha256": self.record_sha256,
            "policy_id": record["policy_id"],
            "spec_version": record.get("spec_version"),
            "spec_digest": record["spec_digest"],
            "policy_digest": record["policy_digest"],
            "signal_date": record["signal_date"],
            "chain_id": record["chain_id"],
            "clock_started": False,
            "orders_placed": 0,
            "kelly_applied": False,
            "is_valid": bool(record["is_valid"]),
            "reason_codes": list(record["reason_codes"]),
            "target_weights": {
                symbol: _decimal_string(weight) for symbol, weight in record["target_weights"].items()
            },
            "bucket_a_target_weights": {
                symbol: _decimal_string(weight)
                for symbol, weight in record["bucket_a_target_weights"].items()
            },
            "bucket_b": {
                "symbol": record["bucket_b"]["symbol"],
                "weight": _decimal_string(record["bucket_b"]["weight"]),
            },
            "regime": dict(record["regime"]),
            "momentum": {
                "ranking": list(record["momentum"]["ranking"]),
                "scores": {
                    symbol: _decimal_string(score)
                    for symbol, score in record["momentum"]["scores"].items()
                },
                "selected_slots": list(record["momentum"]["selected_slots"]),
                "defensive_slots": list(record["momentum"]["defensive_slots"]),
            },
            "prev_record_sha256": record["prev_record_sha256"],
            "data_digest": record["data_digest"],
            "code_digest": record.get("code_digest"),
            "recorded_at_utc": record.get("recorded_at_utc"),
        }
        digest = hashlib.sha256(canonical_json_bytes(envelope)).hexdigest()
        envelope["envelope_sha256"] = digest
        return V2ShadowEnvelope(envelope=envelope, envelope_sha256=digest)


def _materialize_iterable(value: object, field_name: str) -> list[Any]:
    if isinstance(value, (str, bytes)) or isinstance(value, Mapping):
        raise V2PolicySpecError(f"{field_name} must be a non-mapping iterable")
    try:
        return list(value)  # type: ignore[call-overload]
    except TypeError as exc:
        raise V2PolicySpecError(f"{field_name} must be iterable") from exc


def _coerce_returns(monthly_total_returns: object) -> dict[str, list[Any]]:
    mapping = _require_mapping(monthly_total_returns, "monthly_total_returns")
    coerced: dict[str, list[Any]] = {}
    for symbol, series in mapping.items():
        symbol_name = _require_symbol(symbol, "monthly_total_returns symbol")
        coerced[symbol_name] = _materialize_iterable(series, f"monthly_total_returns[{symbol_name}]")
    return coerced


def _coerce_closes(spy_daily_closes: object) -> list[Any]:
    return _materialize_iterable(spy_daily_closes, "spy_daily_closes")


def _json_safe(value: Any) -> Any:
    """Map an observation to a deterministic JSON value for the data digest.

    Non-finite and non-numeric observations are preserved as stable tokens so a
    bad record can still be hashed and recorded as ``is_valid=false`` instead of
    aborting the write.
    """
    if isinstance(value, bool):
        return "invalid:bool"
    if isinstance(value, (int, float)):
        number = float(value)
        if math.isnan(number):
            return "invalid:nan"
        if math.isinf(number):
            return "invalid:inf" if number > 0 else "invalid:-inf"
        return number
    return f"invalid:{type(value).__name__}"


def _validate_signal_date(signal_date: object) -> str:
    if not isinstance(signal_date, str) or not _SIGNAL_DATE_RE.fullmatch(signal_date):
        raise V2PolicySpecError("signal_date must be YYYY-MM-DD")
    try:
        date.fromisoformat(signal_date)
    except ValueError as exc:
        raise V2PolicySpecError("signal_date must be a real calendar date") from exc
    return signal_date


def _record_digest(record: Mapping[str, Any]) -> str:
    payload = {key: value for key, value in record.items() if key != "record_sha256"}
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def build_v2_shadow_candidate(
    *,
    spec: V2PolicySpec,
    signal_date: str,
    monthly_total_returns: Mapping[str, Iterable[float]],
    spy_daily_closes: Iterable[float],
    prior_regime_risk_on: bool,
    prev_record_sha256: str = GENESIS_PREV_RECORD_SHA256,
    code_digest: str | None = None,
    recorded_at_utc: str | None = None,
    chain_id: str = _UNSTARTED_CHAIN_ID,
) -> V2ShadowCandidate:
    """Build a deterministic read-only candidate record for one signal date.

    The record never carries order or clock authority: ``orders_placed`` is 0,
    ``kelly_applied`` is false, and ``clock_started`` is false. Invalid market
    inputs produce ``is_valid=false`` with empty weights, matching the V2
    fail-closed contract.
    """
    if not isinstance(spec, V2PolicySpec):
        raise V2PolicySpecError("spec must be a V2PolicySpec")
    spec.require_clock_stopped()
    signal_day = _validate_signal_date(signal_date)
    if not isinstance(prior_regime_risk_on, bool):
        raise V2PolicySpecError("prior_regime_risk_on must be a boolean")
    prev_hash = _require_optional_hex64(prev_record_sha256, "prev_record_sha256")
    if prev_hash is None:
        raise V2PolicySpecError("prev_record_sha256 is required")
    code_hash = _require_optional_hex64(code_digest, "code_digest")
    if recorded_at_utc is not None and (not isinstance(recorded_at_utc, str) or not recorded_at_utc.strip()):
        raise V2PolicySpecError("recorded_at_utc must be a non-empty string or None")
    if not isinstance(chain_id, str) or not chain_id or chain_id != chain_id.strip():
        raise V2PolicySpecError("chain_id must be a non-empty string without whitespace")

    returns = _coerce_returns(monthly_total_returns)
    closes = _coerce_closes(spy_daily_closes)
    data_digest = hashlib.sha256(
        canonical_json_bytes(
            {
                "signal_date": signal_day,
                "monthly_total_returns": {
                    symbol: [_json_safe(item) for item in series] for symbol, series in returns.items()
                },
                "spy_daily_closes": [_json_safe(item) for item in closes],
                "prior_regime_risk_on": prior_regime_risk_on,
            }
        )
    ).hexdigest()

    bucket_a: V2BucketATarget = compute_v2_bucket_a_target_weights(
        monthly_total_returns=returns,
        spy_daily_closes=closes,
        prior_regime_risk_on=prior_regime_risk_on,
        policy=spec.policy,
    )
    portfolio: V2PortfolioTarget = compute_v2_portfolio_target_weights(
        bucket_a=bucket_a,
        bucket_b_symbol=spec.bucket_b_symbol,
        bucket_b_weight=spec.bucket_b_weight,
    )

    record: dict[str, Any] = {
        "schema": V2_SHADOW_CANDIDATE_SCHEMA,
        "policy_id": spec.policy.policy_id,
        "spec_version": spec.spec.get("spec_version"),
        "spec_digest": spec.spec_digest,
        "policy_digest": spec.policy.policy_digest(),
        "signal_date": signal_day,
        "chain_id": chain_id,
        "clock_started": False,
        "orders_placed": 0,
        "kelly_applied": False,
        "is_valid": portfolio.is_valid,
        "reason_codes": list(portfolio.reason_codes),
        "target_weights": {symbol: float(weight) for symbol, weight in sorted(portfolio.target_weights.items())},
        "bucket_a_target_weights": {
            symbol: float(weight) for symbol, weight in sorted(bucket_a.target_weights.items())
        },
        "bucket_b": {"symbol": spec.bucket_b_symbol, "weight": float(spec.bucket_b_weight)},
        "regime": {
            "risk_on": bucket_a.regime_risk_on,
            "reason": bucket_a.regime_reason,
            "all_defensive": bucket_a.all_defensive,
        },
        "momentum": {
            "ranking": list(bucket_a.momentum_ranking),
            "scores": {symbol: float(score) for symbol, score in sorted(bucket_a.momentum_scores.items())},
            "selected_slots": list(bucket_a.selected_slots),
            "defensive_slots": list(bucket_a.defensive_slots),
        },
        "prev_record_sha256": prev_hash,
        "data_digest": data_digest,
        "code_digest": code_hash,
        "recorded_at_utc": recorded_at_utc,
    }
    digest = _record_digest(record)
    record["record_sha256"] = digest
    return V2ShadowCandidate(record=record, record_sha256=digest)


def _decimal_string(value: object) -> str:
    """Render a finite number as an exact decimal string for ledger bodies."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise V2PolicySpecError("weight values must be numeric before envelope conversion")
    number = float(value)
    if not math.isfinite(number):
        raise V2PolicySpecError("weight values must be finite before envelope conversion")
    try:
        decimal_value = Decimal(str(number))
    except InvalidOperation as exc:
        raise V2PolicySpecError("weight value cannot be represented as a decimal") from exc
    if decimal_value == 0:
        return "0"
    text = format(decimal_value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _contains_float(value: object) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_float(item) for item in value)
    return False


@dataclass(frozen=True)
class V2ShadowEnvelope:
    """A no-float ledger envelope that references the detached candidate payload."""

    envelope: Mapping[str, Any]
    envelope_sha256: str

    def as_dict(self) -> dict[str, Any]:
        return copy.deepcopy(dict(self.envelope))


def _verify_shadow_envelope_weights(payload: Mapping[str, Any]) -> None:
    is_valid = payload.get("is_valid")
    if not isinstance(is_valid, bool):
        raise V2PolicySpecError("is_valid must be a boolean in a shadow envelope")
    weights = _require_mapping(payload.get("target_weights"), "target_weights")
    if is_valid and not weights:
        raise V2PolicySpecError("a valid envelope must carry target weights")
    if not is_valid and weights:
        raise V2PolicySpecError("an invalid envelope must have empty target weights")
    if not weights:
        return
    total = Decimal("0")
    for symbol, raw in weights.items():
        _require_symbol(symbol, "target_weights symbol")
        if not isinstance(raw, str):
            raise V2PolicySpecError("target_weights values must be decimal strings")
        try:
            value = Decimal(raw)
        except InvalidOperation as exc:
            raise V2PolicySpecError(f"target_weights[{symbol}] is not a decimal") from exc
        if value < 0:
            raise V2PolicySpecError(f"target_weights[{symbol}] must be non-negative")
        total += value
    if abs(total - Decimal("1")) > Decimal("1e-9"):
        raise V2PolicySpecError("target_weights must sum to 1")


def verify_v2_shadow_envelope(envelope: Mapping[str, Any]) -> None:
    """Verify an envelope digest, its no-float contract, and shadow invariants."""
    payload = _require_mapping(envelope, "envelope")
    if payload.get("schema") != V2_SHADOW_ENVELOPE_SCHEMA:
        raise V2PolicySpecError(f"schema must be {V2_SHADOW_ENVELOPE_SCHEMA!r}")
    if _contains_float(payload):
        raise V2PolicySpecError("envelope must not contain floats; use decimal strings")
    declared = _require_optional_hex64(payload.get("envelope_sha256"), "envelope_sha256")
    if declared is None:
        raise V2PolicySpecError("envelope_sha256 is required")
    body = {key: value for key, value in payload.items() if key != "envelope_sha256"}
    if hashlib.sha256(canonical_json_bytes(body)).hexdigest() != declared:
        raise V2PolicySpecError("envelope_sha256 does not match the canonical payload")
    if payload.get("orders_placed") != 0:
        raise V2PolicySpecError("orders_placed must be 0 in a shadow envelope")
    if payload.get("kelly_applied") is not False:
        raise V2PolicySpecError("kelly_applied must be false in a shadow envelope")
    if payload.get("clock_started") is not False:
        raise V2PolicySpecError("clock_started must be false in a shadow envelope")
    payload_sha = _require_optional_hex64(payload.get("payload_sha256"), "payload_sha256")
    if payload_sha is None:
        raise V2PolicySpecError("payload_sha256 is required")
    _verify_shadow_envelope_weights(payload)


def verify_v2_shadow_candidate(record: Mapping[str, Any]) -> None:
    """Verify a candidate's digest and its no-order / no-clock invariants."""
    payload = _require_mapping(record, "record")
    if payload.get("schema") != V2_SHADOW_CANDIDATE_SCHEMA:
        raise V2PolicySpecError(f"schema must be {V2_SHADOW_CANDIDATE_SCHEMA!r}")
    declared = _require_optional_hex64(payload.get("record_sha256"), "record_sha256")
    if declared is None:
        raise V2PolicySpecError("record_sha256 is required")
    if _record_digest(payload) != declared:
        raise V2PolicySpecError("record_sha256 does not match the canonical payload")
    if payload.get("orders_placed") != 0:
        raise V2PolicySpecError("orders_placed must be 0 in a shadow candidate")
    if payload.get("kelly_applied") is not False:
        raise V2PolicySpecError("kelly_applied must be false in a shadow candidate")
    if payload.get("clock_started") is not False:
        raise V2PolicySpecError("clock_started must be false in a shadow candidate")


__all__ = (
    "DEFAULT_V2_POLICY_PATH",
    "GENESIS_PREV_RECORD_SHA256",
    "V2_POLICY_SCHEMA",
    "V2_SHADOW_CANDIDATE_SCHEMA",
    "V2PolicySpec",
    "V2PolicySpecError",
    "V2ShadowCandidate",
    "V2ShadowEnvelope",
    "V2SpecNotFrozenError",
    "build_v2_shadow_candidate",
    "load_v2_policy",
    "verify_v2_shadow_candidate",
    "verify_v2_shadow_envelope",
)
