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
BREAK_TZ = ZoneInfo("Asia/Singapore")
ORDER = OrderIntent(symbol="TEST", side="buy", quantity=1.0)

# Half days still have a regular session; it ends at 13:00 ET.
EARLY_CLOSE_DATES = frozenset({date(2026, 11, 27), date(2026, 12, 24)})
FULL_DAY_CLOSURES = frozenset({date(2026, 11, 26), date(2026, 12, 25)})


class _FakeILoc:
    """Minimal pandas ``DataFrame.iloc`` stand-in for a one-row schedule."""

    def __init__(
        self,
        rows: dict[date, tuple[time, time]],
        breaks: dict[date, tuple[time, time]] | None = None,
        tz: ZoneInfo = ET,
    ) -> None:
        self._rows = rows
        self._breaks = breaks or {}
        self._tz = tz

    def __getitem__(self, index: int) -> dict[str, datetime]:
        if index != 0:
            raise IndexError(index)
        trading_day = next(iter(self._rows))
        start, end = self._rows[trading_day]
        row = {
            "market_open": datetime.combine(trading_day, start, tzinfo=self._tz),
            "market_close": datetime.combine(trading_day, end, tzinfo=self._tz),
        }
        break_times = self._breaks.get(trading_day)
        if break_times is not None:
            break_start, break_end = break_times
            row["break_start"] = datetime.combine(
                trading_day, break_start, tzinfo=self._tz
            )
            row["break_end"] = datetime.combine(
                trading_day, break_end, tzinfo=self._tz
            )
        return row


class _FakeSchedule:
    def __init__(
        self,
        rows: dict[date, tuple[time, time]],
        *,
        breaks: dict[date, tuple[time, time]] | None = None,
        tz: ZoneInfo = ET,
    ) -> None:
        self.rows = rows
        self.breaks = breaks or {}
        self.empty = not rows
        self.iloc = _FakeILoc(rows, breaks, tz)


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


class _BreakCalendar(_FakeCalendar):
    """Fake calendar with a 12:00-13:00 lunch break."""

    def schedule(self, *, start_date: date, end_date: date) -> _FakeSchedule:
        self.seen_ranges.append((start_date, end_date))
        rows: dict[date, tuple[time, time]] = {}
        breaks: dict[date, tuple[time, time]] = {}
        current = start_date
        while current <= end_date:
            if current.weekday() < 5:
                rows[current] = (time(9, 30), time(16, 0))
                breaks[current] = (time(12, 0), time(13, 0))
            current += timedelta(days=1)
        return _FakeSchedule(rows, breaks=breaks, tz=BREAK_TZ)

    def open_at_time(self, schedule: _FakeSchedule, dt: datetime) -> bool:
        """Mirror the schedule, including the lunch break."""
        local = dt.astimezone(BREAK_TZ)
        window = schedule.rows.get(local.date())
        if window is None or not (window[0] <= local.time() < window[1]):
            return False
        break_times = schedule.breaks.get(local.date())
        if break_times is None:
            return True
        return not (break_times[0] <= local.time() < break_times[1])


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


class _ClockRecordingDelegate(_FakeDelegate):
    """Fake delegate that records the instant at which the order arrives."""

    def __init__(self, clock: _MutableClock) -> None:
        super().__init__()
        self._clock = clock
        self.call_instants: list[datetime] = []

    def submit_order(self, order: OrderIntent) -> ExecutionReport:
        self.call_instants.append(self._clock.current)
        return super().submit_order(order)


class _AdvancingClock:
    """A monotonic-inspired clock that advances on every read."""

    def __init__(self, start: datetime, step: timedelta) -> None:
        self.current = start
        self.step = step

    def __call__(self) -> datetime:
        instant = self.current
        self.current += self.step
        return instant


class _MutableClock:
    """A clock that only moves when the test or fake calendar moves it."""

    def __init__(self, current: datetime) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current


class _SequenceClock:
    """A clock that yields pre-set values and can raise on a later read."""

    def __init__(self, *values: datetime | Exception) -> None:
        self._values = iter(values)

    def __call__(self) -> datetime:
        value = next(self._values)
        if isinstance(value, Exception):
            raise value
        return value


class _InvalidOffsetDatetime(datetime):
    """A datetime whose UTC offset inspection raises like an invalid value."""

    def utcoffset(self) -> timedelta | None:
        raise ValueError("invalid UTC offset")


