from __future__ import annotations

import datetime as dt
import json
import sys

import pytest

from quant_platform_kit.common.runtime_heartbeat_policy import (
    DUE_REASON_AFTER_CLOSE,
    DUE_REASON_AFTER_EARLY_CLOSE,
    DUE_REASON_CALENDAR_UNRESOLVED,
    DUE_REASON_NON_SESSION_DAY,
    MarketSessionWindow,
    evaluate_due_targets,
    filter_due_targets,
    load_runtime_targets,
    runtime_target_configuration_present,
    target_latest_due_at,
)

def _target(
    *,
    service: str,
    strategy: str,
    scope: str,
    timezone: str,
    calendar: str,
) -> dict[str, object]:
    return {
        "service": service,
        "runtime_target": {
            "service_name": service,
            "strategy_profile": strategy,
            "account_scope": scope,
            "scheduler": {
                "timezone": timezone,
                "main_time": "45 15 * * *",
            },
            "market_calendar": calendar,
            "market_timezone": timezone,
        },
    }


def _market_target(
    *,
    service: str,
    main_time: str,
    market: str = "US",
    timezone: str = "America/New_York",
    calendar: str | None = None,
    require_open_session: bool | None = None,
    session_close_grace_minutes: int | None = None,
) -> dict[str, object]:
    runtime_target: dict[str, object] = {
        "service_name": service,
        "strategy_profile": service,
        "scheduler": {
            "timezone": timezone,
            "main_time": main_time,
        },
        "market": market,
        "market_timezone": timezone,
    }
    if calendar is not None:
        runtime_target["market_calendar"] = calendar
    if require_open_session is not None:
        runtime_target["require_open_session"] = require_open_session
    if session_close_grace_minutes is not None:
        runtime_target["session_close_grace_minutes"] = session_close_grace_minutes
    return {"service": service, "runtime_target": runtime_target}


def _load_single(raw_target: dict[str, object]) -> dict[str, object]:
    targets = load_runtime_targets(
        {"CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps({"targets": [raw_target]})}
    )
    assert len(targets) == 1
    return targets[0]

def test_due_targets_use_each_strategy_market_calendar() -> None:
    targets = load_runtime_targets(
        {
            "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
                {
                    "targets": [
                        _target(
                            service="svc-us",
                            strategy="us-strategy",
                            scope="US",
                            timezone="America/New_York",
                            calendar="NYSE",
                        ),
                        _target(
                            service="svc-hk",
                            strategy="hk-strategy",
                            scope="HK",
                            timezone="Asia/Hong_Kong",
                            calendar="XHKG",
                        ),
                    ]
                }
            )
        }
    )

    due, evaluated = filter_due_targets(
        targets,
        since=dt.datetime(2026, 7, 3, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 7, 3, 22, 0, tzinfo=dt.timezone.utc),
        session_dates_loader=lambda calendar, **_kwargs: (
            {dt.date(2026, 7, 3)} if calendar == "XHKG" else set()
        ),
    )

    assert evaluated is True
    assert [target["strategy_profile"] for target in due] == ["hk-strategy"]

def test_real_exchange_calendars_distinguish_us_holiday_from_hk_session() -> None:
    pytest.importorskip("pandas_market_calendars")
    targets = load_runtime_targets(
        {
            "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
                {
                    "targets": [
                        _target(
                            service="svc-us",
                            strategy="us-strategy",
                            scope="US",
                            timezone="America/New_York",
                            calendar="NYSE",
                        ),
                        _target(
                            service="svc-hk",
                            strategy="hk-strategy",
                            scope="HK",
                            timezone="Asia/Hong_Kong",
                            calendar="XHKG",
                        ),
                    ]
                }
            )
        }
    )

    due, evaluated = filter_due_targets(
        targets,
        since=dt.datetime(2026, 7, 3, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 7, 3, 22, 0, tzinfo=dt.timezone.utc),
    )

    assert evaluated is True
    assert [target["strategy_profile"] for target in due] == ["hk-strategy"]

def test_july_29_us_month_end_target_is_due_at_1545_eastern() -> None:
    raw_target = _target(
        service="svc-us-monthly",
        strategy="us-monthly",
        scope="US",
        timezone="America/New_York",
        calendar="NYSE",
    )
    raw_target["runtime_target"]["scheduler"]["main_time"] = "45 15 25-29 * *"
    targets = load_runtime_targets(
        {
            "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
                {"targets": [raw_target]}
            )
        }
    )

    due, evaluated = filter_due_targets(
        targets,
        since=dt.datetime(2026, 7, 29, 19, 40, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 7, 29, 20, 20, tzinfo=dt.timezone.utc),
        session_dates_loader=lambda _calendar, **_kwargs: {dt.date(2026, 7, 29)},
    )

    assert evaluated is True
    assert [target["strategy_profile"] for target in due] == ["us-monthly"]
    assert target_latest_due_at(due[0]) == dt.datetime(
        2026,
        7,
        29,
        19,
        45,
        tzinfo=dt.timezone.utc,
    )

