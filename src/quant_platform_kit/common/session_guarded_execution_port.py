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

from ..markets.sessions import MarketSessionWindow, resolve_market_session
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
    regular-session window is resolved by
    :func:`quant_platform_kit.markets.sessions.resolve_market_session` for the
    calendar/timezone pair; ``calendar_factory`` is an optional test seam around
    ``pandas_market_calendars.get_calendar``.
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

    def _validated_now(self) -> datetime:
        try:
            instant = self.now()
            if (
                not isinstance(instant, datetime)
                or instant.tzinfo is None
                or instant.utcoffset() is None
            ):
                raise ValueError("clock value is not a timezone-aware datetime")
        except Exception:
            raise SessionGuardRejected(SESSION_CLOCK_INVALID) from None
        return instant

    def _resolve_session_window(self, lookup_instant: datetime) -> MarketSessionWindow:
        try:
            window, error = resolve_market_session(
                calendar_name=self.calendar_name,
                timezone_name=self.timezone_name,
                calendar_factory=self.calendar_factory,
                now=lookup_instant,
            )
        except Exception as exc:
            raise SessionGuardRejected(CALENDAR_UNRESOLVED) from exc
        if error is not None:
            raise SessionGuardRejected(CALENDAR_UNRESOLVED) from error
        if window is None:
            raise SessionGuardRejected(FUSE_SESSION_BLOCKED)
        return window

    def require_open_now(self) -> MarketSessionWindow:
        """Resolve the exchange day once and authorize a fresh clock read.

        Callers that perform blocking work before reaching the broker can pass
        this method as a last-moment check.  The pre-lookup instant only chooses
        the exchange day; the schedule lookup itself can cross the close, so a
        second, fresh clock read decides whether the action may proceed.

        Returns the resolved window so callers can reuse it for diagnostics.
        Raises :class:`SessionGuardRejected` with ``FUSE_SESSION_BLOCKED``,
        ``calendar_unresolved`` or ``SESSION_CLOCK_INVALID``.
        """
        lookup_instant = self._validated_now()
        window = self._resolve_session_window(lookup_instant)
        fresh_instant = self._validated_now()
        if not window.is_open_at(fresh_instant):
            raise SessionGuardRejected(FUSE_SESSION_BLOCKED)
        return window

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        self.require_open_now()
        return self.delegate.submit_order(order)

    def __getattr__(self, name: str) -> Any:
        # Non-submit operations (quotes, cancels, reads) are not session-gated.
        if name == "delegate":
            raise AttributeError(name)
        return getattr(self.delegate, name)
