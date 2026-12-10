"""Pure helper validators used by the canonical evidence package contract."""

from __future__ import annotations

import hashlib
import math
import re
from calendar import monthrange
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from typing import Any


_SOURCE_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_ARTIFACT_DIGEST_FIELDS = {
    "config": "config_sha256",
    "data_manifest": "data_manifest_sha256",
    "backtest": "backtest_sha256",
    "risk": "risk_sha256",
    "information_coefficient": "information_coefficient_sha256",
    "cost_model": "cost_model_sha256",
}

_RESULT_NUMBER_FIELDS = (
    "sharpe_ratio",
    "calmar_ratio",
    "sortino_ratio",
    "max_drawdown",
    "cagr",
    "volatility",
    "win_rate",
    "total_return",
    "observation_count",
    "benchmark_cagr",
    "benchmark_max_drawdown",
    "excess_cagr",
    "oos_sharpe",
    "oos_calmar",
    "oos_max_drawdown",
    "walk_forward_stability",
    "run_duration_seconds",
    "periods_per_year",
)

_RESULT_FIELDS = frozenset(
    {
        "strategy_profile",
        "domain",
        "param_set_id",
        "params",
        "param_version",
        "start_date",
        "end_date",
        "benchmark_symbol",
        "run_id",
        "source_script",
        "computed_at",
        "source_revision",
        "calendar_id",
        "cost_model",
        "validation_identity",
        "cost_inputs",
        *_RESULT_NUMBER_FIELDS,
    }
)


def _validate_information_coefficient(value: Any, issues: list[str]) -> None:
    label = "metrics.information_coefficient"
    metric = _object(value, label, issues)
    if metric is None:
        return
    if metric.get("status") == "computed":
        fields = {"status", "value"}
        _closed_object(metric, label, fields, fields, issues)
        number = metric.get("value")
        _finite_number(number, f"{label}.value", issues)
        if _is_finite_number(number) and not -1 <= number <= 1:
            issues.append(f"{label}.value must be between -1 and 1")
    elif metric.get("status") == "not_applicable":
        fields = {"status", "reason_code", "reason"}
        _closed_object(metric, label, fields, fields, issues)
        if metric.get("reason_code") != "no_prediction_target":
            issues.append(f"{label}.reason_code must equal no_prediction_target")
        _non_empty_string(metric.get("reason"), f"{label}.reason", issues)
    else:
        issues.append(f"{label}.status must equal computed or not_applicable")


def _validate_artifacts(
    value: Any, base_dir: str | Path | None, issues: list[str]
) -> Mapping[str, Any] | None:
    artifacts = _object(value, "artifacts", issues)
    required = set(_ARTIFACT_DIGEST_FIELDS)
    if artifacts is None:
        return None
    _closed_object(artifacts, "artifacts", required, required, issues)
    root = Path(base_dir).resolve() if base_dir is not None else None
    for name in sorted(required):
        label = f"artifacts.{name}"
        artifact = _object(artifacts.get(name), label, issues)
        if artifact is None:
            continue
        _closed_object(artifact, label, {"path", "sha256"}, {"path", "sha256"}, issues)
        raw_path = artifact.get("path")
        expected_sha256 = artifact.get("sha256")
        _artifact_path(raw_path, f"{label}.path", issues)
        _sha256(expected_sha256, f"{label}.sha256", issues)
        if (
            root is None
            or not isinstance(raw_path, str)
            or not _valid_artifact_path(raw_path)
        ):
            continue
        candidate = root / raw_path
        try:
            resolved = candidate.resolve(strict=False)
            resolved.relative_to(root)
        except (OSError, ValueError):
            issues.append(
                f"{label}.path must stay within the evidence package directory"
            )
            continue
        if not resolved.is_file():
            issues.append(f"{label}.path does not exist: {raw_path}")
            continue
        try:
            actual_sha256 = hashlib.sha256(resolved.read_bytes()).hexdigest()
        except OSError as exc:
            issues.append(f"{label}.path cannot be read: {exc}")
            continue
        if isinstance(expected_sha256, str) and actual_sha256 != expected_sha256:
            issues.append(
                f"{label}.sha256 mismatch: expected {expected_sha256}, got {actual_sha256}"
            )
    return artifacts


