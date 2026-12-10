"""Shared Cloud Run runtime guard for the broker repositories.

Platform differences live in :class:`RuntimeGuardProfile`; a platform wrapper
supplies a profile and calls :func:`main`.  Imports have no side effects, so the
module is unit-testable without ``gcloud`` or network access.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Protocol, TextIO

from quant_platform_kit.common.execution_heartbeat_io import (
    load_telegram_token_from_secret,
    send_telegram,
)
from quant_platform_kit.common.operational_notification_localization import (
    format_operational_alert,
)

from . import _runtime_guard_checks as checks

Entry = Mapping[str, Any]
GcloudRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
Notifier = Callable[[str], bool]


class GuardConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class RuntimeGuardProfile:
    """Platform-specific guard behavior; defaults are the shared contract."""

    alert_name: str = "Cloud Run"
    default_service_names: tuple[str, ...] = ()
    default_region: str = ""
    project_env_vars: tuple[str, ...] = (
        "RUNTIME_GUARD_GCP_PROJECT_ID", "GCP_PROJECT_ID", "GOOGLE_CLOUD_PROJECT",
    )
    service_env_vars: tuple[str, ...] = (
        "RUNTIME_GUARD_CLOUD_RUN_SERVICES", "CLOUD_RUN_SERVICES", "CLOUD_RUN_SERVICE",
    )
    name_env_vars: tuple[str, ...] = ("RUNTIME_GUARD_NAME", "GITHUB_REPOSITORY")
    region_env_vars: tuple[str, ...] = (
        "RUNTIME_GUARD_CLOUD_RUN_REGION", "CLOUD_RUN_REGION",
        "CLOUD_RUN_LOCATION", "GOOGLE_CLOUD_REGION",
    )
    default_lookback_minutes: int = 180
    default_log_limit: int = 200
    require_success_default: bool = False
    fail_workflow_default: bool = True
    check_scheduler_default: bool = True
    ignore_pre_ready_logs_default: bool = True
    explicit_services_override_targets: bool = False
    fail_on_enabled_targets_without_services: bool = False
    timestamp_filter_last: bool = False
    ignore_active_lkg_reconcile_gates: bool = False
    localize_alert_issues: bool = False
    include_project_in_alert_context: bool = True
    alert_name_from_env: bool = False
    scheduler_regex_error_fails_run: bool = False
    disable_link_preview: bool = True
    verbose_gcloud_errors: bool = True
    success_line_style: str = "services"

    def __post_init__(self) -> None:
        if not self.alert_name.strip() or not self.project_env_vars:
            raise ValueError("alert_name and project_env_vars must not be empty")
        if self.default_lookback_minutes <= 0 or self.default_log_limit <= 0:
            raise ValueError("default lookback and log limit must be positive")
        if self.success_line_style not in {"count", "services", "no-alerts"}:
            raise ValueError(
                "success_line_style must be 'count', 'services' or 'no-alerts'"
            )


@dataclass(frozen=True)
class GuardOptions:
    """Programmatic overrides; ``None`` means read the environment/default."""

    project: str | None = None
    name: str | None = None
    services: tuple[str, ...] = ()
    region: str | None = None
    lookback_minutes: int | None = None
    log_limit: int | None = None
    require_success: bool | None = None
    fail_workflow_on_alert: bool | None = None
    check_scheduler: bool | None = None
    ignore_pre_ready_logs: bool | None = None
    scheduler_job_pattern: str | None = None


@dataclass(frozen=True)
class _Settings:
    project: str
    name: str
    services: tuple[str, ...]
    region: str
    lookback_minutes: int
    log_limit: int
    require_success: bool
    fail_workflow_on_alert: bool
    check_scheduler: bool
    ignore_pre_ready_logs: bool
    scheduler_job_pattern: str


class DedupeHook(Protocol):
    def event_id(self, entry: Entry) -> str: ...

    def decide(
        self, *, name: str, issues: Sequence[str], event_ids: Sequence[str],
    ) -> Any: ...

    def clear_issues(self) -> None: ...


class _NoDedupe:
    def event_id(self, entry: Entry) -> str:
        return ""

    def decide(
        self, *, name: str, issues: Sequence[str], event_ids: Sequence[str],
    ) -> Any:
        return SimpleNamespace(
            send=True, log_line=lambda: "runtime_guard_dedupe mode=off reason=no_hook"
        )

    def clear_issues(self) -> None:
        return None


_NO_DEDUPE = _NoDedupe()


@dataclass
class _State:
    issues: list[str] = field(default_factory=list)
    display_issues: list[str] = field(default_factory=list)
    event_ids: list[str] = field(default_factory=list)
    success_count: int = 0
    success_by_service: dict[str, int] = field(default_factory=dict)
    queried_services: set[str] = field(default_factory=set)
    cloud_run_failures: dict[str, list[Entry]] = field(default_factory=dict)
    service_since: dict[str, dt.datetime] = field(default_factory=dict)
    scheduler_invalid: bool = False


def _first_env(env: Mapping[str, str], names: Sequence[str]) -> str:
    for name in names:
        value = (env.get(name) or "").strip()
        if value:
            return value
    return ""


def _positive_int(value: object, name: str) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise GuardConfigurationError(f"{name} must be an integer") from exc
    if parsed <= 0:
        raise GuardConfigurationError(f"{name} must be positive")
    return parsed


def _resolve(
    profile: RuntimeGuardProfile,
    env: Mapping[str, str],
    options: GuardOptions,
) -> _Settings:
    project = (options.project or _first_env(env, profile.project_env_vars)).strip()
    if not project:
        raise GuardConfigurationError(
            "GCP_PROJECT_ID or GOOGLE_CLOUD_PROJECT is required"
        )
    name = (options.name or _first_env(env, profile.name_env_vars)
            or profile.alert_name).strip()
    lookback = options.lookback_minutes
    if lookback is None:
        lookback = _positive_int(
            env.get("RUNTIME_GUARD_LOOKBACK_MINUTES")
            or profile.default_lookback_minutes,
            "RUNTIME_GUARD_LOOKBACK_MINUTES",
        )
    limit = options.log_limit
    if limit is None:
        limit = _positive_int(
            env.get("RUNTIME_GUARD_LOG_LIMIT") or profile.default_log_limit,
            "RUNTIME_GUARD_LOG_LIMIT",
        )
    if lookback <= 0 or limit <= 0:
        raise GuardConfigurationError("lookback and limit must be positive")

    def flag(option: bool | None, env_name: str, default: bool) -> bool:
        return option if option is not None else checks.env_bool(env, env_name, default)

    return _Settings(
        project=project,
        name=name,
        services=tuple(
            service for raw in options.services
            for service in checks.split_values(raw)
        ),
        region=(options.region or "").strip(),
        lookback_minutes=lookback,
        log_limit=limit,
        require_success=flag(
            options.require_success,
            "RUNTIME_GUARD_REQUIRE_SUCCESS",
            profile.require_success_default,
        ),
        fail_workflow_on_alert=flag(
            options.fail_workflow_on_alert,
            "RUNTIME_GUARD_FAIL_WORKFLOW_ON_ALERT",
            profile.fail_workflow_default,
        ),
        check_scheduler=flag(
            options.check_scheduler,
            "RUNTIME_GUARD_CHECK_SCHEDULER",
            profile.check_scheduler_default,
        ),
        ignore_pre_ready_logs=flag(
            options.ignore_pre_ready_logs,
            "RUNTIME_GUARD_IGNORE_PRE_READY_REVISION_LOGS",
            profile.ignore_pre_ready_logs_default,
        ),
        scheduler_job_pattern=(
            options.scheduler_job_pattern
            if options.scheduler_job_pattern is not None
            else (env.get("RUNTIME_GUARD_SCHEDULER_JOB_PATTERN") or "").strip()
        ),
    )


def _run_gcloud(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, text=True, capture_output=True, check=False)


def _run_gcloud_json(args: Sequence[str], context: str, runner: GcloudRunner) -> Any:
    result = runner(args)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(detail or f"gcloud {context} failed")
    if not result.stdout.strip():
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gcloud {context} returned invalid JSON: {exc}") from exc


def _run_logging(
    settings: _Settings,
    log_filter: str,
    env: Mapping[str, str],
    runner: GcloudRunner,
    sleep: Callable[[float], None],
) -> list[dict[str, Any]]:
    command = [
        "gcloud", "logging", "read", log_filter, "--project", settings.project,
        "--format=json", f"--limit={settings.log_limit}",
    ]
    attempts, seconds = checks.log_query_retry_config(env)
    detail = ""
    for attempt in range(1, attempts + 1):
        result = runner(command)
        if result.returncode == 0:
            if not result.stdout.strip():
                return []
            try:
                payload = json.loads(result.stdout)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"gcloud returned invalid JSON: {exc}") from exc
            return payload if isinstance(payload, list) else []
        detail = (result.stderr or result.stdout or "").strip()
        if attempt >= attempts or not checks.is_retryable_log_query_error(detail):
            break
        sleep(seconds * attempt)
    suffix = f" after {attempts} attempt(s)" if attempts > 1 else ""
    raise RuntimeError((detail or "gcloud logging read failed") + suffix)


def _revision_started_at(
    project: str, service: str, region: str, runner: GcloudRunner,
) -> dt.datetime | None:
    if not region:
        return None
    payload = _run_gcloud_json(
        ["gcloud", "run", "services", "describe", service, "--project", project,
         "--region", region, "--format=json"],
        f"run services describe {service}", runner,
    )
    status = payload.get("status") if isinstance(payload, Mapping) else None
    revision = str(status.get("latestReadyRevisionName") or "").strip() if isinstance(
        status, Mapping
    ) else ""
    if not revision:
        return None
    revision_payload = _run_gcloud_json(
        ["gcloud", "run", "revisions", "describe", revision, "--project", project,
         "--region", region, "--format=json"],
        f"run revisions describe {revision}", runner,
    )
    metadata = revision_payload.get("metadata") if isinstance(
        revision_payload, Mapping
    ) else None
    return checks.parse_timestamp(metadata.get("creationTimestamp")) if isinstance(
        metadata, Mapping
    ) else None


def _collect_cloud_run(
    profile: RuntimeGuardProfile,
    settings: _Settings,
    env: Mapping[str, str],
    services: Sequence[str],
    since: dt.datetime,
    runner: GcloudRunner,
    sleep: Callable[[float], None],
    stderr: TextIO,
    state: _State,
    hook: DedupeHook,
) -> None:
    for service in services:
        region = settings.region or checks.region_for_service(service, env, profile)
        try:
            revision_start = (
                _revision_started_at(settings.project, service, region, runner)
                if settings.ignore_pre_ready_logs else None
            )
        except RuntimeError as exc:
            revision_start = None
            detail = (f"Unable to resolve latest ready revision for {service}; "
                      f"using lookback window: {exc}") if profile.verbose_gcloud_errors else (
                      "Unable to resolve latest ready revision for a monitored "
                      "service; using lookback window.")
            print(detail, file=stderr)
        service_since = (
            revision_start if revision_start and revision_start > since else since
        )
        state.service_since[service] = service_since
        log_filter = checks.cloud_run_log_filter(
            service, checks.format_timestamp(service_since), region,
            timestamp_last=profile.timestamp_filter_last,
        )
        try:
            entries = _run_logging(settings, log_filter, env, runner, sleep)
        except RuntimeError as exc:
            state.issues.append(checks.notice(
                env, "runtime_guard_cloud_run_log_query_failed", service=service
            ))
            state.display_issues.append(checks.notice(
                env, "runtime_guard_cloud_run_log_query_failed",
                service=checks.display_service(env),
            ))
            if profile.verbose_gcloud_errors:
                print(f"Cloud Run log query failed for {service}: {exc}", file=stderr)
            continue
        state.queried_services.add(service)
        failures = [e for e in entries if checks.is_failure(e, env, profile)]
        state.cloud_run_failures[service] = failures
        count = sum(1 for entry in entries if checks.is_success(entry))
        state.success_by_service[service] = count
        state.success_count += count
        if failures:
            state.issues.append(checks.notice(
                env, "runtime_guard_cloud_run_failure_logs",
                count=len(failures), service=service,
            ))
            state.display_issues.append(checks.display_failure_count(
                env, len(failures), f"Cloud Run ({checks.display_service(env)})"
            ))
            state.event_ids.extend(hook.event_id(entry) for entry in failures)


def _collect_scheduler(
    profile: RuntimeGuardProfile,
    settings: _Settings,
    env: Mapping[str, str],
    scheduler_pattern: str,
    since: dt.datetime,
    runner: GcloudRunner,
    sleep: Callable[[float], None],
    stderr: TextIO,
    state: _State,
    hook: DedupeHook,
) -> None:
    if not settings.check_scheduler:
        return
    if not scheduler_pattern:
        print("Skipping Cloud Scheduler check because no scheduler job pattern "
              "could be derived.", file=stderr)
        return
    log_filter = (
        f'resource.type="cloud_scheduler_job" AND '
        f'timestamp >= "{checks.format_timestamp(since)}"'
    )
    try:
        regex = re.compile(scheduler_pattern)
        entries = _run_logging(settings, log_filter, env, runner, sleep)
        entries = [
            entry for entry in entries
            if regex.search(checks.entry_job_name(entry).rsplit("/", 1)[-1])
        ]
        failures: list[Entry] = []
        for entry in entries:
            if not checks.is_failure(entry, env, profile):
                continue
            stamp = checks.parse_timestamp(entry.get("timestamp"))
            entry_since = checks.scheduler_entry_since(
                entry, state.service_since, since
            )
            if stamp and stamp < entry_since:
                continue
            if checks.is_duplicate_scheduler_failure(entry, state.cloud_run_failures):
                continue
            failures.append(entry)
        if failures:
            state.issues.append(checks.notice(
                env, "runtime_guard_scheduler_failure_logs", count=len(failures)
            ))
            state.display_issues.append(checks.display_failure_count(
                env, len(failures), "Cloud Scheduler"
            ))
            state.event_ids.extend(hook.event_id(entry) for entry in failures)
    except re.error:
        state.scheduler_invalid = True
        issue = ("调度检查配置无效" if checks.notification_locale(env) == "zh"
                 else "Scheduler check configuration is invalid")
        state.issues.append(issue)
        state.display_issues.append(issue)
    except RuntimeError as exc:
        state.issues.append(checks.notice(
            env, "runtime_guard_scheduler_log_query_failed"
        ))
        state.display_issues.append(checks.notice(
            env, "runtime_guard_scheduler_log_query_failed"
        ))
        if profile.verbose_gcloud_errors:
            print(f"Cloud Scheduler log query failed: {exc}", file=stderr)


def _success_text(
    profile: RuntimeGuardProfile, settings: _Settings, services: Sequence[str],
) -> str:
    service_text = ", ".join(services) if services else "<none configured>"
    if profile.success_line_style == "count":
        return f"Runtime guard OK: monitored_services={len(services)}, lookback={settings.lookback_minutes}m"
    if profile.success_line_style == "no-alerts":
        return (f"Runtime guard found no configured log alerts for {settings.name}: "
                f"services={service_text}, lookback={settings.lookback_minutes}m. "
                "Business-cycle completion is not checked.")
    return f"Runtime guard OK for {settings.name}: services={service_text}, lookback={settings.lookback_minutes}m"


def run_runtime_guard(
    profile: RuntimeGuardProfile,
    *,
    env: Mapping[str, str] | None = None,
    options: GuardOptions | None = None,
    gcloud: GcloudRunner | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: dt.datetime | None = None,
    dedupe: DedupeHook | None = None,
    notifier: Notifier | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run one guard cycle and return the workflow exit code."""
    env_map = dict(os.environ if env is None else env)
    out, err = stdout or sys.stdout, stderr or sys.stderr
    runner, hook = gcloud or _run_gcloud, dedupe or _NO_DEDUPE
    settings, state = _resolve(profile, env_map, options or GuardOptions()), _State()
    since = (now or dt.datetime.now(dt.timezone.utc)).replace(microsecond=0) - (
        dt.timedelta(minutes=settings.lookback_minutes)
    )

    try:
        services = checks.load_services(env_map, profile, cli_services=settings.services)
        if (profile.fail_on_enabled_targets_without_services and not services
                and checks.enabled_runtime_target_configured(env_map)):
            issue = checks.notice(env_map, "runtime_guard_service_configuration_error")
            state.issues.append(issue)
            state.display_issues.append(issue)
    except RuntimeError as exc:
        services = []
        issue = checks.notice(env_map, "runtime_guard_service_configuration_error")
        state.issues.append(issue)
        state.display_issues.append(issue)
        if profile.verbose_gcloud_errors:
            print(f"service configuration error: {exc}", file=err)

    scheduler_pattern = settings.scheduler_job_pattern or (
        checks.scheduler_job_pattern_for_services(services)
    )
    _collect_cloud_run(
        profile, settings, env_map, services, since, runner, sleep, err, state, hook
    )
    if services and settings.require_success:
        for service in (
            service for service in services
            if service in state.queried_services
            and state.success_by_service.get(service, 0) == 0
        ):
            state.issues.append(checks.notice(
                env_map, "runtime_guard_no_successful_request", service=service,
                lookback_minutes=settings.lookback_minutes,
            ))
            state.display_issues.append(checks.notice(
                env_map, "runtime_guard_no_successful_request",
                service=checks.display_service(env_map),
                lookback_minutes=settings.lookback_minutes,
            ))
    _collect_scheduler(
        profile, settings, env_map, scheduler_pattern, since, runner, sleep,
        err, state, hook,
    )

    if not state.issues:
        hook.clear_issues()
        unit = "HTTP 2xx/3xx requests" if profile.success_line_style == "no-alerts" else "successes"
        print(f"{_success_text(profile, settings, services)}; {unit}={state.success_count}", file=out)
        return 0
    context: dict[str, object] = {"lookback_minutes": settings.lookback_minutes}
    context.update({"project": settings.project} if profile.include_project_in_alert_context else {})
    message = format_operational_alert(
        locale=checks.notification_locale(env_map), alert_type="runtime_guard",
        name=(settings.name if profile.alert_name_from_env else profile.alert_name), context=context,
        issues=(state.display_issues if profile.localize_alert_issues and state.display_issues else state.issues),
        technical_details=(),  # keep provider audit payloads in their source logs
        workflow_url=(
            f"{env_map['GITHUB_SERVER_URL']}/{env_map['GITHUB_REPOSITORY']}/actions/runs/{env_map['GITHUB_RUN_ID']}"
            if env_map.get("GITHUB_SERVER_URL") and env_map.get("GITHUB_REPOSITORY") and env_map.get("GITHUB_RUN_ID") else ""),
    )
    print(message, file=out)
    decision = hook.decide(
        name=settings.name, issues=state.issues, event_ids=state.event_ids
    )
    print(decision.log_line(), file=out)
    exit_code = int(settings.fail_workflow_on_alert or state.scheduler_invalid)
    if not decision.send:
        if profile.alert_name_from_env:
            print(f"Runtime guard alert suppressed as a repeat for {settings.name}; "
                  "no new failure entries.", file=out)
        else:
            print("Runtime guard alert suppressed as a repeat; no new failure entries.", file=out)
        return exit_code
    if notifier is not None:
        notifier(message[:3900])
    else:
        secret_env = dict(env_map)
        if not secret_env.get("TELEGRAM_TOKEN_SECRET_PROJECT"):
            secret_env["GCP_PROJECT_ID"] = settings.project

        def _load_secret(secret: str) -> str:
            if profile.verbose_gcloud_errors:
                return load_telegram_token_from_secret(secret, env=secret_env, runner=runner)
            try:
                return runner(
                    ["secrets", "versions", "access", "latest", f"--secret={secret}",
                     f"--project={secret_env.get('TELEGRAM_TOKEN_SECRET_PROJECT') or settings.project}"],
                    False,
                ).strip()
            except RuntimeError:
                print("Failed to load Telegram bot token from Secret Manager", file=err)
                return ""

        send_telegram(
            message[:3900], env=secret_env, disable_link_preview=profile.disable_link_preview,
            token_loader=_load_secret,
        )
    return exit_code


