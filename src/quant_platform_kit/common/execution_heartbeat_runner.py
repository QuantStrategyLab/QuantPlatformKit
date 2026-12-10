"""Shared execution-report heartbeat runner for broker heartbeat scripts.

Report discovery, payload matching, status evaluation, schedule hydration,
scan accounting and alert assembly live here.  Platform differences are a
frozen :class:`HeartbeatProfile`; every process, network and notification
boundary is an injectable :class:`HeartbeatHooks` callable.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from quant_platform_kit.common._execution_heartbeat_helpers import (
    DEFAULT_ACCEPT_STAGES,
    DEFAULT_ACCEPT_STATUSES,
    DEFAULT_REJECT_STAGES,
    DEFAULT_REJECT_STATUSES,
    QUIET_EXECUTION_STATUSES,
    ReportPolicy,
    build_report_globs,
    evaluate_report,
    expected_report_day_window,
    is_quiet_report,
    match_report_payload,
    report_execution_backend,
    resolve_base_report_uris,
    resolve_required_services,
)
from quant_platform_kit.common.execution_heartbeat_io import (
    cat_gcs_json,
    describe_scheduler_job,
    enabled_value,
    env_bool,
    heartbeat_skip_reason_for_schedule,
    hydrate_runtime_target_schedules,
    list_gcs_objects,
    notice,
    notification_locale,
    object_updated_at,
    object_uri,
    parse_timestamp,
    payload_service_name,
    run_gcloud,
    runtime_target_enabled,
    scheduler_location,
    split_values,
    write_assessment,
)
from quant_platform_kit.common.operational_notification_localization import (
    format_operational_alert,
)
from quant_platform_kit.common.runtime_heartbeat_policy import (
    filter_due_targets,
    filter_services_for_targets,
    load_runtime_targets,
    runtime_target_configuration_has_enabled_targets,
    runtime_target_configuration_present,
    target_key,
    target_label,
    target_latest_due_at,
)


class HeartbeatConfigurationError(ValueError):
    """A fail-closed configuration error the caller must surface as an alert."""


@dataclass(frozen=True)
class HeartbeatProfile:
    """Per-broker switches; fail-closed defaults, IBKR-style flows opt in explicitly."""

    include_state_bucket_fallback: bool = False
    underscore_month_globs: bool = False
    schedule_window: str = "midnight"  # midnight | rolling
    execution_gate: str = "guard_aware"  # guard_aware | strict
    execution_gate_first: bool = False
    quiet_count_key: str = "orders_submitted_count"
    quiet_allow_dry_run: bool = False
    quiet_allow_receipt_only: bool = False
    allow_empty_report_json: bool = False
    explicit_service_override: bool = True
    no_due_notice_key: str = "heartbeat_no_scheduled_window_due"
    no_scheduler_notice_key: str = "heartbeat_no_scheduler_run_due"


@dataclass(frozen=True)
class HeartbeatHooks:
    """Injectable I/O and notifier boundaries; ``None`` uses the shared default."""

    gcloud: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = run_gcloud
    list_objects: Callable[[str, str | None], list[dict[str, Any]]] | None = None
    read_report: Callable[[str, str | None], dict[str, Any] | None] | None = None
    describe_job: Callable[[str, str | None], dict[str, Any] | None] | None = None
    load_targets: Callable[[Mapping[str, str]], list[dict[str, Any]]] = load_runtime_targets
    load_all_targets: Callable[[Mapping[str, str]], list[dict[str, Any]]] | None = None
    notify: Callable[["HeartbeatResult"], int | None] | None = None
    record_assessment: Callable[[str, str], None] | None = None


@dataclass(frozen=True)
class HeartbeatResult:
    """Outcome for one heartbeat scan, including the process exit code."""

    name: str
    status: str  # ok | no_due | disabled | alert | scheduler_error
    exit_code: int = 0
    message: str = ""
    detail: str = ""
    quiet_eligible: bool = False
    reports: tuple[Mapping[str, Any], ...] = ()
    affected_keys: tuple[str, ...] = ()
    recovery_at: dt.datetime | None = None
    inspected: tuple[str, ...] = ()
    kind: str = ""


@dataclass
class ScanOutcome:
    sorted_objects: list[tuple[str, dt.datetime]]
    list_errors: list[str]
    inspected: list[str]
    accepted: list[tuple[str, dt.datetime, str, str]]
    accepted_by_service: dict[str, tuple[str, dt.datetime, str, str]]
    quiet_by_service: dict[str, bool]
    quiet_reports: list[bool]
    latest_report_issues: list[str]
    read_incomplete: bool
    accepted_payloads: list[Mapping[str, Any]]
    recovery_at: dt.datetime | None
    unacceptable_keys: set[str]


def _project_runner(gcloud: Callable[[Sequence[str]], subprocess.CompletedProcess[str]],
                    project: str | None) -> Callable[[Sequence[str]], subprocess.CompletedProcess[str]]:
    if not project:
        return gcloud
    return lambda args: gcloud([*args, "--project", project])


def list_report_objects(
    gcs_glob: str, *, project: str | None,
    gcloud: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = run_gcloud,
) -> list[dict[str, Any]]:
    return list_gcs_objects(gcs_glob, runner=_project_runner(gcloud, project))


def read_report_json(
    uri: str, *, project: str | None,
    gcloud: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = run_gcloud,
    allow_empty: bool = True,
) -> dict[str, Any] | None:
    """Read one report; an empty object is unusable unless the profile allows it."""
    observed: list[subprocess.CompletedProcess[str]] = []
    base_runner = _project_runner(gcloud, project)

    def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        observed.append(base_runner(list(args)))
        return observed[-1]

    payload = cat_gcs_json(uri, runner=runner)
    if not observed or observed[-1].returncode != 0:
        return None
    if payload:
        return payload
    try:
        decoded = json.loads(observed[-1].stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(decoded, dict):
        return None
    return decoded if allow_empty or decoded else None


def hydrate_target_schedules(
    targets: list[dict[str, Any]], *, project: str | None, env: Mapping[str, str],
    describe_job: Callable[[str, str | None], dict[str, Any] | None],
) -> list[dict[str, Any]]:
    """Fill incomplete target schedules from Cloud Scheduler; missing data raises."""
    return hydrate_runtime_target_schedules(targets, project=project, env=env, describe_job=describe_job)


def _required_plan(
    due_targets: Sequence[Mapping[str, Any]], required_services: Sequence[str]
) -> tuple[list[dict[str, Any]], list[str], dict[str, str], dict[str, dt.datetime], set[str]]:
    targets = [dict(t) for t in due_targets
               if not required_services or str(t.get("service") or "").strip() in required_services]
    keys = [target_key(target) for target in targets]
    labels = {target_key(target): target_label(target) for target in targets}
    due_at = {target_key(t): value for t in targets if (value := target_latest_due_at(t)) is not None}
    services = {str(t.get("service") or "").strip() for t in targets}
    for service in required_services:
        if service not in services:
            keys.append(service)
            labels[service] = service
    return targets, keys, labels, due_at, services


def _report_policy(profile: HeartbeatProfile, env: Mapping[str, str]) -> ReportPolicy:
    def values(key: str, default: frozenset[str], *, upper: bool = False) -> frozenset[str]:
        return frozenset(v.upper() if upper else v.lower()
                         for v in (split_values(env.get(key)) or default))

    return ReportPolicy(
        accept_statuses=values("RUNTIME_HEARTBEAT_ACCEPT_STATUSES", DEFAULT_ACCEPT_STATUSES),
        reject_statuses=values("RUNTIME_HEARTBEAT_REJECT_STATUSES", DEFAULT_REJECT_STATUSES),
        accept_stages=values("RUNTIME_HEARTBEAT_ACCEPT_STAGES", DEFAULT_ACCEPT_STAGES, upper=True),
        reject_stages=values("RUNTIME_HEARTBEAT_REJECT_STAGES", DEFAULT_REJECT_STAGES, upper=True),
        allow_errors=env_bool("RUNTIME_HEARTBEAT_ACCEPT_REPORTS_WITH_ERRORS", False, env=env),
        require_status=env_bool("RUNTIME_HEARTBEAT_REQUIRE_STATUS", False, env=env),
        execution_gate=profile.execution_gate,
        execution_gate_first=profile.execution_gate_first,
        allow_empty_payload=profile.allow_empty_report_json,
    )


def scan_reports(  # noqa: C901 - one visible scan ledger
    *, globs: Sequence[str], since: dt.datetime, due_since: dt.datetime, max_reports: int,
    project: str | None, name: str, now: dt.datetime, profile: HeartbeatProfile,
    policy: ReportPolicy, required_services: Sequence[str],
    required_targets: Sequence[Mapping[str, Any]], required_keys: Sequence[str],
    required_due_at: Mapping[str, dt.datetime], expected_platform: str, expected_scope: str,
    list_objects: Callable[[str, str | None], list[dict[str, Any]]],
    read_report: Callable[[str, str | None], dict[str, Any] | None],
) -> ScanOutcome:
    """List, read and classify reports; every read/list failure stays visible."""
    objects: dict[str, tuple[str, dt.datetime]] = {}
    list_errors: list[str] = []
    for gcs_glob in globs:
        try:
            for entry in list_objects(gcs_glob, project):
                uri, updated = object_uri(entry), object_updated_at(entry)
                if uri and updated and updated >= since:
                    objects[uri] = (uri, updated)
        except RuntimeError as exc:
            list_errors.append(f"{gcs_glob}: {exc}")
    sorted_objects = sorted(objects.values(), key=lambda item: item[1], reverse=True)
    accepted: list[tuple[str, dt.datetime, str, str]] = []
    accepted_by_service: dict[str, tuple[str, dt.datetime, str, str]] = {}
    accepted_payloads: list[Mapping[str, Any]] = []
    inspected: list[str] = []
    quiet_by_service: dict[str, bool] = {}
    quiet_reports: list[bool] = []
    latest_report_seen: set[str] = set()
    latest_services_seen: set[str] = set()
    unreadable_objects: list[dt.datetime] = []
    latest_report_issues: list[str] = []
    unacceptable_keys: set[str] = set()
    recovery_times: list[dt.datetime] = []
    target_services = {str(t.get("service") or "").strip() for t in required_targets}
    known_services = set(required_services) | target_services
    for uri, updated in sorted_objects[:max_reports]:
        payload = read_report(uri, project)
        if payload is None or (not payload and not profile.allow_empty_report_json):
            unreadable_objects.append(updated)
            inspected.append(f"- {updated.isoformat()} {uri} unreadable")
            continue
        matches, service_name, filter_reason = match_report_payload(
            payload, required_services, expected_platform=expected_platform,
            expected_scope=expected_scope, required_targets=required_targets)
        if not matches:
            rt = payload.get("runtime_target")
            raw_service = payload_service_name(payload) or (
                str(rt.get("service") or "").strip() if isinstance(rt, Mapping) else ""
            )
            if raw_service and raw_service in known_services and raw_service not in latest_services_seen:
                latest_services_seen.add(raw_service)
                latest_report_issues.append(f"{raw_service}: conflicting report identity ({filter_reason})")
                unacceptable_keys.add(raw_service)
            inspected.append(f"- {updated.isoformat()} {uri} skipped {filter_reason}")
            continue
        if profile.schedule_window == "rolling" and updated < due_since:
            inspected.append(f"- {updated.isoformat()} {uri} skipped predates current window")
            continue
        latest_due_at = required_due_at.get(service_name)
        if latest_due_at is not None and updated < latest_due_at:
            inspected.append(f"- {updated.isoformat()} {uri} skipped predates latest due schedule "
                             f"{latest_due_at.isoformat()}")
            continue
        ok, reason = evaluate_report(payload, policy)
        latest_services_seen.add(payload_service_name(payload))
        is_latest_report = service_name not in latest_report_seen
        if is_latest_report:
            latest_report_seen.add(service_name)
            if not ok:
                latest_report_issues.append(f"{service_name or name}: {reason}")
                if service_name:
                    unacceptable_keys.add(service_name)
        inspected.append(f"- {updated.isoformat()} {uri} {reason}")
        if not (ok and is_latest_report):
            continue
        quiet = is_quiet_report(
            payload, now=now, count_key=profile.quiet_count_key,
            execution_statuses=QUIET_EXECUTION_STATUSES,
            allow_dry_run=profile.quiet_allow_dry_run,
            allow_receipt_only=profile.quiet_allow_receipt_only)
        finished = parse_timestamp(payload.get("finished_at"), require_timezone=True)
        if quiet and latest_due_at is not None and (finished is None or finished < latest_due_at):
            quiet = False
        if quiet and finished is not None:
            recovery_times.append(finished)
        accepted_payloads.append(payload)
        entry = (uri, updated, reason, report_execution_backend(payload))
        if required_keys:
            quiet_by_service.setdefault(service_name, quiet)
            accepted_by_service.setdefault(service_name, entry)
        else:
            accepted.append(entry)
            quiet_reports.append(quiet)
    read_incomplete = bool(unreadable_objects)
    if (required_keys and not latest_report_issues
            and all(key in accepted_by_service and quiet_by_service.get(key) for key in required_keys)):
        floor = min(accepted_by_service[key][1] for key in required_keys)
        read_incomplete = any(updated >= floor for updated in unreadable_objects)
    return ScanOutcome(sorted_objects, list_errors, inspected, accepted, accepted_by_service,
                       quiet_by_service, quiet_reports, latest_report_issues, read_incomplete,
                       accepted_payloads, min(recovery_times) if recovery_times else None,
                       unacceptable_keys)


def _workflow_run_url(env: Mapping[str, str]) -> str:
    if all(env.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")):
        return f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"
    return ""


def _default_notify(result: HeartbeatResult, fail_workflow: bool) -> int:
    if result.message:
        print(result.message)
    if result.status in {"alert", "scheduler_error"}:
        return 1 if fail_workflow else 0
    return 0


def run_heartbeat(  # noqa: C901 - branch-per-fail-closed outcome
    profile: HeartbeatProfile | None = None,
    hooks: HeartbeatHooks | None = None,
    *,
    now: dt.datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> HeartbeatResult:
    """Run one heartbeat scan and return its notification-ready outcome."""

    profile, hooks = profile or HeartbeatProfile(), hooks or HeartbeatHooks()
    env = os.environ if env is None else env
    name = env.get("RUNTIME_HEARTBEAT_NAME") or env.get("GITHUB_REPOSITORY") or "runtime"
    project = (
        env.get("RUNTIME_HEARTBEAT_GCP_PROJECT_ID")
        or env.get("GCP_PROJECT_ID")
        or env.get("GOOGLE_CLOUD_PROJECT")
    )
    fail_workflow = env_bool("RUNTIME_HEARTBEAT_FAIL_WORKFLOW_ON_ALERT", True, env=env)
    gcloud, location = hooks.gcloud, scheduler_location(env)
    list_objects = hooks.list_objects or (
        lambda glob, target_project: list_report_objects(
            glob, project=target_project, gcloud=gcloud
        )
    )
    read_report = hooks.read_report or (
        lambda uri, target_project: read_report_json(
            uri,
            project=target_project,
            gcloud=gcloud,
            allow_empty=profile.allow_empty_report_json,
        )
    )
    describe_job = hooks.describe_job or (
        lambda job_name, project: describe_scheduler_job(
            job_name, project=project, location=location, runner=gcloud
        )
    )
    assess = hooks.record_assessment or (
        lambda status, reason: write_assessment(status, reason, env=env)
    )

    def finish(result: HeartbeatResult) -> HeartbeatResult:
        code = hooks.notify(result) if hooks.notify else None
        return replace(
            result,
            exit_code=int(code if code is not None else _default_notify(result, fail_workflow)),
        )

    def skip(status: str, message: str, detail: str = "") -> HeartbeatResult:
        return finish(HeartbeatResult(name, status, message=message, detail=detail))

    try:
        configured = runtime_target_configuration_present(env)
        any_enabled = (
            runtime_target_configuration_has_enabled_targets(env) if configured else False
        )
    except ValueError as exc:
        raise HeartbeatConfigurationError(str(exc)) from exc
    raw_enabled = (env.get("RUNTIME_TARGET_ENABLED") or "").strip()
    if (raw_enabled and not enabled_value(raw_enabled)) or (
        not runtime_target_enabled(env) and not any_enabled
    ):
        assess("not_applicable", "runtime_target_disabled")
        return skip(
            "disabled",
            f"Execution report heartbeat skipped for {name}: runtime target is disabled",
        )
    if configured and not any_enabled:
        assess("not_applicable", "no_enabled_runtime_target")
        return skip(
            "disabled",
            f"Execution report heartbeat skipped for {name}: "
            "no enabled runtime target matches this heartbeat",
        )

    try:
        lookback = float(env.get("RUNTIME_HEARTBEAT_LOOKBACK_HOURS") or "36")
        max_reports = int(env.get("RUNTIME_HEARTBEAT_MAX_REPORTS_TO_READ") or "20")
    except ValueError as exc:
        raise HeartbeatConfigurationError(f"Invalid numeric heartbeat limit: {exc}") from exc
    if not (lookback > 0 and lookback < float("inf")):
        raise HeartbeatConfigurationError("RUNTIME_HEARTBEAT_LOOKBACK_HOURS must be finite and positive")
    if max_reports <= 0:
        raise HeartbeatConfigurationError("RUNTIME_HEARTBEAT_MAX_REPORTS_TO_READ must be positive")
    now = now or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    now = now.astimezone(dt.timezone.utc)
    since = now - dt.timedelta(hours=lookback)
    due_since = (
        max(since, now.replace(hour=0, minute=0, second=0, microsecond=0))
        if profile.schedule_window == "midnight"
        else max(since, now - dt.timedelta(hours=24))
    )
    try:
        runtime_targets = hooks.load_targets(env)
        if hooks.load_all_targets is not None:
            all_targets = hooks.load_all_targets(env)
        elif configured:
            all_targets = load_runtime_targets(env, include_disabled=True)
        else:
            all_targets = list(runtime_targets)
    except ValueError as exc:
        raise HeartbeatConfigurationError(str(exc)) from exc
    try:
        runtime_targets = hydrate_target_schedules(
            runtime_targets, project=project, env=env, describe_job=describe_job
        )
    except RuntimeError as exc:
        assess("unavailable", "scheduler_policy_unavailable")
        message = format_operational_alert(
            locale=notification_locale(env),
            alert_type="execution_report_heartbeat",
            name=name,
            context={"lookback_hours": lookback},
            issues=[notice("heartbeat_scheduler_policy_error", env=env)],
            technical_details=[str(exc)],
        )
        return finish(HeartbeatResult(name, "scheduler_error", message=message, kind="real_error"))
    grace = float(env.get("RUNTIME_HEARTBEAT_PUBLICATION_GRACE_MINUTES") or "30")
    if grace < 0:
        raise HeartbeatConfigurationError(
            "RUNTIME_HEARTBEAT_PUBLICATION_GRACE_MINUTES must be non-negative"
        )
    due_targets, evaluated = filter_due_targets(
        runtime_targets,
        since=due_since,
        now=now,
        market_aware=env_bool("RUNTIME_HEARTBEAT_MARKET_AWARE", True, env=env),
        publication_grace=dt.timedelta(minutes=grace),
    )
    schedule_reason = heartbeat_skip_reason_for_schedule(due_since, now, env=env)
    if runtime_targets and evaluated and not due_targets:
        target_names = ", ".join(target_label(target) for target in runtime_targets)
        assess("not_due", "no_due_runtime_schedule")
        return skip(
            "no_due",
            f"Execution report heartbeat skipped for {name}: "
            + (
                schedule_reason
                or f"no runtime target main schedule was due on an open market session "
                f"({target_names})"
            ),
            notice(profile.no_due_notice_key, env=env),
        )
    if not runtime_targets and schedule_reason:
        assess("not_due", "no_due_runtime_schedule")
        return skip(
            "no_due",
            f"Execution report heartbeat skipped for {name}: {schedule_reason}",
            notice(profile.no_scheduler_notice_key, env=env),
        )

    enabled_services = {
        service
        for target in (*all_targets, *runtime_targets)
        if target.get("enabled") is not False
        and (service := str(target.get("service") or "").strip())
    }
    disabled_services = {
        service
        for target in all_targets
        if target.get("enabled") is False
        and (service := str(target.get("service") or "").strip())
    }
    required_services = resolve_required_services(
        env,
        runtime_targets,
        explicit_service_override=profile.explicit_service_override,
        enabled_services=sorted(enabled_services),
        disabled_services=sorted(disabled_services),
    )
    if (profile.explicit_service_override and not required_services
            and split_values(env.get("RUNTIME_HEARTBEAT_REQUIRED_SERVICES"))):
        assess("not_due", "all_explicit_services_disabled")
        return skip("no_due", f"Execution report heartbeat skipped for {name}: "
                    "all explicitly required heartbeat services are disabled")
    if due_targets:
        required_services = filter_services_for_targets(
            required_services, due_targets, all_targets=runtime_targets
        )
    required_targets, required_keys, labels, required_due_at, target_services = _required_plan(
        due_targets, required_services
    )
    if required_keys:
        max_reports = max(max_reports, min(200, len(required_keys) * 4))
    try:
        day_window = expected_report_day_window(now, env)
    except ValueError as exc:
        raise HeartbeatConfigurationError(str(exc)) from exc
    if day_window and not day_window[0]:
        assess("not_due", "outside_expected_day_of_month_window")
        return skip(
            "no_due",
            f"Execution report heartbeat skipped for {name}: {day_window[1]}",
            notice(profile.no_due_notice_key, env=env),
        )
    globs = build_report_globs(
        since,
        now,
        env=env,
        base_uris=resolve_base_report_uris(
            env, include_state_bucket_fallback=profile.include_state_bucket_fallback
        ),
        underscore_months=profile.underscore_month_globs,
    )
    if not globs:
        raise HeartbeatConfigurationError("No heartbeat GCS report URI configured")
    scan = scan_reports(
        globs=globs,
        since=since,
        due_since=due_since,
        max_reports=max_reports,
        project=project,
        name=name,
        now=now,
        profile=profile,
        policy=_report_policy(profile, env),
        required_services=required_services,
        required_targets=required_targets,
        required_keys=required_keys,
        required_due_at=required_due_at,
        expected_platform=(env.get("RUNTIME_HEARTBEAT_REPORT_PLATFORM") or "").strip().lower(),
        expected_scope=(env.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE") or "").strip().lower(),
        list_objects=list_objects,
        read_report=read_report,
    )
    failed = bool(scan.list_errors or scan.read_incomplete or scan.latest_report_issues)
    if required_keys:
        missing = [key for key in required_keys if key not in scan.accepted_by_service]
        if not missing and not failed:
            quiet = all(scan.quiet_by_service.get(key) for key in required_keys)
            affected = tuple(
                key for key in required_keys if not scan.quiet_by_service.get(key)
            )
            details = ", ".join(
                f"{labels[key]}@{scan.accepted_by_service[key][1].isoformat()} "
                f"backend={scan.accepted_by_service[key][3]}"
                for key in required_keys
            )
            assess(
                "healthy" if quiet else "attention",
                "acceptable_report_observed" if quiet else "receipt_evidence_unconfirmed",
            )
            return finish(
                HeartbeatResult(
                    name,
                    "ok",
                    message=f"Execution report heartbeat OK for {name}: {details}",
                    detail=details,
                    quiet_eligible=quiet,
                    reports=tuple(scan.accepted_payloads),
                    affected_keys=affected if not quiet else (),
                    recovery_at=scan.recovery_at if quiet else None,
                )
            )
    if scan.accepted and not failed:
        uri, updated, reason, backend = scan.accepted[0]
        quiet = all(scan.quiet_reports)
        affected = tuple(
            dict.fromkeys(
                payload_service_name(payload)
                for payload, report_quiet in zip(
                    scan.accepted_payloads, scan.quiet_reports, strict=True
                )
                if not report_quiet and payload_service_name(payload)
            )
        )
        details = f"{reason}, updated={updated.isoformat()}, backend={backend}, uri={uri}"
        assess(
            "healthy" if quiet else "attention",
            "acceptable_report_observed" if quiet else "receipt_evidence_unconfirmed",
        )
        return finish(
            HeartbeatResult(
                name,
                "ok",
                message=f"Execution report heartbeat OK for {name}: {details}",
                detail=details,
                quiet_eligible=quiet,
                reports=tuple(scan.accepted_payloads),
                affected_keys=affected if not quiet else (),
                recovery_at=scan.recovery_at if quiet else None,
            )
        )

    inspected_count = min(len(scan.sorted_objects), max_reports)
    issues: list[str] = []
    technical_details = list(scan.latest_report_issues)
    if scan.read_incomplete or scan.latest_report_issues:
        issues.append(notice("heartbeat_no_acceptable_report", count=inspected_count, env=env))
    if scan.list_errors:
        issues.append(notice("heartbeat_list_failed", env=env))
        technical_details.extend(scan.list_errors[:3])
    if not scan.sorted_objects:
        issues.append(notice("heartbeat_no_recent_report", lookback_hours=f"{lookback:g}", env=env))
    elif required_keys:
        missing = [key for key in required_keys if key not in scan.accepted_by_service]
        issues.append(
            notice(
                "heartbeat_missing_acceptable_report",
                targets=", ".join(labels[key] for key in missing),
                env=env,
            )
        )
    else:
        issues.append(notice("heartbeat_no_acceptable_report", count=inspected_count, env=env))
    message = format_operational_alert(
        locale=notification_locale(env),
        alert_type="execution_report_heartbeat",
        name=name,
        context={"lookback_hours": f"{lookback:g}"},
        issues=issues,
        recent_reports=scan.inspected[:max_reports],
        technical_details=technical_details,
        workflow_url=_workflow_run_url(env),
    )
    unavailable = bool(scan.list_errors or scan.read_incomplete)
    assess(
        "unavailable" if unavailable else "attention",
        "report_read_unavailable" if unavailable else "acceptable_report_missing",
    )
    affected_list = [
        key
        for key in required_keys
        if key not in scan.accepted_by_service or not scan.quiet_by_service.get(key)
    ]
    for key in sorted(scan.unacceptable_keys):
        if key not in affected_list:
            affected_list.append(key)
    affected = tuple(affected_list)
    return finish(
        HeartbeatResult(
            name,
            "alert",
            message=message,
            affected_keys=affected,
            inspected=tuple(scan.inspected[:max_reports]),
            kind=(
                "receipt_missing"
                if not scan.sorted_objects
                else "receipt_stale"
                if not failed
                else "receipt_unacceptable"
            ),
        )
    )