def test_neutral_daily_heartbeat_tracks_latest_due_time_per_market() -> None:
    targets = load_runtime_targets(
        {
            "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
                {
                    "targets": [
                        _target(
                            service="svc-us",
                            strategy="us-strategy",
                            scope="US",
                            timezone="America/New_York",
                            calendar="NYSE",
                        ),
                        _target(
                            service="svc-hk",
                            strategy="hk-strategy",
                            scope="HK",
                            timezone="Asia/Hong_Kong",
                            calendar="XHKG",
                        ),
                    ]
                }
            )
        }
    )

    due, evaluated = filter_due_targets(
        targets,
        since=dt.datetime(2026, 7, 28, 10, 20, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 7, 29, 22, 20, tzinfo=dt.timezone.utc),
        session_dates_loader=lambda _calendar, **_kwargs: {
            dt.date(2026, 7, 28),
            dt.date(2026, 7, 29),
        },
    )

    assert evaluated is True
    assert {
        target["strategy_profile"]: target_latest_due_at(target)
        for target in due
    } == {
        "us-strategy": dt.datetime(
            2026,
            7,
            29,
            19,
            45,
            tzinfo=dt.timezone.utc,
        ),
        "hk-strategy": dt.datetime(
            2026,
            7,
            29,
            7,
            45,
            tzinfo=dt.timezone.utc,
        ),
    }

def test_scheduler_timezone_beats_account_region_when_market_is_not_explicit() -> None:
    targets = load_runtime_targets(
        {
            "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
                {
                    "targets": [
                        {
                            "service": "longbridge-sg-us-service",
                            "account_scope": "SG",
                            "runtime_target": {
                                "service_name": "longbridge-sg-us-service",
                                "strategy_profile": "us-strategy",
                                "account_scope": "SG",
                                "scheduler": {
                                    "timezone": "America/New_York",
                                    "main_time": "45 15 * * *",
                                },
                            },
                        }
                    ]
                }
            )
        }
    )

    assert targets[0]["market"] == "US"
    assert targets[0]["market_calendar"] == "NYSE"
    assert targets[0]["market_timezone"] == "America/New_York"

def test_ambiguous_sg_account_does_not_guess_a_stock_exchange() -> None:
    targets = load_runtime_targets(
        {
            "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
                {
                    "targets": [
                        {
                            "service": "longbridge-sg-service",
                            "account_scope": "SG",
                            "runtime_target": {
                                "service_name": "longbridge-sg-service",
                                "strategy_profile": "unknown-strategy",
                                "account_scope": "SG",
                                "scheduler": {
                                    "timezone": "UTC",
                                    "main_time": "0 12 * * *",
                                },
                            },
                        }
                    ]
                }
            )
        }
    )

    assert targets[0]["market"] == ""
    assert targets[0]["market_calendar"] == ""

def test_calendar_failure_keeps_target_due_fail_closed() -> None:
    targets = load_runtime_targets(
        {
            "RUNTIME_TARGET_JSON": json.dumps(
                _target(
                    service="svc-us",
                    strategy="us-strategy",
                    scope="US",
                    timezone="America/New_York",
                    calendar="INVALID",
                )["runtime_target"]
            )
        }
    )

    def fail_calendar(_calendar: str, **_kwargs: object) -> set[dt.date]:
        raise RuntimeError("calendar unavailable")

    due, evaluated = filter_due_targets(
        targets,
        since=dt.datetime(2026, 7, 3, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 7, 3, 22, 0, tzinfo=dt.timezone.utc),
        session_dates_loader=fail_calendar,
        warning_logger=lambda _message: None,
    )

    assert len(due) == 1
    assert target_latest_due_at(due[0]) == dt.datetime(
        2026,
        7,
        3,
        19,
        45,
        tzinfo=dt.timezone.utc,
    )
    assert evaluated is False

    evaluation = evaluate_due_targets(
        targets,
        since=dt.datetime(2026, 7, 3, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 7, 3, 22, 0, tzinfo=dt.timezone.utc),
        session_dates_loader=fail_calendar,
        warning_logger=lambda _message: None,
    )[0]
    assert evaluation.due is True
    assert evaluation.reason == DUE_REASON_CALENDAR_UNRESOLVED

def test_target_defaults_and_scheduler_aliases_are_normalized() -> None:
    targets = load_runtime_targets(
        {
            "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
                {
                    "defaults": {
                        "env": {
                            "RUNTIME_TARGET_ENABLED": "false",
                            "CLOUD_SCHEDULER_MAIN_TIME": "45 15 25-29 * *",
                        },
                        "market": "US",
                    },
                    "targets": [
                        {
                            "service": "disabled-service",
                            "runtime_target": {
                                "strategy_profile": "disabled-strategy",
                            },
                        },
                        {
                            "service": "enabled-service",
                            "RUNTIME_TARGET_ENABLED": "true",
                            "runtime_target": {
                                "strategy_profile": "enabled-strategy",
                            },
                        },
                    ],
                }
            )
        }
    )

    assert len(targets) == 1
    assert targets[0]["service"] == "enabled-service"
    assert targets[0]["market"] == "US"
    assert targets[0]["scheduler"] == {
        "main_time": "45 15 25-29 * *",
        "timezone": "America/New_York",
    }

