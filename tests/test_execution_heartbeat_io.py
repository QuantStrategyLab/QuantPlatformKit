from __future__ import annotations

import datetime as dt
import io
import json
import subprocess
import sys
import types
import urllib.error
import urllib.parse

import pytest

from quant_platform_kit.common.execution_heartbeat_io import (
    base_report_uris,
    cat_gcs_json,
    describe_scheduler_job,
    enabled_value,
    env_bool,
    heartbeat_skip_reason_for_schedule,
    hydrate_runtime_target_schedules,
    list_gcs_objects,
    market_closed_by_calendar,
    month_segments,
    object_updated_at,
    parse_schedule_day_of_month_field,
    parse_timestamp,
    payload_account_scope,
    payload_matches,
    payload_service_name,
    report_errors,
    report_execution_status,
    report_globs,
    report_notification_failure,
    report_status,
    runtime_target_enabled,
    runtime_target_payload,
    runtime_target_scheduler,
    send_telegram,
    split_values,
    write_assessment,
)
from quant_platform_kit.common.operational_notification_localization import (
    resolve_operational_notification_locale,
)


def _completed(stdout: str = "", stderr: str = "", code: int = 0):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def test_env_and_text_helpers() -> None:
    assert split_values("a, b;c\nd,, ") == ["a", "b", "c", "d"]
    assert env_bool("FLAG", True, env={"FLAG": "off"}) is False
    assert env_bool("FLAG", True, env={}) is True
    assert enabled_value(None) is True
    assert enabled_value("no") is False
    assert enabled_value("anything") is True
    assert parse_timestamp("2026-01-02T03:04:05Z") == dt.datetime(
        2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc
    )
    assert parse_timestamp("2026-01-02T03:04:05", require_timezone=True) is None


def test_runtime_target_schedule_helpers() -> None:
    env = {
        "RUNTIME_TARGET_ENABLED": "false",
        "RUNTIME_TARGET_JSON": json.dumps(
            {
                "runtime_target_enabled": True,
                "scheduler": {"main_time": "45 15 25-29 * *", "timezone": "UTC"},
            }
        ),
    }
    assert runtime_target_payload(env)["runtime_target_enabled"] is True
    assert runtime_target_enabled(env) is False
    assert runtime_target_scheduler(env)["timezone"] == "UTC"
    assert parse_schedule_day_of_month_field("25-29") == {25, 26, 27, 28, 29}
    assert parse_schedule_day_of_month_field("*") is None
    assert parse_schedule_day_of_month_field("bad") is None

    due = dt.datetime(2026, 1, 26, 12, tzinfo=dt.timezone.utc)
    assert heartbeat_skip_reason_for_schedule(due, due, env=env) is None
    not_due = dt.datetime(2026, 1, 20, 12, tzinfo=dt.timezone.utc)
    reason = heartbeat_skip_reason_for_schedule(not_due, not_due, env=env)
    assert reason is not None
    assert "not due today" in reason


def test_month_segments_roll_over_utc_year() -> None:
    start = dt.datetime(2025, 12, 31, 23, tzinfo=dt.timezone.utc)
    end = dt.datetime(2026, 1, 1, 1, tzinfo=dt.timezone.utc)
    assert month_segments(start, end) == ["2025-12", "2026-01"]


def test_base_report_uris_keeps_firstrade_bucket_opt_in() -> None:
    env = {
        "RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-a/reports/, gs://example-a/reports",
        "EXECUTION_REPORT_GCS_URI": "gs://example-b/reports/",
        "FIRSTRADE_GCS_STATE_BUCKET": "example-state",
        "FIRSTRADE_STATE_PREFIX": "firstrade/",
    }
    assert base_report_uris(env) == [
        "gs://example-a/reports",
        "gs://example-b/reports",
    ]
    assert base_report_uris(env, include_firstrade_state_bucket=True) == [
        "gs://example-a/reports",
        "gs://example-b/reports",
        "gs://example-state/firstrade/strategy-runs",
    ]