class _LookupAdvancingCalendar(_FakeCalendar):
    """Fake calendar whose schedule lookup advances the injected clock."""

    def __init__(self, clock: _MutableClock, step: timedelta) -> None:
        super().__init__()
        self._clock = clock
        self._step = step

    def schedule(self, *, start_date: date, end_date: date) -> _FakeSchedule:
        schedule = super().schedule(start_date=start_date, end_date=end_date)
        self._clock.current += self._step
        return schedule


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


def _break_at(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    second: int = 0,
    microsecond: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, microsecond, tzinfo=BREAK_TZ)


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


@pytest.mark.parametrize(
    ("instant", "allowed"),
    [
        (_break_at(2026, 11, 20, 12, 30), False),
        (_break_at(2026, 11, 20, 13, 30), True),
    ],
    ids=["lunch-break", "afternoon-session"],
)
def test_lunch_break_is_refused_and_afternoon_session_is_allowed(
    instant, allowed
) -> None:
    calendar = _BreakCalendar()
    delegate = _FakeDelegate()
    port = SessionGuardedExecutionPort(
        delegate,
        calendar_name="TEST",
        timezone_name="Asia/Singapore",
        now=lambda: instant,
        calendar_factory=lambda _name: calendar,
    )

    if allowed:
        assert port.submit_order(ORDER) is delegate.report
        assert delegate.calls == [ORDER]
    else:
        with pytest.raises(SessionGuardRejected) as caught:
            port.submit_order(ORDER)
        assert caught.value.reason == FUSE_SESSION_BLOCKED
        assert delegate.calls == []

    assert calendar.seen_ranges == [(date(2026, 11, 20), date(2026, 11, 20))]


class _HalfBreakCalendar(_BreakCalendar):
    """Synthetic calendar whose schedule gives a break start but no break end."""

    def schedule(self, *, start_date: date, end_date: date):
        full = super().schedule(start_date=start_date, end_date=end_date)
        row = dict(full.iloc[0])
        row["break_end"] = None

        class _Schedule:
            empty = False
            iloc = (row,)

        return _Schedule()


def test_break_with_missing_end_fails_closed() -> None:
    calendar = _HalfBreakCalendar()
    delegate = _FakeDelegate()
    port = SessionGuardedExecutionPort(
        delegate,
        calendar_name="TEST",
        timezone_name="Asia/Singapore",
        now=lambda: _break_at(2026, 11, 20, 12, 30),
        calendar_factory=lambda _name: calendar,
    )

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(ORDER)
    assert caught.value.reason == CALENDAR_UNRESOLVED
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
    # Read-advance variant: 2026-11-27 is a 13:00 ET half day.  The wrapper is
    # entered at 12:59:59.999001 ET; the post-lookup clock read lands at
    # 13:00:00.400702 ET, past the close.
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


def test_schedule_lookup_crossing_half_day_close_submits_strictly_before_close() -> None:
    # 2026-11-27 is a 13:00 ET half day.  Each schedule lookup advances the
    # clock 300 ms.  Entering at 12:59:59.500, the single new lookup lands the
    # fresh read at 12:59:59.800, still strictly before the close.  The old
    # double-check would instead perform a second lookup and reach the delegate
    # at 13:00:00.100, at/after the close.
    clock = _MutableClock(_at(2026, 11, 27, 12, 59, 59, microsecond=500000))
    calendar = _LookupAdvancingCalendar(clock, timedelta(milliseconds=300))
    delegate = _ClockRecordingDelegate(clock)
    port = SessionGuardedExecutionPort(
        delegate,
        now=clock,
        calendar_factory=lambda _name: calendar,
    )

    assert port.submit_order(ORDER) is delegate.report

    assert delegate.calls == [ORDER]
    assert delegate.call_instants == [
        _at(2026, 11, 27, 12, 59, 59, microsecond=800000)
    ]
    assert delegate.call_instants[0] < _at(2026, 11, 27, 13, 0, 0)
    assert calendar.seen_ranges == [(date(2026, 11, 27), date(2026, 11, 27))]