def test_reconcile_only_target_is_not_an_execution_heartbeat_target() -> None:
    environ = {
        "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
            {
                "targets": [
                    {
                        "service": "reconcile-only-service",
                        "runtime_target": {
                            "service_name": "reconcile-only-service",
                            "strategy_profile": "strategy-a",
                            "live_continuity": {"state": "RECONCILE_ONLY"},
                        },
                    }
                ]
            }
        )
    }

    assert load_runtime_targets(environ) == []
    assert runtime_target_configuration_present(environ) is True

def test_strategy_profile_resolver_canonicalizes_aliases() -> None:
    targets = load_runtime_targets(
        {
            "RUNTIME_TARGET_JSON": json.dumps(
                {
                    "service_name": "alias-service",
                    "strategy_profile": "supported-alias",
                    "scheduler": {
                        "main_time": "45 15 * * *",
                        "timezone": "UTC",
                    },
                }
            )
        },
        profile_resolver=lambda value: (
            "canonical-strategy" if value == "supported-alias" else value
        ),
    )

    assert targets[0]["strategy_profile"] == "canonical-strategy"

def test_publication_grace_uses_previous_matured_schedule_cutoff() -> None:
    targets = load_runtime_targets(
        {
            "RUNTIME_TARGET_JSON": json.dumps(
                {
                    "service_name": "grace-service",
                    "strategy_profile": "grace-strategy",
                    "scheduler": {
                        "main_time": "0 12 * * *",
                        "timezone": "UTC",
                    },
                }
            )
        }
    )
    since = dt.datetime(2026, 7, 28, 11, 30, tzinfo=dt.timezone.utc)

    within_grace, evaluated = filter_due_targets(
        targets,
        since=since,
        now=dt.datetime(2026, 7, 29, 12, 5, tzinfo=dt.timezone.utc),
        market_aware=False,
        publication_grace=dt.timedelta(minutes=30),
    )
    after_grace, _ = filter_due_targets(
        targets,
        since=since,
        now=dt.datetime(2026, 7, 29, 12, 31, tzinfo=dt.timezone.utc),
        market_aware=False,
        publication_grace=dt.timedelta(minutes=30),
    )

    assert evaluated is True
    assert target_latest_due_at(within_grace[0]) == dt.datetime(
        2026,
        7,
        28,
        12,
        0,
        tzinfo=dt.timezone.utc,
    )
    assert target_latest_due_at(after_grace[0]) == dt.datetime(
        2026,
        7,
        29,
        12,
        0,
        tzinfo=dt.timezone.utc,
    )

def test_runtime_target_configuration_presence_is_preserved_when_all_disabled() -> None:
    environ = {
        "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
            {
                "defaults": {"runtime_target_enabled": False},
                "targets": [{"service": "disabled-service"}],
            }
        )
    }

    assert runtime_target_configuration_present(environ) is True
    assert load_runtime_targets(environ) == []
    assert load_runtime_targets(environ, include_disabled=True)[0]["enabled"] is False


def test_us_early_close_skips_post_close_schedule_on_black_friday() -> None:
    targets = load_runtime_targets(
        {
            "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
                {
                    "targets": [
                        _target(
                            service="svc-us",
                            strategy="ibit_smart_dca",
                            scope="US",
                            timezone="America/New_York",
                            calendar="NYSE",
                        ),
                    ]
                }
            )
        }
    )

    due, evaluated = filter_due_targets(
        targets,
        since=dt.datetime(2026, 11, 26, 15, 54, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 11, 28, 3, 54, tzinfo=dt.timezone.utc),
        session_dates_loader=lambda _calendar, **_kwargs: {dt.date(2026, 11, 27)},
        early_closes_loader=lambda _calendar, **_kwargs: {
            dt.date(2026, 11, 27): dt.datetime(2026, 11, 27, 18, 0, tzinfo=dt.timezone.utc),
        },
    )

    assert evaluated is True
    assert due == []


def test_real_exchange_calendars_skip_post_close_schedule_on_black_friday() -> None:
    pytest.importorskip("pandas_market_calendars")
    targets = load_runtime_targets(
        {
            "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
                {
                    "targets": [
                        _target(
                            service="svc-us",
                            strategy="ibit_smart_dca",
                            scope="US",
                            timezone="America/New_York",
                            calendar="NYSE",
                        ),
                    ]
                }
            )
        }
    )

    due, evaluated = filter_due_targets(
        targets,
        since=dt.datetime(2026, 11, 25, 15, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 11, 28, 3, 54, tzinfo=dt.timezone.utc),
    )

    assert evaluated is True
    assert len(due) == 1
    assert target_latest_due_at(due[0]) == dt.datetime(
        2026,
        11,
        25,
        20,
        45,
        tzinfo=dt.timezone.utc,
    )