def test_report_globs_cover_months_and_platform_prefix() -> None:
    env = {
        "EXECUTION_REPORT_GCS_URI": "gs://example-reports/heartbeat",
        "RUNTIME_HEARTBEAT_REPORT_PLATFORM": "ibkr",
    }
    globs = report_globs(
        dt.datetime(2026, 1, 31, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 2, 1, tzinfo=dt.timezone.utc),
        env=env,
    )
    assert globs == [
        "gs://example-reports/heartbeat/ibkr/**/2026-01/*.json",
        "gs://example-reports/heartbeat/ibkr/**/2026-02/*.json",
    ]
    assert report_globs(
        dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc),
        env={"RUNTIME_HEARTBEAT_GCS_GLOBS": "gs://example-explicit/*.json"},
    ) == ["gs://example-explicit/*.json"]


def test_payload_helpers_and_filters() -> None:
    payload = {
        "platform": "IBKR",
        "account_scope": "acct-example",
        "runtime_target": {"service_name": "svc-a"},
        "summary": {"errors": ["boom"], "execution_status": "ok"},
        "notification_error": "not delivered",
    }
    assert payload_service_name(payload) == "svc-a"
    assert payload_account_scope(payload) == "acct-example"
    assert payload_matches(
        payload,
        platform="ibkr",
        services=["svc-a"],
        account_scope="ACCT-EXAMPLE",
    )
    assert not payload_matches(payload, platform="schwab")
    assert not payload_matches(payload, services=["svc-b"])
    assert not payload_matches(payload, account_scope="other")
    assert report_status(payload) == ""
    assert report_errors(payload) == ["boom"]
    assert report_execution_status(payload) == "ok"
    assert report_notification_failure(payload) == "notification delivery failed"

    acknowledged = {
        "summary": {
            "notification_delivery_summary": {"all_acknowledged": False},
            "notification_error": "ignored",
            "notification_suppressed": True,
        }
    }
    assert (
        report_notification_failure(acknowledged)
        == "notification delivery not acknowledged"
    )
    assert report_notification_failure({"notification_error": "x", "notification_suppressed": True}) is None


def test_gcs_readers_handle_empty_invalid_and_failed_results(capsys) -> None:
    assert list_gcs_objects("gs://example-bucket/*.json", runner=lambda args: _completed(stderr="matched no objects")) == []
    assert list_gcs_objects(
        "gs://example-bucket/*.json",
        runner=lambda args: _completed(stdout='[{"url": "gs://example-bucket/a.json"}]'),
    ) == [{"url": "gs://example-bucket/a.json"}]
    with pytest.raises(RuntimeError, match="invalid JSON"):
        list_gcs_objects("gs://example-bucket/*.json", runner=lambda args: _completed(stdout="{"))

    assert cat_gcs_json("gs://example-bucket/a.json#1", runner=lambda args: _completed(stdout='{"ok": true}')) == {"ok": True}
    assert cat_gcs_json("gs://example-bucket/a.json", runner=lambda args: _completed(stderr="denied", code=1)) == {}
    assert cat_gcs_json("gs://example-bucket/a.json", runner=lambda args: _completed(stdout="{")) == {}
    assert "not valid JSON" in capsys.readouterr().err


