"""Pure parsing, validation, formatting, and serialization helpers for performance data.

Extracted from :mod:`quant_platform_kit.strategy_lifecycle.performance_store`.
This module never imports ``performance_store``; callers import these names
through that module, which re-exports every symbol defined here.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import date
from typing import Any

from quant_platform_kit.strategy_lifecycle.contracts import (
    INTERVAL_SNAPSHOT_SCHEMA_VERSION,
    BacktestResult,
    BacktestValidationIdentity,
    DriftDimension,
    DriftResult,
    DriftStatus,
    OptimizationProposal,
    ResearchDailyLedger,
    ResearchLedgerDay,
    ResearchLedgerEvent,
    ResearchPositionMark,
    ResearchTrialRecord,
    ResearchTrialStatus,
    StrategyPerformanceSnapshot,
    UpdateLogEntry,
    UpdateStage,
    WindowPerformance,
    normalize_interval_return_coverage,
)

SCHEMA_VERSION = "strategy_lifecycle.v1"


# ── Deserialization helpers ──────────────────────────────────────────


def _observation_date(data: Mapping[str, Any]) -> date | None:
    # Retain otherwise valid risk evidence without inventing a current date.
    try:
        return date.fromisoformat(str(data["as_of"]))
    except (KeyError, TypeError, ValueError):
        return None


def _optional_int(value: Any) -> int | None:
    return int(value) if value is not None else None


def _snapshot_from_dict(data: Mapping[str, Any]) -> StrategyPerformanceSnapshot | None:
    try:
        coverage = None
        version = data.get("schema_version")
        if version == INTERVAL_SNAPSHOT_SCHEMA_VERSION:
            if set(data) != {"schema_version", "snapshot", "interval_return_coverage"}:
                return None
            coverage = normalize_interval_return_coverage(data["interval_return_coverage"])
            if coverage["coverage_status"] == "unavailable" or not isinstance(data["snapshot"], Mapping):
                return None
            data = data["snapshot"]
            expected = {"strategy_profile", "domain", "platform", "as_of", "windows", "latest_return",
                        "benchmark_symbol", "drift_score", "drift_status", "data_freshness_days",
                        "source_artifact_path", "computed_at", "source_revision", "cost_model", "observation_status"}
            if (set(data) != expected or not data.get("strategy_profile") or not data.get("domain")
                    or _observation_date(data) is None
                    or "interval_return_coverage" in data or "schema_version" in data):
                return None
        elif version not in (None, SCHEMA_VERSION) or "interval_return_coverage" in data:
            return None

        windows_raw = data.get("windows", {})
        windows: dict[int, WindowPerformance] = {}
        for k, v in (windows_raw or {}).items():
            if not isinstance(v, Mapping):
                continue
            windows[int(k)] = WindowPerformance(
                window_name=str(v.get("window_name", "")),
                window_days=int(v.get("window_days", 0)),
                start_date=date.fromisoformat(str(v.get("start_date", ""))) if v.get("start_date") else date.today(),
                end_date=date.fromisoformat(str(v.get("end_date", ""))) if v.get("end_date") else date.today(),
                observation_count=int(v.get("observation_count", 0)),
                total_return=float(v.get("total_return", 0)),
                cagr=float(v.get("cagr", 0)),
                volatility=float(v.get("volatility", 0)),
                sharpe_ratio=float(v.get("sharpe_ratio", 0)),
                sortino_ratio=float(v.get("sortino_ratio", 0)),
                calmar_ratio=float(v.get("calmar_ratio", 0)),
                max_drawdown=float(v.get("max_drawdown", 0)),
                win_rate=float(v.get("win_rate", 0)),
                profit_factor=v.get("profit_factor"),
                benchmark_symbol=str(v.get("benchmark_symbol", "")),
                benchmark_return=float(v.get("benchmark_return")) if v.get("benchmark_return") is not None else None,
                benchmark_cagr=float(v.get("benchmark_cagr")) if v.get("benchmark_cagr") is not None else None,
                benchmark_max_drawdown=float(v.get("benchmark_max_drawdown")) if v.get("benchmark_max_drawdown") is not None else None,
                excess_cagr=float(v.get("excess_cagr")) if v.get("excess_cagr") is not None else None,
                alpha=float(v.get("alpha")) if v.get("alpha") is not None else None,
                information_ratio=float(v.get("information_ratio")) if v.get("information_ratio") is not None else None,
                calendar_id=str(v.get("calendar_id", "") or ""),
                periods_per_year=float(v["periods_per_year"]) if v.get("periods_per_year") is not None else 252.0,
                metric_semantics_version=str(v.get("metric_semantics_version", "") or ""),
                daily_win_rate_ex_zero=(float(v["daily_win_rate_ex_zero"])
                                        if v.get("daily_win_rate_ex_zero") is not None else None),
                zero_return_days=_optional_int(v.get("zero_return_days")),
                volatility_ddof=int(v.get("volatility_ddof") or 0),
                benchmark_aligned_days=_optional_int(v.get("benchmark_aligned_days")),
                benchmark_dropped_strategy_days=_optional_int(v.get("benchmark_dropped_strategy_days")),
                benchmark_dropped_benchmark_days=_optional_int(v.get("benchmark_dropped_benchmark_days")),
            )
        return StrategyPerformanceSnapshot(
            strategy_profile=str(data.get("strategy_profile", "")),
            domain=str(data.get("domain", "")),
            platform=str(data.get("platform", "")),
            as_of=_observation_date(data),
            windows=windows,
            latest_return=float(data["latest_return"]) if data.get("latest_return") is not None else None,
            benchmark_symbol=str(data.get("benchmark_symbol", "")),
            drift_score=float(data["drift_score"]) if data.get("drift_score") is not None else None,
            drift_status=(None if coverage is not None and data.get("drift_status") is None
                          else str(data.get("drift_status", ""))),
            data_freshness_days=int(data.get("data_freshness_days", 0)),
            source_artifact_path=str(data.get("source_artifact_path", "")),
            computed_at=str(data.get("computed_at", "")),
            source_revision=data.get("source_revision") if isinstance(data.get("source_revision"), str) else "",
            cost_model=data.get("cost_model") if isinstance(data.get("cost_model"), str) else "",
            observation_status=str(data.get("observation_status", "") or ""),
            interval_return_coverage=coverage,
        )
    except Exception:
        return None


def _drift_from_dict(data: Mapping[str, Any]) -> DriftResult | None:
    try:
        dimensions_raw = data.get("dimensions", {})
        dimensions: dict[str, DriftDimension] = {}
        for k, v in (dimensions_raw or {}).items():
            if not isinstance(v, Mapping):
                continue
            dimensions[k] = DriftDimension(
                metric_name=str(v.get("metric_name", k)),
                actual=float(v.get("actual", 0)),
                expected=float(v.get("expected", 0)),
                deviation=float(v.get("deviation", 0)),
                deviation_pct=float(v.get("deviation_pct", 0)),
                threshold=float(v.get("threshold", 0)),
                breached=bool(v.get("breached", False)),
            )
        return DriftResult(
            strategy_profile=str(data.get("strategy_profile", "")),
            domain=str(data.get("domain", "")),
            as_of=_observation_date(data),
            source_revision=data.get("source_revision") if isinstance(data.get("source_revision"), str) else "",
            drift_score=float(data.get("drift_score", 0)),
            status=DriftStatus(str(data.get("status", "healthy"))),
            dimensions=dimensions,
            previous_status=DriftStatus(str(data["previous_status"])) if data.get("previous_status") else None,
            baseline_param_set_id=str(data["baseline_param_set_id"]) if data.get("baseline_param_set_id") else None,
            baseline_available=bool(data.get("baseline_available", True)),
            baseline_param_version=(
                int(data["baseline_param_version"])
                if data.get("baseline_param_version") is not None
                else None
            ),
            baseline_artifact_id=(
                str(data["baseline_artifact_id"])
                if data.get("baseline_artifact_id")
                else None
            ),
            reason=str(data.get("reason", "") or ""),
        )
    except Exception:
        return None


def _finite_nonnegative_number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("cost_inputs")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("cost_inputs")
    return number


def _cost_inputs_from_payload(data: Mapping[str, Any]) -> dict[str, float]:
    if "cost_inputs" not in data:
        return {}
    raw = data["cost_inputs"]
    if not isinstance(raw, Mapping):
        raise ValueError("cost_inputs")
    parsed: dict[str, float] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key:
            raise ValueError("cost_inputs")
        parsed[key] = _finite_nonnegative_number(value)
    return parsed


def _stored_text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("validation_identity")
    return value


def _optional_stored_date(value: object) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError("validation_identity")
    return date.fromisoformat(value)


def _required_stored_date(value: object) -> date:
    if not isinstance(value, str) or not value:
        raise ValueError("validation_identity")
    return date.fromisoformat(value)


def _positive_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("validation_identity")
    return value


def _validation_identity_from_payload(data: Mapping[str, Any]) -> BacktestValidationIdentity | None:
    if "validation_identity" not in data or data["validation_identity"] is None:
        return None
    raw = data["validation_identity"]
    if not isinstance(raw, Mapping):
        raise ValueError("validation_identity")
    required = (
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
    )
    if any(name not in raw for name in required):
        raise ValueError("validation_identity")
    return BacktestValidationIdentity(
        protocol=_stored_text(raw["protocol"]),
        fold_id=_stored_text(raw["fold_id"]),
        fold_role=_stored_text(raw["fold_role"]),
        train_start=_optional_stored_date(raw["train_start"]),
        train_end=_optional_stored_date(raw["train_end"]),
        test_start=_required_stored_date(raw["test_start"]),
        test_end=_required_stored_date(raw["test_end"]),
        locked_oos_start=_required_stored_date(raw["locked_oos_start"]),
        locked_oos_end=_required_stored_date(raw["locked_oos_end"]),
        purge_days=_positive_int(raw["purge_days"]),
        embargo_days=_positive_int(raw["embargo_days"]),
    )


def _backtest_from_dict(data: Mapping[str, Any]) -> BacktestResult | None:
    try:
        return BacktestResult(
            strategy_profile=str(data.get("strategy_profile", "")),
            domain=str(data.get("domain", "")),
            param_set_id=str(data.get("param_set_id", "")),
            params=dict(data.get("params", {})),
            param_version=int(data.get("param_version", 1)),
            sharpe_ratio=float(data["sharpe_ratio"]) if data.get("sharpe_ratio") is not None else None,
            calmar_ratio=float(data["calmar_ratio"]) if data.get("calmar_ratio") is not None else None,
            sortino_ratio=float(data["sortino_ratio"]) if data.get("sortino_ratio") is not None else None,
            max_drawdown=float(data["max_drawdown"]) if data.get("max_drawdown") is not None else None,
            cagr=float(data["cagr"]) if data.get("cagr") is not None else None,
            volatility=float(data["volatility"]) if data.get("volatility") is not None else None,
            win_rate=float(data["win_rate"]) if data.get("win_rate") is not None else None,
            total_return=float(data["total_return"]) if data.get("total_return") is not None else None,
            start_date=date.fromisoformat(str(data["start_date"])) if data.get("start_date") else None,
            end_date=date.fromisoformat(str(data["end_date"])) if data.get("end_date") else None,
            observation_count=int(data.get("observation_count", 0)),
            benchmark_symbol=str(data.get("benchmark_symbol", "")),
            benchmark_cagr=float(data["benchmark_cagr"]) if data.get("benchmark_cagr") is not None else None,
            benchmark_max_drawdown=(
                float(data["benchmark_max_drawdown"]) if data.get("benchmark_max_drawdown") is not None else None
            ),
            excess_cagr=float(data["excess_cagr"]) if data.get("excess_cagr") is not None else None,
            oos_sharpe=float(data["oos_sharpe"]) if data.get("oos_sharpe") is not None else None,
            oos_calmar=float(data["oos_calmar"]) if data.get("oos_calmar") is not None else None,
            oos_max_drawdown=float(data["oos_max_drawdown"]) if data.get("oos_max_drawdown") is not None else None,
            walk_forward_stability=(
                float(data["walk_forward_stability"]) if data.get("walk_forward_stability") is not None else None
            ),
            run_id=str(data.get("run_id", "")),
            run_duration_seconds=float(data.get("run_duration_seconds", 0.0) or 0.0),
            source_script=str(data.get("source_script", "")),
            computed_at=str(data.get("computed_at", "")),
            source_revision=data.get("source_revision") if isinstance(data.get("source_revision"), str) else "",
            cost_model=data.get("cost_model") if isinstance(data.get("cost_model"), str) else "",
            validation_identity=_validation_identity_from_payload(data),
            cost_inputs=_cost_inputs_from_payload(data),
            periods_per_year=(
                float(data["periods_per_year"]) if data.get("periods_per_year") is not None else None
            ),
            calendar_id=str(data.get("calendar_id", "") or ""),
        )
    except Exception:
        return None


def _backtest_sort_key(result: BacktestResult, key: str) -> tuple[str, int, str]:
    computed_at = str(result.computed_at or "")
    return (computed_at, int(result.param_version or 0), str(key))


def _is_baseline_backtest(result: BacktestResult) -> bool:
    marker = str(result.param_set_id or "").strip().lower()
    return "_baseline" in marker or marker.startswith("baseline")


def _proposal_from_dict(data: Mapping[str, Any]) -> OptimizationProposal | None:
    try:
        current_metrics = _backtest_from_dict(data["current_metrics"]) if isinstance(data.get("current_metrics"), Mapping) else None
        proposed_metrics = _backtest_from_dict(data["proposed_metrics"]) if isinstance(data.get("proposed_metrics"), Mapping) else None
        return OptimizationProposal(
            strategy_profile=str(data.get("strategy_profile", "")),
            domain=str(data.get("domain", "")),
            current_params=dict(data.get("current_params", {})),
            current_metrics=current_metrics,
            proposed_params=dict(data.get("proposed_params", {})),
            proposed_metrics=proposed_metrics,
            improvement_score=float(data.get("improvement_score", 0)),
            confidence=float(data.get("confidence", 0)),
            recommendation=str(data.get("recommendation", "")),
            optimization_method=str(data.get("optimization_method", "")),
            computed_at=str(data.get("computed_at", "")),
        )
    except Exception:
        return None


def _audit_from_dict(data: Mapping[str, Any]) -> UpdateLogEntry | None:
    try:
        return UpdateLogEntry(
            strategy_profile=str(data.get("strategy_profile", "")),
            domain=str(data.get("domain", "")),
            entry_id=str(data.get("entry_id", "")),
            stage=UpdateStage(str(data.get("stage", "optimized"))),
            timestamp=str(data.get("timestamp", "")),
            operator=str(data.get("operator", "")),
            reason=str(data.get("reason", "")),
        )
    except Exception:
        return None



def _research_payload(record: ResearchTrialRecord | ResearchDailyLedger) -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, **record.to_dict()}


def _research_object(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    try:
        data = json.loads(text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _research_same_text(current: str, expected: str, *, ledger: bool) -> None:
    if current == expected:
        return
    code = "research_ledger_malformed" if ledger else "research_trial_malformed"
    parsed = (
        _research_ledger_from_dict(_research_object(current))
        if ledger
        else _research_trial_from_dict(_research_object(current))
    )
    if parsed is None:
        raise ValueError(code)
    raise ValueError("research_trial_conflict")


def _research_date(value: object) -> date:
    if not isinstance(value, str) or not value:
        raise ValueError("window")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("window")
    return parsed


_POSITION_FIELDS = frozenset({"symbol", "quantity", "valuation"})
_OPTION_POSITION_FIELDS = _POSITION_FIELDS | {
    "option_underlying", "option_right", "option_strike", "option_expiration", "option_multiplier",
    "option_premium_cashflow",
}
_DAY_FIELDS = frozenset({"session_date", "cash", "positions", "trade_net_cashflow", "fees", "nav", "daily_return"})
_DAY_OPTIONAL_FIELDS = _DAY_FIELDS | {
    "income_cashflow", "external_cashflow", "dividend_receivable", "declared_event_ids", "events",
    "restricted_cash", "option_settlement_cashflow", "equity_trade_cashflow",
    "equity_trade_quantities", "equity_trade_phase",
}
_LEDGER_FIELDS = frozenset({
    "schema_version", "trial_id", "domain", "strategy_profile", "run_id", "param_version",
    "input_id", "calendar_id", "periods_per_year", "cost_source", "cost_inputs",
    "initial_session_date", "initial_nav", "initial_cash", "initial_positions", "days", "synthetic",
})
_LEDGER_COLLATERAL_FIELDS = _LEDGER_FIELDS | {"initial_restricted_cash"}
_TRIAL_FIELDS = frozenset({
    "schema_version", "trial_id", "domain", "strategy_profile", "status", "candidate_config_id",
    "actual_params", "param_set_id", "source_revision", "input_id", "window_start", "window_end",
    "calendar_id", "periods_per_year", "cost_source", "cost_inputs", "reason_code", "synthetic",
    "run_id", "param_version",
})
_TRIAL_IDENTITY_FIELDS = _TRIAL_FIELDS | {"research_identity"}


def _research_positions(value: object) -> tuple[ResearchPositionMark, ...]:
    if not isinstance(value, list):
        raise ValueError("position_mark")
    marks: list[ResearchPositionMark] = []
    for item in value:
        if not isinstance(item, dict) or frozenset(item) not in {_POSITION_FIELDS, _OPTION_POSITION_FIELDS}:
            raise ValueError("position_mark")
        parsed = dict(item)
        if "option_expiration" in parsed:
            parsed["option_expiration"] = _research_date(parsed["option_expiration"])
        marks.append(ResearchPositionMark(**parsed))
    return tuple(marks)


def _research_days(value: object) -> tuple[ResearchLedgerDay, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("ledger_dates")
    days: list[ResearchLedgerDay] = []
    for item in value:
        if (
            not isinstance(item, dict)
            or not _DAY_FIELDS.issubset(item)
            or not frozenset(item).issubset(_DAY_OPTIONAL_FIELDS)
        ):
            raise ValueError("ledger_dates")
        parsed_events = []
        for event in item.get("events", []):
            if not isinstance(event, dict):
                raise ValueError("ledger_event")
            event_type = event.get("event_type")
            event_fields = {
                "split": {"event_id", "event_type", "symbol", "ratio"},
                "dividend_accrual": {"event_id", "event_type", "symbol", "per_share"},
                "dividend_payment": {"event_id", "event_type", "symbol", "amount", "reference_event_id"},
                "option_trade": {"event_id", "event_type", "symbol", "amount"},
                "option_settlement": {"event_id", "event_type", "symbol", "settlement_price"},
                "collateral_change": {"event_id", "event_type", "symbol", "amount"},
            }.get(event_type)
            if event_fields is None or frozenset(event) != event_fields:
                raise ValueError("ledger_event_fields")
            parsed_events.append(ResearchLedgerEvent(**event))
        days.append(ResearchLedgerDay(
            session_date=_research_date(item["session_date"]),
            cash=item["cash"],
            positions=_research_positions(item["positions"]),
            trade_net_cashflow=item["trade_net_cashflow"],
            fees=item["fees"],
            nav=item["nav"],
            daily_return=item["daily_return"],
            income_cashflow=item.get("income_cashflow", 0.0),
            external_cashflow=item.get("external_cashflow", 0.0),
            dividend_receivable=item.get("dividend_receivable", 0.0),
            declared_event_ids=item.get("declared_event_ids"),
            events=tuple(parsed_events),
            restricted_cash=item.get("restricted_cash", 0.0),
            option_settlement_cashflow=item.get("option_settlement_cashflow", 0.0),
            equity_trade_cashflow=item.get("equity_trade_cashflow"),
            equity_trade_quantities=item.get("equity_trade_quantities"),
            equity_trade_phase=item.get("equity_trade_phase"),
        ))
    return tuple(days)


def _research_ledger_from_dict(data: Mapping[str, Any] | None) -> ResearchDailyLedger | None:
    if (
        not isinstance(data, dict)
        or frozenset(data) not in {_LEDGER_FIELDS, _LEDGER_COLLATERAL_FIELDS}
        or data.get("schema_version") != SCHEMA_VERSION
    ):
        return None
    try:
        return ResearchDailyLedger(
            trial_id=data["trial_id"],
            domain=data["domain"],
            strategy_profile=data["strategy_profile"],
            run_id=data["run_id"],
            param_version=data["param_version"],
            input_id=data["input_id"],
            calendar_id=data["calendar_id"],
            periods_per_year=data["periods_per_year"],
            cost_source=data["cost_source"],
            cost_inputs=data["cost_inputs"],
            initial_session_date=_research_date(data["initial_session_date"]),
            initial_nav=data["initial_nav"],
            initial_cash=data["initial_cash"],
            initial_positions=_research_positions(data["initial_positions"]),
            days=_research_days(data["days"]),
            synthetic=data["synthetic"],
            initial_restricted_cash=data.get("initial_restricted_cash", 0.0),
        )
    except Exception:
        return None


def _research_trial_from_dict(data: Mapping[str, Any] | None) -> ResearchTrialRecord | None:
    if (
        not isinstance(data, dict)
        or frozenset(data) not in {_TRIAL_FIELDS, _TRIAL_IDENTITY_FIELDS}
        or data.get("schema_version") != SCHEMA_VERSION
    ):
        return None
    try:
        return ResearchTrialRecord(
            trial_id=data["trial_id"],
            domain=data["domain"],
            strategy_profile=data["strategy_profile"],
            status=data["status"],
            candidate_config_id=data["candidate_config_id"],
            actual_params=data["actual_params"],
            param_set_id=data["param_set_id"],
            source_revision=data["source_revision"],
            input_id=data["input_id"],
            window_start=_research_date(data["window_start"]),
            window_end=_research_date(data["window_end"]),
            calendar_id=data["calendar_id"],
            periods_per_year=data["periods_per_year"],
            cost_source=data["cost_source"],
            cost_inputs=data["cost_inputs"],
            reason_code=data["reason_code"],
            synthetic=data["synthetic"],
            run_id=data["run_id"],
            param_version=data["param_version"],
            research_identity=data.get("research_identity"),
        )
    except Exception:
        return None


def _research_trial_continues(started: ResearchTrialRecord, terminal: ResearchTrialRecord) -> bool:
    if started.status is not ResearchTrialStatus.STARTED or terminal.status is ResearchTrialStatus.STARTED:
        return False
    if (
        started.trial_id != terminal.trial_id
        or started.domain != terminal.domain
        or started.strategy_profile != terminal.strategy_profile
        or started.candidate_config_id != terminal.candidate_config_id
        or started.input_id != terminal.input_id
        or started.window_start != terminal.window_start
        or started.window_end != terminal.window_end
        or started.calendar_id != terminal.calendar_id
        or started.periods_per_year != terminal.periods_per_year
        or started.synthetic is not terminal.synthetic
        or not _research_json_mapping_equal(started.research_identity, terminal.research_identity)
    ):
        return False
    if started.actual_params is not None and not _research_json_mapping_equal(
        started.actual_params, terminal.actual_params
    ):
        return False
    if started.param_set_id is not None and started.param_set_id != terminal.param_set_id:
        return False
    if started.source_revision is not None and started.source_revision != terminal.source_revision:
        return False
    if started.cost_source is not None and started.cost_source != terminal.cost_source:
        return False
    if started.cost_inputs and dict(started.cost_inputs) != dict(terminal.cost_inputs):
        return False
    return True


def _research_json_mapping_equal(left: Mapping[str, Any] | None, right: Mapping[str, Any] | None) -> bool:
    try:
        return json.dumps(left, sort_keys=True, separators=(",", ":"), allow_nan=False) == json.dumps(
            right, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError):
        return False


def _research_result_matches(result: BacktestResult, trial: ResearchTrialRecord, ledger: ResearchDailyLedger) -> bool:
    if trial.actual_params is None or not trial.param_set_id or not trial.source_revision:
        return False
    result_params = dict(result.params)
    if trial.research_identity is None:
        if "research_identity" in result_params:
            return False
    else:
        result_identity = result_params.pop("research_identity", None)
        if not isinstance(result_identity, Mapping) or not _research_json_mapping_equal(
            result_identity, trial.research_identity
        ):
            return False
    return (
        _research_json_mapping_equal(result_params, trial.actual_params)
        and result.param_set_id == trial.param_set_id
        and result.source_revision == trial.source_revision
        and result.run_id == trial.run_id
        and result.param_version == trial.param_version
        and result.domain == trial.domain
        and result.strategy_profile == trial.strategy_profile
        and result.start_date == trial.window_start
        and result.end_date == trial.window_end
        and result.calendar_id == trial.calendar_id
        and result.periods_per_year == trial.periods_per_year
        and result.cost_model == trial.cost_source
        and dict(result.cost_inputs) == dict(trial.cost_inputs)
        and result.observation_count == ledger.observation_count
        and result.total_return == ledger.total_return
        and ledger.trial_id == trial.trial_id
        and ledger.run_id == trial.run_id
        and ledger.param_version == trial.param_version
        and ledger.domain == trial.domain
        and ledger.strategy_profile == trial.strategy_profile
        and ledger.input_id == trial.input_id
        and ledger.calendar_id == trial.calendar_id
        and ledger.periods_per_year == trial.periods_per_year
        and ledger.cost_source == trial.cost_source
        and dict(ledger.cost_inputs) == dict(trial.cost_inputs)
        and ledger.window_start == trial.window_start
        and ledger.window_end == trial.window_end
        and ledger.synthetic is trial.synthetic
    )