def _fixed_schedule_loader(
    windows: dict[dt.date, MarketSessionWindow],
):
    def load(_calendar: str, *, start_date: dt.date, end_date: dt.date):
        return {
            day: window
            for day, window in windows.items()
            if start_date <= day <= end_date
        }

    return load


def test_weekend_slots_are_non_session_days() -> None:
    cases = (("6", dt.date(2026, 11, 28)), ("0", dt.date(2026, 11, 29)))
    for day_of_week, day in cases:
        target = _load_single(
            _market_target(
                service=f"weekend-{day_of_week}",
                main_time=f"45 15 * * {day_of_week}",
            )
        )
        evaluations = evaluate_due_targets(
            [target],
            since=dt.datetime.combine(day, dt.time(0, 0), tzinfo=dt.timezone.utc),
            now=dt.datetime.combine(day, dt.time(23, 0), tzinfo=dt.timezone.utc),
            session_schedule_loader=_fixed_schedule_loader({}),
        )

        assert evaluations[0].due is False
        assert evaluations[0].evaluated is True
        assert evaluations[0].reason == DUE_REASON_NON_SESSION_DAY

        due, evaluated = filter_due_targets(
            [target],
            since=dt.datetime.combine(day, dt.time(0, 0), tzinfo=dt.timezone.utc),
            now=dt.datetime.combine(day, dt.time(23, 0), tzinfo=dt.timezone.utc),
            session_schedule_loader=_fixed_schedule_loader({}),
        )
        assert (due, evaluated) == ([], True)


@pytest.mark.parametrize(
    "session_day",
    [dt.date(2026, 11, 27), dt.date(2026, 12, 24)],
)
def test_early_close_rejects_1545_but_allows_1230(session_day: dt.date) -> None:
    early_close_schedule = _fixed_schedule_loader(
        {
            session_day: MarketSessionWindow(
                open_at=dt.datetime.combine(
                    session_day, dt.time(14, 30), tzinfo=dt.timezone.utc
                ),
                close_at=dt.datetime.combine(
                    session_day, dt.time(18, 0), tzinfo=dt.timezone.utc
                ),
                early_close=True,
            )
        }
    )
    after_close_target = _load_single(
        _market_target(
            service="dca-after-early-close",
            main_time="45 15 * * *",
            require_open_session=True,
        )
    )
    before_close_target = _load_single(
        _market_target(
            service="dca-before-early-close",
            main_time="30 12 * * *",
            require_open_session=True,
        )
    )
    since = dt.datetime.combine(session_day, dt.time(0, 0), tzinfo=dt.timezone.utc)
    now = dt.datetime.combine(session_day, dt.time(23, 0), tzinfo=dt.timezone.utc)

    evaluations = evaluate_due_targets(
        [after_close_target, before_close_target],
        since=since,
        now=now,
        session_schedule_loader=early_close_schedule,
    )

    assert evaluations[0].due is False
    assert evaluations[0].reason == DUE_REASON_AFTER_EARLY_CLOSE
    assert evaluations[1].due is True
    assert evaluations[1].latest_due_at == dt.datetime.combine(
        session_day, dt.time(17, 30), tzinfo=dt.timezone.utc
    )


@pytest.mark.parametrize(
    ("session_day", "expected_due_at"),
    [
        (
            dt.date(2026, 3, 9),
            dt.datetime(2026, 3, 9, 19, 45, tzinfo=dt.timezone.utc),
        ),
        (
            dt.date(2026, 11, 2),
            dt.datetime(2026, 11, 2, 20, 45, tzinfo=dt.timezone.utc),
        ),
    ],
)
def test_dst_weeks_evaluate_1545_eastern_at_the_right_utc_time(
    session_day: dt.date,
    expected_due_at: dt.datetime,
) -> None:
    target = _load_single(
        _market_target(
            service="dst-slot",
            main_time="45 15 * * *",
            require_open_session=True,
        )
    )
    broad_session = _fixed_schedule_loader(
        {
            session_day: MarketSessionWindow(
                open_at=dt.datetime.combine(
                    session_day, dt.time(13, 30), tzinfo=dt.timezone.utc
                ),
                close_at=dt.datetime.combine(
                    session_day, dt.time(22, 0), tzinfo=dt.timezone.utc
                ),
            )
        }
    )

    evaluations = evaluate_due_targets(
        [target],
        since=dt.datetime.combine(session_day, dt.time(0, 0), tzinfo=dt.timezone.utc),
        now=dt.datetime.combine(session_day, dt.time(23, 0), tzinfo=dt.timezone.utc),
        session_schedule_loader=broad_session,
    )

    assert evaluations[0].due is True
    assert evaluations[0].latest_due_at == expected_due_at


