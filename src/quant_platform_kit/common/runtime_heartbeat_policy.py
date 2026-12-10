"""Per-runtime-target schedule and market-session policy for heartbeat checks.

Due evaluation is calendar-aware by default for targets that declare a market
context, but calendar-day fallback remains available only through the explicit
``market_aware=False`` opt-out.  A declared market whose calendar cannot be
resolved, or a target that requires an open session without a resolvable
calendar, fails closed: the target stays required and carries the
``calendar_unresolved`` reason, so a missing heartbeat alert is not suppressed.

Session-time filtering (market open/close, including early closes) is opt-in per
target through ``require_open_session: true``.  The default keeps the historical
date-plus-early-close semantics so existing heartbeat targets do not change
silently.  Order/DCA producers should set the flag and may tune the post-close
grace with ``session_close_grace_minutes``.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo

from ._runtime_heartbeat_policy_helpers import (
    DUE_REASON_AFTER_CLOSE as DUE_REASON_AFTER_CLOSE,
    DUE_REASON_AFTER_EARLY_CLOSE as DUE_REASON_AFTER_EARLY_CLOSE,
    DUE_REASON_BEFORE_OPEN as DUE_REASON_BEFORE_OPEN,
    DUE_REASON_CALENDAR_UNRESOLVED as DUE_REASON_CALENDAR_UNRESOLVED,
    DUE_REASON_NON_SESSION_DAY as DUE_REASON_NON_SESSION_DAY,
    EarlyClosesLoader as EarlyClosesLoader,
    MarketSessionWindow as MarketSessionWindow,
    ProfileResolver as ProfileResolver,
    SessionDatesLoader as SessionDatesLoader,
    SessionScheduleLoader as SessionScheduleLoader,
    TargetDueEvaluation as TargetDueEvaluation,
    WarningLogger as WarningLogger,
    _ACCOUNT_SCOPE_MARKETS as _ACCOUNT_SCOPE_MARKETS,
    _ALWAYS_OPEN_CALENDARS as _ALWAYS_OPEN_CALENDARS,
    _LATEST_DUE_AT_KEY as _LATEST_DUE_AT_KEY,
    _MARKET_DEFAULTS as _MARKET_DEFAULTS,
    _PLATFORM_MARKETS as _PLATFORM_MARKETS,
    _TIMEZONE_MARKETS as _TIMEZONE_MARKETS,
    _account_scope_declares_market as _account_scope_declares_market,
    _as_utc as _as_utc,
    _calendar_unresolved_warning as _calendar_unresolved_warning,
    _coerce_session_window as _coerce_session_window,
    _cron_field_values as _cron_field_values,
    _cron_token_value as _cron_token_value,
    _enabled as _enabled,
    _first_setting as _first_setting,
    _first_value as _first_value,
    _mapping as _mapping,
    _market_session_schedule as _market_session_schedule,
    _payload_value as _payload_value,
    _resolve_target_market_context as _resolve_target_market_context,
    _session_slot_outcome as _session_slot_outcome,
    _split_values as _split_values,
    _suffix_value as _suffix_value,
    _target_field as _target_field,
    _target_session_close_grace as _target_session_close_grace,
    cron_matches as cron_matches,
    match_payload_target as match_payload_target,
    runtime_target_permits_standard_execution as runtime_target_permits_standard_execution,
    target_key as target_key,
    target_label as target_label,
    target_latest_due_at as target_latest_due_at,
)


def _runtime_target(
    item: Mapping[str, Any],
    defaults: Mapping[str, Any],
) -> dict[str, Any]:
    value = _target_field(item, defaults, "runtime_target", "runtime_target_json")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"runtime target JSON is invalid: {exc}") from exc
    if isinstance(value, Mapping):
        return dict(value)
    return dict(item)


def _service_values(
    item: Mapping[str, Any],
    runtime_target: Mapping[str, Any],
    defaults: Mapping[str, Any],
    environ: Mapping[str, str],
) -> list[str]:
    value = _target_field(
        item,
        defaults,
        "service",
        "service_name",
        "cloud_run_service",
    )
    if value is None:
        value = _first_value(
            [runtime_target],
            ("service", "service_name", "cloud_run_service"),
        )
    if value:
        return _split_values(str(value))
    services = _split_values(environ.get("CLOUD_RUN_SERVICES"))
    services.extend(_split_values(environ.get("CLOUD_RUN_SERVICE")))
    return list(dict.fromkeys(services))


def _normalize_target(
    item: Mapping[str, Any],
    runtime_target: Mapping[str, Any],
    defaults: Mapping[str, Any],
    service: str,
    environ: Mapping[str, str],
    *,
    use_global_market_fallback: bool,
    profile_resolver: ProfileResolver | None,
) -> dict[str, Any]:
    sources = [
        runtime_target,
        item,
        _mapping(item.get("env")),
        defaults,
        _mapping(defaults.get("env")),
    ]
    scheduler = next(
        (
            value
            for source in sources
            if isinstance((value := source.get("scheduler")), dict)
        ),
        {},
    )
    scheduler = dict(scheduler)
    if not str(scheduler.get("main_time") or "").strip():
        main_time = _target_field(
            item,
            defaults,
            "CLOUD_SCHEDULER_MAIN_TIME",
            "cloud_scheduler_main_time",
        )
        if main_time is None:
            main_time = environ.get("CLOUD_SCHEDULER_MAIN_TIME")
        if main_time is not None and str(main_time).strip():
            scheduler["main_time"] = str(main_time).strip()
    account_scope = _first_value(
        sources,
        (
            "account_scope",
            "account_group",
            "account_region",
            "ACCOUNT_GROUP",
            "ACCOUNT_REGION",
        ),
    )
    target_market_timezone = (
        _first_value(sources, ("market_timezone", "MARKET_TIMEZONE"))
        or _suffix_value(sources, "_MARKET_TIMEZONE")
    )
    global_market_timezone = (
        str(environ.get("RUNTIME_HEARTBEAT_MARKET_TIMEZONE") or "").strip()
        or _suffix_value([environ], "_MARKET_TIMEZONE")
    )
    market_timezone = target_market_timezone or (
        global_market_timezone if use_global_market_fallback else ""
    )
    explicit_market = (
        _first_value(sources, ("market", "MARKET"))
        or _suffix_value(sources, "_MARKET")
    ).upper()
    platform_id = _first_value(sources, ("platform_id",)).lower()
    target_market_calendar = (
        _first_value(sources, ("market_calendar", "MARKET_CALENDAR"))
        or _suffix_value(sources, "_MARKET_CALENDAR")
    )
    global_market_calendar = (
        str(environ.get("RUNTIME_HEARTBEAT_MARKET_CALENDAR") or "").strip()
        or _suffix_value([environ], "_MARKET_CALENDAR")
    )
    global_market = (
        str(environ.get("RUNTIME_HEARTBEAT_MARKET") or "").strip().upper()
        if use_global_market_fallback
        else ""
    )
    # Record whether the target actually declares market context, before any
    # scheduler-timezone or market-default inference below.  Cron-only targets
    # must keep pure cron semantics even though normalization fills
    # ``market_timezone`` (and possibly ``market``/``market_calendar``).
    market_declared = bool(
        explicit_market
        or target_market_timezone
        or target_market_calendar
        or platform_id
        or _account_scope_declares_market(
            account_scope, str(scheduler.get("timezone") or "").strip()
        )
        or (
            use_global_market_fallback
            and (global_market_timezone or global_market_calendar or global_market)
        )
    )
    market = explicit_market
    if not market:
        market = _TIMEZONE_MARKETS.get(target_market_timezone, "")
    if not market:
        market = _TIMEZONE_MARKETS.get(str(scheduler.get("timezone") or "").strip(), "")
    if not market:
        market = _PLATFORM_MARKETS.get(platform_id, "")
    if not market and account_scope.upper() in _ACCOUNT_SCOPE_MARKETS:
        market = account_scope.upper()
    if not market and global_market:
        market = global_market
    if not market:
        # Preserve an explicitly declared, as-yet-unresolved market so the due
        # evaluator can report ``calendar_unresolved`` instead of treating the
        # target as a pure cron target.
        market = explicit_market
    default_calendar, default_timezone = _MARKET_DEFAULTS.get(market, ("", ""))
    market_calendar = (
        target_market_calendar
        or (global_market_calendar if use_global_market_fallback else "")
        or default_calendar
    )
    market_timezone = (
        market_timezone
        or default_timezone
        or str(scheduler.get("timezone") or "").strip()
    )
    if scheduler and not str(scheduler.get("timezone") or "").strip() and market_timezone:
        scheduler["timezone"] = market_timezone
    strategy_profile = _first_value(
        sources,
        ("strategy_profile", "strategy", "profile"),
    )
    if strategy_profile and profile_resolver is not None:
        strategy_profile = profile_resolver(strategy_profile)
    target = {
        "service": str(service).strip(),
        "strategy_profile": strategy_profile,
        "account_scope": account_scope,
        "scheduler": scheduler,
        "market": market,
        "market_calendar": market_calendar,
        "market_timezone": market_timezone,
        "market_declared": market_declared,
    }
    setting_sources = [
        runtime_target,
        item,
        _mapping(item.get("env")),
        defaults,
        _mapping(defaults.get("env")),
    ]
    require_open_session = _first_setting(
        setting_sources,
        ("require_open_session", "REQUIRE_OPEN_SESSION"),
    )
    if require_open_session is not None and str(require_open_session).strip():
        target["require_open_session"] = _enabled(require_open_session, default=False)
        if target["require_open_session"]:
            target["market_declared"] = True
    session_close_grace_minutes = _first_setting(
        setting_sources,
        ("session_close_grace_minutes", "SESSION_CLOSE_GRACE_MINUTES"),
    )
    if (
        session_close_grace_minutes is not None
        and str(session_close_grace_minutes).strip()
    ):
        target["session_close_grace_minutes"] = session_close_grace_minutes
    return target


def _load_runtime_target_items(
    environ: Mapping[str, str],
) -> tuple[list[Mapping[str, Any]], Mapping[str, Any]]:
    raw_targets = str(environ.get("CLOUD_RUN_SERVICE_TARGETS_JSON") or "").strip()
    items: list[Mapping[str, Any]] = []
    defaults: Mapping[str, Any] = {}
    if raw_targets:
        try:
            payload = json.loads(raw_targets)
        except json.JSONDecodeError as exc:
            raise ValueError(f"CLOUD_RUN_SERVICE_TARGETS_JSON is invalid: {exc}") from exc
        if isinstance(payload, Mapping):
            targets = payload.get("targets")
            defaults = _mapping(payload.get("defaults"))
        else:
            targets = payload
        if isinstance(targets, list):
            items = [target for target in targets if isinstance(target, Mapping)]
        else:
            raise ValueError(
                "CLOUD_RUN_SERVICE_TARGETS_JSON must be an array or object with targets"
            )

    if not items:
        raw_runtime_target = str(environ.get("RUNTIME_TARGET_JSON") or "").strip()
        if raw_runtime_target:
            try:
                runtime_target = json.loads(raw_runtime_target)
            except json.JSONDecodeError as exc:
                raise ValueError(f"RUNTIME_TARGET_JSON is invalid: {exc}") from exc
            if isinstance(runtime_target, Mapping):
                items = [runtime_target]
            else:
                raise ValueError("RUNTIME_TARGET_JSON must decode to an object")
    return items, defaults


def runtime_target_configuration_present(environ: Mapping[str, str]) -> bool:
    return bool(
        str(environ.get("CLOUD_RUN_SERVICE_TARGETS_JSON") or "").strip()
        or str(environ.get("RUNTIME_TARGET_JSON") or "").strip()
    )


def runtime_target_configuration_has_enabled_targets(
    environ: Mapping[str, str],
) -> bool:
    items, defaults = _load_runtime_target_items(environ)
    if not items:
        return False
    expected_scope = str(environ.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE") or "").strip().lower()
    for item in items:
        runtime_target = _runtime_target(item, defaults)
        target_scope = _first_value(
            [
                runtime_target,
                item,
                _mapping(item.get("env")),
                defaults,
                _mapping(defaults.get("env")),
            ],
            (
                "account_scope",
                "account_group",
                "account_region",
                "ACCOUNT_GROUP",
                "ACCOUNT_REGION",
            ),
        )
        if expected_scope and target_scope and target_scope.lower() != expected_scope:
            continue
        enabled_value = _target_field(
            item,
            defaults,
            "runtime_target_enabled",
            "RUNTIME_TARGET_ENABLED",
        )
        if enabled_value is None:
            enabled_value = runtime_target.get("runtime_target_enabled")
        if _enabled(enabled_value) and runtime_target_permits_standard_execution(runtime_target):
            return True
    return False


def load_runtime_targets(
    environ: Mapping[str, str],
    *,
    include_disabled: bool = False,
    profile_resolver: ProfileResolver | None = None,
) -> list[dict[str, Any]]:
    items, defaults = _load_runtime_target_items(environ)

    expected_scope = str(environ.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE") or "").strip().lower()
    eligible: list[tuple[Mapping[str, Any], dict[str, Any], bool]] = []
    for item in items:
        runtime_target = _runtime_target(item, defaults)
        enabled_value = _target_field(
            item,
            defaults,
            "runtime_target_enabled",
            "RUNTIME_TARGET_ENABLED",
        )
        if enabled_value is None:
            enabled_value = runtime_target.get("runtime_target_enabled")
        enabled = (
            _enabled(enabled_value)
            and runtime_target_permits_standard_execution(runtime_target)
        )
        if not enabled and not include_disabled:
            continue
        target_scope = _first_value(
            [
                runtime_target,
                item,
                _mapping(item.get("env")),
                defaults,
                _mapping(defaults.get("env")),
            ],
            (
                "account_scope",
                "account_group",
                "account_region",
                "ACCOUNT_GROUP",
                "ACCOUNT_REGION",
            ),
        )
        if expected_scope and target_scope and target_scope.lower() != expected_scope:
            continue
        eligible.append((item, runtime_target, enabled))

    normalized: list[dict[str, Any]] = []
    enabled_count = sum(1 for _item, _runtime_target_value, enabled in eligible if enabled)
    for item, runtime_target, enabled in eligible:
        for service in _service_values(item, runtime_target, defaults, environ):
            target = _normalize_target(
                item,
                runtime_target,
                defaults,
                service,
                environ,
                use_global_market_fallback=enabled_count == 1,
                profile_resolver=profile_resolver,
            )
            if include_disabled:
                target["enabled"] = enabled
            key = target_key(target)
            if key and all(target_key(existing) != key for existing in normalized):
                normalized.append(target)
    return normalized


def _market_session_dates(
    calendar: str,
    *,
    start_date: dt.date,
    end_date: dt.date,
) -> set[dt.date]:
    return set(
        _market_session_schedule(
            calendar,
            start_date=start_date,
            end_date=end_date,
        )
    )


def _market_early_close_cutoffs(
    calendar: str,
    *,
    start_date: dt.date,
    end_date: dt.date,
) -> dict[dt.date, dt.datetime]:
    return {
        session_day: window.close_at
        for session_day, window in _market_session_schedule(
            calendar,
            start_date=start_date,
            end_date=end_date,
        ).items()
        if window.early_close
    }


def _evaluation_view(target: Mapping[str, Any]) -> Mapping[str, Any]:
    """Merge a raw ``runtime_target`` item so direct callers see nested fields."""

    runtime_target = target.get("runtime_target")
    if not isinstance(runtime_target, Mapping):
        return target
    merged = dict(runtime_target)
    for key, value in target.items():
        if key not in merged:
            merged[key] = value
    return merged


def _target_due_evaluation(
    target: Mapping[str, Any],
    *,
    since: dt.datetime,
    now: dt.datetime,
    market_aware: bool,
    session_dates_loader: SessionDatesLoader,
    early_closes_loader: EarlyClosesLoader | None,
    session_schedule_loader: SessionScheduleLoader | None,
    warning_logger: WarningLogger,
    publication_grace: dt.timedelta,
    session_close_grace: dt.timedelta,
) -> TargetDueEvaluation:
    view = _evaluation_view(target)
    scheduler = view.get("scheduler")
    if not isinstance(scheduler, Mapping):
        return TargetDueEvaluation(target=target, due=True, evaluated=False)
    schedule = str(scheduler.get("main_time") or "").strip()
    fields = schedule.split()
    if len(fields) != 5:
        return TargetDueEvaluation(target=target, due=True, evaluated=False)
    timezone_name = str(scheduler.get("timezone") or "UTC").strip() or "UTC"
    try:
        scheduler_timezone = ZoneInfo(timezone_name)
    except Exception as exc:  # noqa: BLE001
        warning_logger(
            f"Unable to evaluate heartbeat scheduler timezone {timezone_name}: "
            f"{type(exc).__name__}; keeping target required"
        )
        return TargetDueEvaluation(target=target, due=True, evaluated=False)

    since_utc = since.astimezone(dt.timezone.utc)
    now_utc = now.astimezone(dt.timezone.utc)
    cursor = since_utc.replace(second=0, microsecond=0)
    if cursor < since_utc:
        cursor += dt.timedelta(minutes=1)
    matured_at = now_utc - max(publication_grace, dt.timedelta())
    cron_due_at: list[dt.datetime] = []
    while cursor <= now_utc:
        local_time = cursor.astimezone(scheduler_timezone)
        try:
            matches = cron_matches(schedule, local_time)
        except (TypeError, ValueError) as exc:
            warning_logger(
                f"Unable to evaluate heartbeat cron for {target_label(target)}: "
                f"{type(exc).__name__}; keeping target required"
            )
            return TargetDueEvaluation(target=target, due=True, evaluated=False)
        if matches and cursor <= matured_at:
            cron_due_at.append(cursor)
        cursor += dt.timedelta(minutes=1)
    latest_cron_due_at = cron_due_at[-1] if cron_due_at else None

    session_dates: set[dt.date] | None = None
    session_windows: dict[dt.date, MarketSessionWindow] = {}
    session_windows_available = False
    early_close_cutoffs: dict[dt.date, dt.datetime] = {}
    market_calendar, market_timezone_name, market_declared = (
        _resolve_target_market_context(view)
    )
    require_open_session = _enabled(
        view.get("require_open_session"),
        default=False,
    )
    close_grace = _target_session_close_grace(view, session_close_grace)
    if market_aware and market_calendar:
        if market_calendar.upper() in _ALWAYS_OPEN_CALENDARS:
            market_calendar = ""
        else:
            try:
                market_timezone = ZoneInfo(market_timezone_name)
                start_day = since_utc.astimezone(market_timezone).date()
                end_day = now_utc.astimezone(market_timezone).date()
                resolved_schedule_loader: SessionScheduleLoader | None = (
                    session_schedule_loader
                )
                if (
                    resolved_schedule_loader is None
                    and session_dates_loader is _market_session_dates
                ):
                    resolved_schedule_loader = _market_session_schedule
                if resolved_schedule_loader is not None:
                    session_windows_available = True
                    for session_day, raw_window in resolved_schedule_loader(
                        market_calendar,
                        start_date=start_day,
                        end_date=end_day,
                    ).items():
                        session_windows[session_day] = _coerce_session_window(
                            raw_window
                        )
                    session_dates = set(session_windows)
                    early_close_cutoffs = {
                        session_day: window.close_at
                        for session_day, window in session_windows.items()
                        if window.early_close
                    }
                else:
                    session_dates = session_dates_loader(
                        market_calendar,
                        start_date=start_day,
                        end_date=end_day,
                    )
                if early_closes_loader is not None:
                    for session_day, cutoff in early_closes_loader(
                        market_calendar,
                        start_date=start_day,
                        end_date=end_day,
                    ).items():
                        cutoff_utc = _as_utc(cutoff)
                        early_close_cutoffs[session_day] = cutoff_utc
                        window = session_windows.get(session_day)
                        if window is not None:
                            session_windows[session_day] = MarketSessionWindow(
                                open_at=window.open_at,
                                close_at=min(window.close_at, cutoff_utc),
                                early_close=True,
                            )
            except Exception:  # noqa: BLE001
                warning_logger(_calendar_unresolved_warning(market_calendar))
                return TargetDueEvaluation(
                    target=target,
                    due=True,
                    evaluated=False,
                    reason=DUE_REASON_CALENDAR_UNRESOLVED,
                    latest_due_at=latest_cron_due_at,
                )
    elif market_aware and (market_declared or require_open_session):
        warning_logger(_calendar_unresolved_warning(market_calendar))
        return TargetDueEvaluation(
            target=target,
            due=True,
            evaluated=False,
            reason=DUE_REASON_CALENDAR_UNRESOLVED,
            latest_due_at=latest_cron_due_at,
        )

    if session_dates is not None:
        if require_open_session and not session_windows_available:
            warning_logger(_calendar_unresolved_warning(market_calendar))
            return TargetDueEvaluation(
                target=target,
                due=True,
                evaluated=False,
                reason=DUE_REASON_CALENDAR_UNRESOLVED,
                latest_due_at=latest_cron_due_at,
            )
        market_timezone = ZoneInfo(market_timezone_name)
        latest_due_at: dt.datetime | None = None
        reason: str | None = None
        for due_at in reversed(cron_due_at):
            is_due, slot_reason = _session_slot_outcome(
                due_at,
                market_timezone=market_timezone,
                session_dates=session_dates,
                session_windows=session_windows,
                early_close_cutoffs=early_close_cutoffs,
                require_open_session=require_open_session,
                close_grace=close_grace,
            )
            if is_due:
                latest_due_at = due_at
                break
            if reason is None:
                reason = slot_reason
        if latest_due_at is not None:
            return TargetDueEvaluation(
                target=target,
                due=True,
                evaluated=True,
                latest_due_at=latest_due_at,
            )
        return TargetDueEvaluation(
            target=target,
            due=False,
            evaluated=True,
            reason=reason,
        )

    return TargetDueEvaluation(
        target=target,
        due=latest_cron_due_at is not None,
        evaluated=True,
        latest_due_at=latest_cron_due_at,
    )


def _target_due_status(
    target: Mapping[str, Any],
    *,
    since: dt.datetime,
    now: dt.datetime,
    market_aware: bool,
    session_dates_loader: SessionDatesLoader,
    early_closes_loader: EarlyClosesLoader | None,
    warning_logger: WarningLogger,
    publication_grace: dt.timedelta,
    session_schedule_loader: SessionScheduleLoader | None = None,
    session_close_grace: dt.timedelta = dt.timedelta(),
) -> tuple[bool | None, dt.datetime | None]:
    evaluation = _target_due_evaluation(
        target,
        since=since,
        now=now,
        market_aware=market_aware,
        session_dates_loader=session_dates_loader,
        early_closes_loader=early_closes_loader,
        session_schedule_loader=session_schedule_loader,
        warning_logger=warning_logger,
        publication_grace=publication_grace,
        session_close_grace=session_close_grace,
    )
    status = None if not evaluation.evaluated else evaluation.due
    return status, evaluation.latest_due_at


def evaluate_due_targets(
    targets: list[dict[str, Any]],
    *,
    since: dt.datetime,
    now: dt.datetime,
    market_aware: bool = True,
    publication_grace: dt.timedelta = dt.timedelta(minutes=30),
    session_close_grace: dt.timedelta = dt.timedelta(),
    session_dates_loader: SessionDatesLoader = _market_session_dates,
    early_closes_loader: EarlyClosesLoader | None = None,
    session_schedule_loader: SessionScheduleLoader | None = None,
    warning_logger: WarningLogger = lambda message: print(message, file=sys.stderr),
) -> list[TargetDueEvaluation]:
    """Evaluate due targets and expose precise not-due reasons.

    ``require_open_session`` is a per-target opt-in.  When true, a cron slot is
    due only inside ``[market_open, market_close + grace]`` for the session;
    early closes shorten ``market_close``.  ``session_close_grace_minutes`` may
    override the ``session_close_grace`` argument per target.  Targets that
    declare no market context remain pure-cron unless ``require_open_session``
    is set; a required target without a resolvable calendar, like one that
    declares a market without one, fails closed (remain due) with reason
    ``calendar_unresolved``.
    """

    return [
        _target_due_evaluation(
            target,
            since=since,
            now=now,
            market_aware=market_aware,
            session_dates_loader=session_dates_loader,
            early_closes_loader=early_closes_loader,
            session_schedule_loader=session_schedule_loader,
            warning_logger=warning_logger,
            publication_grace=publication_grace,
            session_close_grace=session_close_grace,
        )
        for target in targets
    ]


def filter_due_targets(
    targets: list[dict[str, Any]],
    *,
    since: dt.datetime,
    now: dt.datetime,
    market_aware: bool = True,
    publication_grace: dt.timedelta = dt.timedelta(minutes=30),
    session_close_grace: dt.timedelta = dt.timedelta(),
    session_dates_loader: SessionDatesLoader = _market_session_dates,
    early_closes_loader: EarlyClosesLoader | None = None,
    session_schedule_loader: SessionScheduleLoader | None = None,
    warning_logger: WarningLogger = lambda message: print(message, file=sys.stderr),
) -> tuple[list[dict[str, Any]], bool]:
    due: list[dict[str, Any]] = []
    evaluated = False
    for evaluation in evaluate_due_targets(
        targets,
        since=since,
        now=now,
        market_aware=market_aware,
        publication_grace=publication_grace,
        session_close_grace=session_close_grace,
        session_dates_loader=session_dates_loader,
        early_closes_loader=early_closes_loader,
        session_schedule_loader=session_schedule_loader,
        warning_logger=warning_logger,
    ):
        if evaluation.evaluated:
            evaluated = True
        if evaluation.due:
            due_target = dict(evaluation.target)
            if evaluation.latest_due_at is not None:
                due_target[_LATEST_DUE_AT_KEY] = evaluation.latest_due_at
            due.append(due_target)
    return due, evaluated


def filter_services_for_targets(
    services: list[str],
    targets: list[dict[str, Any]],
    *,
    all_targets: list[dict[str, Any]] | None = None,
) -> list[str]:
    if not targets:
        return services
    target_services = {
        str(target.get("service") or "").strip()
        for target in targets
        if str(target.get("service") or "").strip()
    }
    configured_services = {
        str(target.get("service") or "").strip()
        for target in (all_targets or targets)
        if str(target.get("service") or "").strip()
    }
    return [
        service
        for service in services
        if service not in configured_services or service in target_services
    ]
