"""Broker-agnostic pure helpers for account-level NEW_RISK gate adapters.

Shared coercion, FUSE timezone/trade-date, telemetry, admission and scaling.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from quant_platform_kit.common.broker_new_risk_gate_helpers import (
    coerce_optional_float, mapping_or_empty, positive_limit_or_none)
from quant_platform_kit.risk.account_new_risk_gate import (
    NewRiskAdmissionResult, NewRiskDisposition)
from quant_platform_kit.risk.capital_risk_envelope import (
    INVALID_RISK_INPUT_REASONS, apply_combined_scale_to_targets)
from quant_platform_kit.risk.contracts import RuntimeRiskLimits
from quant_platform_kit.risk.fuse_readback import FuseReadbackDecision

AccountNewRiskAdmission = NewRiskAdmissionResult
ACCOUNT_NEW_RISK_GATE_ENV = "ACCOUNT_NEW_RISK_GATE"
DEFAULT_FUSE_MARKET_TIMEZONE = "America/New_York"
DEFAULT_DAILY_LOSS_LIMIT_CARRIER_SYMBOL = "SPY"
FUSE_CONTROL_ENV_KEYS = (
    "FUSE_READBACK_MODE", "FUSE_TRADE_DATE", "FUSE_OBSERVE_UNTIL",
    "FUSE_READBACK_STATE_PATH", "FUSE_READBACK_STATE_URI")
FUSE_TELEMETRY_KEYS = (
    "fuse_readback_effective_mode", "fuse_readback_would_block",
    "fuse_readback_reason_codes", "fuse_readback_observe_window_expired")
# Union of the Schwab/LongBridge aliases. Unknown markets stay None so callers
# fall through to their configured default instead of guessing.
_MARKET_DEFAULT_TIMEZONES = {
    "US": "America/New_York", "US_EQUITY": "America/New_York",
    "USA": "America/New_York", "NYSE": "America/New_York",
    "NASDAQ": "America/New_York", "HK": "Asia/Hong_Kong",
    "HK_EQUITY": "Asia/Hong_Kong", "HONG_KONG": "Asia/Hong_Kong",
    "HONGKONG": "Asia/Hong_Kong"}
MarketTimezoneResolver = Callable[[object], str | None]

def coerce_positive_float(value: object) -> float | None:
    number = coerce_optional_float(value)
    return number if number is not None and number > 0.0 else None

def first_env_nonempty(
    env: Mapping[str, Any] | str | None = None, *keys: str
) -> str | None:
    if isinstance(env, str):
        keys, source = (env, *keys), os.environ
    else:
        source = os.environ if env is None else env
    if not isinstance(source, Mapping):
        return None
    for key in keys:
        value = str(source.get(key) or "").strip()
        if value:
            return value
    return None

def first_nonempty_str(*values: object, require_str: bool = True) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if not require_str and value is not None and str(value).strip():
            return str(value).strip()
    return None

def _get(source: object, key: str, default: object = None) -> object:
    if isinstance(source, Mapping):
        return source.get(key, default)
    return getattr(source, key, default)

def is_account_new_risk_gate_enabled(env: Mapping[str, Any] | None = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(ACCOUNT_NEW_RISK_GATE_ENV, "") or "").strip() != "0"

def market_to_timezone(market: object) -> str | None:
    normalized = str(market or "").strip().upper()
    return _MARKET_DEFAULT_TIMEZONES.get(normalized) if normalized else None

def _market_timezone(
    market: object, resolver: MarketTimezoneResolver | None = None
) -> str | None:
    if resolver is not None:
        resolved = resolver(market)
        if isinstance(resolved, str) and resolved.strip():
            return resolved.strip()
    return market_to_timezone(market)

def timezone_from_mapping(mapping: object) -> str | None:
    if not isinstance(mapping, Mapping):
        return None
    explicit = str(mapping.get("market_timezone") or "").strip()
    return explicit or market_to_timezone(mapping.get("market"))

def _runtime_target_payload(
    env: Mapping[str, Any] | None = None, runtime_target: object = None
) -> Mapping[str, Any] | None:
    source = os.environ if env is None else env
    raw = runtime_target if runtime_target is not None else (
        source.get("QSL_RUNTIME_TARGET_JSON") or source.get("RUNTIME_TARGET_JSON") or "")
    if isinstance(raw, Mapping):
        return raw
    try:
        payload = json.loads(str(raw or "").strip() or "{}")
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, Mapping) else None

def _runtime_target_parts(
    env: Mapping[str, Any] | None = None, runtime_target: object = None
) -> tuple[str | None, str]:
    payload = _runtime_target_payload(env, runtime_target)
    if payload is None:
        return None, ""
    timezone_name = str(payload.get("market_timezone") or "").strip() or None
    return timezone_name, str(payload.get("market") or "").strip()

def resolve_runtime_target_timezone_or_market(
    env: Mapping[str, Any] | None = None, runtime_target: object = None
) -> str | None:
    timezone_name, market = _runtime_target_parts(env, runtime_target)
    return timezone_name or market_to_timezone(market)

def _first_source_timezone(
    sources: Iterable[object],
    resolver: MarketTimezoneResolver | None = None,
) -> tuple[str | None, str]:
    market = ""
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        explicit = str(source.get("market_timezone") or "").strip()
        if explicit:
            return explicit, market
        src_market = str(source.get("market") or "").strip()
        if src_market:
            mapped = _market_timezone(src_market, resolver)
            if mapped:
                return mapped, src_market
            market = market or src_market
    return None, market

def _first_market_env_timezone(
    env: Mapping[str, Any], keys: tuple[str, ...],
    resolver: MarketTimezoneResolver | None,
) -> str | None:
    for key in keys:
        market = str(env.get(key) or "").strip()
        resolved = _market_timezone(market, resolver) if market else None
        if resolved:
            return resolved
    return None

def resolve_fuse_market_timezone(
    *, env: Mapping[str, Any] | None = None,
    portfolio: Mapping[str, Any] | None = None, runtime_target: object = None,
    default_timezone: str = DEFAULT_FUSE_MARKET_TIMEZONE,
    execution: Mapping[str, Any] | None = None,
    timezone_env_keys: tuple[str, ...] = ("MARKET_TIMEZONE",),
    market_env_keys: tuple[str, ...] = ("MARKET",),
    prefer_env_timezone: bool = False, prefer_runtime_target: bool = False,
    prefer_env_market: bool = False,
    market_timezone_resolver: MarketTimezoneResolver | None = None,
) -> str:
    source_env = os.environ if env is None else env
    portfolio_map = mapping_or_empty(portfolio)
    sources = (portfolio_map, mapping_or_empty(portfolio_map.get("metadata")), execution)
    target_tz, target_market = _runtime_target_parts(source_env, runtime_target)
    env_tz = first_env_nonempty(source_env, *timezone_env_keys)
    if prefer_env_timezone and env_tz:
        return env_tz
    if prefer_runtime_target and target_tz:
        return target_tz
    env_market_tz = _first_market_env_timezone(
        source_env, market_env_keys, market_timezone_resolver)
    if prefer_env_market and env_market_tz:
        return env_market_tz
    explicit_tz, source_market = _first_source_timezone(sources, market_timezone_resolver)
    if explicit_tz:
        return explicit_tz
    if env_tz:
        return env_tz
    if target_tz:
        return target_tz
    if not prefer_env_market and env_market_tz:
        return env_market_tz
    markets = (target_market, source_market) if prefer_env_market else (source_market, target_market)
    for market in markets:
        mapped_tz = _market_timezone(market, market_timezone_resolver)
        if mapped_tz:
            return mapped_tz
    return str(default_timezone or "").strip() or DEFAULT_FUSE_MARKET_TIMEZONE

def current_fuse_trade_date(
    *, now: datetime | None = None, env: Mapping[str, Any] | None = None,
    portfolio: Mapping[str, Any] | None = None, runtime_target: object = None,
    default_timezone: str = DEFAULT_FUSE_MARKET_TIMEZONE,
    execution: Mapping[str, Any] | None = None,
    market_timezone: str | None = None,
    invalid_timezone_result: str = "__INVALID_MARKET_TIMEZONE__",
) -> str:
    timezone_name = str(market_timezone or "").strip() or resolve_fuse_market_timezone(
        env=env, portfolio=portfolio, runtime_target=runtime_target,
        default_timezone=default_timezone, execution=execution)
    try:
        timezone_info = ZoneInfo(timezone_name)
    except Exception:
        return invalid_timezone_result
    reference = now if now is not None else datetime.now(timezone_info)
    if not isinstance(reference, datetime):
        return invalid_timezone_result
    if reference.tzinfo is None:  # Naive values are market-zone wall time.
        return reference.date().isoformat()
    return reference.astimezone(timezone_info).date().isoformat()

def attach_snapshot_fuse_metadata(
    snapshot: object, fuse_metadata: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    target = dict(snapshot) if isinstance(snapshot, Mapping) else {}
    metadata = fuse_metadata if isinstance(fuse_metadata, Mapping) else (
        getattr(fuse_metadata, "metadata", None) or getattr(snapshot, "metadata", None))
    if not isinstance(metadata, Mapping):
        return target
    target.update({k: metadata[k] for k in ("fuse_enabled", "fuse_readback") if k in metadata})
    for key in ("market_timezone", "market"):
        if key in metadata and key not in target:
            target[key] = metadata[key]
    return target

def _telemetry_copy(source: Mapping[str, Any] | None) -> dict[str, Any]:
    copied = dict(source) if isinstance(source, Mapping) else {}
    reasons = copied.get("fuse_readback_reason_codes")
    if isinstance(reasons, (list, tuple)):
        copied["fuse_readback_reason_codes"] = list(reasons)
    return copied

def fuse_telemetry_from_admission(admission: object) -> dict[str, Any]:
    decision = _get(admission, "fuse_decision")
    if decision is None:
        return {}
    reasons = _get(decision, "reason_codes", ())
    return {
        "fuse_readback_effective_mode": _get(decision, "effective_mode"),
        "fuse_readback_would_block": bool(_get(decision, "would_block", False)),
        "fuse_readback_reason_codes": [
            str(code) for code in reasons
        ] if isinstance(reasons, (list, tuple)) else [],
        "fuse_readback_observe_window_expired": bool(
            _get(decision, "observe_window_expired", False)
        ),
    }

_UNSET: object = object()


def copy_fuse_telemetry(
    telemetry: Mapping[str, Any] | None,
    source: object = _UNSET,
) -> dict[str, Any]:
    if source is _UNSET:
        target, incoming = {}, telemetry
    else:
        target, incoming = _telemetry_copy(telemetry), source
    if not isinstance(incoming, Mapping):
        return target
    for key in FUSE_TELEMETRY_KEYS:
        if key in incoming:
            value = incoming[key]
            target[key] = list(value) if isinstance(value, (list, tuple)) else value
    return target

def merge_fuse_telemetry(
    base: Mapping[str, Any] | None, override: Mapping[str, Any] | None
) -> dict[str, Any]:
    existing, added = _telemetry_copy(base), _telemetry_copy(override)
    if not added:
        return existing
    if not existing:
        return added
    existing_blocks = (
        bool(existing.get("fuse_readback_would_block"))
        and not existing.get("fuse_readback_effective_mode")
    )
    added_blocks = (
        bool(added.get("fuse_readback_would_block"))
        and not added.get("fuse_readback_effective_mode")
    )
    merged_mode = "enforce" if (
        "enforce" in (
            existing.get("fuse_readback_effective_mode"),
            added.get("fuse_readback_effective_mode"),
        )
        or existing_blocks
        or added_blocks
    ) else (
        added.get("fuse_readback_effective_mode")
        or existing.get("fuse_readback_effective_mode")
    )
    existing_reasons = existing.get("fuse_readback_reason_codes")
    added_reasons = added.get("fuse_readback_reason_codes")
    merged_reasons = list(dict.fromkeys((
        *(existing_reasons if isinstance(existing_reasons, (list, tuple)) else ()),
        *(added_reasons if isinstance(added_reasons, (list, tuple)) else ()),
    )))
    return {
        "fuse_readback_effective_mode": merged_mode,
        "fuse_readback_would_block": bool(
            existing.get("fuse_readback_would_block")
            or added.get("fuse_readback_would_block")
        ),
        "fuse_readback_reason_codes": merged_reasons,
        "fuse_readback_observe_window_expired": bool(
            existing.get("fuse_readback_observe_window_expired")
            or added.get("fuse_readback_observe_window_expired")
        ),
    }

def snapshot_has_fuse_signal(snapshot: object) -> bool:
    if snapshot is None:
        return False
    return (
        bool(_get(snapshot, "fuse_enabled", False))
        or _get(snapshot, "fuse_readback") is not None
        or _get(snapshot, "fuse_trade_date") is not None
        or _get(snapshot, "fuse_observe_until") is not None
        or _get(snapshot, "fuse_mode", "enforce") != "enforce")

def portfolio_has_explicit_fuse_readback(portfolio: object) -> bool:
    if not isinstance(portfolio, Mapping):
        return False
    return "fuse_readback" in portfolio or any(
        isinstance(portfolio.get(key), Mapping) and "fuse_readback" in portfolio[key]
        for key in ("metadata", "account_new_risk_snapshot"))

def _portfolio_fuse_enabled(
    portfolio: Mapping[str, Any], env: Mapping[str, Any] | None = None
) -> bool:
    """Pure signal check: inspects portfolio/metadata/projection without storage I/O."""
    portfolio_map = mapping_or_empty(portfolio)
    metadata = mapping_or_empty(portfolio_map.get("metadata"))
    projection = mapping_or_empty(portfolio_map.get("account_new_risk_snapshot"))
    if (portfolio_map.get("fuse_enabled") or metadata.get("fuse_enabled")
            or projection.get("fuse_enabled")):
        return True
    if portfolio_has_explicit_fuse_readback(portfolio_map):
        return True
    return any(
        snapshot_has_fuse_signal(scope)
        for scope in (portfolio_map, metadata, projection)
        if scope
    )

def is_fuse_readback_active(
    env: Mapping[str, Any] | None = None, *,
    portfolio: Mapping[str, Any] | None = None, snapshot: object = None,
) -> bool:
    if snapshot is not None and snapshot_has_fuse_signal(snapshot):
        return True
    if portfolio is not None and _portfolio_fuse_enabled(portfolio, env):
        return True
    source_env = os.environ if env is None else env
    return any(str(source_env.get(key) or "").strip() for key in FUSE_CONTROL_ENV_KEYS)

def is_effective_new_risk_gate_enabled(
    env: Mapping[str, Any] | None = None, *,
    portfolio: Mapping[str, Any] | None = None, snapshot: object = None,
) -> bool:
    return is_account_new_risk_gate_enabled(env) or is_fuse_readback_active(
        env, portfolio=portfolio, snapshot=snapshot
    )

def _fuse_decision_from_telemetry(
    telemetry: Mapping[str, Any] | None,
) -> FuseReadbackDecision | None:
    if not isinstance(telemetry, Mapping) or not any(
            key in telemetry for key in FUSE_TELEMETRY_KEYS):
        return None
    reasons = telemetry.get("fuse_readback_reason_codes")
    reason_tuple = (
        tuple(str(code) for code in reasons)
        if isinstance(reasons, (list, tuple))
        else ()
    )
    effective_mode = str(telemetry.get("fuse_readback_effective_mode") or "enforce")
    would_block = bool(telemetry.get("fuse_readback_would_block"))
    blocks_new_risk = would_block and effective_mode == "enforce"
    stale_or_invalid = any("STALE" in code or "INVALID" in code for code in reason_tuple)
    return FuseReadbackDecision(
        effective_mode=effective_mode,
        blocks_new_risk=blocks_new_risk,
        would_block=would_block,
        reason_codes=reason_tuple,
        stale_or_invalid=stale_or_invalid, legacy_switch_enabled=None,
        legacy_tighter_block=not blocks_new_risk,
        observe_window_expired=bool(
            telemetry.get("fuse_readback_observe_window_expired")))

def prohibited_admission(
    reason_codes: str | Iterable[str], *, gate_enabled: bool = True,
    fuse_telemetry: Mapping[str, Any] | None = None,
    combined_scale: float | None = None,
    risk_input_invalid: bool | None = None,
    hard_brake_triggered: bool | None = None,
    fuse_decision: FuseReadbackDecision | None = None,
) -> NewRiskAdmissionResult:
    reason_codes = () if reason_codes is None else reason_codes
    codes = (reason_codes,) if isinstance(reason_codes, str) else tuple(
        c for c in reason_codes if isinstance(c, str) and c)
    codes = tuple(dict.fromkeys(codes)) or ("NEW_RISK_PROHIBITED",)
    if fuse_decision is None:
        fuse_decision = _fuse_decision_from_telemetry(fuse_telemetry)
    if risk_input_invalid is None:
        risk_input_invalid = bool(
            INVALID_RISK_INPUT_REASONS.intersection(codes)
        ) or "EQUITY_UNKNOWN_FAIL_CLOSED" in codes
    if hard_brake_triggered is None:
        hard_brake_triggered = "DRAWDOWN_BRAKE_TRIPPED" in codes
    return NewRiskAdmissionResult(
        disposition=NewRiskDisposition.NEW_RISK_PROHIBITED,
        reason_codes=codes, combined_scale=combined_scale,
        risk_input_invalid=risk_input_invalid,
        hard_brake_triggered=hard_brake_triggered,
        fuse_decision=fuse_decision)

def new_risk_buy_prohibited(admission: object) -> bool:
    if admission is None:
        raise AttributeError("admission_required")
    return _get(admission, "disposition") == NewRiskDisposition.NEW_RISK_PROHIBITED


def _tighter_scale(admission_scale: float | None, explicit_scale: float | None) -> float | None:
    a = coerce_optional_float(admission_scale)
    e = coerce_optional_float(explicit_scale)
    a_valid = a is not None and a >= 0.0
    e_valid = e is not None and e >= 0.0
    if a_valid and e_valid:
        return min(a, e)
    if a_valid:
        return a
    if e_valid:
        return e
    return a if a is not None else e


def apply_combined_scale_to_allocation_targets(
    targets: Mapping[str, Any] | None,
    admission: NewRiskAdmissionResult | float | None = None, *,
    combined_scale: float | None = None, allocation: bool | None = None,
) -> dict[str, Any]:
    """Scale allocation wrapper targets (never relaxes an admission scale)."""
    if isinstance(admission, NewRiskAdmissionResult):
        scale = _tighter_scale(admission.combined_scale, combined_scale)
        wrapper = bool(allocation) if allocation is not None else (
            isinstance(targets, Mapping) and "targets" in targets)
    else:
        scale = _tighter_scale(admission, combined_scale)
        wrapper = bool(allocation) if allocation is not None else True
    if not wrapper:
        return apply_combined_scale_to_targets(targets, scale)
    output = dict(targets or {}) if isinstance(targets, Mapping) else {}
    output["targets"] = apply_combined_scale_to_targets(output.get("targets"), scale)
    return output

def apply_combined_scale_to_target_weights(
    target_weights: Mapping[str, Any] | None, combined_scale: float | None,
) -> dict[str, float]:
    return apply_combined_scale_to_allocation_targets(
        target_weights, combined_scale, allocation=False)

def runtime_risk_limits_for_daily_loss_axis(
    max_daily_loss_usd: float | None, *,
    carrier_symbol: str = DEFAULT_DAILY_LOSS_LIMIT_CARRIER_SYMBOL,
) -> RuntimeRiskLimits | None:
    if max_daily_loss_usd is None:
        return None
    return RuntimeRiskLimits(
        allowed_symbols=(carrier_symbol,),
        product_leverage_factors={carrier_symbol: 1},
        nominal_caps={carrier_symbol: 1.0},
        total_nominal_exposure_cap=1.0,
        total_effective_exposure_cap=1.0,
        max_positions=1, max_daily_loss_usd=max_daily_loss_usd)

__all__ = [
    "ACCOUNT_NEW_RISK_GATE_ENV", "AccountNewRiskAdmission",
    "DEFAULT_DAILY_LOSS_LIMIT_CARRIER_SYMBOL", "DEFAULT_FUSE_MARKET_TIMEZONE",
    "FUSE_CONTROL_ENV_KEYS", "FUSE_TELEMETRY_KEYS",
    "apply_combined_scale_to_allocation_targets",
    "apply_combined_scale_to_target_weights", "attach_snapshot_fuse_metadata",
    "coerce_optional_float", "coerce_positive_float", "copy_fuse_telemetry",
    "current_fuse_trade_date", "first_env_nonempty", "first_nonempty_str",
    "fuse_telemetry_from_admission", "is_account_new_risk_gate_enabled",
    "is_effective_new_risk_gate_enabled", "is_fuse_readback_active",
    "mapping_or_empty", "market_to_timezone", "merge_fuse_telemetry",
    "new_risk_buy_prohibited", "portfolio_has_explicit_fuse_readback",
    "positive_limit_or_none", "prohibited_admission",
    "resolve_fuse_market_timezone", "resolve_runtime_target_timezone_or_market",
    "runtime_risk_limits_for_daily_loss_axis", "snapshot_has_fuse_signal",
    "timezone_from_mapping",
]
