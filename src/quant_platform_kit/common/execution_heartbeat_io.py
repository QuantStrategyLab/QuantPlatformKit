"""Shared I/O helpers for broker execution-report heartbeat scripts.

These helpers cover the parts that were byte-identical across the broker
heartbeat scripts: environment parsing, runtime-target schedules, report
timestamps/URIs, GCS and Cloud Scheduler calls, and Telegram delivery.

The module is standard library plus ``quant_platform_kit.common``.  Broker
packages, ``quant_platform_kit.cloud`` and ``quant_platform_kit.notifications``
must not be imported here; process and network boundaries are injectable so
tests do not need to patch module globals.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from quant_platform_kit.common.operational_notification_localization import (
    operational_notification_text,
    resolve_operational_notification_locale,
)


_TELEGRAM_RETRY_AFTER_MAX_SECONDS = 15
_TELEGRAM_ERROR_BODY_MAX_BYTES = 64 * 1024


def split_values(raw: str | None) -> list[str]:
    """Split a comma/semicolon/newline separated environment value."""

    if not raw:
        return []
    return [part.strip() for part in re.split(r"[,;\n]+", raw) if part.strip()]


def env_bool(
    name: str,
    default: bool = False,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Read a boolean environment flag, returning ``default`` when unset."""

    value = (_environment(env).get(name) or "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "y", "on"}


def enabled_value(value: Any, *, default: bool = True) -> bool:
    """Interpret an optional enabled flag; only explicit falsey text disables."""

    if value is None:
        return default
    text = str(value).strip().lower()
    if not text:
        return default
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return True


def notification_locale(env: Mapping[str, str] | None = None) -> str:
    return resolve_operational_notification_locale(
        _environment(env).get("NOTIFY_LANG")
    )


def notice(
    key: str,
    /,
    *,
    env: Mapping[str, str] | None = None,
    **values: object,
) -> str:
    return operational_notification_text(notification_locale(env), key, **values)


def write_assessment(
    status: str,
    reason: str,
    *,
    env: Mapping[str, str] | None = None,
) -> None:
    """Publish bounded machine-readable facts independently of log wording."""

    path = _environment(env).get("RUNTIME_HEARTBEAT_ASSESSMENT_PATH")
    if path:
        Path(path).write_text(json.dumps({"status": status, "reason": reason}) + "\n")


def runtime_target_payload(
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    raw = (_environment(env).get("RUNTIME_TARGET_JSON") or "").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def runtime_target_enabled(env: Mapping[str, str] | None = None) -> bool:
    environment = _environment(env)
    value: Any = environment.get("RUNTIME_TARGET_ENABLED")
    if value is None or not str(value).strip():
        value = runtime_target_payload(environment).get("runtime_target_enabled")
    return enabled_value(value, default=True)


def runtime_target_scheduler(
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    payload = runtime_target_payload(env)
    scheduler = payload.get("scheduler")
    return scheduler if isinstance(scheduler, dict) else {}


def _parse_dom_part(part: str) -> set[int] | None:
    has_step = "/" in part
    step = 1
    if has_step:
        part, step_text = part.split("/", 1)
        try:
            step = int(step_text)
        except ValueError:
            return None
        if step <= 0:
            return None
    if part in {"*", "?"}:
        return set(range(1, 32, step)) if has_step else None
    if "-" in part:
        start_text, end_text = part.split("-", 1)
        try:
            start, end = int(start_text), int(end_text)
        except ValueError:
            return None
        if start > end:
            return None
        return {day for day in range(start, end + 1, step) if 1 <= day <= 31}
    try:
        day = int(part)
    except ValueError:
        return None
    if not (1 <= day <= 31):
        return set()
    return set(range(day, 32, step)) if has_step else {day}


def parse_schedule_day_of_month_field(raw: str) -> set[int] | None:
    """Parse a cron day-of-month field; ``None`` means "any day"."""

    text = str(raw or "").strip()
    if not text or text in {"*", "?"}:
        return None
    days: set[int] = set()
    for chunk in text.split(","):
        part = chunk.strip()
        if not part:
            continue
        parsed = _parse_dom_part(part)
        if parsed is None:
            return None
        days.update(parsed)
    return days or None


def heartbeat_skip_reason_for_schedule(
    since: dt.datetime,
    now: dt.datetime,
    *,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Skip reason when the target's monthly main schedule is not due."""

    scheduler = runtime_target_scheduler(env)
    cron = str(scheduler.get("main_time") or "").strip()
    fields = cron.split()
    if len(fields) != 5:
        return None
    # Standard 5-field cron ORs a restricted day-of-week with day-of-month and
    # honors month restrictions; fail open whenever those fields are restricted.
    if fields[3] not in {"*", "?"} or fields[4] not in {"*", "?"}:
        return None
    expected_days = parse_schedule_day_of_month_field(fields[2])
    if not expected_days:
        return None
    timezone_name = str(scheduler.get("timezone") or "UTC").strip() or "UTC"
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        timezone = dt.timezone.utc
        timezone_name = "UTC"
    local_since_date = since.astimezone(timezone).date()
    local_now_date = now.astimezone(timezone).date()
    cursor = local_since_date
    while cursor <= local_now_date:
        if cursor.day in expected_days:
            return None
        cursor += dt.timedelta(days=1)
    day_text = ",".join(str(day) for day in sorted(expected_days))
    return (
        f"runtime scheduler main_time is not due today "
        f"({timezone_name} date_window={local_since_date.isoformat()}.."
        f"{local_now_date.isoformat()}; expected day(s)={day_text})"
    )


def market_closed_by_calendar(
    since: dt.datetime,
    now: dt.datetime,
    *,
    exchange: str,
) -> bool | None:
    """Recheck that no session overlapped ``[since, now]``.

    Returns ``None`` when the calendar library is unavailable or the calendar
    cannot be resolved, so callers can keep the report visible instead of
    treating an unknown calendar as proof of closure.
    """

    try:
        import exchange_calendars as xcals

        started = _as_utc_aware(since)
        finished = _as_utc_aware(now)
        if finished < started:
            return False
        calendar = xcals.get_calendar(exchange)
        # Pad by one day on both sides so sessions labeled on Monday that open
        # Sunday evening UTC (or cross UTC midnight) are never skipped.
        sessions = calendar.sessions_in_range(
            started.date() - dt.timedelta(days=1),
            finished.date() + dt.timedelta(days=1),
        )
        if len(sessions) == 0:
            return True
        for session in sessions:
            opened = _as_utc_aware(calendar.session_open(session))
            closed = _as_utc_aware(calendar.session_close(session))
            if closed <= opened:
                return None
            if started <= closed and finished >= opened:
                return False
        return True
    except Exception:  # noqa: BLE001 - an unreadable calendar is never closure
        return None


def parse_timestamp(value: Any, *, require_timezone: bool = False) -> dt.datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if require_timezone:
            return None
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def month_segments(start: dt.datetime, end: dt.datetime) -> list[str]:
    """UTC month buckets (``YYYY-MM``) covering both endpoints."""

    start_utc = _as_utc(start)
    end_utc = _as_utc(end)
    months: list[str] = []
    cursor = dt.datetime(start_utc.year, start_utc.month, 1, tzinfo=dt.timezone.utc)
    end_cursor = dt.datetime(end_utc.year, end_utc.month, 1, tzinfo=dt.timezone.utc)
    while cursor <= end_cursor:
        months.append(f"{cursor.year:04d}-{cursor.month:02d}")
        if cursor.month == 12:
            cursor = dt.datetime(cursor.year + 1, 1, 1, tzinfo=dt.timezone.utc)
        else:
            cursor = dt.datetime(cursor.year, cursor.month + 1, 1, tzinfo=dt.timezone.utc)
    return months


def base_report_uris(
    env: Mapping[str, str] | None = None,
    *,
    include_firstrade_state_bucket: bool = False,
) -> list[str]:
    """Report roots from environment settings, de-duplicated and unslashed.

    Firstrade's state bucket is opt-in so other brokers never inherit that
    lookup by accident.
    """

    environment = _environment(env)
    uris = split_values(environment.get("RUNTIME_HEARTBEAT_GCS_URIS"))
    uris.extend(split_values(environment.get("EXECUTION_REPORT_GCS_URI")))

    if include_firstrade_state_bucket:
        state_bucket = (environment.get("FIRSTRADE_GCS_STATE_BUCKET") or "").strip()
        if state_bucket:
            state_prefix = (
                environment.get("FIRSTRADE_STATE_PREFIX") or "firstrade-platform"
            ).strip("/")
            base = f"gs://{state_bucket}"
            if state_prefix:
                base = f"{base}/{state_prefix}"
            uris.append(f"{base}/strategy-runs")

    seen: set[str] = set()
    unique: list[str] = []
    for uri in uris:
        clean = uri.rstrip("/")
        if clean and clean not in seen:
            seen.add(clean)
            unique.append(clean)
    return unique


def report_globs(
    since: dt.datetime,
    now: dt.datetime,
    *,
    env: Mapping[str, str] | None = None,
    base_uris: Sequence[str] | None = None,
) -> list[str]:
    environment = _environment(env)
    explicit = split_values(environment.get("RUNTIME_HEARTBEAT_GCS_GLOBS"))
    if explicit:
        return explicit
    globs: list[str] = []
    platform = (environment.get("RUNTIME_HEARTBEAT_REPORT_PLATFORM") or "").strip("/")
    for base in base_uris if base_uris is not None else base_report_uris(environment):
        if platform and not base.rstrip("/").endswith(f"/{platform}"):
            base = f"{base}/{platform}"
        for month in month_segments(since, now):
            globs.append(f"{base}/**/{month}/*.json")
    return globs


def object_uri(entry: Mapping[str, Any]) -> str:
    return str(entry.get("url") or "").split("#", 1)[0]


def object_updated_at(entry: Mapping[str, Any]) -> dt.datetime | None:
    metadata = entry.get("metadata") or {}
    if not isinstance(metadata, Mapping):
        return None
    return parse_timestamp(metadata.get("updated") or metadata.get("timeCreated"))


def payload_service_name(payload: Mapping[str, Any]) -> str:
    runtime_target = payload.get("runtime_target")
    service = payload.get("service_name")
    if not service and isinstance(runtime_target, Mapping):
        service = runtime_target.get("service_name")
    return str(service or "").strip()


def payload_account_scope(payload: Mapping[str, Any]) -> str:
    for key in ("account_scope", "account_group", "account_region"):
        value = payload.get(key)
        if value:
            return str(value).strip()
    return ""


def payload_matches(
    payload: Mapping[str, Any],
    *,
    platform: str | None = None,
    services: Sequence[str] = (),
    account_scope: str | None = None,
) -> bool:
    """Apply the heartbeat's explicit platform/service/scope filters."""

    expected_platform = str(platform or "").strip().lower()
    if expected_platform:
        actual_platform = str(payload.get("platform") or "").strip().lower()
        if actual_platform != expected_platform:
            return False

    expected_scope = str(account_scope or "").strip().lower()
    if expected_scope:
        actual_scope = payload_account_scope(payload).lower()
        if actual_scope != expected_scope:
            return False

    if services:
        if payload_service_name(payload) not in {
            str(service).strip() for service in services
        }:
            return False
    return True


def report_status(payload: Mapping[str, Any]) -> str:
    summary = payload.get("summary")
    summary = summary if isinstance(summary, Mapping) else {}
    return str(payload.get("status") or summary.get("status") or "").strip()


def report_errors(payload: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    for scope in (payload, payload.get("summary"), payload.get("diagnostics")):
        if not isinstance(scope, Mapping):
            continue
        for key in (
            "errors",
            "error",
            "plugin_error",
            "persistence_error",
            "report_persistence_error",
            "strategy_plugin_error",
            "strategy_plugin_alert_error",
            "strategy_run_persistence_error",
            "market_hours_check_error",
        ):
            value = scope.get(key)
            if value:
                errors.extend(
                    str(item) for item in (value if isinstance(value, list) else [value])
                )
        error_summary = scope.get("error_summary")
        if isinstance(error_summary, Mapping) and error_summary.get("errors"):
            value = error_summary["errors"]
            errors.extend(
                str(item) for item in (value if isinstance(value, list) else [value])
            )
    return errors


def report_execution_status(payload: Mapping[str, Any]) -> str:
    summary = payload.get("summary")
    nested_status = summary.get("execution_status") if isinstance(summary, Mapping) else None
    return str(payload.get("execution_status") or nested_status or "").strip()


def report_notification_failure(payload: Mapping[str, Any]) -> str | None:
    scopes = [payload]
    summary = payload.get("summary")
    if isinstance(summary, Mapping):
        scopes.append(summary)
    suppressed = any(scope.get("notification_suppressed") is True for scope in scopes)
    for scope in scopes:
        delivery_summary = scope.get("notification_delivery_summary")
        if isinstance(delivery_summary, Mapping) and delivery_summary.get("all_acknowledged") is False:
            return "notification delivery not acknowledged"
        if scope.get("notification_error") and not suppressed:
            return "notification delivery failed"
    return None


def run_gcloud(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(args), text=True, capture_output=True, check=False)


def list_gcs_objects(
    glob: str,
    *,
    runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = run_gcloud,
) -> list[dict[str, Any]]:
    try:
        result = runner(["gcloud", "storage", "ls", "--json", glob])
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"gcloud storage ls failed for {glob}: {type(exc).__name__}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if "matched no objects" in detail.lower() or "no urls matched" in detail.lower():
            return []
        raise RuntimeError(detail or f"gcloud storage ls failed for {glob}")
    if not result.stdout.strip():
        return []
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"gcloud storage ls returned invalid JSON for {glob}: {exc}"
        ) from exc
    return payload if isinstance(payload, list) else []


def cat_gcs_json(
    uri: str,
    *,
    runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = run_gcloud,
) -> dict[str, Any]:
    clean_uri = uri.split("#", 1)[0]
    try:
        result = runner(["gcloud", "storage", "cat", clean_uri])
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Unable to read report {clean_uri}: {type(exc).__name__}", file=sys.stderr)
        return {}
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        print(f"Unable to read report {clean_uri}: {detail}", file=sys.stderr)
        return {}
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        print(f"Report is not valid JSON: {clean_uri}", file=sys.stderr)
        return {}
    return payload if isinstance(payload, dict) else {}


def scheduler_location(env: Mapping[str, str] | None = None) -> str:
    environment = _environment(env)
    return (
        environment.get("RUNTIME_HEARTBEAT_SCHEDULER_LOCATION")
        or environment.get("CLOUD_RUN_REGION")
        or "us-central1"
    )


def describe_scheduler_job(
    job_name: str,
    *,
    project: str | None,
    location: str | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = run_gcloud,
) -> dict[str, Any] | None:
    command = [
        "gcloud",
        "scheduler",
        "jobs",
        "describe",
        job_name,
        "--location",
        location or scheduler_location(env),
        "--format=json",
    ]
    if project:
        command.extend(["--project", project])
    try:
        result = runner(command)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            f"gcloud scheduler jobs describe failed for {job_name}: {type(exc).__name__}"
        ) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if "not_found" in detail.lower() or "not found" in detail.lower():
            return None
        raise RuntimeError(
            detail or f"gcloud scheduler jobs describe failed for {job_name}"
        )
    if not result.stdout.strip():
        return None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"gcloud scheduler jobs describe returned invalid JSON for {job_name}: {exc}"
        ) from exc
    return payload if isinstance(payload, dict) else None


def hydrate_runtime_target_schedules(
    targets: Sequence[dict[str, Any]],
    *,
    project: str | None,
    env: Mapping[str, str] | None = None,
    describe_job: Callable[..., dict[str, Any] | None] | None = None,
) -> list[dict[str, Any]]:
    """Fill incomplete target schedules from their Cloud Scheduler jobs."""

    environment = _environment(env)
    hydrated: list[dict[str, Any]] = []
    for target in targets:
        scheduler = target.get("scheduler")
        effective_scheduler = dict(scheduler) if isinstance(scheduler, dict) else {}
        if len(str(effective_scheduler.get("main_time") or "").split()) == 5:
            hydrated.append(target)
            continue
        if not env_bool(
            "RUNTIME_HEARTBEAT_SCHEDULER_AWARE", True, env=environment
        ):
            raise RuntimeError(
                "runtime target schedule is incomplete and scheduler lookup is disabled"
            )
        service = str(target.get("service") or "").strip()
        job = None
        for job_name in _scheduler_job_name_candidates(service):
            if describe_job is None:
                job = describe_scheduler_job(
                    job_name,
                    project=project,
                    env=environment,
                )
            else:
                job = describe_job(job_name, project=project)
            if job is not None:
                break
        schedule = str((job or {}).get("schedule") or "").strip()
        if len(schedule.split()) != 5:
            raise RuntimeError(
                "unable to resolve effective five-field scheduler cron for "
                f"{service or '<unknown-service>'}"
            )
        timezone_name = str((job or {}).get("timeZone") or "").strip()
        effective_scheduler["main_time"] = schedule
        if timezone_name:
            effective_scheduler["timezone"] = timezone_name
        hydrated.append({**target, "scheduler": effective_scheduler})
    return hydrated


def telegram_secret_project(env: Mapping[str, str] | None = None) -> str | None:
    environment = _environment(env)
    return (
        environment.get("RUNTIME_HEARTBEAT_GCP_PROJECT_ID")
        or environment.get("RUNTIME_GUARD_GCP_PROJECT_ID")
        or environment.get("GCP_PROJECT_ID")
        or environment.get("GOOGLE_CLOUD_PROJECT")
    )


def load_telegram_token_from_secret(
    secret_name: str,
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = run_gcloud,
) -> str | None:
    name = str(secret_name or "").strip()
    if not name:
        return None
    command = ["gcloud", "secrets", "versions", "access", "latest", "--secret", name]
    project = telegram_secret_project(env)
    if project:
        command.extend(["--project", project])
    try:
        result = runner(command)
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            "Unable to read Telegram token from Secret Manager: "
            f"{type(exc).__name__}",
            file=sys.stderr,
        )
        return None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        print(
            "Unable to read Telegram token from Secret Manager: "
            f"{detail or 'gcloud failed'}",
            file=sys.stderr,
        )
        return None
    token = result.stdout.strip()
    return token or None


def send_telegram(
    message: str,
    *,
    env: Mapping[str, str] | None = None,
    retry_429_once: bool = False,
    disable_link_preview: bool = False,
    urlopen: Any = None,
    token_loader: Callable[[str], str | None] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> bool:
    """Send ``message`` to every configured chat; return overall success."""

    environment = _environment(env)
    token = _telegram_token(environment, token_loader)
    targets = [
        (token, chat_id)
        for chat_id in split_values(environment.get("GLOBAL_TELEGRAM_CHAT_ID"))
        if token
    ]
    unique_targets = list(dict.fromkeys(targets))
    if not unique_targets:
        print(
            "No Telegram token/chat configured; unable to send heartbeat alert.",
            file=sys.stderr,
        )
        return False

    open_url = urlopen or urllib.request.urlopen
    pause = sleep or time.sleep
    base_url = "https://api.telegram.org"
    ok = True
    for token_value, chat_id in unique_targets:
        form = {"chat_id": chat_id, "text": message}
        if disable_link_preview:
            form["link_preview_options"] = json.dumps({"is_disabled": True})
        body = urllib.parse.urlencode(form).encode()
        request = urllib.request.Request(
            f"{base_url.rstrip('/')}/bot{token_value}/sendMessage",
            data=body,
            method="POST",
        )
        try:
            with open_url(request, timeout=15) as response:
                ok = ok and _response_ok(response)
        except urllib.error.HTTPError as exc:
            retry_after = (
                _telegram_retry_after_seconds(exc) if retry_429_once else None
            )
            if retry_after is None:
                ok = False
                print(
                    f"Telegram send failed: {type(exc).__name__}",
                    file=sys.stderr,
                )
                continue
            pause(retry_after)
            try:
                with open_url(request, timeout=15) as response:
                    ok = ok and _response_ok(response)
            except Exception as retry_exc:  # noqa: BLE001
                ok = False
                print(
                    f"Telegram send failed: {type(retry_exc).__name__}",
                    file=sys.stderr,
                )
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(f"Telegram send failed: {type(exc).__name__}", file=sys.stderr)
    return ok


def _environment(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _as_utc(value: Any) -> dt.datetime:
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()
    if not isinstance(value, dt.datetime):
        raise TypeError(f"expected datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def _as_utc_aware(value: Any) -> dt.datetime:
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()
    if not isinstance(value, dt.datetime):
        raise TypeError(f"expected datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timezone-aware datetime required")
    return value.astimezone(dt.timezone.utc)


def _scheduler_job_name_candidates(service: str) -> list[str]:
    service_name = str(service or "").strip()
    if not service_name:
        return []
    candidates = [f"{service_name}-scheduler"]
    if service_name.endswith("-service"):
        candidates.append(f"{service_name.removesuffix('-service')}-scheduler")
    return list(dict.fromkeys(candidates))


def _telegram_token(
    env: Mapping[str, str],
    token_loader: Callable[[str], str | None] | None,
) -> str:
    direct_token = (env.get("TELEGRAM_TOKEN") or env.get("TG_TOKEN") or "").strip()
    if direct_token:
        return direct_token
    secret_name = (env.get("TELEGRAM_TOKEN_SECRET_NAME") or "").strip()
    if not secret_name:
        return ""
    if token_loader is not None:
        return str(token_loader(secret_name) or "").strip()
    return load_telegram_token_from_secret(secret_name, env=env) or ""


def _response_ok(response: Any) -> bool:
    status = getattr(response, "status", None)
    if status is None:
        status = response.getcode()
    return int(status) < 400


def _telegram_retry_after_seconds(exc: urllib.error.HTTPError) -> int | None:
    if exc.code != 429:
        return None
    try:
        try:
            raw_body = exc.read(_TELEGRAM_ERROR_BODY_MAX_BYTES + 1)
        finally:
            exc.close()
        if len(raw_body) > _TELEGRAM_ERROR_BODY_MAX_BYTES:
            return None
        payload = json.loads(raw_body)
    except Exception:  # noqa: BLE001
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("ok") is not False
        or type(payload.get("error_code")) is not int
        or payload["error_code"] != 429
    ):
        return None
    parameters = payload.get("parameters")
    if not isinstance(parameters, dict):
        return None
    retry_after = parameters.get("retry_after")
    if (
        type(retry_after) is not int
        or retry_after <= 0
        or retry_after > _TELEGRAM_RETRY_AFTER_MAX_SECONDS
    ):
        return None
    return retry_after
