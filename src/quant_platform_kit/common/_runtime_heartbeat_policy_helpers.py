"""Pure helpers for :mod:`quant_platform_kit.common.runtime_heartbeat_policy`.

This module owns the frozen result dataclasses, cron matcher, market-session
calendar adapters and pure target/value helpers used by the policy module.
Imports are one-way: ``runtime_heartbeat_policy`` imports from here, never the
reverse, so the public module remains the single compatibility surface.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo


SessionDatesLoader = Callable[..., set[dt.date]]
EarlyClosesLoader = Callable[..., dict[dt.date, dt.datetime]]
WarningLogger = Callable[[str], None]
ProfileResolver = Callable[[str], str]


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
            if isinstance(name, str) and name in source:
                return source[name]
    return None


def _first_setting(
    sources: list[Mapping[str, Any]],
    names: tuple[str, ...],
) -> Any:
    for source in sources:
        for name in names:
            if isinstance(name, str) and name in source:
                return source[name]
    return None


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
