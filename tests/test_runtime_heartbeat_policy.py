from __future__ import annotations

import datetime as dt
import json
import pytest

from quant_platform_kit.common.runtime_heartbeat_policy import filter_due_targets, load_runtime_targets, match_payload_target, runtime_target_configuration_present, target_key, target_latest_due_at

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


def test_early_close_cutoffs_empty_schedule_has_no_cutoffs(monkeypatch) -> None:
    import sys
    import types

    class _EmptySchedule:
        empty = True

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
