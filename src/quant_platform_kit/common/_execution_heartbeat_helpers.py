"""Pure policy helpers for the shared execution-report heartbeat runner.

No broker, network or cloud-SDK import lives here.  The runner injects every
I/O boundary, so one policy serves all broker heartbeat scripts without cycles.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from quant_platform_kit.common.execution_heartbeat_io import (
    base_report_uris,
    parse_timestamp,
    payload_account_scope,
    payload_matches,
    payload_service_name,
    report_errors,
    report_execution_status,
    report_globs,
    report_notification_failure,
    report_status,
    split_values,
)
from quant_platform_kit.common.runtime_heartbeat_policy import match_payload_target

DEFAULT_ACCEPT_STATUSES = frozenset({"ok", "skipped", "success", "completed", "no_action"})
DEFAULT_REJECT_STATUSES = frozenset({"error", "failed", "failure", "cancelled", "canceled", "timed_out"})
DEFAULT_ACCEPT_STAGES = frozenset(
    "DRY_RUN_COMPLETED FUNDING_BLOCKED NO_ACTION ORDERS_PLANNED PARTIAL_SUBMITTED RECONCILED SUBMITTED COMPLETED".split())
DEFAULT_REJECT_STAGES = frozenset({"ERROR", "EXECUTION_BLOCKED", "FAILED", "FAILURE"})
DEFAULT_REJECT_EXECUTION_STATUSES = frozenset({"error", "failed", "failure"})
EXPECTED_GUARD_PREFIXES = ("pending_orders_detected:", "same_day_fills_detected:", "same_day_execution_locked:")
REPORTABLE_EXECUTION_BACKENDS = frozenset({"gateway", "quantconnect"})
QUIET_EXECUTION_STATUSES = frozenset(
    "no_op no_action completed dry_run_completed executed submitted broker_acknowledged partially_filled pending".split())
QUIET_ACCEPT_STATUSES = frozenset({"ok", "success", "completed", "no_action", "skipped"})
QUIET_SCOPE_STATUSES = frozenset({"ok", "success", "completed", "no_action", "skipped"})
QUIET_RECEIPT_OUTCOMES = frozenset({"not_due", "no_action", "no_signal", "no_rebalance"})
RECEIPT_PLATFORM_ALIASES = {"interactive_brokers": "ibkr", "charles_schwab": "schwab"}
ORDER_COUNT_KEYS = ("orders_submitted_count", "orders_pending_count", "orders_filled_count",
                    "orders_partially_filled_count")
ORDER_ACTIVITY_KEYS = (
    "orders_submitted submitted_orders orders_pending orders_filled orders_partially_filled "
    "option_orders_submitted option_orders_pending option_orders_filled "
    "option_orders_partially_filled").split()


@dataclass(frozen=True)
class ReportPolicy:
    """Status, stage and execution-gate settings for one heartbeat profile."""

    accept_statuses: frozenset[str] = DEFAULT_ACCEPT_STATUSES
    reject_statuses: frozenset[str] = DEFAULT_REJECT_STATUSES
    accept_stages: frozenset[str] = DEFAULT_ACCEPT_STAGES
    reject_stages: frozenset[str] = DEFAULT_REJECT_STAGES
    allow_errors: bool = False
    require_status: bool = False
    execution_gate: str = "guard_aware"  # guard_aware | strict
    execution_gate_first: bool = False
    guard_prefixes: tuple[str, ...] = EXPECTED_GUARD_PREFIXES
    allow_empty_payload: bool = False

    def __post_init__(self) -> None:
        if self.execution_gate not in {"guard_aware", "strict"}:
            raise ValueError("execution_gate must be 'guard_aware' or 'strict'")
        object.__setattr__(self, "accept_statuses", frozenset(v.lower() for v in self.accept_statuses))
        object.__setattr__(self, "reject_statuses", frozenset(v.lower() for v in self.reject_statuses))
        object.__setattr__(self, "accept_stages", frozenset(v.upper() for v in self.accept_stages))
        object.__setattr__(self, "reject_stages", frozenset(v.upper() for v in self.reject_stages))


def report_stage(payload: Mapping[str, Any]) -> str:
    summary = payload.get("summary")
    return str(payload.get("stage") or (summary.get("stage") if isinstance(summary, Mapping) else None) or "").strip()


def report_no_op_reason(payload: Mapping[str, Any]) -> str:
    summary = payload.get("summary")
    nested = summary.get("no_op_reason") if isinstance(summary, Mapping) else None
    return str(payload.get("no_op_reason") or nested or "").strip()


def is_expected_execution_guard(
    execution_status: str, no_op_reason: str, prefixes: Sequence[str] = EXPECTED_GUARD_PREFIXES
) -> bool:
    """An expected guard block still proves the runtime ran; a bare block does not."""
    return execution_status.lower() == "blocked" and no_op_reason.lower().startswith(tuple(prefixes))


def report_execution_backend(payload: Mapping[str, Any]) -> str:
    backend = payload.get("execution_backend")
    if isinstance(backend, str) and backend in REPORTABLE_EXECUTION_BACKENDS:
        return backend
    return "unknown"


def _execution_gate(payload: Mapping[str, Any], policy: ReportPolicy) -> str:
    if policy.execution_gate == "guard_aware":
        execution_status = report_execution_status(payload)
        key = execution_status.lower()
        if key in DEFAULT_REJECT_EXECUTION_STATUSES:
            return f"rejected execution_status={execution_status}"
        if key == "blocked" and not is_expected_execution_guard(
                execution_status, report_no_op_reason(payload), policy.guard_prefixes):
            return f"rejected execution_status={execution_status}"
        return ""
    summary = payload.get("summary")
    values = {str(summary.get("execution_status") or "").strip().lower() if isinstance(summary, Mapping) else ""}
    values.add(report_execution_status(payload).lower())
    for value in sorted(values - {""}):
        if value in {"blocked", "error", "failed", "failure"} or value.endswith("_blocked"):
            return f"rejected execution_status={value}"
    return ""


def evaluate_report(payload: Mapping[str, Any], policy: ReportPolicy = ReportPolicy()) -> tuple[bool, str]:
    """Decide whether a matched report is acceptable evidence of a run."""
    if not payload and not policy.allow_empty_payload:
        return False, "empty report payload"
    status, stage = report_status(payload), report_stage(payload)
    status_key, stage_key = status.lower(), stage.upper()
    errors, notification_failure = report_errors(payload), report_notification_failure(payload)
    if policy.execution_gate_first and (reason := _execution_gate(payload, policy)):
        return False, reason
    if errors and not policy.allow_errors:
        return False, f"errors={len(errors)} status={status or '-'} stage={stage or '-'}"
    if notification_failure:
        return False, notification_failure
    if status_key in policy.reject_statuses or stage_key in policy.reject_stages:
        return False, f"rejected status={status or '-'} stage={stage or '-'}"
    if not policy.execution_gate_first and (reason := _execution_gate(payload, policy)):
        return False, reason
    if status_key and status_key in policy.accept_statuses:
        return True, f"status={status}"
    if stage_key and stage_key in policy.accept_stages:
        return True, f"stage={stage}"
    if not status_key and not stage_key and not errors and not policy.require_status:
        return True, "report exists"
    return False, f"unaccepted status={status or '-'} stage={stage or '-'}"


def is_quiet_report(  # noqa: C901 - one fail-closed evidence checklist
    payload: Mapping[str, Any], *, now: dt.datetime | None = None,
    count_key: str = "orders_submitted_count",
    execution_statuses: frozenset[str] = QUIET_EXECUTION_STATUSES,
    allow_dry_run: bool = False, allow_receipt_only: bool = False,
    market_closed_checker: Callable[[Mapping[str, Any]], bool] | None = None,
) -> bool:
    """Quiet a complete healthy receipt without duplicating the business alert."""
    if payload.get("errors") != [] or not isinstance(payload.get("errors"), list):
        return False
    if report_errors(payload) or report_notification_failure(payload):
        return False
    started = parse_timestamp(payload.get("started_at"), require_timezone=True)
    finished = parse_timestamp(payload.get("finished_at"), require_timezone=True)
    if started is None or finished is None or finished < started or (
            now is not None and finished > now + dt.timedelta(minutes=5)):
        return False
    summary, diagnostics = payload.get("summary"), payload.get("diagnostics")
    if not isinstance(summary, Mapping) or not isinstance(diagnostics, Mapping):
        return False
    for scope in (payload, summary, diagnostics):
        scope_status = str(scope.get("status") or "").strip().lower()
        scope_stage = str(scope.get("stage") or "").strip().upper()
        if scope_status and scope_status not in QUIET_SCOPE_STATUSES:
            return False
        if scope_stage == "FUNDING_BLOCKED" or (scope_stage and scope_stage not in DEFAULT_ACCEPT_STAGES):
            return False
        if any(scope.get(key) for key in (
                "pending_reconciliation", "reconciliation_required", "execution_blocked", "plugin_error",
                "persistence_error", "report_persistence_error", "notification_error")):
            return False
        if count_key in scope and (type(scope[count_key]) is not int or scope[count_key] < 0):
            return False
        for order_key in ORDER_COUNT_KEYS:
            if order_key in scope and (type(scope[order_key]) is not int or scope[order_key] < 0):
                return False
        execution_status = str(scope.get("execution_status") or "").strip().lower()
        if execution_status == "dry_run" and not (allow_dry_run and payload.get("dry_run") is True):
            return False
        if (execution_status and execution_status not in execution_statuses
                and not (allow_dry_run and execution_status == "dry_run" and payload.get("dry_run") is True)):
            return False
    receipt: dict[str, str] | None = None
    if "execution_receipt" in payload:
        from quant_platform_kit.common.execution_receipts import validate_execution_receipt

        try:
            receipt = validate_execution_receipt(payload["execution_receipt"])
        except (ValueError, TypeError):
            return False
        if (receipt["outcome"] in {"reconciliation_required", "failed", "risk_blocked"}
                or receipt["outcome"] not in QUIET_RECEIPT_OUTCOMES
                and report_status(payload).lower() == "skipped"):
            return False
        if receipt["strategy_profile"] != payload.get("strategy_profile"):
            return False
        if receipt["platform"] != RECEIPT_PLATFORM_ALIASES.get(payload.get("platform"), payload.get("platform")):
            return False
    if (report_status(payload).lower() == "skipped"
            or str(summary.get("status") or "").strip().lower() == "skipped"):
        return _skipped_report_is_market_closed(payload, summary, diagnostics, receipt, count_key, market_closed_checker)
    summary_status = str(summary.get("execution_status") or "").lower()
    quiet_status = summary_status in execution_statuses or (
        allow_dry_run and summary_status == "dry_run" and payload.get("dry_run") is True)
    if allow_receipt_only and not str(summary.get("execution_status") or "").strip() and receipt is not None:
        quiet_status = True
    return (report_status(payload).lower() in QUIET_ACCEPT_STATUSES and quiet_status
            and type(summary.get(count_key)) is int and summary[count_key] >= 0)


def _skipped_report_is_market_closed(
    payload: Mapping[str, Any], summary: Mapping[str, Any], diagnostics: Mapping[str, Any],
    receipt: Mapping[str, str] | None, count_key: str,
    checker: Callable[[Mapping[str, Any]], bool] | None,
) -> bool:
    """A skipped report quiets only with proven closure and no order activity."""
    runtime_target = payload.get("runtime_target")
    closure: dict[str, Any] = dict(payload)
    for key in ("market", "market_calendar", "market_timezone"):
        nested = runtime_target.get(key) if isinstance(runtime_target, Mapping) else None
        if payload.get(key) and nested and payload[key] != nested:
            return False
        closure[key] = payload.get(key) or nested
    if str(diagnostics.get("skip_reason") or "").strip().lower() != "market_closed":
        return False
    for scope in (payload, summary, diagnostics):
        if any(scope.get(key) for key in ORDER_ACTIVITY_KEYS):
            return False
        if count_key in scope and scope[count_key] != 0:
            return False
        if any(scope.get(key, 0) != 0 for key in ORDER_COUNT_KEYS):
            return False
        if str(scope.get("execution_status") or "").strip().lower() not in {"", "no_op", "no_action"}:
            return False
    if receipt is not None and receipt["outcome"] not in QUIET_RECEIPT_OUTCOMES:
        return False
    if not closure.get("market") or not closure.get("market_calendar"):
        return False
    try:
        ZoneInfo(str(closure.get("market_timezone") or ""))
    except (ValueError, ZoneInfoNotFoundError):
        return False
    try:  # The producer's fallback flag is not proof; recheck unless a verifier is injected.
        return bool((checker or _market_closed_by_payload)(closure))
    except Exception:  # noqa: BLE001 - an unreadable calendar is never closure
        return False


def _market_closed_by_payload(payload: Mapping[str, Any]) -> bool:
    """Recheck closure across the report run with the market calendar."""
    try:
        import pandas_market_calendars as mcal

        timezone = ZoneInfo(str(payload.get("market_timezone") or ""))
        started = parse_timestamp(payload.get("started_at"), require_timezone=True)
        finished = parse_timestamp(payload.get("finished_at"), require_timezone=True)
        if started is None or finished is None or finished < started:
            return False
        calendar = mcal.get_calendar(str(payload.get("market_calendar") or ""))
        if str(calendar.tz) != str(timezone):
            return False
        schedule = calendar.schedule(start_date=started.astimezone(timezone).date(),
                                     end_date=finished.astimezone(timezone).date())
        if len(schedule.index) == 0:
            return True
        for _day, session in schedule.iterrows():
            opened = parse_timestamp(session.get("market_open"), require_timezone=True)
            closed = parse_timestamp(session.get("market_close"), require_timezone=True)
            if opened is None or closed is None or closed <= opened:
                return False
            if started < closed and finished >= opened:
                return False
        return True
    except Exception:  # noqa: BLE001 - unreadable calendar must remain visible
        return False


def resolve_base_report_uris(env: Mapping[str, str], *, include_state_bucket_fallback: bool = False) -> list[str]:
    """Report roots, optionally adding Firstrade's state bucket as a fallback."""
    if not include_state_bucket_fallback:
        return base_report_uris(env, include_firstrade_state_bucket=False)
    explicit = bool((env.get("RUNTIME_HEARTBEAT_GCS_URIS") or "").strip()
                    or (env.get("EXECUTION_REPORT_GCS_URI") or "").strip())
    return base_report_uris(env, include_firstrade_state_bucket=not explicit)