def test_missing_calendar_keeps_target_required_with_reason() -> None:
    target = _load_single(
        _market_target(
            service="unknown-market",
            main_time="45 15 * * *",
            market="ZZ",
            timezone="UTC",
        )
    )

    assert target["market"] == "ZZ"
    assert target["market_calendar"] == ""

    since = dt.datetime(2026, 11, 27, 0, 0, tzinfo=dt.timezone.utc)
    now = dt.datetime(2026, 11, 27, 23, 0, tzinfo=dt.timezone.utc)
    warnings: list[str] = []
    evaluations = evaluate_due_targets(
        [target],
        since=since,
        now=now,
        warning_logger=warnings.append,
    )

    assert evaluations[0].due is True
    assert evaluations[0].evaluated is False
    assert evaluations[0].reason == DUE_REASON_CALENDAR_UNRESOLVED
    assert evaluations[0].latest_due_at == dt.datetime(
        2026, 11, 27, 15, 45, tzinfo=dt.timezone.utc
    )
    assert any("keeping target required" in message for message in warnings)

    due, evaluated = filter_due_targets(
        [target],
        since=since,
        now=now,
        warning_logger=lambda _message: None,
    )
    assert evaluated is False
    assert [target["service"] for target in due] == ["unknown-market"]
    assert target_latest_due_at(due[0]) == dt.datetime(
        2026, 11, 27, 15, 45, tzinfo=dt.timezone.utc
    )


def test_market_defaults_resolve_calendar_for_loaded_and_raw_targets() -> None:
    loaded_target = _load_single(
        _market_target(
            service="market-default",
            main_time="45 15 * * *",
            require_open_session=True,
        )
    )
    assert loaded_target["market"] == "US"
    assert loaded_target["market_calendar"] == "NYSE"

    raw_target = {
        "scheduler": {
            "timezone": "America/New_York",
            "main_time": "45 15 * * *",
        },
        "market": "US",
        "require_open_session": True,
    }
    regular_session = _fixed_schedule_loader(
        {
            dt.date(2026, 11, 25): MarketSessionWindow(
                open_at=dt.datetime(2026, 11, 25, 14, 30, tzinfo=dt.timezone.utc),
                close_at=dt.datetime(2026, 11, 25, 21, 0, tzinfo=dt.timezone.utc),
            )
        }
    )

    evaluations = evaluate_due_targets(
        [loaded_target, raw_target],
        since=dt.datetime(2026, 11, 25, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 11, 25, 23, 0, tzinfo=dt.timezone.utc),
        session_schedule_loader=regular_session,
    )

    expected_due_at = dt.datetime(2026, 11, 25, 20, 45, tzinfo=dt.timezone.utc)
    assert [evaluation.due for evaluation in evaluations] == [True, True]
    assert [evaluation.latest_due_at for evaluation in evaluations] == [
        expected_due_at,
        expected_due_at,
    ]


def test_market_aware_false_keeps_pure_cron_semantics() -> None:
    target = _load_single(
        _market_target(
            service="pure-cron",
            main_time="45 15 * * 6",
        )
    )
    since = dt.datetime(2026, 11, 28, 0, 0, tzinfo=dt.timezone.utc)
    now = dt.datetime(2026, 11, 28, 23, 0, tzinfo=dt.timezone.utc)

    due, evaluated = filter_due_targets(
        [target],
        since=since,
        now=now,
        market_aware=False,
    )

    assert evaluated is True
    assert [evaluation.reason for evaluation in evaluate_due_targets(
        [target], since=since, now=now, market_aware=False
    )] == [None]
    assert target_latest_due_at(due[0]) == dt.datetime(
        2026, 11, 28, 20, 45, tzinfo=dt.timezone.utc
    )


def test_cron_only_utc_target_keeps_pure_cron_semantics_on_weekend() -> None:
    target = _load_single(
        {
            "service": "cron-only-utc",
            "runtime_target": {
                "service_name": "cron-only-utc",
                "strategy_profile": "cron-only-utc",
                "scheduler": {
                    "timezone": "UTC",
                    "main_time": "0 12 * * 1-5",
                },
            },
        }
    )
    assert target["market"] == ""
    assert target["market_calendar"] == ""
    assert target["market_declared"] is False

    saturday = dt.date(2026, 11, 28)
    saturday_evaluation = evaluate_due_targets(
        [target],
        since=dt.datetime.combine(saturday, dt.time(0, 0), tzinfo=dt.timezone.utc),
        now=dt.datetime.combine(saturday, dt.time(23, 0), tzinfo=dt.timezone.utc),
        warning_logger=lambda _message: None,
    )[0]
    assert saturday_evaluation.due is False
    assert saturday_evaluation.evaluated is True
    assert saturday_evaluation.reason is None

    monday = dt.date(2026, 11, 30)
    monday_evaluation = evaluate_due_targets(
        [target],
        since=dt.datetime.combine(monday, dt.time(0, 0), tzinfo=dt.timezone.utc),
        now=dt.datetime.combine(monday, dt.time(23, 0), tzinfo=dt.timezone.utc),
        warning_logger=lambda _message: None,
    )[0]
    assert monday_evaluation.due is True
    assert monday_evaluation.evaluated is True
    assert monday_evaluation.reason is None
    assert monday_evaluation.latest_due_at == dt.datetime(
        2026, 11, 30, 12, 0, tzinfo=dt.timezone.utc
    )


