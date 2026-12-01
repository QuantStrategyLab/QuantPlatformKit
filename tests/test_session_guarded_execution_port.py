"""Unit tests for the submission-time session guard wrapper."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.common.session_guarded_execution_port import (
    CALENDAR_UNRESOLVED,
    FUSE_SESSION_BLOCKED,
    SESSION_CLOCK_INVALID,
    SessionGuardedExecutionPort,
    SessionGuardRejected,
)

ET = ZoneInfo("America/New_York")
ORDER = OrderIntent(symbol="TEST", side="buy", quantity=1.0)

# Half days still have a regular session; it ends at 13:00 ET.
EARLY_CLOSE_DATES = frozenset({date(2026, 11, 27), date(2026, 12, 24)})
FULL_DAY_CLOSURES = frozenset({date(2026, 11, 26), date(2026, 12, 25)})


class _FakeSchedule:
    def __init__(self, rows: dict[date, tuple[time, time]]) -> None:
        self.rows = rows
        self.empty = not rows


class _FakeCalendar:
    """Deterministic stand-in for a pandas_market_calendars calendar."""

    def __init__(self, *, schedule_error: Exception | None = None, open_error: Exception | None = None) -> None:
        self._schedule_error = schedule_error
        self._open_error = open_error
        self.seen_ranges: list[tuple[date, date]] = []

    def schedule(self, *, start_date: date, end_date: date) -> _FakeSchedule:
        if self._schedule_error is not None:
            raise self._schedule_error
        self.seen_ranges.append((start_date, end_date))
        rows: dict[date, tuple[time, time]] = {}
        current = start_date
        while current <= end_date:
            if current.weekday() < 5 and current not in FULL_DAY_CLOSURES:
                close = time(13, 0) if current in EARLY_CLOSE_DATES else time(16, 0)
                rows[current] = (time(9, 30), close)
            current += timedelta(days=1)
        return _FakeSchedule(rows)

    def open_at_time(self, schedule: _FakeSchedule, dt: datetime) -> bool:
        if self._open_error is not None:
            raise self._open_error
        local = dt.astimezone(ET)
        window = schedule.rows.get(local.date())
        if window is None:
            return False
        start, end = window
        return start <= local.time() < end


class _FakeDelegate:
    def __init__(self) -> None:
        self.calls: list[OrderIntent] = []
        self.cancels: list[str] = []
        self.report = ExecutionReport(
            symbol="TEST", side="buy", quantity=1.0, status="synthetic"
        )

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        self.calls.append(order)
        return self.report

    def cancel_order(self, order_id: str) -> str:
        self.cancels.append(order_id)
        return f"cancelled:{order_id}"

    def get_quote(self, symbol: str) -> str:
        return f"quote:{symbol}"


class _AdvancingClock:
    """A monotonic-inspired clock that advances on every read."""

    def __init__(self, start: datetime, step: timedelta) -> None:
        self.current = start
        self.step = step

    def __call__(self) -> datetime:
        instant = self.current
        self.current += self.step
        return instant


def _at(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    second: int = 0,
    microsecond: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, microsecond, tzinfo=ET)


def _port(
    delegate: _FakeDelegate,
    instant: datetime,
    *,
    calendar: _FakeCalendar | None = None,
) -> SessionGuardedExecutionPort:
    resolved = calendar if calendar is not None else _FakeCalendar()
    return SessionGuardedExecutionPort(
        delegate,
        now=lambda: instant,
        calendar_factory=lambda _name: resolved,
    )


@pytest.mark.parametrize(
    ("instant", "allowed"),
    [
        (_at(2026, 11, 20, 9, 29, 59), False),
        (_at(2026, 11, 20, 9, 30, 0), True),
        (_at(2026, 11, 20, 15, 59, 59), True),
        (_at(2026, 11, 20, 16, 0, 0), False),
        (_at(2026, 11, 27, 12, 59, 59), True),
        (_at(2026, 11, 27, 13, 0, 0), False),
        (_at(2026, 12, 24, 12, 59, 59), True),
        (_at(2026, 12, 24, 13, 0, 0), False),
        (_at(2026, 11, 28, 12, 0, 0), False),
        (_at(2026, 11, 20, 20, 30, 0), False),
        (_at(2026, 11, 26, 12, 0, 0), False),
    ],
)
def test_submission_allowed_only_inside_todays_regular_session(instant, allowed) -> None:
    delegate = _FakeDelegate()
    port = _port(delegate, instant)

    if allowed:
        result = port.submit_order(ORDER)
        assert result is delegate.report
        assert delegate.calls == [ORDER]
    else:
        with pytest.raises(SessionGuardRejected) as caught:
            port.submit_order(ORDER)
        assert caught.value.reason == FUSE_SESSION_BLOCKED
        assert str(caught.value) == FUSE_SESSION_BLOCKED
        assert vars(caught.value) == {"reason": FUSE_SESSION_BLOCKED}
        assert delegate.calls == []


def test_guard_rechecks_the_clock_on_every_submission() -> None:
    current = [_at(2026, 11, 20, 15, 59, 59)]
    delegate = _FakeDelegate()
    port = SessionGuardedExecutionPort(
        delegate,
        now=lambda: current[0],
        calendar_factory=lambda _name: _FakeCalendar(),
    )

    assert port.submit_order(ORDER) is delegate.report
    current[0] = _at(2026, 11, 20, 16, 0, 0)

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(ORDER)

    assert caught.value.reason == FUSE_SESSION_BLOCKED
    assert delegate.calls == [ORDER]


def test_clock_crossing_early_close_during_calendar_lookup_refuses_before_delegate() -> None:
    # Reviewer scenario: 2026-11-27 is a 13:00 ET half day.  The wrapper is
    # entered at 12:59:59.999001 ET; resolving the calendar advances the
    # monotonic clock to 13:00:00.400702 ET, past the close.
    clock = _AdvancingClock(
        _at(2026, 11, 27, 12, 59, 59, microsecond=999001),
        timedelta(microseconds=401701),
    )
    delegate = _FakeDelegate()
    port = SessionGuardedExecutionPort(
        delegate,
        now=clock,
        calendar_factory=lambda _name: _FakeCalendar(),
    )

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(ORDER)

    assert caught.value.reason == FUSE_SESSION_BLOCKED
    assert delegate.calls == []
    assert clock.current > _at(2026, 11, 27, 13, 0, 0)


@pytest.mark.parametrize(
    "calendar",
    [
        _FakeCalendar(schedule_error=RuntimeError("calendar unavailable")),
        _FakeCalendar(open_error=RuntimeError("calendar unavailable")),
    ],
)
def test_calendar_errors_refuse_and_never_call_delegate(calendar) -> None:
    delegate = _FakeDelegate()
    port = _port(delegate, _at(2026, 11, 20, 10, 0, 0), calendar=calendar)

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(ORDER)

    assert caught.value.reason == CALENDAR_UNRESOLVED
    assert delegate.calls == []


def test_naive_clock_refuses_and_never_calls_delegate() -> None:
    delegate = _FakeDelegate()
    port = SessionGuardedExecutionPort(
        delegate,
        now=lambda: datetime(2026, 11, 20, 9, 30, 0),
        calendar_factory=lambda _name: _FakeCalendar(),
    )

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(ORDER)

    assert caught.value.reason == SESSION_CLOCK_INVALID
    assert delegate.calls == []


def test_non_submit_methods_pass_through_after_close() -> None:
    delegate = _FakeDelegate()
    port = _port(delegate, _at(2026, 11, 20, 16, 30, 0))

    assert port.cancel_order("order-1") == "cancelled:order-1"
    assert port.get_quote("TEST") == "quote:TEST"
    assert delegate.cancels == ["order-1"]

    with pytest.raises(SessionGuardRejected):
        port.submit_order(ORDER)

    assert delegate.calls == []


def test_force_run_environment_flag_does_not_bypass_the_guard(monkeypatch) -> None:
    monkeypatch.setenv("FORCE_RUN", "true")
    monkeypatch.setenv("IBKR_FORCE_RUN", "true")
    monkeypatch.setenv("SCHWAB_FORCE_RUN", "true")
    monkeypatch.setenv("LONGBRIDGE_FORCE_RUN", "true")
    delegate = _FakeDelegate()
    port = _port(delegate, _at(2026, 11, 20, 20, 30, 0))

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(ORDER)

    assert caught.value.reason == FUSE_SESSION_BLOCKED
    assert delegate.calls == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"now": "not-callable"},
        {"calendar_factory": "not-callable"},
    ],
)
def test_invalid_policy_seam_is_rejected(kwargs) -> None:
    with pytest.raises(TypeError, match="SESSION_GUARD_POLICY_INVALID"):
        SessionGuardedExecutionPort(_FakeDelegate(), **kwargs)


def test_exported_from_execution_package() -> None:
    from quant_platform_kit import execution

    assert execution.SessionGuardedExecutionPort is SessionGuardedExecutionPort
    assert execution.SessionGuardRejected is SessionGuardRejected
