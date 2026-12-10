"""Canonical, dependency-free strategy evidence package validation."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ._evidence_package_v2_helpers import (
    _ARTIFACT_DIGEST_FIELDS,
    _SHA256_RE,
    _add_calendar_months,
    _calendar_date,
    _closed_object,
    _finite_integer,
    _finite_number,
    _is_finite_number,
    _is_integer,
    _legacy_non_empty,
    _non_empty_string,
    _object,
    _parse_legacy_datetime,
    _sha256,
    _source_revision,
    _timezone_datetime,
    _valid_artifact_path,
    _validate_artifacts,
    _validate_backtest_result,
    _validate_cost_stress,
    _validate_human_acceptance,
    _validate_information_coefficient,
    _validate_lifecycle_claims,
    _validate_risk_assessment,
)
from ._evidence_package_v2_helpers import (  # noqa: F401 - compatibility re-exports
    _RESULT_FIELDS,
    _RESULT_NUMBER_FIELDS,
    _SOURCE_REVISION_RE,
    _artifact_path,
    _parse_timezone_datetime,
)


STRATEGY_EVIDENCE_PACKAGE_SCHEMA_VERSION = "strategy_evidence_package.v2"

SUPPORTED_STRATEGY_EVIDENCE_PACKAGE_SCHEMA_VERSIONS = (
    STRATEGY_EVIDENCE_PACKAGE_SCHEMA_VERSION,
    "strategy_evidence_package.v3",
)

_CORE_FIELDS = (
    "schema_version",
    "evidence_package_id",
    "generated_at",
    "requested_stage",
    "strategy",
    "input_provenance",
    "backtest",
    "artifacts",
    "metrics",
    "cost_stress",
    "risk_assessment",
)

_TOP_LEVEL_FIELDS = frozenset(
    (*_CORE_FIELDS, "digests", "human_acceptance", "lifecycle_claims")
)

_METRIC_FIELDS = (
    "sharpe_ratio",
    "sortino_ratio",
    "max_drawdown",
    "annualized_return",
    "annualized_volatility",
    "calmar_ratio",
    "information_ratio",
    "information_coefficient",
    "var_95",
    "cvar_95",
    "turnover",
    "trade_count",
    "win_rate",
    "profit_factor",
)

_LEGACY_ALLOWED_REQUESTED_STAGES = {
    "research_active",
    "shadow_active",
    "paper_active",
    "live_enabled",
    "research_backtest_only",
    "ai_monitored_candidate",
    "shadow_candidate",
    "live_candidate",
    "runtime_enabled",
}

_LEGACY_KELLY_LEVELS = {"K0", "K1", "K2", "K3", "K4"}

_LEGACY_ARTIFACTS = (
    "returns",
    "trades",
    "positions",
    "config",
    "data_manifest",
    "candidate_registry",
    "benchmark_registry",
    "cost_model",
    "risk_report",
    "kelly_readiness_report",
)

_LEGACY_METRICS = (
    "sharpe_ratio",
    "sortino_ratio",
    "max_drawdown",
    "annualized_return",
    "annualized_volatility",
    "calmar_ratio",
    "information_ratio",
    "var_95",
    "cvar_95",
    "turnover",
    "trade_count",
    "win_rate",
    "profit_factor",
)


def canonical_evidence_package_v2_bytes(payload: Mapping[str, Any]) -> bytes:
    """Return deterministic UTF-8 JSON bytes and reject non-finite values."""

    if not isinstance(payload, Mapping):
        raise TypeError("evidence package must be a mapping")
    return json.dumps(
        dict(payload),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def read_evidence_package_v2_json(path: str | Path) -> dict[str, Any]:
    """Read strict JSON: UTF-8 only, no duplicate keys or non-finite numbers."""

    evidence_path = Path(path)
    try:
        raw = evidence_path.read_bytes()
    except FileNotFoundError:
        raise ValueError(f"file not found: {evidence_path}") from None
    except OSError as exc:
        raise ValueError(f"failed to read file: {exc}") from exc
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError(f"invalid UTF-8: byte {exc.start}") from exc

    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"invalid JSON: duplicate key: {key}")
            result[key] = value
        return result

    def reject_constant(value: str) -> Any:
        raise ValueError(f"invalid JSON: non-finite number: {value}")

    try:
        payload = json.loads(
            text,
            object_pairs_hook=reject_duplicates,
            parse_constant=reject_constant,
        )
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"invalid JSON: {exc.msg} (line {exc.lineno}, column {exc.colno})"
        ) from exc
    if not isinstance(payload, dict):
        raise ValueError("top-level JSON must be an object")
    return payload


def validate_evidence_package_v2(
    payload: Mapping[str, Any], *, base_dir: str | Path | None = None
) -> tuple[str, ...]:
    """Validate the closed v2 contract without optional runtime dependencies."""

    return _validate_canonical_evidence_package(
        payload, schema_version=STRATEGY_EVIDENCE_PACKAGE_SCHEMA_VERSION, base_dir=base_dir
    )


def _validate_canonical_evidence_package(
    payload: Mapping[str, Any], *, schema_version: str, base_dir: str | Path | None
) -> tuple[str, ...]:
    issues: list[str] = []
    if not isinstance(payload, Mapping):
        return ("top-level evidence package must be an object",)
    _closed_object(payload, "top-level", _TOP_LEVEL_FIELDS, _TOP_LEVEL_FIELDS, issues)

    if payload.get("schema_version") != schema_version:
        issues.append(f"schema_version must equal {schema_version}")
    _non_empty_string(payload.get("evidence_package_id"), "evidence_package_id", issues)
    generated_at = _timezone_datetime(
        payload.get("generated_at"), "generated_at", issues
    )
    if payload.get("requested_stage") not in _LEGACY_ALLOWED_REQUESTED_STAGES:
        issues.append("requested_stage is unsupported")

    strategy = _object(payload.get("strategy"), "strategy", issues)
    if strategy is not None:
        _closed_object(
            strategy,
            "strategy",
            {"profile", "domain", "source_revision"},
            {"profile", "domain", "source_revision"},
            issues,
        )
        _non_empty_string(strategy.get("profile"), "strategy.profile", issues)
        _non_empty_string(strategy.get("domain"), "strategy.domain", issues)
        _source_revision(
            strategy.get("source_revision"), "strategy.source_revision", issues
        )

    input_provenance = _object(
        payload.get("input_provenance"), "input_provenance", issues
    )
    if input_provenance is not None:
        allowed = {
            "source",
            "source_revision",
            "license",
            "usage_scope",
            "range",
            "timestamp",
            "manifest_sha256",
        }
        _closed_object(input_provenance, "input_provenance", allowed, allowed, issues)
        for field in ("source", "source_revision", "license", "usage_scope"):
            _non_empty_string(
                input_provenance.get(field), f"input_provenance.{field}", issues
            )
        input_range = _object(
            input_provenance.get("range"), "input_provenance.range", issues
        )
        if input_range is not None:
            _closed_object(
                input_range,
                "input_provenance.range",
                {"start", "end"},
                {"start", "end"},
                issues,
            )
            start = _calendar_date(
                input_range.get("start"), "input_provenance.range.start", issues
            )
            end = _calendar_date(
                input_range.get("end"), "input_provenance.range.end", issues
            )
            if start is not None and end is not None and start > end:
                issues.append("input_provenance.range boundaries are reversed")
        input_timestamp = _timezone_datetime(
            input_provenance.get("timestamp"), "input_provenance.timestamp", issues
        )
        if (
            generated_at is not None
            and input_timestamp is not None
            and input_timestamp > generated_at
        ):
            issues.append("input_provenance.timestamp cannot be after generated_at")
        _sha256(
            input_provenance.get("manifest_sha256"),
            "input_provenance.manifest_sha256",
            issues,
        )

    artifacts = _validate_artifacts(payload.get("artifacts"), base_dir, issues)
    metrics = _object(payload.get("metrics"), "metrics", issues)
    if metrics is not None:
        _closed_object(
            metrics, "metrics", set(_METRIC_FIELDS), set(_METRIC_FIELDS), issues
        )
        for field in _METRIC_FIELDS:
            if (
                field == "information_coefficient"
                and schema_version == "strategy_evidence_package.v3"
            ):
                _validate_information_coefficient(metrics.get(field), issues)
            elif field == "trade_count":
                _finite_integer(
                    metrics.get(field), f"metrics.{field}", issues, minimum=0
                )
            else:
                _finite_number(metrics.get(field), f"metrics.{field}", issues)
        win_rate = metrics.get("win_rate")
        if _is_finite_number(win_rate) and not 0 <= float(win_rate) <= 1:
            issues.append("metrics.win_rate must be between 0 and 1")

    cost_stress = _validate_cost_stress(payload.get("cost_stress"), issues)
    _validate_risk_assessment(payload.get("risk_assessment"), issues)
    _validate_backtest(
        payload.get("backtest"),
        strategy,
        input_provenance,
        cost_stress,
        issues,
    )

    digests = _object(payload.get("digests"), "digests", issues)
    digest_fields = {
        *_ARTIFACT_DIGEST_FIELDS.values(),
        "evidence_core_sha256",
        "package_sha256",
    }
    if digests is not None:
        _closed_object(digests, "digests", digest_fields, digest_fields, issues)
        for field in sorted(digest_fields):
            _sha256(digests.get(field), f"digests.{field}", issues)
        for artifact_name, digest_field in _ARTIFACT_DIGEST_FIELDS.items():
            artifact = artifacts.get(artifact_name) if artifacts is not None else None
            if isinstance(artifact, Mapping) and digests.get(
                digest_field
            ) != artifact.get("sha256"):
                issues.append(
                    f"digests.{digest_field} must match artifacts.{artifact_name}.sha256"
                )
        if input_provenance is not None and digests.get(
            "data_manifest_sha256"
        ) != input_provenance.get("manifest_sha256"):
            issues.append(
                "input_provenance.manifest_sha256 must match digests.data_manifest_sha256"
            )

    expected_core_sha256: str | None = None
    try:
        core = {field: payload[field] for field in _CORE_FIELDS}
        expected_core_sha256 = hashlib.sha256(
            canonical_evidence_package_v2_bytes(core)
        ).hexdigest()
    except (KeyError, TypeError, ValueError) as exc:
        issues.append(f"evidence core cannot be canonicalized: {exc}")
    if (
        expected_core_sha256 is not None
        and digests is not None
        and digests.get("evidence_core_sha256") != expected_core_sha256
    ):
        issues.append("digests.evidence_core_sha256 mismatch")

    acceptance_ok = _validate_human_acceptance(
        payload.get("human_acceptance"),
        generated_at=generated_at,
        evidence_core_sha256=expected_core_sha256,
        issues=issues,
    )
    _validate_lifecycle_claims(
        payload.get("lifecycle_claims"), acceptance_ok=acceptance_ok, issues=issues
    )

    if digests is not None and _SHA256_RE.fullmatch(
        str(digests.get("package_sha256") or "")
    ):
        try:
            package_projection = copy.deepcopy(dict(payload))
            package_projection["digests"].pop("package_sha256", None)
            expected_package_sha256 = hashlib.sha256(
                canonical_evidence_package_v2_bytes(package_projection)
            ).hexdigest()
            if digests.get("package_sha256") != expected_package_sha256:
                issues.append("digests.package_sha256 mismatch")
        except (TypeError, ValueError) as exc:
            issues.append(f"package cannot be canonicalized: {exc}")

    return tuple(dict.fromkeys(issues))


def validate_strategy_evidence_payload(
    payload: Any, *, base_dir: Path | None = None
) -> list[str]:
    """Dispatch explicit canonical revisions without relaxing the legacy v2 API."""

    if (
        isinstance(payload, Mapping)
        and payload.get("schema_version")
        in SUPPORTED_STRATEGY_EVIDENCE_PACKAGE_SCHEMA_VERSIONS
    ):
        return list(
            _validate_canonical_evidence_package(
                payload, schema_version=payload["schema_version"], base_dir=base_dir
            )
        )
    if (
        isinstance(payload, Mapping)
        and payload.get("schema_version") != "strategy_evidence_package.v1"
        and str(payload.get("schema_version", "")).startswith("strategy_evidence_package.")
    ):
        return ["schema_version is unsupported"]
    return _validate_legacy_payload(payload, base_dir=base_dir)


def validate_strategy_evidence_file(path: str | Path) -> list[str]:
    evidence_path = Path(path)
    try:
        payload = read_evidence_package_v2_json(evidence_path)
    except ValueError as exc:
        return [str(exc)]
    return validate_strategy_evidence_payload(payload, base_dir=evidence_path.parent)


def _validate_backtest(
    value: Any,
    strategy: Mapping[str, Any] | None,
    input_provenance: Mapping[str, Any] | None,
    cost_stress: Mapping[str, Any] | None,
    issues: list[str],
) -> None:
    backtest = _object(value, "backtest", issues)
    if backtest is None:
        return
    allowed = {
        "orchestrator",
        "protocol",
        "calendar",
        "timezone",
        "signal_timing",
        "execution_timing",
        "locked_independent_oos",
        "promotion_run",
    }
    _closed_object(backtest, "backtest", allowed, allowed, issues)
    if backtest.get("orchestrator") != "BacktestOrchestrator":
        issues.append("backtest.orchestrator must equal BacktestOrchestrator")
    if backtest.get("protocol") != "purged_walk_forward.v1":
        issues.append("backtest.protocol must equal purged_walk_forward.v1")
    for field in ("calendar", "timezone", "signal_timing", "execution_timing"):
        _non_empty_string(backtest.get(field), f"backtest.{field}", issues)
    locked = _object(
        backtest.get("locked_independent_oos"),
        "backtest.locked_independent_oos",
        issues,
    )
    if locked is not None:
        fields = {"locked", "independent", "reused_for_selection"}
        _closed_object(
            locked, "backtest.locked_independent_oos", fields, fields, issues
        )
        if locked.get("locked") is not True:
            issues.append("backtest.locked_independent_oos.locked must be true")
        if locked.get("independent") is not True:
            issues.append("backtest.locked_independent_oos.independent must be true")
        if locked.get("reused_for_selection") is not False:
            issues.append(
                "backtest.locked_independent_oos.reused_for_selection must be false"
            )
    run = _object(backtest.get("promotion_run"), "backtest.promotion_run", issues)
    if run is None:
        return
    run_fields = {
        "strategy_profile",
        "domain",
        "folds",
        "fold_results",
        "locked_oos_result",
        "locked_oos_start",
        "locked_oos_end",
        "purge_days",
        "embargo_days",
        "source_revision",
        "cost_model",
    }
    _closed_object(run, "backtest.promotion_run", run_fields, run_fields, issues)
    if strategy is not None:
        if run.get("strategy_profile") != strategy.get("profile"):
            issues.append(
                "backtest.promotion_run.strategy_profile must match strategy.profile"
            )
        if run.get("domain") != strategy.get("domain"):
            issues.append("backtest.promotion_run.domain must match strategy.domain")
        if run.get("source_revision") != strategy.get("source_revision"):
            issues.append(
                "backtest.promotion_run.source_revision must match strategy.source_revision"
            )
    _source_revision(
        run.get("source_revision"), "backtest.promotion_run.source_revision", issues
    )
    purge_days = _finite_integer(
        run.get("purge_days"), "backtest.promotion_run.purge_days", issues, minimum=1
    )
    embargo_days = _finite_integer(
        run.get("embargo_days"),
        "backtest.promotion_run.embargo_days",
        issues,
        minimum=1,
    )
    locked_start = _calendar_date(
        run.get("locked_oos_start"), "backtest.promotion_run.locked_oos_start", issues
    )
    locked_end = _calendar_date(
        run.get("locked_oos_end"), "backtest.promotion_run.locked_oos_end", issues
    )
    if (
        locked_start is not None
        and locked_end is not None
        and locked_end < _add_calendar_months(locked_start, 12)
    ):
        issues.append(
            "backtest.promotion_run locked OOS must span at least 12 calendar months"
        )

    cost_model = _object(
        run.get("cost_model"), "backtest.promotion_run.cost_model", issues
    )
    cost_values: dict[str, float] = {}
    if cost_model is not None:
        cost_fields = {
            "model_id",
            "commission_bps",
            "slippage_bps",
            "market_impact_bps",
        }
        _closed_object(
            cost_model,
            "backtest.promotion_run.cost_model",
            cost_fields,
            cost_fields,
            issues,
        )
        _non_empty_string(
            cost_model.get("model_id"),
            "backtest.promotion_run.cost_model.model_id",
            issues,
        )
        for field in ("commission_bps", "slippage_bps", "market_impact_bps"):
            number = _finite_number(
                cost_model.get(field),
                f"backtest.promotion_run.cost_model.{field}",
                issues,
                minimum=0,
            )
            if number is not None:
                cost_values[field] = number
    if len(cost_values) == 3 and cost_stress is not None:
        scenarios = cost_stress.get("scenarios")
        if isinstance(scenarios, list) and len(scenarios) == 3:
            base_cost = sum(cost_values.values())
            for index, multiplier in enumerate((1, 2, 3)):
                scenario = scenarios[index]
                if isinstance(scenario, Mapping) and _is_finite_number(
                    scenario.get("total_cost_bps")
                ):
                    if not math.isclose(
                        float(scenario["total_cost_bps"]),
                        base_cost * multiplier,
                        rel_tol=0,
                        abs_tol=1e-12,
                    ):
                        issues.append(
                            f"cost_stress.scenarios[{index}].total_cost_bps must match {multiplier}x declared costs"
                        )

    folds = run.get("folds")
    fold_results = run.get("fold_results")
    if not isinstance(folds, list) or len(folds) < 3:
        issues.append(
            "backtest.promotion_run.folds must contain at least three ordered folds"
        )
        folds = []
    if not isinstance(fold_results, list) or len(fold_results) < 3:
        issues.append(
            "backtest.promotion_run.fold_results must contain at least three results"
        )
        fold_results = []
    if len(folds) != len(fold_results):
        issues.append("backtest.promotion_run fold/result counts must match")

    parsed_folds: list[tuple[date, date, date, date]] = []
    previous_test_end: date | None = None
    for index, fold_value in enumerate(folds):
        fold = _object(fold_value, f"backtest.promotion_run.folds[{index}]", issues)
        if fold is None:
            continue
        fold_fields = {"train_start", "train_end", "test_start", "test_end"}
        _closed_object(
            fold,
            f"backtest.promotion_run.folds[{index}]",
            fold_fields,
            fold_fields,
            issues,
        )
        boundaries = tuple(
            _calendar_date(
                fold.get(field),
                f"backtest.promotion_run.folds[{index}].{field}",
                issues,
            )
            for field in ("train_start", "train_end", "test_start", "test_end")
        )
        if any(boundary is None for boundary in boundaries):
            continue
        train_start, train_end, test_start, test_end = boundaries
        assert train_start and train_end and test_start and test_end
        if train_start > train_end or test_start > test_end:
            issues.append(
                f"backtest.promotion_run.folds[{index}] boundaries are reversed"
            )
        if (
            purge_days is not None
            and train_end + timedelta(days=purge_days) >= test_start
        ):
            issues.append(f"backtest.promotion_run.folds[{index}] violates purge")
        if (
            previous_test_end is not None
            and embargo_days is not None
            and previous_test_end + timedelta(days=embargo_days) >= train_start
        ):
            issues.append(
                f"backtest.promotion_run.folds[{index}] violates ordered embargo"
            )
        parsed_folds.append((train_start, train_end, test_start, test_end))
        previous_test_end = test_end
    if (
        previous_test_end is not None
        and locked_start is not None
        and embargo_days is not None
        and previous_test_end + timedelta(days=embargo_days) >= locked_start
    ):
        issues.append("backtest.promotion_run locked OOS overlaps folds or embargo")
    if input_provenance is not None and parsed_folds and locked_end is not None:
        input_range = input_provenance.get("range")
        if isinstance(input_range, Mapping):
            try:
                input_start = date.fromisoformat(str(input_range.get("start")))
                input_end = date.fromisoformat(str(input_range.get("end")))
            except ValueError:
                pass
            else:
                if input_start > parsed_folds[0][0] or input_end < locked_end:
                    issues.append(
                        "input_provenance.range must cover every fold and locked OOS window"
                    )

    for index, result in enumerate(fold_results):
        fold = parsed_folds[index] if index < len(parsed_folds) else None
        _validate_backtest_result(
            result,
            label=f"backtest.promotion_run.fold_results[{index}]",
            strategy=strategy,
            run=run,
            cost_values=cost_values,
            fold_role="test",
            fold=fold,
            locked_start=locked_start,
            locked_end=locked_end,
            issues=issues,
        )
    _validate_backtest_result(
        run.get("locked_oos_result"),
        label="backtest.promotion_run.locked_oos_result",
        strategy=strategy,
        run=run,
        cost_values=cost_values,
        fold_role="locked_oos",
        fold=(None, None, locked_start, locked_end)
        if locked_start is not None and locked_end is not None
        else None,
        locked_start=locked_start,
        locked_end=locked_end,
        issues=issues,
    )


def _validate_legacy_payload(payload: Any, *, base_dir: Path | None) -> list[str]:
    issues: list[str] = []
    if not isinstance(payload, dict):
        return ["top-level JSON must be an object"]
    required = (
        "schema_version",
        "profile",
        "market",
        "requested_stage",
        "generated_at",
        "evidence_package_id",
        "artifacts",
        "validation",
        "risk",
        "kelly_readiness",
        "ai_optimization",
    )
    for field in required:
        if field not in payload:
            issues.append(f"missing required field: {field}")
    for field in ("schema_version", "profile", "market", "evidence_package_id"):
        _legacy_non_empty(payload, field, issues)
    requested_stage = payload.get("requested_stage")
    if not isinstance(requested_stage, str) or not requested_stage.strip():
        issues.append("requested_stage must be a non-empty string")
    elif requested_stage not in _LEGACY_ALLOWED_REQUESTED_STAGES:
        issues.append(f"unsupported requested_stage: {requested_stage!r}")
    generated_at = payload.get("generated_at")
    if not isinstance(generated_at, str) or not generated_at.strip():
        issues.append("generated_at must be a non-empty string")
    elif _parse_legacy_datetime(generated_at) is None:
        issues.append(f"generated_at is not a valid date-time: {generated_at!r}")
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, dict):
        issues.append("artifacts must be an object")
    else:
        for name in _LEGACY_ARTIFACTS:
            artifact = artifacts.get(name)
            if not isinstance(artifact, dict):
                issues.append(f"artifacts.{name} must be an object")
                continue
            _legacy_non_empty(artifact, "path", issues, prefix=f"artifacts.{name}")
            sha = artifact.get("sha256")
            if not isinstance(sha, str) or not re.fullmatch(r"[A-Fa-f0-9]{64}", sha):
                issues.append(
                    f"artifacts.{name}.sha256 must be a 64-character hex string"
                )
            elif base_dir is not None:
                _legacy_artifact_file(name, artifact, sha, base_dir, issues)
    validation = payload.get("validation")
    if not isinstance(validation, dict):
        issues.append("validation must be an object")
    else:
        for flag in ("oos_passed", "overfit_report_present"):
            if not isinstance(validation.get(flag), bool):
                issues.append(f"validation.{flag} must be a boolean")
            if (
                requested_stage in {"live_candidate", "live_enabled", "runtime_enabled"}
                and validation.get(flag) is not True
            ):
                issues.append(f"{requested_stage} requires validation.{flag}=true")
    risk = payload.get("risk")
    if not isinstance(risk, dict):
        issues.append("risk must be an object")
    else:
        metrics = risk.get("metrics")
        if not isinstance(metrics, dict):
            issues.append("risk.metrics must be an object")
        else:
            for field in _LEGACY_METRICS:
                value = metrics.get(field)
                if field == "trade_count":
                    if not _is_integer(value):
                        issues.append("risk.metrics.trade_count must be an integer")
                    elif value < 0:
                        issues.append("risk.metrics.trade_count must be >= 0")
                elif not _is_finite_number(value):
                    issues.append(f"risk.metrics.{field} must be a number")
            if (
                _is_finite_number(metrics.get("win_rate"))
                and not 0 <= metrics["win_rate"] <= 1
            ):
                issues.append("risk.metrics.win_rate must be between 0 and 1")
        benchmark = risk.get("benchmark")
        if not isinstance(benchmark, dict):
            issues.append("risk.benchmark must be an object")
        else:
            _legacy_non_empty(benchmark, "name", issues, prefix="risk.benchmark")
            for field in ("alpha", "beta"):
                if not _is_finite_number(benchmark.get(field)):
                    issues.append(f"risk.benchmark.{field} must be a number")
        cost = risk.get("cost_stress")
        if not isinstance(cost, dict):
            issues.append("risk.cost_stress must be an object")
        else:
            for field in ("slippage_bps", "commission_bps"):
                if not _is_finite_number(cost.get(field)):
                    issues.append(f"risk.cost_stress.{field} must be a number")
            if not isinstance(cost.get("passed"), bool):
                issues.append("risk.cost_stress.passed must be a boolean")
        oos = risk.get("oos")
        if not isinstance(oos, dict):
            issues.append("risk.oos must be an object")
        else:
            for field in ("window_start", "window_end"):
                _legacy_non_empty(oos, field, issues, prefix="risk.oos")
            if not isinstance(oos.get("locked"), bool):
                issues.append("risk.oos.locked must be a boolean")
    kelly = payload.get("kelly_readiness")
    if not isinstance(kelly, dict):
        issues.append("kelly_readiness must be an object")
    else:
        if kelly.get("level") not in _LEGACY_KELLY_LEVELS:
            issues.append("kelly_readiness.level must be one of K0, K1, K2, K3, K4")
        if kelly.get("full_kelly_allowed") is not False:
            issues.append("kelly_readiness.full_kelly_allowed must be false")
    if not isinstance(payload.get("ai_optimization"), dict):
        issues.append("ai_optimization must be an object")
    return issues


def _legacy_artifact_file(
    name: str,
    artifact: Mapping[str, Any],
    expected_sha256: str,
    base_dir: Path,
    issues: list[str],
) -> None:
    raw_path = str(artifact.get("path") or "").strip()
    label = f"artifacts.{name}"
    if not raw_path:
        return
    if not _valid_artifact_path(raw_path):
        if Path(raw_path).is_absolute():
            issues.append(f"{label}.path must be repo-relative, got absolute path")
        else:
            issues.append(
                f"{label}.path must stay within the evidence package directory"
            )
        return
    root = base_dir.resolve()
    resolved = (root / raw_path).resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError:
        issues.append(f"{label}.path must stay within the evidence package directory")
        return
    if not resolved.is_file():
        issues.append(f"{label}.path does not exist: {raw_path}")
        return
    actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
    if actual.lower() != expected_sha256.lower():
        issues.append(
            f"{label}.sha256 mismatch: expected {expected_sha256.lower()}, got {actual.lower()}"
        )