def test_cron_only_inferred_market_is_not_a_market_declaration() -> None:
    target = _load_single(
        {
            "service": "cron-only-new-york",
            "runtime_target": {
                "service_name": "cron-only-new-york",
                "strategy_profile": "cron-only-new-york",
                "scheduler": {
                    "timezone": "America/New_York",
                    "main_time": "0 12 * * 1-5",
                },
            },
        }
    )
    # Normalization still exposes the inferred market, but it was not declared.
    assert target["market"] == "US"
    assert target["market_declared"] is False

    saturday = dt.date(2026, 11, 28)
    evaluation = evaluate_due_targets(
        [target],
        since=dt.datetime.combine(saturday, dt.time(0, 0), tzinfo=dt.timezone.utc),
        now=dt.datetime.combine(saturday, dt.time(23, 0), tzinfo=dt.timezone.utc),
        warning_logger=lambda _message: None,
    )[0]
    assert evaluation.due is False
    assert evaluation.evaluated is True
    assert evaluation.reason is None


def test_require_open_session_is_opt_in_with_after_close_reason_and_grace() -> None:
    raw_target = _market_target(
        service="post-close-slot",
        main_time="5 16 * * *",
    )
    default_target = _load_single(raw_target)
    opted_in_target = _load_single({**raw_target, "runtime_target": {
        **raw_target["runtime_target"],
        "require_open_session": True,
    }})
    regular_session = _fixed_schedule_loader(
        {
            dt.date(2026, 11, 25): MarketSessionWindow(
                open_at=dt.datetime(2026, 11, 25, 14, 30, tzinfo=dt.timezone.utc),
                close_at=dt.datetime(2026, 11, 25, 21, 0, tzinfo=dt.timezone.utc),
            )
        }
    )
    since = dt.datetime(2026, 11, 25, 0, 0, tzinfo=dt.timezone.utc)
    now = dt.datetime(2026, 11, 25, 23, 0, tzinfo=dt.timezone.utc)

    default_evaluation, opted_in_evaluation = evaluate_due_targets(
        [default_target, opted_in_target],
        since=since,
        now=now,
        session_schedule_loader=regular_session,
    )
    assert default_evaluation.due is True
    assert default_evaluation.reason is None

    assert opted_in_evaluation.due is False
    assert opted_in_evaluation.reason == DUE_REASON_AFTER_CLOSE

    with_grace = evaluate_due_targets(
        [opted_in_target],
        since=since,
        now=now,
        session_close_grace=dt.timedelta(minutes=10),
        session_schedule_loader=regular_session,
    )
    assert with_grace[0].due is True
    assert with_grace[0].latest_due_at == dt.datetime(
        2026, 11, 25, 21, 5, tzinfo=dt.timezone.utc
    )

    per_target_grace = _load_single({**raw_target, "runtime_target": {
        **raw_target["runtime_target"],
        "require_open_session": True,
        "session_close_grace_minutes": 10,
    }})
    per_target = evaluate_due_targets(
        [per_target_grace],
        since=since,
        now=now,
        session_schedule_loader=regular_session,
    )
    assert per_target[0].due is True
    assert per_target[0].latest_due_at == dt.datetime(
        2026, 11, 25, 21, 5, tzinfo=dt.timezone.utc
    )


@pytest.mark.parametrize(
    ("session_day", "main_time", "expected_due", "expected_reason"),
    [
        (dt.date(2026, 11, 27), "45 15 * * *", False, DUE_REASON_AFTER_EARLY_CLOSE),
        (dt.date(2026, 11, 27), "30 12 * * *", True, None),
        (dt.date(2026, 12, 24), "45 15 * * *", False, DUE_REASON_AFTER_EARLY_CLOSE),
        (dt.date(2026, 12, 24), "30 12 * * *", True, None),
        (dt.date(2026, 3, 9), "45 15 * * *", True, None),
        (dt.date(2026, 11, 2), "45 15 * * *", True, None),
    ],
)
def test_real_market_calendar_session_windows(
    session_day: dt.date,
    main_time: str,
    expected_due: bool,
    expected_reason: str | None,
) -> None:
    pytest.importorskip("pandas_market_calendars")
    target = _load_single(
        _market_target(
            service="real-calendar",
            main_time=main_time,
            require_open_session=True,
        )
    )

    evaluations = evaluate_due_targets(
        [target],
        since=dt.datetime.combine(session_day, dt.time(0, 0), tzinfo=dt.timezone.utc),
        now=dt.datetime.combine(session_day, dt.time(23, 0), tzinfo=dt.timezone.utc),
    )

    assert evaluations[0].due is expected_due
    assert evaluations[0].reason == expected_reason


