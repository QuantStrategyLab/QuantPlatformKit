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
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import math
from pathlib import Path
import re
from typing import Any

from quant_platform_kit.common.jsonio import canonical_json_bytes, strict_json_loads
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

    def require_frozen(self) -> None:
        """Raise unless the owner has frozen this spec for forward observation."""
        if self.status != V2_SPEC_FROZEN:
            raise V2SpecNotFrozenError(
                f"V2 spec status is {self.status!r}; owner freeze is required before a clock can start"
            )

    def require_clock_stopped(self) -> None:
        """Raise if the spec claims a started clock; this skeleton never starts one."""
        if self.clock_started:
            raise V2PolicySpecError("clock_started must remain false until V2-S2 authorization")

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
    status = spec.get("status")
    if status not in V2_SPEC_STATUSES:
        raise V2PolicySpecError(f"status must be one of {sorted(V2_SPEC_STATUSES)}")
    clock = _require_mapping(spec.get("clock"), "clock")
    clock_started = clock.get("started")
    if not isinstance(clock_started, bool):
        raise V2PolicySpecError("clock.started must be a boolean")
    policy, bucket_b_symbol, bucket_b_weight = _build_policy(spec)
    digest = hashlib.sha256(canonical_json_bytes(dict(spec))).hexdigest()
    return V2PolicySpec(
        spec=dict(spec),
        spec_digest=digest,
        policy=policy,
        bucket_b_symbol=bucket_b_symbol,
        bucket_b_weight=bucket_b_weight,
        status=str(status),
        clock_started=clock_started,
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
