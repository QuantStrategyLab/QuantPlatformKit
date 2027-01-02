"""US execution windows and the accounting boundary shared by all sessions."""

from datetime import date, datetime, time, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from quant_platform_kit.common.session_guarded_execution_port import SessionGuardedExecutionPort
from quant_platform_kit.common.us_equity_sessions import US_EQUITY_TIMEZONE
from quant_platform_kit.markets.sessions import (
    MarketPhase, MarketProfileId, MarketSessionWindow, evaluate_market_session, resolve_market_session,
)
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError

from .broker import REGULAR

SESSIONS = REGULAR | {"overnight", "pre_market", "post_market", "weekend"}
NEW_YORK = ZoneInfo(US_EQUITY_TIMEZONE)
ROLLOVER = time(20)


def regular_calendar(name):
    """Reuse each resolved regular session only within this observation."""
    @cache
    def factory(calendar_name):
        import pandas_market_calendars as mcal

        return mcal.get_calendar(calendar_name)

    @cache
    def lookup(day):
        window, error = resolve_market_session(calendar_name=name, timezone_name=US_EQUITY_TIMEZONE,
                                               calendar_factory=factory, now=datetime.combine(day, time(12), NEW_YORK))
        if error is not None:
            raise PilotLimitError("calendar_unavailable") from error
        if window:
            opens = window.market_open.astimezone(NEW_YORK)
            closes = window.market_close.astimezone(NEW_YORK)
            if (opens != datetime.combine(day, time(9, 30), NEW_YORK) or window.break_start
                    or not opens < closes <= datetime.combine(day, time(16), NEW_YORK)):
                raise PilotLimitError("calendar_unavailable")
        return window

    return lookup


def _trading_day(day, step, calendar):
    for offset in range(8):
        candidate = day + timedelta(days=step * offset)
        if calendar(candidate):
            return candidate
    raise PilotLimitError("calendar_unavailable")


def trade_day(at: datetime, zone, calendar=None) -> date:
    """Night and weekend accounting starts at 20:00 ET on the preceding trading day."""
    if calendar is None:
        return at.astimezone(zone).date()
    local = at.astimezone(NEW_YORK)
    first = local.date()
    if local.time() >= ROLLOVER:
        first += timedelta(days=1)
    return _trading_day(first, 1, calendar)


def day_start(day, zone, calendar=None):
    if calendar is None:
        return datetime.combine(day, time.min, zone)
    previous = _trading_day(day - timedelta(days=1), -1, calendar)
    return datetime.combine(previous, ROLLOVER, NEW_YORK)


def _window(phase, local, day, calendar):
    if phase == MarketPhase.WEEKEND:
        friday = local.date() - timedelta(days=local.weekday() - 4)
        start = datetime.combine(friday, ROLLOVER, NEW_YORK)
        return MarketSessionWindow(start, start + timedelta(days=2))
    morning = datetime.combine(day, time(4), NEW_YORK)
    if phase == MarketPhase.OVERNIGHT:
        start = datetime.combine(day - timedelta(days=1), time(21), NEW_YORK)
        return MarketSessionWindow(start, morning)
    regular = calendar(day)
    if phase == MarketPhase.PRE_MARKET:
        return MarketSessionWindow(morning, regular.market_open)
    if phase == MarketPhase.REGULAR:
        return regular
    if phase == MarketPhase.POST_MARKET:
        early = regular.market_close.astimezone(NEW_YORK).time() == time(13)
        return MarketSessionWindow(regular.market_close, datetime.combine(day, time(17) if early else ROLLOVER, NEW_YORK))
    raise PilotLimitError("session_closed")


def extended_window(at, enabled, calendar):
    """Use the policy for admission, then pin its single phase through dispatch."""
    try:
        decision = evaluate_market_session(
            MarketProfileId.US_EQUITY_WEEKEND, at, is_trading_day=lambda d: calendar(d) is not None,
            early_close_by_date=lambda d: calendar(d).market_close.astimezone(NEW_YORK).time(),
        )
        phase = decision.phase
        if not decision.is_open or phase.value not in enabled:
            raise PilotLimitError("session_closed")
        day = decision.effective_trade_date
        window = _window(phase, at.astimezone(NEW_YORK), day, calendar)
        if not window.is_open_at(at) or day != trade_day(at, NEW_YORK, calendar):
            raise PilotLimitError("calendar_unavailable")
        return phase.value, window
    except PilotLimitError:
        raise
    except Exception as exc:
        raise PilotLimitError("calendar_unavailable") from exc


def require_window(cfg, broker, at, now):
    calendar = None
    if cfg.enabled_sessions == REGULAR:
        phase = "regular"
        zone = ZoneInfo(cfg.timezone)
        window = SessionGuardedExecutionPort(broker, now=now, calendar_name=cfg.calendar,
                                             timezone_name=cfg.timezone).require_open_now()
        if window.market_open.astimezone(zone).date() != at.astimezone(zone).date():
            raise PilotLimitError("session_closed")
    else:
        lookup = regular_calendar(cfg.calendar)
        phase, window = extended_window(at, cfg.enabled_sessions, lookup)
        if not window.is_open_at(now()):
            raise PilotLimitError("session_closed")
        if cfg.enabled_sessions & {"overnight", "weekend"}:
            calendar = lookup
    supported = getattr(broker.capabilities, "supported_sessions", None)
    if not isinstance(supported, frozenset) or not supported <= SESSIONS or phase not in supported:
        raise PilotLimitError("unsupported_session")
    return window, calendar