def test_require_open_session_without_calendar_is_calendar_unresolved() -> None:
    target = _load_single(
        {
            "service": "calendar-less-required",
            "runtime_target": {
                "service_name": "calendar-less-required",
                "strategy_profile": "calendar-less-required",
                "scheduler": {
                    "timezone": "UTC",
                    "main_time": "45 15 * * 6",
                },
                "require_open_session": True,
            },
        }
    )
    assert target["market"] == ""
    assert target["market_calendar"] == ""

    evaluation = evaluate_due_targets(
        [target],
        since=dt.datetime(2026, 11, 28, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 11, 28, 23, 0, tzinfo=dt.timezone.utc),
    )[0]

    assert evaluation.due is True
    assert evaluation.evaluated is False
    assert evaluation.reason == DUE_REASON_CALENDAR_UNRESOLVED
    assert evaluation.latest_due_at == dt.datetime(
        2026, 11, 28, 15, 45, tzinfo=dt.timezone.utc
    )


def test_explicit_unknown_market_is_not_overridden_by_timezone_inference() -> None:
    target = _load_single(
        _market_target(
            service="unknown-market-ny-timezone",
            main_time="45 15 * * *",
            market="ZZ",
            timezone="America/New_York",
        )
    )
    assert target["market"] == "ZZ"
    assert target["market_calendar"] == ""

    warnings: list[str] = []
    evaluation = evaluate_due_targets(
        [target],
        since=dt.datetime(2026, 11, 26, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 11, 26, 23, 0, tzinfo=dt.timezone.utc),
        session_dates_loader=lambda _calendar, **_kwargs: set(),
        warning_logger=warnings.append,
    )[0]

    assert evaluation.due is True
    assert evaluation.evaluated is False
    assert evaluation.reason == DUE_REASON_CALENDAR_UNRESOLVED
    assert any(DUE_REASON_CALENDAR_UNRESOLVED in message for message in warnings)


def test_runtime_target_settings_override_defaults() -> None:
    targets = load_runtime_targets(
        {
            "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps(
                {
                    "defaults": {
                        "require_open_session": False,
                        "session_close_grace_minutes": 0,
                    },
                    "targets": [
                        {
                            "service": "per-target-settings",
                            "runtime_target": {
                                "service_name": "per-target-settings",
                                "strategy_profile": "per-target-settings",
                                "scheduler": {
                                    "timezone": "America/New_York",
                                    "main_time": "45 15 * * *",
                                },
                                "market": "US",
                                "require_open_session": True,
                                "session_close_grace_minutes": 10,
                            },
                        }
                    ],
                }
            )
        }
    )

    assert len(targets) == 1
    assert targets[0]["require_open_session"] is True
    assert targets[0]["session_close_grace_minutes"] == 10


def test_session_dates_loader_without_session_windows_is_calendar_unresolved() -> None:
    target = _load_single(
        _market_target(
            service="session-dates-only",
            main_time="5 16 * * *",
            require_open_session=True,
        )
    )
    warnings: list[str] = []
    evaluation = evaluate_due_targets(
        [target],
        since=dt.datetime(2026, 11, 25, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 11, 25, 23, 0, tzinfo=dt.timezone.utc),
        session_dates_loader=lambda _calendar, **_kwargs: {dt.date(2026, 11, 25)},
        warning_logger=warnings.append,
    )[0]

    assert evaluation.due is True
    assert evaluation.evaluated is False
    assert evaluation.reason == DUE_REASON_CALENDAR_UNRESOLVED
    assert evaluation.latest_due_at == dt.datetime(
        2026, 11, 25, 21, 5, tzinfo=dt.timezone.utc
    )
    assert any(DUE_REASON_CALENDAR_UNRESOLVED in message for message in warnings)


def test_calendar_unresolved_warnings_omit_target_labels_and_scopes() -> None:
    unresolved = _load_single(
        {
            "service": "alpha-marker",
            "runtime_target": {
                "service_name": "alpha-marker",
                "strategy_profile": "alpha-marker-strategy",
                "account_scope": "alpha-marker-scope",
                "scheduler": {
                    "timezone": "UTC",
                    "main_time": "45 15 * * *",
                },
                "market": "ZZ",
            },
        }
    )
    session_only = _load_single(
        {
            "service": "beta-marker",
            "runtime_target": {
                "service_name": "beta-marker",
                "strategy_profile": "beta-marker-strategy",
                "account_scope": "beta-marker-scope",
                "scheduler": {
                    "timezone": "America/New_York",
                    "main_time": "5 16 * * *",
                },
                "market": "US",
                "require_open_session": True,
            },
        }
    )
    warnings: list[str] = []
    evaluate_due_targets(
        [unresolved, session_only],
        since=dt.datetime(2026, 11, 25, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 11, 25, 23, 0, tzinfo=dt.timezone.utc),
        session_dates_loader=lambda _calendar, **_kwargs: {dt.date(2026, 11, 25)},
        warning_logger=warnings.append,
    )

    joined = "\n".join(warnings)
    assert DUE_REASON_CALENDAR_UNRESOLVED in joined
    for marker in (
        "alpha-marker",
        "beta-marker",
        "-strategy",
        "-scope",
        "ZZ",
    ):
        assert marker not in joined


