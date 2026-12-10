"""Pure checks and parsing helpers for the shared Cloud Run runtime guard."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from quant_platform_kit.common.operational_notification_localization import (
    operational_notification_text,
    resolve_operational_notification_locale,
)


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


Entry = Mapping[str, Any]
ERROR_SEVERITIES = frozenset({"ERROR", "CRITICAL", "ALERT", "EMERGENCY"})
FAILURE_WORDS = (
    "DEADLINE_EXCEEDED", "INTERNAL_ERROR", "PERMISSION_DENIED",
    "UNAUTHENTICATED", "URL_ERROR", "URL_UNREACHABLE",
)
SCHEDULER_CLOUD_RUN_DEDUP_SECONDS = 120
DEFAULT_LOG_QUERY_MAX_ATTEMPTS = 3
DEFAULT_LOG_QUERY_RETRY_SECONDS = 1.0
RETRYABLE_LOG_QUERY_MARKERS = (
    "http 429", "http 500", "http 502", "http 503", "http 504",
    '"code": 429', '"code": 500', '"code": 502', '"code": 503', '"code": 504',
    "internal error", "unavailable", "timed out", "network connectivity",
    "connection reset", "rate limit",
)


def split_values(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in re.split(r"[,;\n]+", raw) if part.strip()]


def env_bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    value = (env.get(name) or "").strip().lower()
    return default if not value else value in {"1", "true", "yes", "y", "on"}


def notification_locale(env: Mapping[str, str]) -> str:
    return resolve_operational_notification_locale(env.get("NOTIFY_LANG"))


def notice(env: Mapping[str, str], key: str, /, **values: object) -> str:
    return operational_notification_text(notification_locale(env), key, **values)


def display_service(env: Mapping[str, str]) -> str:
    return "受监控服务" if notification_locale(env) == "zh" else "monitored service"


def display_failure_count(env: Mapping[str, str], count: int, source: str) -> str:
    if notification_locale(env) == "zh":
        return f"{source}：检测到 {count} 条失败记录；原因和当前状态待核对"
    plural = "s" if count != 1 else ""
    return (
        f"{source}: Detected {count} failure record{plural}; "
        "cause and current status require verification"
    )


def load_services(
    env: Mapping[str, str],
    profile: RuntimeGuardProfile,
    cli_services: Sequence[str] = (),
) -> list[str]:
    """Resolve services from CLI/env variables and enabled runtime targets."""
    services: list[str] = list(cli_services)
    if not services:
        for name in profile.service_env_vars:
            services.extend(split_values(env.get(name)))
    explicit_services = bool(services)
    enabled: list[str] = []
    disabled: list[str] = []
    raw_targets = (env.get("CLOUD_RUN_SERVICE_TARGETS_JSON") or "").strip()
    if raw_targets:
        try:
            payload = json.loads(raw_targets)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"CLOUD_RUN_SERVICE_TARGETS_JSON is invalid: {exc}"
            ) from exc
        defaults = payload.get("defaults") if isinstance(payload, dict) else {}
        defaults = defaults if isinstance(defaults, dict) else {}
        targets = payload.get("targets") if isinstance(payload, dict) else payload
        for target in targets if isinstance(targets, list) else []:
            if not isinstance(target, dict):
                continue
            names = target_service_names(target, defaults)
            (enabled if target_enabled(target, defaults) else disabled).extend(names)
    if not cli_services and not (profile.explicit_services_override_targets and explicit_services):
        services.extend(enabled)
    if not services and not explicit_services and not enabled:
        services.extend(profile.default_service_names)
    removed = set(disabled) - set(enabled)
    return list(dict.fromkeys(s for s in services if s not in removed))


def enabled_runtime_target_configured(env: Mapping[str, str]) -> bool:
    raw = (env.get("RUNTIME_TARGET_ENABLED") or "").strip()
    if raw and coerce_bool(raw, False):
        return True
    raw_targets = (env.get("CLOUD_RUN_SERVICE_TARGETS_JSON") or "").strip()
    if not raw_targets:
        return False
    try:
        payload = json.loads(raw_targets)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"CLOUD_RUN_SERVICE_TARGETS_JSON is invalid: {exc}"
        ) from exc
    defaults = payload.get("defaults") if isinstance(payload, dict) else {}
    defaults = defaults if isinstance(defaults, dict) else {}
    targets = payload.get("targets") if isinstance(payload, dict) else payload
    if not isinstance(targets, list):
        return False
    return any(
        isinstance(t, dict) and target_enabled(t, defaults) for t in targets
    )


def cloud_run_log_filter(
    service: str,
    since_text: str,
    region: str = "",
    *,
    timestamp_last: bool = False,
) -> str:
    parts = ['resource.type="cloud_run_revision"']
    parts.append(f'resource.labels.service_name="{service}"')
    if not timestamp_last:
        parts.append(f'timestamp >= "{since_text}"')
    if region:
        parts.append(f'resource.labels.location="{region}"')
    if timestamp_last:
        parts.append(f'timestamp >= "{since_text}"')
    return " AND ".join(parts)


def scheduler_job_names(service: str) -> list[str]:
    service_name = str(service or "").strip()
    if not service_name:
        return []
    aliases = [service_name]
    if service_name.endswith("-service"):
        aliases.append(service_name.removesuffix("-service"))
    return list(dict.fromkeys(
        f"{alias}{suffix}"
        for alias in aliases
        for suffix in ("-scheduler", "-probe-scheduler", "-precheck-scheduler")
    ))


def scheduler_job_pattern_for_services(services: Sequence[str]) -> str:
    names = list(dict.fromkeys(
        name for service in services for name in scheduler_job_names(service)
    ))
    if not names:
        return ""
    return r"^(?:" + "|".join(re.escape(name) for name in names) + r")\Z"


def job_matches_service(job_name: str, service: str) -> bool:
    normalized = str(job_name or "").strip().rsplit("/", 1)[-1]
    return normalized in scheduler_job_names(service)


def entry_job_name(entry: Entry) -> str:
    resource = entry.get("resource")
    labels = resource.get("labels") if isinstance(resource, Mapping) else {}
    return str(labels.get("job_id") or labels.get("job_name") or "") if isinstance(labels, dict) else ""


def scheduler_entry_since(
    entry: Entry,
    service_since_by_name: Mapping[str, dt.datetime],
    fallback: dt.datetime,
) -> dt.datetime:
    matches = [
        service_since
        for service, service_since in service_since_by_name.items()
        if job_matches_service(entry_job_name(entry), service)
    ]
    return max(matches) if matches else fallback


def is_duplicate_scheduler_failure(
    entry: Entry,
    cloud_run_failures_by_service: Mapping[str, Sequence[Entry]],
) -> bool:
    scheduler_timestamp = parse_timestamp(entry.get("timestamp"))
    job_name = entry_job_name(entry)
    if scheduler_timestamp is None or not job_name:
        return False
    tolerance = dt.timedelta(seconds=SCHEDULER_CLOUD_RUN_DEDUP_SECONDS)
    for service, failures in cloud_run_failures_by_service.items():
        if not job_matches_service(job_name, service):
            continue
        for failure in failures:
            cloud_run_timestamp = parse_timestamp(failure.get("timestamp"))
            if (cloud_run_timestamp is not None
                    and abs(scheduler_timestamp - cloud_run_timestamp) <= tolerance):
                return True
    return False


def log_query_retry_config(env: Mapping[str, str]) -> tuple[int, float]:
    try:
        attempts = int(
            env.get("RUNTIME_GUARD_LOG_QUERY_MAX_ATTEMPTS")
            or DEFAULT_LOG_QUERY_MAX_ATTEMPTS
        )
    except ValueError:
        attempts = DEFAULT_LOG_QUERY_MAX_ATTEMPTS
    try:
        seconds = float(
            env.get("RUNTIME_GUARD_LOG_QUERY_RETRY_SECONDS")
            or DEFAULT_LOG_QUERY_RETRY_SECONDS
        )
    except ValueError:
        seconds = DEFAULT_LOG_QUERY_RETRY_SECONDS
    return max(1, min(attempts, 5)), max(0.0, min(seconds, 10.0))


def is_retryable_log_query_error(detail: str) -> bool:
    normalized = detail.lower()
    if "403" in normalized or "permission_denied" in normalized:
        return False
    return any(marker in normalized for marker in RETRYABLE_LOG_QUERY_MARKERS)


def parse_timestamp(value: object) -> dt.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def format_timestamp(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def target_configuration(env: Mapping[str, str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw = (env.get("CLOUD_RUN_SERVICE_TARGETS_JSON") or "").strip()
    if not raw:
        return [], {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return [], {}
    defaults = payload.get("defaults") if isinstance(payload, dict) else {}
    defaults = defaults if isinstance(defaults, dict) else {}
    targets = payload.get("targets") if isinstance(payload, dict) else payload
    if not isinstance(targets, list):
        return [], defaults
    return [target for target in targets if isinstance(target, dict)], defaults


def target_field(target: Entry, defaults: Entry, *names: str) -> Any:
    target_env = target.get("env") if isinstance(target.get("env"), dict) else {}
    defaults_env = defaults.get("env") if isinstance(defaults.get("env"), dict) else {}
    for source in (target, target_env, defaults, defaults_env):
        for name in names:
            if name in source:
                return source[name]
    return None


def runtime_target(target: Entry, defaults: Entry | None = None) -> dict[str, Any]:
    value = target_field(target, defaults or {}, "runtime_target", "runtime_target_json")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = {}
    return value if isinstance(value, dict) else {}


def coerce_bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    return default if not text else text in {"1", "true", "yes", "y", "on"}


def target_enabled(target: Entry, defaults: Entry | None = None) -> bool:
    defaults = defaults or {}
    payload = runtime_target(target, defaults)
    value = target_field(
        target, defaults, "runtime_target_enabled", "RUNTIME_TARGET_ENABLED"
    )
    if value is not None:
        return coerce_bool(value, True)
    for key in ("runtime_target_enabled", "RUNTIME_TARGET_ENABLED"):
        if key in payload:
            return coerce_bool(payload.get(key), True)
    return True


def target_service_names(target: Entry, defaults: Entry | None = None) -> list[str]:
    defaults = defaults or {}
    payload = runtime_target(target, defaults)
    value = target_field(
        target, defaults, "service", "service_name", "cloud_run_service"
    )
    if value is None:
        for key in ("service", "service_name", "cloud_run_service"):
            if payload.get(key):
                value = payload[key]
                break
    return split_values(str(value)) if value else []


def region_for_service(
    service: str, env: Mapping[str, str], profile: RuntimeGuardProfile
) -> str:
    targets, defaults = target_configuration(env)
    for target in targets:
        if service not in target_service_names(target, defaults):
            continue
        payload = runtime_target(target, defaults)
        for key in ("region", "cloud_run_region", "location"):
            value = target_field(target, defaults, key) or payload.get(key)
            if value:
                return str(value).strip()
    for name in profile.region_env_vars:
        value = (env.get(name) or "").strip()
        if value:
            return value
    return profile.default_region


def entry_status(entry: Entry) -> int | None:
    request = entry.get("httpRequest")
    value = request.get("status") if isinstance(request, Mapping) else None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def entry_text(entry: Entry) -> str:
    chunks = [str(entry[key]) for key in ("textPayload", "message") if entry.get(key)]
    chunks.extend(
        json.dumps(entry[key], sort_keys=True)
        for key in ("jsonPayload", "protoPayload")
        if entry.get(key)
    )
    return " ".join(chunks)


def request_path(entry: Entry) -> str:
    request = entry.get("httpRequest")
    url = str(request.get("requestUrl") or "").strip() if isinstance(request, Mapping) else ""
    return urlparse(url).path if url else ""


def is_ignorable_monitor_dispatch_capacity_warning(
    entry: Entry, env: Mapping[str, str]
) -> bool:
    if not env_bool(env, "RUNTIME_GUARD_IGNORE_MONITOR_DISPATCH_CAPACITY_WARNINGS", True):
        return False
    return (
        entry_status(entry) == 429
        and request_path(entry) == "/monitor-dispatch"
        and "NO AVAILABLE INSTANCE" in entry_text(entry).upper()
    )


def live_continuity_state(env: Mapping[str, str]) -> str:
    raw = (env.get("RUNTIME_TARGET_JSON") or "").strip()
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return ""
    continuity = payload.get("live_continuity") if isinstance(payload, dict) else None
    return str(continuity.get("state") or "").strip() if isinstance(continuity, dict) else ""


def is_ignorable_active_lkg_reconcile_gate_reject(
    entry: Entry, env: Mapping[str, str]
) -> bool:
    if not env_bool(env, "RUNTIME_TARGET_ENABLED", False):
        return False
    if live_continuity_state(env) != "ACTIVE_LKG":
        return False
    return entry_status(entry) == 503 and request_path(entry) == "/reconcile"


def is_failure(
    entry: Entry, env: Mapping[str, str], profile: RuntimeGuardProfile
) -> bool:
    if is_ignorable_monitor_dispatch_capacity_warning(entry, env):
        return False
    if profile.ignore_active_lkg_reconcile_gates and env_bool(
        env, "RUNTIME_GUARD_IGNORE_ACTIVE_LKG_RECONCILE_GATE_REJECTS", False
    ) and is_ignorable_active_lkg_reconcile_gate_reject(entry, env):
        return False
    severity = str(entry.get("severity") or "").upper()
    status = entry_status(entry)
    text = entry_text(entry).upper()
    return (
        severity in ERROR_SEVERITIES
        or (status is not None and status >= 400)
        or any(word in text for word in FAILURE_WORDS)
    )


def is_success(entry: Entry) -> bool:
    status = entry_status(entry)
    return status is not None and 200 <= status < 400