def _validate_cost_stress(value: Any, issues: list[str]) -> Mapping[str, Any] | None:
    cost_stress = _object(value, "cost_stress", issues)
    if cost_stress is None:
        return None
    _closed_object(
        cost_stress,
        "cost_stress",
        {"scenarios", "status"},
        {"scenarios", "status"},
        issues,
    )
    if cost_stress.get("status") != "PASS":
        issues.append("cost_stress.status must equal PASS")
    scenarios = cost_stress.get("scenarios")
    if not isinstance(scenarios, list) or len(scenarios) != 3:
        issues.append(
            "cost_stress.scenarios must contain ordered 1x, 2x, and 3x scenarios"
        )
        return cost_stress
    for index, (scenario, multiplier) in enumerate(zip(scenarios, (1, 2, 3))):
        label = f"cost_stress.scenarios[{index}]"
        item = _object(scenario, label, issues)
        if item is None:
            continue
        _closed_object(
            item,
            label,
            {"multiplier", "total_cost_bps"},
            {"multiplier", "total_cost_bps"},
            issues,
        )
        if item.get("multiplier") != multiplier or isinstance(
            item.get("multiplier"), bool
        ):
            issues.append(f"{label}.multiplier must equal {multiplier}")
        _finite_number(
            item.get("total_cost_bps"), f"{label}.total_cost_bps", issues, minimum=0
        )
    return cost_stress


def _validate_risk_assessment(value: Any, issues: list[str]) -> None:
    risk = _object(value, "risk_assessment", issues)
    if risk is None:
        return
    allowed = {"status", "standard_id", "standard_sha256"}
    _closed_object(risk, "risk_assessment", allowed, allowed, issues)
    if risk.get("status") != "PASS":
        issues.append("risk_assessment.status must equal PASS")
    _non_empty_string(risk.get("standard_id"), "risk_assessment.standard_id", issues)
    _sha256(risk.get("standard_sha256"), "risk_assessment.standard_sha256", issues)


def _validate_backtest_result(
    value: Any,
    *,
    label: str,
    strategy: Mapping[str, Any] | None,
    run: Mapping[str, Any],
    cost_values: Mapping[str, float],
    fold_role: str,
    fold: tuple[date | None, date | None, date | None, date | None] | None,
    locked_start: date | None,
    locked_end: date | None,
    issues: list[str],
) -> None:
    result = _object(value, label, issues)
    if result is None:
        return
    required = {
        "strategy_profile",
        "domain",
        "start_date",
        "end_date",
        "source_revision",
        "cost_model",
        "cost_inputs",
        "validation_identity",
        "sharpe_ratio",
        "max_drawdown",
        "cagr",
        "observation_count",
        "run_duration_seconds",
    }
    _closed_object(result, label, required, _RESULT_FIELDS, issues)
    if strategy is not None:
        if result.get("strategy_profile") != strategy.get("profile"):
            issues.append(f"{label}.strategy_profile mismatch")
        if result.get("domain") != strategy.get("domain"):
            issues.append(f"{label}.domain mismatch")
        if result.get("source_revision") != strategy.get("source_revision"):
            issues.append(f"{label}.source_revision mismatch")
    cost_model = run.get("cost_model")
    model_id = cost_model.get("model_id") if isinstance(cost_model, Mapping) else None
    if result.get("cost_model") != model_id:
        issues.append(f"{label}.cost_model mismatch")
    for field in _RESULT_NUMBER_FIELDS:
        if field not in result:
            continue
        if field in {"observation_count", "param_version"}:
            _finite_integer(result.get(field), f"{label}.{field}", issues, minimum=0)
        elif result.get(field) is not None:
            _finite_number(result.get(field), f"{label}.{field}", issues)
    if (
        _is_finite_number(result.get("observation_count"))
        and int(result["observation_count"]) <= 0
    ):
        issues.append(f"{label}.observation_count must be positive")
    if (
        _is_finite_number(result.get("run_duration_seconds"))
        and float(result["run_duration_seconds"]) < 0
    ):
        issues.append(f"{label}.run_duration_seconds must be non-negative")
    if "calendar_id" in result and result.get("calendar_id") not in (None, ""):
        _non_empty_string(result.get("calendar_id"), f"{label}.calendar_id", issues)
    if "periods_per_year" in result and result.get("periods_per_year") is not None:
        periods_per_year = _finite_number(
            result.get("periods_per_year"), f"{label}.periods_per_year", issues
        )
        if periods_per_year is not None and periods_per_year <= 0:
            issues.append(f"{label}.periods_per_year must be positive")
    start_date = _calendar_date(result.get("start_date"), f"{label}.start_date", issues)
    end_date = _calendar_date(result.get("end_date"), f"{label}.end_date", issues)
    if fold is not None and (start_date, end_date) != (fold[2], fold[3]):
        issues.append(f"{label} dates must match the orchestrator window")
    inputs = _object(result.get("cost_inputs"), f"{label}.cost_inputs", issues)
    if inputs is not None:
        fields = {"commission_bps", "slippage_bps", "market_impact_bps"}
        _closed_object(inputs, f"{label}.cost_inputs", fields, fields, issues)
        for field in fields:
            number = _finite_number(
                inputs.get(field), f"{label}.cost_inputs.{field}", issues, minimum=0
            )
            if (
                number is not None
                and field in cost_values
                and number != cost_values[field]
            ):
                issues.append(f"{label}.cost_inputs.{field} mismatch")
    identity = _object(
        result.get("validation_identity"), f"{label}.validation_identity", issues
    )
    if identity is None:
        return
    identity_fields = {
        "protocol",
        "fold_id",
        "fold_role",
        "train_start",
        "train_end",
        "test_start",
        "test_end",
        "locked_oos_start",
        "locked_oos_end",
        "purge_days",
        "embargo_days",
    }
    _closed_object(
        identity,
        f"{label}.validation_identity",
        identity_fields,
        identity_fields,
        issues,
    )
    if identity.get("protocol") != "purged_walk_forward.v1":
        issues.append(f"{label}.validation_identity.protocol mismatch")
    _non_empty_string(
        identity.get("fold_id"), f"{label}.validation_identity.fold_id", issues
    )
    if identity.get("fold_role") != fold_role:
        issues.append(f"{label}.validation_identity.fold_role mismatch")
    identity_dates = {
        name: _calendar_date(
            identity.get(name), f"{label}.validation_identity.{name}", issues
        )
        for name in ("test_start", "test_end", "locked_oos_start", "locked_oos_end")
    }
    for name in ("train_start", "train_end"):
        if fold_role == "locked_oos":
            if identity.get(name) is not None:
                issues.append(f"{label}.validation_identity.{name} must be null")
        else:
            identity_dates[name] = _calendar_date(
                identity.get(name), f"{label}.validation_identity.{name}", issues
            )
    if fold is not None:
        expected = {
            "train_start": fold[0],
            "train_end": fold[1],
            "test_start": fold[2],
            "test_end": fold[3],
        }
        for name, expected_value in expected.items():
            if fold_role != "locked_oos" or name.startswith("test"):
                if identity_dates.get(name) != expected_value:
                    issues.append(f"{label}.validation_identity.{name} mismatch")
    if (
        identity_dates.get("locked_oos_start") != locked_start
        or identity_dates.get("locked_oos_end") != locked_end
    ):
        issues.append(f"{label}.validation_identity locked OOS mismatch")
    for name in ("purge_days", "embargo_days"):
        value_number = _finite_integer(
            identity.get(name), f"{label}.validation_identity.{name}", issues, minimum=1
        )
        if value_number is not None and value_number != run.get(name):
            issues.append(f"{label}.validation_identity.{name} mismatch")