def test_early_closes_failure_is_calendar_unresolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _EmptyFrame:
        index = ()

    class _Iloc:
        def __getitem__(self, _key: object) -> _EmptyFrame:
            return _EmptyFrame()

    class _Schedule:
        empty = False

        @property
        def iloc(self) -> _Iloc:
            return _Iloc()

        def iterrows(self):
            yield (
                dt.datetime(2026, 11, 27, tzinfo=dt.timezone.utc),
                {
                    "market_open": dt.datetime(
                        2026, 11, 27, 14, 30, tzinfo=dt.timezone.utc
                    ),
                    "market_close": dt.datetime(
                        2026, 11, 27, 21, 0, tzinfo=dt.timezone.utc
                    ),
                },
            )

    class _Calendar:
        def schedule(self, **_kwargs: object) -> _Schedule:
            return _Schedule()

        def early_closes(self, _schedule: _Schedule) -> object:
            raise RuntimeError("early close data unavailable")

    class _Calendars:
        @staticmethod
        def get_calendar(_name: str) -> _Calendar:
            return _Calendar()

    monkeypatch.setitem(sys.modules, "pandas_market_calendars", _Calendars())

    target = _load_single(
        _market_target(
            service="early-close-failure",
            main_time="45 15 * * *",
            require_open_session=True,
        )
    )
    warnings: list[str] = []
    evaluation = evaluate_due_targets(
        [target],
        since=dt.datetime(2026, 11, 27, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 11, 27, 23, 0, tzinfo=dt.timezone.utc),
        warning_logger=warnings.append,
    )[0]

    assert evaluation.due is True
    assert evaluation.evaluated is False
    assert evaluation.reason == DUE_REASON_CALENDAR_UNRESOLVED
    assert evaluation.latest_due_at == dt.datetime(
        2026, 11, 27, 20, 45, tzinfo=dt.timezone.utc
    )
    assert any(DUE_REASON_CALENDAR_UNRESOLVED in message for message in warnings)


def test_raw_target_open_session_opt_in_declares_market_context() -> None:
    raw_target = {
        "service_name": "raw-open-session",
        "strategy_profile": "raw-open-session",
        "scheduler": {"timezone": "America/New_York", "main_time": "0 8 * * 1-5"},
        "require_open_session": True,
    }
    regular_session = _fixed_schedule_loader(
        {
            dt.date(2026, 11, 25): MarketSessionWindow(
                open_at=dt.datetime(2026, 11, 25, 14, 30, tzinfo=dt.timezone.utc),
                close_at=dt.datetime(2026, 11, 25, 21, 0, tzinfo=dt.timezone.utc),
            )
        }
    )
    evaluation = evaluate_due_targets(
        [raw_target],
        since=dt.datetime(2026, 11, 25, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 11, 25, 13, 30, tzinfo=dt.timezone.utc),
        session_schedule_loader=regular_session,
    )[0]
    assert evaluation.due is False
    assert evaluation.reason == "before_open"


def test_early_close_cutoffs_empty_schedule_has_no_cutoffs(monkeypatch) -> None:
    import sys
    import types

    class _EmptySchedule:
        empty = True

        def iterrows(self):
            return iter(())

    class _Calendar:
        def schedule(self, **_kwargs):
            return _EmptySchedule()

        def early_closes(self, _schedule):
            raise AttributeError("Can only use .dt accessor with datetimelike values")

    fake = types.SimpleNamespace(get_calendar=lambda _name: _Calendar())
    monkeypatch.setitem(sys.modules, "pandas_market_calendars", fake)
    from quant_platform_kit.common import runtime_heartbeat_policy as policy

    assert policy._market_early_close_cutoffs(
        "NYSE", start_date=dt.date(2026, 6, 20), end_date=dt.date(2026, 6, 20)
    ) == {}


@pytest.mark.parametrize("normalized", [True, False])
@pytest.mark.parametrize(
    ("timezone", "account_scope", "due", "reason"),
    [
        # A logical label on a UTC cron names no exchange: pure cron semantics.
        ("UTC", "default", False, None),
        # The New York timezone identifies the market, so holidays are skipped.
        ("America/New_York", "live-monthly", False, "non_session_day"),
    ],
)
def test_account_label_declares_market_only_with_market_timezone(
    normalized, timezone, account_scope, due, reason
) -> None:
    raw = {
        "service": "labelled",
        "account_scope": account_scope,
        "runtime_target": {
            "service_name": "labelled",
            "strategy_profile": "labelled",
            "scheduler": {"timezone": timezone, "main_time": "0 12 * * 1-5"},
        },
    }
    # UTC: Saturday, no cron slot. New York: Thanksgiving, cron slot on a holiday.
    day = 28 if timezone == "UTC" else 26
    evaluation = evaluate_due_targets(
        [_load_single(raw) if normalized else raw],
        since=dt.datetime(2026, 11, day, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 11, day, 23, 0, tzinfo=dt.timezone.utc),
        session_schedule_loader=_fixed_schedule_loader({}),
    )[0]
    assert evaluation.due is due
    assert evaluation.evaluated is True
    if reason is not None:
        assert evaluation.reason == reason