def test_scheduler_describe_and_hydration() -> None:
    def not_found(args):
        return _completed(stderr="NOT_FOUND: job missing", code=1)

    assert describe_scheduler_job("svc-a-scheduler", project=None, runner=not_found) is None
    with pytest.raises(RuntimeError, match="invalid JSON"):
        describe_scheduler_job(
            "svc-a-scheduler", project=None, runner=lambda args: _completed(stdout="{")
        )

    def describe(job_name, *, project):
        assert job_name == "svc-a-scheduler"
        assert project == "example-project"
        return {"schedule": "45 15 * * 1-5", "timeZone": "America/New_York"}

    target = {"service": "svc-a", "scheduler": {"timezone": "UTC"}}
    hydrated = hydrate_runtime_target_schedules(
        [target], project="example-project", describe_job=describe
    )
    assert hydrated[0]["scheduler"] == {
        "timezone": "America/New_York",
        "main_time": "45 15 * * 1-5",
    }
    assert target["scheduler"] == {"timezone": "UTC"}

    with pytest.raises(RuntimeError, match="scheduler lookup is disabled"):
        hydrate_runtime_target_schedules(
            [target],
            project=None,
            env={"RUNTIME_HEARTBEAT_SCHEDULER_AWARE": "false"},
            describe_job=describe,
        )


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_send_telegram_success_preview_and_retry() -> None:
    assert send_telegram("hello", env={}) is False

    requests = []

    def ok_urlopen(request, timeout=None):
        requests.append(request)
        return _Response()

    env = {"TELEGRAM_TOKEN": "token-example", "GLOBAL_TELEGRAM_CHAT_ID": "1,1,2"}
    assert send_telegram(
        "hello",
        env=env,
        disable_link_preview=True,
        urlopen=ok_urlopen,
    ) is True
    assert len(requests) == 2
    form = urllib.parse.parse_qs(requests[0].data.decode())
    assert form["link_preview_options"] == ['{"is_disabled": true}']

    calls = []
    sleeps = []

    def retry_urlopen(request, timeout=None):
        calls.append(request)
        if len(calls) == 1:
            raise urllib.error.HTTPError(
                request.full_url,
                429,
                "Too Many Requests",
                {},
                io.BytesIO(
                    b'{"ok": false, "error_code": 429, "parameters": {"retry_after": 2}}'
                ),
            )
        return _Response()

    assert send_telegram(
        "hello",
        env={"TELEGRAM_TOKEN": "token-example", "GLOBAL_TELEGRAM_CHAT_ID": "1"},
        retry_429_once=True,
        urlopen=retry_urlopen,
        sleep=sleeps.append,
    ) is True
    assert sleeps == [2]
    assert len(calls) == 2


def test_send_telegram_loads_secret_token_when_needed() -> None:
    loaded = []

    def ok_urlopen(request, timeout=None):
        return _Response()

    def token_loader(secret_name):
        loaded.append(secret_name)
        return "secret-token"

    assert send_telegram(
        "hello",
        env={
            "TELEGRAM_TOKEN_SECRET_NAME": "example-secret",
            "GLOBAL_TELEGRAM_CHAT_ID": "1",
        },
        urlopen=ok_urlopen,
        token_loader=token_loader,
    ) is True
    assert loaded == ["example-secret"]


def test_market_closed_by_calendar_weekend_session_and_failure(monkeypatch) -> None:
    class _Calendar:
        def __init__(self, session_days):
            self.session_days = session_days

        def sessions_in_range(self, start, end):
            return [day for day in self.session_days if start <= day <= end]

        def session_open(self, day):
            return dt.datetime.combine(day, dt.time(14, 30), tzinfo=dt.timezone.utc)

        def session_close(self, day):
            return dt.datetime.combine(day, dt.time(21, 0), tzinfo=dt.timezone.utc)

    monkeypatch.setitem(
        sys.modules,
        "exchange_calendars",
        types.SimpleNamespace(
            get_calendar=lambda name: _Calendar([dt.date(2026, 1, 5)])
        ),
    )

    weekend_since = dt.datetime(2026, 1, 3, 12, tzinfo=dt.timezone.utc)
    weekend_now = dt.datetime(2026, 1, 4, 12, tzinfo=dt.timezone.utc)
    assert market_closed_by_calendar(weekend_since, weekend_now, exchange="NYSE") is True

    session_since = dt.datetime(2026, 1, 5, 15, tzinfo=dt.timezone.utc)
    session_now = dt.datetime(2026, 1, 5, 16, tzinfo=dt.timezone.utc)
    assert market_closed_by_calendar(session_since, session_now, exchange="NYSE") is False

    monkeypatch.setitem(
        sys.modules,
        "exchange_calendars",
        types.SimpleNamespace(
            get_calendar=lambda name: (_ for _ in ()).throw(ValueError("unknown"))
        ),
    )
    assert market_closed_by_calendar(weekend_since, weekend_now, exchange="NYSE") is None