def _validate_human_acceptance(
    value: Any,
    *,
    generated_at: datetime | None,
    evidence_core_sha256: str | None,
    issues: list[str],
) -> bool:
    if value is None:
        return False
    acceptance = _object(value, "human_acceptance", issues)
    if acceptance is None:
        return False
    fields = {
        "decision",
        "acceptance_id",
        "actor",
        "accepted_at",
        "authority_receipt_sha256",
        "evidence_core_sha256",
    }
    _closed_object(acceptance, "human_acceptance", fields, fields, issues)
    if acceptance.get("decision") not in {"ACCEPTED", "REJECTED"}:
        issues.append("human_acceptance.decision must be ACCEPTED or REJECTED")
    _non_empty_string(
        acceptance.get("acceptance_id"), "human_acceptance.acceptance_id", issues
    )
    _non_empty_string(acceptance.get("actor"), "human_acceptance.actor", issues)
    accepted_at = _timezone_datetime(
        acceptance.get("accepted_at"), "human_acceptance.accepted_at", issues
    )
    _sha256(
        acceptance.get("authority_receipt_sha256"),
        "human_acceptance.authority_receipt_sha256",
        issues,
    )
    _sha256(
        acceptance.get("evidence_core_sha256"),
        "human_acceptance.evidence_core_sha256",
        issues,
    )
    matches = (
        evidence_core_sha256 is not None
        and acceptance.get("evidence_core_sha256") == evidence_core_sha256
    )
    if not matches:
        issues.append("human_acceptance.evidence_core_sha256 mismatch")
    current = (
        generated_at is not None
        and accepted_at is not None
        and accepted_at >= generated_at
    )
    return acceptance.get("decision") == "ACCEPTED" and matches and current


