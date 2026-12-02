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
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo


SessionDatesLoader = Callable[..., set[dt.date]]
EarlyClosesLoader = Callable[..., dict[dt.date, dt.datetime]]
WarningLogger = Callable[[str], None]
ProfileResolver = Callable[[str], str]

# Reasons returned by :func:`evaluate_due_targets`; ``calendar_unresolved`` is
# the fail-closed case (target remains due) and the rest are known not-due cases.
DUE_REASON_NON_SESSION_DAY = "non_session_day"
DUE_REASON_AFTER_CLOSE = "after_close"
DUE_REASON_AFTER_EARLY_CLOSE = "after_early_close"
DUE_REASON_BEFORE_OPEN = "before_open"
DUE_REASON_CALENDAR_UNRESOLVED = "calendar_unresolved"

_LATEST_DUE_AT_KEY = "_heartbeat_latest_due_at"
_ALWAYS_OPEN_CALENDARS = frozenset({"24/7", "24X7"})
_MARKET_DEFAULTS = {
    "US": ("NYSE", "America/New_York"),
    "HK": ("XHKG", "Asia/Hong_Kong"),
    "CN": ("SSE", "Asia/Shanghai"),
    "SG": ("XSES", "Asia/Singapore"),
    "CRYPTO": ("24/7", "UTC"),
}
_TIMEZONE_MARKETS = {
    "America/New_York": "US",
    "Asia/Hong_Kong": "HK",
    "Asia/Shanghai": "CN",
    "Asia/Singapore": "SG",
}
_PLATFORM_MARKETS = {
    "schwab": "US",
    "firstrade": "US",
    "qmt": "CN",
    "binance": "CRYPTO",
}


_ACCOUNT_SCOPE_MARKETS = frozenset({"US", "HK", "CN"})


def _account_scope_declares_market(account_scope: str, scheduler_timezone: str) -> bool:
    """A logical label such as ``default`` names no exchange by itself.

    It only counts when the scheduler timezone identifies the market, as for
    ``live-monthly`` targets scheduled in ``America/New_York``.
    """

    if not account_scope:
        return False
    return (
        account_scope.upper() in _ACCOUNT_SCOPE_MARKETS
        or scheduler_timezone in _TIMEZONE_MARKETS
    )


@dataclass(frozen=True)
class MarketSessionWindow:
    """UTC open/close window for one regular trading session."""

    open_at: dt.datetime
    close_at: dt.datetime
    early_close: bool = False


@dataclass(frozen=True)
class TargetDueEvaluation:
    """Calendar-aware due result for one runtime target.

    ``evaluated`` is false when the target could not be fully evaluated (invalid
    cron, unknown timezone, or calendar resolution/loader failure); such a
    target remains required (fail-closed) as before.  ``reason`` is one of the
    ``DUE_REASON_*`` constants for not-due outcomes, and is
    ``calendar_unresolved`` for the fail-closed calendar cases (where ``due`` is
    true and ``evaluated`` is false).
    """

    target: Mapping[str, Any]
    due: bool
    evaluated: bool
    reason: str | None = None
    latest_due_at: dt.datetime | None = None


SessionScheduleLoader = Callable[..., Mapping[dt.date, MarketSessionWindow]]


def _split_values(raw: str | None) -> list[str]:
    if not raw:
        return []
    values = str(raw).replace(";", ",").replace("\n", ",").split(",")
    return [value.strip() for value in values if value.strip()]


def _enabled(value: Any, *, default: bool = True) -> bool:
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() not in {"0", "false", "no", "n", "off"}