def test_schedule_lookup_crossing_half_day_close_refuses_after_fresh_read() -> None:
    # Entering at 12:59:59.800, the lookup advances the fresh read to
    # 13:00:00.100, at/after the half-day close, so the guard refuses.
    clock = _MutableClock(_at(2026, 11, 27, 12, 59, 59, microsecond=800000))
    calendar = _LookupAdvancingCalendar(clock, timedelta(milliseconds=300))
    delegate = _FakeDelegate()
    port = SessionGuardedExecutionPort(
        delegate,
        now=clock,
        calendar_factory=lambda _name: calendar,
    )

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(ORDER)

    assert caught.value.reason == FUSE_SESSION_BLOCKED
    assert delegate.calls == []
    assert clock.current >= _at(2026, 11, 27, 13, 0, 0)
    assert calendar.seen_ranges == [(date(2026, 11, 27), date(2026, 11, 27))]


def test_calendar_is_resolved_once_per_submission() -> None:
    clock = _MutableClock(_at(2026, 11, 20, 10, 0, 0))
    calendar = _FakeCalendar()
    delegate = _FakeDelegate()
    port = SessionGuardedExecutionPort(
        delegate,
        now=clock,
        calendar_factory=lambda _name: calendar,
    )

    lookups_per_submission = []
    for _ in range(2):
        before = len(calendar.seen_ranges)
        assert port.submit_order(ORDER) is delegate.report
        lookups_per_submission.append(len(calendar.seen_ranges) - before)

    assert delegate.calls == [ORDER, ORDER]
    # Each submission resolves the calendar exactly once: no double lookup and
    # no window cached from an earlier submission.
    assert lookups_per_submission == [1, 1]


class _MissingWindowCalendar(_FakeCalendar):
    """Calendar whose schedule row cannot supply the session window."""

    def schedule(self, *, start_date: date, end_date: date):
        self.seen_ranges.append((start_date, end_date))

        class _Schedule:
            empty = False
            iloc = ({},)

        return _Schedule()


@pytest.mark.parametrize(
    "calendar",
    [
        _FakeCalendar(schedule_error=RuntimeError("calendar unavailable")),
        _MissingWindowCalendar(),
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


def test_naive_clock_after_calendar_lookup_refuses_and_never_calls_delegate() -> None:
    instants = iter(
        [
            _at(2026, 11, 20, 10, 0, 0),
            datetime(2026, 11, 20, 10, 0, 0),
        ]
    )
    calendar = _FakeCalendar()
    delegate = _FakeDelegate()
    port = SessionGuardedExecutionPort(
        delegate,
        now=lambda: next(instants),
        calendar_factory=lambda _name: calendar,
    )

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(ORDER)

    assert caught.value.reason == SESSION_CLOCK_INVALID
    assert delegate.calls == []
    assert calendar.seen_ranges == [(date(2026, 11, 20), date(2026, 11, 20))]


@pytest.mark.parametrize(
    "second_read",
    [
        ValueError("clock read failed"),
        _InvalidOffsetDatetime(2026, 11, 20, 10, 0, 0, tzinfo=ET),
    ],
    ids=["clock-raises", "invalid-offset"],
)
def test_clock_error_after_calendar_lookup_is_clock_invalid(second_read) -> None:
    clock = _SequenceClock(_at(2026, 11, 20, 10, 0, 0), second_read)
    calendar = _FakeCalendar()
    delegate = _FakeDelegate()
    port = SessionGuardedExecutionPort(
        delegate,
        now=clock,
        calendar_factory=lambda _name: calendar,
    )

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(ORDER)

    assert caught.value.reason == SESSION_CLOCK_INVALID
    assert delegate.calls == []
    assert calendar.seen_ranges == [(date(2026, 11, 20), date(2026, 11, 20))]


def test_require_open_now_is_a_reusable_last_moment_check() -> None:
    current = [_at(2026, 11, 20, 15, 59, 59)]
    delegate = _FakeDelegate()
    port = SessionGuardedExecutionPort(
        delegate,
        now=lambda: current[0],
        calendar_factory=lambda _name: _FakeCalendar(),
    )

    window = port.require_open_now()
    assert window.market_open == _at(2026, 11, 20, 9, 30)
    assert window.market_close == _at(2026, 11, 20, 16, 0)
    assert delegate.calls == []

    current[0] = _at(2026, 11, 20, 16, 0, 0)
    with pytest.raises(SessionGuardRejected) as caught:
        port.require_open_now()

    assert caught.value.reason == FUSE_SESSION_BLOCKED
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
    assert execution.FUSE_SESSION_BLOCKED is FUSE_SESSION_BLOCKED
    assert execution.CALENDAR_UNRESOLVED is CALENDAR_UNRESOLVED
    assert execution.SESSION_CLOCK_INVALID is SESSION_CLOCK_INVALID