def test_assessment_and_object_metadata(tmp_path, monkeypatch) -> None:
    assessment = tmp_path / "assessment.json"
    write_assessment("ok", "fresh", env={"RUNTIME_HEARTBEAT_ASSESSMENT_PATH": str(assessment)})
    assert json.loads(assessment.read_text()) == {"status": "ok", "reason": "fresh"}

    entry = {
        "url": "gs://example-bucket/a.json#1",
        "metadata": {"updated": "2026-01-02T03:04:05Z"},
    }
    assert object_updated_at(entry) == parse_timestamp("2026-01-02T03:04:05Z")
    assert object_updated_at({"metadata": {"updated": "not-a-time"}}) is None


def test_notification_locale_uses_injected_environment() -> None:
    from quant_platform_kit.common.execution_heartbeat_io import notification_locale

    assert notification_locale({"NOTIFY_LANG": "zh"}) == resolve_operational_notification_locale("zh")


def test_codex_review_regressions(monkeypatch) -> None:
    # UTC-normalized month_segments across timezone boundary
    sgt = dt.timezone(dt.timedelta(hours=8))
    assert month_segments(
        dt.datetime(2026, 2, 1, 0, 10, tzinfo=sgt),
        dt.datetime(2026, 2, 1, 0, 20, tzinfo=sgt),
    ) == ["2026-01"]

    # Blank platform/account_scope filters are ignored
    payload = {"platform": "ibkr", "account_scope": "LIVE"}
    assert payload_matches(payload, platform="", account_scope="  ") is True

    # Monday session opening Sunday 23:00 UTC + naive datetime rejection
    class _OvernightCalendar:
        def sessions_in_range(self, start, end):
            mon = dt.date(2026, 1, 5)
            return [mon] if start <= mon <= end else []

        def session_open(self, session):
            return dt.datetime(2026, 1, 4, 23, 0, tzinfo=dt.timezone.utc)

        def session_close(self, session):
            return dt.datetime(2026, 1, 5, 7, 0, tzinfo=dt.timezone.utc)

    monkeypatch.setitem(
        sys.modules,
        "exchange_calendars",
        types.SimpleNamespace(get_calendar=lambda name: _OvernightCalendar()),
    )
    assert market_closed_by_calendar(
        dt.datetime(2026, 1, 4, 23, 15, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 1, 4, 23, 30, tzinfo=dt.timezone.utc),
        exchange="XASX",
    ) is False
    assert market_closed_by_calendar(
        dt.datetime(2026, 1, 3, 12, 0),
        dt.datetime(2026, 1, 4, 12, 0),
        exchange="XASX",
    ) is None

    # Blank RUNTIME_TARGET_ENABLED falls back to RUNTIME_TARGET_JSON
    assert runtime_target_enabled(
        {"RUNTIME_TARGET_ENABLED": "  ", "RUNTIME_TARGET_JSON": '{"runtime_target_enabled": false}'}
    ) is False

    # Cron step N/S and OR day-of-week fail-open
    assert parse_schedule_day_of_month_field("25/3") == {25, 28, 31}
    assert heartbeat_skip_reason_for_schedule(
        dt.datetime(2026, 1, 12, 10, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 1, 12, 16, tzinfo=dt.timezone.utc),
        env={"RUNTIME_TARGET_JSON": '{"scheduler": {"main_time": "45 15 25 * 1", "timezone": "UTC"}}'},
    ) is None

    # Runner spawn error in secret lookup returns None cleanly
    from quant_platform_kit.common.execution_heartbeat_io import load_telegram_token_from_secret

    assert load_telegram_token_from_secret(
        "secret-name",
        env={},
        runner=lambda args: (_ for _ in ()).throw(FileNotFoundError("gcloud missing")),
    ) is None

    # Cross-scope notification_suppressed suppresses error
    assert report_notification_failure(
        {"notification_suppressed": True, "summary": {"notification_error": "ignored"}}
    ) is None