def runtime_target_permits_standard_execution(runtime_target: Mapping[str, Any]) -> bool:
    """Return whether the generic execution heartbeat should require a receipt."""

    continuity = _mapping(runtime_target.get("live_continuity"))
    state = str(continuity.get("state") or "").strip().upper()
    return not state or state in {"ACTIVE_LKG", "ROLLBACK_LKG"}


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _target_field(
    item: Mapping[str, Any],
    defaults: Mapping[str, Any],
    *names: str,
) -> Any:
    for source in (
        item,
        _mapping(item.get("env")),
        defaults,
        _mapping(defaults.get("env")),
    ):
        for name in names:
            if name in source:
                return source[name]
    return None


def _first_setting(
    sources: list[Mapping[str, Any]],
    names: tuple[str, ...],
) -> Any:
    for source in sources:
        for name in names:
            if name in source:
                return source[name]
    return None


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


def _first_value(sources: list[Mapping[str, Any]], keys: tuple[str, ...]) -> str:
    for source in sources:
        for key in keys:
            value = source.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return ""


def _suffix_value(sources: list[Mapping[str, Any]], suffix: str) -> str:
    for source in sources:
        for key, value in source.items():
            if str(key).upper().endswith(suffix) and value is not None and str(value).strip():
                return str(value).strip()
    return ""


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


def target_key(target: Mapping[str, Any]) -> str:
    service = str(target.get("service") or "").strip().lower()
    strategy = str(target.get("strategy_profile") or "").strip().lower()
    scope = str(target.get("account_scope") or "").strip().lower()
    return f"{service}|{strategy or '*'}|{scope or '*'}" if service else ""


def target_label(target: Mapping[str, Any]) -> str:
    service = str(target.get("service") or "").strip() or "<unknown-service>"
    strategy = str(target.get("strategy_profile") or "").strip()
    scope = str(target.get("account_scope") or "").strip()
    qualifiers = "/".join(value for value in (strategy, scope) if value)
    return f"{service}[{qualifiers}]" if qualifiers else service


def target_latest_due_at(target: Mapping[str, Any]) -> dt.datetime | None:
    value = target.get(_LATEST_DUE_AT_KEY)
    return value if isinstance(value, dt.datetime) else None