def build_parser(profile: RuntimeGuardProfile) -> argparse.ArgumentParser:
    """Build the CLI parser; defaults are resolved from env/profile."""
    parser = argparse.ArgumentParser(
        prog="cloud-run-runtime-guard",
        description=f"Check Cloud Run and Cloud Scheduler logs. Profile: {profile.alert_name}.",
    )
    parser.add_argument("--project", help="GCP project id")
    parser.add_argument("--name", help="guard name used for alert de-duplication")
    parser.add_argument("--service", action="append", default=None, metavar="SERVICE")
    parser.add_argument("--region", help="Cloud Run region override")
    parser.add_argument("--lookback-minutes", type=int, default=None)
    parser.add_argument("--log-limit", type=int, default=None)
    parser.add_argument("--require-success", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--fail-workflow-on-alert", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--check-scheduler", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--ignore-pre-ready-logs", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--scheduler-job-pattern", default=None)
    return parser


def main(
    profile: RuntimeGuardProfile,
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    gcloud: GcloudRunner | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: dt.datetime | None = None,
    dedupe: DedupeHook | None = None,
    notifier: Notifier | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """CLI entry point used by a platform's thin ``scripts`` wrapper."""
    parser = build_parser(profile)
    args = parser.parse_args(argv)
    options = GuardOptions(
        project=args.project, name=args.name, services=tuple(args.service or ()),
        region=args.region, lookback_minutes=args.lookback_minutes,
        log_limit=args.log_limit, require_success=args.require_success,
        fail_workflow_on_alert=args.fail_workflow_on_alert,
        check_scheduler=args.check_scheduler,
        ignore_pre_ready_logs=args.ignore_pre_ready_logs,
        scheduler_job_pattern=args.scheduler_job_pattern,
    )
    try:
        return run_runtime_guard(
            profile, env=env, options=options, gcloud=gcloud, sleep=sleep,
            now=now, dedupe=dedupe, notifier=notifier, stdout=stdout, stderr=stderr,
        )
    except GuardConfigurationError as exc:
        parser.error(str(exc))