def _validate_lifecycle_claims(
    value: Any, *, acceptance_ok: bool, issues: list[str]
) -> None:
    claims = _object(value, "lifecycle_claims", issues)
    if claims is None:
        return
    fields = {
        "learning_only",
        "promotion_eligible",
        "live_ready",
        "size_zero_required",
        "no_order",
    }
    _closed_object(claims, "lifecycle_claims", fields, fields, issues)
    for field in fields:
        if not isinstance(claims.get(field), bool):
            issues.append(f"lifecycle_claims.{field} must be a boolean")
    if claims.get("live_ready") is not False:
        issues.append("lifecycle_claims.live_ready must remain false")
    if claims.get("size_zero_required") is not True:
        issues.append("lifecycle_claims.size_zero_required must remain true")
    if claims.get("no_order") is not True:
        issues.append("lifecycle_claims.no_order must remain true")
    if (
        claims.get("learning_only") is True
        and claims.get("promotion_eligible") is not False
    ):
        issues.append("learning_only requires promotion_eligible=false")
    if claims.get("promotion_eligible") is True:
        if claims.get("learning_only") is True:
            issues.append("learning_only evidence cannot be promotion_eligible")
        if not acceptance_ok:
            issues.append(
                "promotion_eligible=true requires current bound human_acceptance"
            )


def _closed_object(
    value: Mapping[str, Any],
    label: str,
    required: set[str] | frozenset[str],
    allowed: set[str] | frozenset[str],
    issues: list[str],
) -> None:
    for field in sorted(required - set(value)):
        issues.append(f"{label} missing required field: {field}")
    for field in sorted(set(value) - allowed):
        issues.append(f"{label} contains unexpected field: {field}")


def _object(value: Any, label: str, issues: list[str]) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        issues.append(f"{label} must be an object")
        return None
    return value


def _non_empty_string(value: Any, label: str, issues: list[str]) -> str | None:
    if not isinstance(value, str) or not value.strip():
        issues.append(f"{label} must be a non-empty string")
        return None
    return value


def _source_revision(value: Any, label: str, issues: list[str]) -> str | None:
    if not isinstance(value, str) or not _SOURCE_REVISION_RE.fullmatch(value):
        issues.append(f"{label} must be a lowercase 40-character Git revision")
        return None
    return value


def _sha256(value: Any, label: str, issues: list[str]) -> str | None:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        issues.append(f"{label} must be a lowercase SHA-256")
        return None
    return value


def _finite_number(
    value: Any, label: str, issues: list[str], *, minimum: float | None = None
) -> float | None:
    if not _is_finite_number(value):
        issues.append(f"{label} must be a finite non-boolean number")
        return None
    number = float(value)
    if minimum is not None and number < minimum:
        issues.append(f"{label} must be >= {minimum:g}")
        return None
    return number


def _finite_integer(
    value: Any, label: str, issues: list[str], *, minimum: int | None = None
) -> int | None:
    if not _is_integer(value):
        issues.append(f"{label} must be an integer")
        return None
    if minimum is not None and value < minimum:
        issues.append(f"{label} must be >= {minimum}")
        return None
    return value


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _calendar_date(value: Any, label: str, issues: list[str]) -> date | None:
    if not isinstance(value, str):
        issues.append(f"{label} must be an ISO calendar date")
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        issues.append(f"{label} must be an ISO calendar date")
        return None
    if parsed.isoformat() != value:
        issues.append(f"{label} must use canonical YYYY-MM-DD form")
        return None
    return parsed


def _parse_timezone_datetime(value: str) -> datetime | None:
    candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _parse_legacy_datetime(value: str) -> datetime | None:
    candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        return datetime.fromisoformat(candidate)
    except ValueError:
        return None


def _timezone_datetime(value: Any, label: str, issues: list[str]) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        issues.append(f"{label} must be a timezone-qualified date-time")
        return None
    parsed = _parse_timezone_datetime(value)
    if parsed is None:
        issues.append(f"{label} must be a timezone-qualified date-time")
    return parsed


def _artifact_path(value: Any, label: str, issues: list[str]) -> None:
    if not isinstance(value, str) or not _valid_artifact_path(value):
        issues.append(
            f"{label} must be a confined repo-relative path without aliases or control characters"
        )


def _valid_artifact_path(value: str) -> bool:
    if not value or Path(value).is_absolute() or "\\" in value:
        return False
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return False
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    return PurePosixPath(value).as_posix() == value


def _add_calendar_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, monthrange(year, month)[1])
    return date(year, month, day)


def _legacy_non_empty(
    payload: Mapping[str, Any],
    field: str,
    issues: list[str],
    *,
    prefix: str | None = None,
) -> None:
    value = payload.get(field)
    label = f"{prefix}.{field}" if prefix else field
    if not isinstance(value, str) or not value.strip():
        issues.append(f"{label} must be a non-empty string")