def _payload_value(payload: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    runtime_target = payload.get("runtime_target")
    sources = [payload]
    if isinstance(runtime_target, Mapping):
        sources.append(runtime_target)
    return _first_value(sources, keys)


def match_payload_target(
    payload: Mapping[str, Any],
    targets: list[dict[str, Any]],
) -> tuple[str | None, str]:
    service = _payload_value(
        payload,
        ("service_name", "service", "cloud_run_service"),
    ).lower()
    strategy = _payload_value(
        payload,
        ("strategy_profile", "strategy", "profile"),
    ).lower()
    scope = _payload_value(
        payload,
        ("account_scope", "account_group", "account_region"),
    ).lower()
    for target in targets:
        expected_service = str(target.get("service") or "").strip().lower()
        expected_strategy = str(target.get("strategy_profile") or "").strip().lower()
        expected_scope = str(target.get("account_scope") or "").strip().lower()
        if service != expected_service:
            continue
        if expected_strategy and strategy != expected_strategy:
            continue
        if expected_scope and scope != expected_scope:
            continue
        return target_key(target), "matched runtime target"
    return None, (
        f"runtime_target={service or '-'}/{strategy or '-'}/{scope or '-'}"
    )


def _cron_token_value(token: str, *, names: dict[str, int] | None = None) -> int:
    normalized = token.strip().lower()
    if names and normalized in names:
        return names[normalized]
    return int(normalized)


def _cron_field_values(
    field: str,
    *,
    minimum: int,
    maximum: int,
    names: dict[str, int] | None = None,
) -> set[int] | None:
    text = str(field or "").strip().lower()
    if text in {"", "*"}:
        return None
    values: set[int] = set()
    for raw_part in text.split(","):
        part = raw_part.strip()
        if not part:
            continue
        base, raw_step = part, "1"
        if "/" in part:
            base, raw_step = part.split("/", 1)
        step = max(1, int(raw_step))
        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            raw_start, raw_end = base.split("-", 1)
            start = _cron_token_value(raw_start, names=names)
            end = _cron_token_value(raw_end, names=names)
        else:
            start = end = _cron_token_value(base, names=names)
        for value in range(start, end + 1, step):
            if minimum <= value <= maximum:
                values.add(value)
            elif maximum == 6 and value == 7:
                values.add(0)
    return values


def cron_matches(schedule: str, value: dt.datetime) -> bool:
    fields = str(schedule or "").split()
    if len(fields) == 2:
        fields.extend(("*", "*", "*"))
    if len(fields) != 5:
        return False
    minute, hour, day_of_month, month, day_of_week = fields
    dow_names = {
        "sun": 0,
        "mon": 1,
        "tue": 2,
        "wed": 3,
        "thu": 4,
        "fri": 5,
        "sat": 6,
    }
    minute_values = _cron_field_values(minute, minimum=0, maximum=59)
    hour_values = _cron_field_values(hour, minimum=0, maximum=23)
    dom_values = _cron_field_values(day_of_month, minimum=1, maximum=31)
    month_values = _cron_field_values(month, minimum=1, maximum=12)
    dow_values = _cron_field_values(day_of_week, minimum=0, maximum=6, names=dow_names)
    if minute_values is not None and value.minute not in minute_values:
        return False
    if hour_values is not None and value.hour not in hour_values:
        return False
    if month_values is not None and value.month not in month_values:
        return False
    dom_matches = dom_values is None or value.day in dom_values
    dow_matches = dow_values is None or value.isoweekday() % 7 in dow_values
    if dom_values is not None and dow_values is not None:
        return dom_matches or dow_matches
    return dom_matches and dow_matches


def _as_utc(value: Any) -> dt.datetime:
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()
    if not isinstance(value, dt.datetime):
        raise TypeError(f"expected datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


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


def _market_session_schedule(
    calendar: str,
    *,
    start_date: dt.date,
    end_date: dt.date,
) -> dict[dt.date, MarketSessionWindow]:
    """Load UTC open/close windows, including early closes, from a market calendar."""

    import pandas_market_calendars as mcal

    cal = mcal.get_calendar(calendar)
    schedule = cal.schedule(
        start_date=start_date,
        end_date=end_date,
    )
    early_close_days: set[dt.date] = set()
    if not schedule.empty:
        early_closes = cal.early_closes(schedule)
        if early_closes is not None:
            early_close_days = {
                session_idx.date() for session_idx in early_closes.index
            }
    windows: dict[dt.date, MarketSessionWindow] = {}
    for session_idx, row in schedule.iterrows():
        session_day = session_idx.date()
        windows[session_day] = MarketSessionWindow(
            open_at=_as_utc(row["market_open"]),
            close_at=_as_utc(row["market_close"]),
            early_close=session_day in early_close_days,
        )
    return windows


def _coerce_session_window(value: Any) -> MarketSessionWindow:
    if isinstance(value, MarketSessionWindow):
        return value
    if isinstance(value, Mapping):
        open_value = value.get("open_at", value.get("open"))
        close_value = value.get("close_at", value.get("close"))
        early_close = bool(value.get("early_close", False))
        return MarketSessionWindow(
            open_at=_as_utc(open_value),
            close_at=_as_utc(close_value),
            early_close=early_close,
        )
    if isinstance(value, (tuple, list)) and len(value) >= 2:
        return MarketSessionWindow(
            open_at=_as_utc(value[0]),
            close_at=_as_utc(value[1]),
            early_close=bool(value[2]) if len(value) > 2 else False,
        )
    raise TypeError(f"unsupported market session window: {type(value).__name__}")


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


def _resolve_target_market_context(
    target: Mapping[str, Any],
) -> tuple[str, str, bool]:
    """Return ``(calendar, market_timezone, declared)`` for a due evaluation."""

    sources = [target, _mapping(target.get("env"))]
    scheduler = target.get("scheduler")
    scheduler_timezone = (
        str(scheduler.get("timezone") or "").strip()
        if isinstance(scheduler, Mapping)
        else ""
    )
    explicit_market = (
        _first_value(sources, ("market", "MARKET"))
        or _suffix_value(sources, "_MARKET")
    ).upper()
    market_calendar = (
        _first_value(sources, ("market_calendar", "MARKET_CALENDAR"))
        or _suffix_value(sources, "_MARKET_CALENDAR")
    )
    market_timezone = (
        _first_value(sources, ("market_timezone", "MARKET_TIMEZONE"))
        or _suffix_value(sources, "_MARKET_TIMEZONE")
    )
    platform_id = _first_value(sources, ("platform_id",)).lower()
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
    declared_override = target.get("market_declared")
    if declared_override is None:
        declared = bool(
            explicit_market
            or market_calendar
            or market_timezone
            or platform_id
            or _account_scope_declares_market(account_scope, scheduler_timezone)
            # Opting into open-session gating declares market context, as it
            # does for targets normalized through ``load_runtime_targets``.
            or _enabled(target.get("require_open_session"), default=False)
        )
    else:
        declared = _enabled(declared_override, default=False)
    if not declared:
        # A target normalized from cron-only configuration carries the
        # scheduler-timezone fallback in ``market_timezone`` (and may carry an
        # inferred ``market``/``market_calendar``); none of that is a market
        # declaration, so keep pure cron semantics.
        return "", market_timezone or scheduler_timezone or "UTC", False
    market = explicit_market
    if not market:
        market = _TIMEZONE_MARKETS.get(market_timezone, "")
    if not market:
        market = _TIMEZONE_MARKETS.get(scheduler_timezone, "")
    if not market:
        market = _PLATFORM_MARKETS.get(platform_id, "")
    if not market and account_scope.upper() in _ACCOUNT_SCOPE_MARKETS:
        market = account_scope.upper()
    if not market:
        market = explicit_market
    default_calendar, default_timezone = _MARKET_DEFAULTS.get(market, ("", ""))
    return (
        market_calendar or default_calendar,
        market_timezone or default_timezone or scheduler_timezone or "UTC",
        declared,
    )


def _target_session_close_grace(
    target: Mapping[str, Any],
    default: dt.timedelta,
) -> dt.timedelta:
    value = target.get("session_close_grace_minutes")
    if value is None or not str(value).strip():
        return max(default, dt.timedelta())
    try:
        minutes = float(str(value).strip())
    except (TypeError, ValueError):
        return max(default, dt.timedelta())
    return dt.timedelta(minutes=max(minutes, 0.0))


def _session_slot_outcome(
    due_at: dt.datetime,
    *,
    market_timezone: ZoneInfo,
    session_dates: set[dt.date] | None,
    session_windows: Mapping[dt.date, MarketSessionWindow],
    early_close_cutoffs: Mapping[dt.date, dt.datetime],
    require_open_session: bool,
    close_grace: dt.timedelta,
) -> tuple[bool, str | None]:
    session_day = due_at.astimezone(market_timezone).date()
    if session_dates is not None and session_day not in session_dates:
        return False, DUE_REASON_NON_SESSION_DAY
    if session_day in early_close_cutoffs:
        if due_at > early_close_cutoffs[session_day] + close_grace:
            return False, DUE_REASON_AFTER_EARLY_CLOSE
    if require_open_session:
        window = session_windows.get(session_day)
        if window is not None:
            if due_at < window.open_at:
                return False, DUE_REASON_BEFORE_OPEN
            if due_at > window.close_at + close_grace:
                return False, DUE_REASON_AFTER_CLOSE
    return True, None


def _calendar_unresolved_warning(calendar: str) -> str:
    return (
        f"heartbeat reason={DUE_REASON_CALENDAR_UNRESOLVED} "
        f"calendar={calendar or '-'}; keeping target required"
    )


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