def resolve_required_services(
    env: Mapping[str, str],
    targets: Sequence[Mapping[str, Any]],
    *,
    explicit_service_override: bool = True,
    enabled_services: Sequence[str] = (),
    disabled_services: Sequence[str] = (),
) -> list[str]:
    """Explicit services, else Cloud Run names plus enabled target services.

    Services whose only configured targets are disabled are excluded.
    """
    enabled = {str(s).strip() for s in enabled_services if str(s).strip()}
    excluded = {str(s).strip() for s in disabled_services if str(s).strip()} - enabled
    keep = lambda values: [value for value in values if value not in excluded]  # noqa: E731
    explicit = keep(requested := split_values(env.get("RUNTIME_HEARTBEAT_REQUIRED_SERVICES")))
    if requested and explicit_service_override:
        return list(dict.fromkeys(explicit))
    services: list[str] = list(explicit)
    for key in ("CLOUD_RUN_SERVICES", "CLOUD_RUN_SERVICE"):
        services.extend(keep(split_values(env.get(key))))
    services.extend(str(t.get("service") or "").strip() for t in targets if str(t.get("service") or "").strip())
    return list(dict.fromkeys(services))


def _parse_expected_days(raw: str) -> set[int]:
    days: set[int] = set()
    for part in split_values(raw):
        if part == "*":
            return set(range(1, 32))
        match = re.fullmatch(r"(\d{1,2})(?:-(\d{1,2}))?", part)
        if not match:
            raise ValueError(f"Invalid RUNTIME_HEARTBEAT_EXPECTED_DAY_OF_MONTH value: {part!r}")
        start, end = int(match.group(1)), int(match.group(2) or match.group(1))
        if start < 1 or end > 31 or start > end:
            raise ValueError(f"Invalid day-of-month range: {part!r}")
        days.update(range(start, end + 1))
    return days


