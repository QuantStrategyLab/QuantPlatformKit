"""Refuse order submission outside the exchange's regular session at submit time.

The guard is evaluated inside :meth:`SessionGuardedExecutionPort.submit_order`,
not at cycle admission or construction.  A cycle admitted at 15:59:59 (or
12:59:59 on a half-day) therefore cannot submit after the close.

There is deliberately no ``*_FORCE_RUN`` bypass in this wrapper: a force flag
may remain an admission concern, but it never authorizes a post-close
submission.  Any calendar failure refuses (fail closed) and the delegate is not
called.

Only submitting orders is guarded.  Quotes, cancels and reads pass through to
the delegate unchanged, so cancels remain allowed after the close.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from ..markets.sessions import is_market_open_now
from .models import ExecutionReport, OrderIntent
from .ports import ExecutionPort

FUSE_SESSION_BLOCKED = "FUSE_SESSION_BLOCKED"
SESSION_CLOCK_INVALID = "SESSION_CLOCK_INVALID"
CALENDAR_UNRESOLVED = "calendar_unresolved"


class SessionGuardRejected(RuntimeError):
    """The exchange calendar does not permit the delegate call at submit time."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason: str = reason


class SessionGuardedExecutionPort:
    """Re-check the regular session on every ``submit_order`` call.

    ``now`` is injectable so callers and tests can freeze the clock.  The
    calendar is resolved by :func:`quant_platform_kit.markets.sessions.is_market_open_now`
    for the calendar/timezone pair; ``calendar_factory`` is an optional test
    seam around ``pandas_market_calendars.get_calendar``.
    """

    def __init__(
        self,
        delegate: ExecutionPort,
        *,
        calendar_name: str = "NYSE",
        timezone_name: str = "America/New_York",
        now: Callable[[], datetime] | None = None,
        calendar_factory: Callable[[str], object] | None = None,
    ) -> None:
        if now is not None and not callable(now):
            raise TypeError("SESSION_GUARD_POLICY_INVALID")
        if calendar_factory is not None and not callable(calendar_factory):
            raise TypeError("SESSION_GUARD_POLICY_INVALID")
        self.delegate = delegate
        self.calendar_name = calendar_name
        self.timezone_name = timezone_name
        self.now = now if now is not None else lambda: datetime.now(timezone.utc)
        self.calendar_factory = calendar_factory

    def _require_regular_session(self, instant: datetime) -> None:
        if (
            not isinstance(instant, datetime)
            or instant.tzinfo is None
            or instant.utcoffset() is None
        ):
            raise SessionGuardRejected(SESSION_CLOCK_INVALID)

        try:
            is_open, error = is_market_open_now(
                calendar_name=self.calendar_name,
                timezone_name=self.timezone_name,
                calendar_factory=self.calendar_factory,
                now=instant,
            )
        except Exception:
            raise SessionGuardRejected(CALENDAR_UNRESOLVED) from None
        if error is not None:
            raise SessionGuardRejected(CALENDAR_UNRESOLVED)
        if not is_open:
            raise SessionGuardRejected(FUSE_SESSION_BLOCKED)

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        self._require_regular_session(self.now())
        # Resolving the calendar can cross the close.  Re-read the clock after
        # that lookup and re-check it before the delegate sees the order.
        self._require_regular_session(self.now())
        return self.delegate.submit_order(order)

    def __getattr__(self, name: str) -> Any:
        # Non-submit operations (quotes, cancels, reads) are not session-gated.
        if name == "delegate":
            raise AttributeError(name)
        return getattr(self.delegate, name)