def expected_report_day_window(now: dt.datetime, env: Mapping[str, str]) -> tuple[bool, str] | None:
    """Return whether ``now`` falls inside the configured monthly report window."""
    raw_days = (env.get("RUNTIME_HEARTBEAT_EXPECTED_DAY_OF_MONTH")
                or env.get("RUNTIME_HEARTBEAT_EXPECTED_MONTH_DAYS") or "").strip()
    if not raw_days:
        return None
    timezone_name = (env.get("RUNTIME_HEARTBEAT_EXPECTED_TIMEZONE")
                     or env.get("RUNTIME_HEARTBEAT_TIMEZONE") or "UTC").strip()
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid RUNTIME_HEARTBEAT_EXPECTED_TIMEZONE value: {timezone_name!r}") from exc
    expected_days = _parse_expected_days(raw_days)
    if not expected_days:
        return None
    local_now = now.astimezone(timezone)
    local_date, inside = local_now.date().isoformat(), local_now.day in expected_days
    where = "inside" if inside else "outside"
    return inside, (f"{where} expected day-of-month window {raw_days} in {timezone_name}; "
                    f"local_date={local_date}")


def build_report_globs(
    since: dt.datetime,
    now: dt.datetime,
    *,
    env: Mapping[str, str],
    base_uris: Sequence[str],
    underscore_months: bool = False,
) -> list[str]:
    """Report globs with optional ``YYYY_MM`` archive siblings."""

    patterns = report_globs(since, now, env=env, base_uris=base_uris)
    if not underscore_months or (env.get("RUNTIME_HEARTBEAT_GCS_GLOBS") or "").strip():
        return patterns
    expanded: list[str] = []
    for pattern in patterns:
        expanded.append(pattern)
        prefix, separator, tail = pattern.partition("/**/")
        if not separator:
            continue
        month, _, remainder = tail.partition("/")
        if re.fullmatch(r"\d{4}-\d{2}", month):
            expanded.append(f"{prefix}/**/{month.replace('-', '_')}/{remainder}")
    return expanded


def match_report_payload(
    payload: Mapping[str, Any],
    required_services: Sequence[str],
    *,
    expected_platform: str = "",
    expected_scope: str = "",
    required_targets: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[bool, str, str]:
    """Apply platform, account scope, service and runtime-target filters."""

    service_name = payload_service_name(payload)
    if expected_platform:
        platform = str(payload.get("platform") or "").strip().lower()
        if platform != expected_platform:
            return False, "", f"platform={platform or '-'}"
    if expected_scope:
        account_scope = payload_account_scope(payload).lower()
        if account_scope != expected_scope:
            return False, "", f"account_scope={account_scope or '-'}"
    if not payload_matches(payload, services=required_services):
        return False, service_name, f"service_name={service_name or '-'}"
    if required_targets:
        matched_target, reason = match_payload_target(payload, list(required_targets))
        if matched_target:
            return True, matched_target, reason
        target_services = {str(target.get("service") or "").strip() for target in required_targets}
        if service_name in target_services:
            return False, service_name, reason
    return True, service_name, "matched filters"
