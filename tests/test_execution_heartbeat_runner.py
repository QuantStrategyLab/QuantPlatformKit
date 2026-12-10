from __future__ import annotations

import datetime as dt
import json
import subprocess

import pytest

from quant_platform_kit.common._execution_heartbeat_helpers import (
    ReportPolicy,
    build_report_globs,
    evaluate_report,
    is_quiet_report,
    match_report_payload,
    resolve_base_report_uris,
)
from quant_platform_kit.common.execution_heartbeat_runner import (
    HeartbeatConfigurationError,
    HeartbeatHooks,
    HeartbeatProfile,
    hydrate_target_schedules,
    list_report_objects,
    read_report_json,
    run_heartbeat,
    scan_reports,
)

NOW = dt.datetime(2026, 5, 20, 12, tzinfo=dt.timezone.utc)

def _report(**overrides):
    report = {
        "platform": "example_broker", "service_name": "example-service",
        "status": "ok", "errors": [],
        "started_at": "2026-05-20T10:00:00Z", "finished_at": "2026-05-20T10:05:00Z",
        "summary": {"execution_status": "completed", "orders_submitted_count": 0},
        "diagnostics": {},
    }
    report.update(overrides)
    return report

def _entry(uri: str, updated: dt.datetime = NOW):
    return {"url": uri, "metadata": {"updated": updated.isoformat()}}

def _completed(stdout: str = "", stderr: str = "", code: int = 0):
    return subprocess.CompletedProcess([], code, stdout, stderr)

def _scan(**overrides):
    kwargs = {
        "globs": ["gs://example-bucket/reports/**/2026-05/*.json"],
        "since": NOW - dt.timedelta(hours=36), "due_since": NOW - dt.timedelta(hours=24),
        "max_reports": 20, "project": None, "name": "example", "now": NOW,
        "profile": HeartbeatProfile(), "policy": ReportPolicy(),
        "required_services": ["example-service"], "required_targets": [],
        "required_keys": [], "required_due_at": {},
        "expected_platform": "", "expected_scope": "",
        "list_objects": lambda glob, project: [], "read_report": lambda uri, project: None,
    }
    kwargs.update(overrides)
    return scan_reports(**kwargs)

def test_globs_cover_platform_months_and_underscore_archives() -> None:
    env = {"RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports/"}
    globs = build_report_globs(
        NOW - dt.timedelta(days=40), NOW, env=env,
        base_uris=resolve_base_report_uris(env), underscore_months=True,
    )
    assert "gs://example-bucket/reports/**/2026-04/*.json" in globs
    assert "gs://example-bucket/reports/**/2026_04/*.json" in globs
    env["RUNTIME_HEARTBEAT_REPORT_PLATFORM"] = "example_broker"
    assert "gs://example-bucket/reports/example_broker/**/2026-05/*.json" in build_report_globs(
        NOW - dt.timedelta(hours=36), NOW, env=env, base_uris=resolve_base_report_uris(env)
    )
    explicit = {"RUNTIME_HEARTBEAT_GCS_GLOBS": "gs://example-bucket/explicit/*.json"}
    assert build_report_globs(NOW, NOW, env=explicit, base_uris=[], underscore_months=True) == [
        "gs://example-bucket/explicit/*.json"
    ]

def test_base_uris_add_state_bucket_only_as_fallback() -> None:
    env = {"FIRSTRADE_GCS_STATE_BUCKET": "example-state", "FIRSTRADE_STATE_PREFIX": "example"}
    assert resolve_base_report_uris(env, include_state_bucket_fallback=True) == [
        "gs://example-state/example/strategy-runs"]
    env["RUNTIME_HEARTBEAT_GCS_URIS"] = "gs://example-bucket/reports/"
    assert resolve_base_report_uris(env, include_state_bucket_fallback=True) == [
        "gs://example-bucket/reports"]
    assert resolve_base_report_uris(env) == ["gs://example-bucket/reports"]

def test_match_payload_applies_platform_scope_service_and_targets() -> None:
    assert match_report_payload(_report(), ["example-service"], expected_platform="example_broker") == (
        True, "example-service", "matched filters")
    assert match_report_payload(_report(platform="other"), [], expected_platform="example_broker")[0] is False
    assert match_report_payload(
        _report(account_scope="HK"), [], expected_scope="US"
    ) == (False, "", "account_scope=hk")
    assert match_report_payload(_report(), ["other-service"]) == (
        False, "example-service", "service_name=example-service")
    target = {"service": "example-service", "strategy_profile": "core", "account_scope": "US"}
    assert match_report_payload(
        _report(strategy_profile="core", account_scope="US"),
        ["example-service"],
        required_targets=[target],
    ) == (True, "example-service|core|us", "matched runtime target")
    assert match_report_payload(
        _report(strategy_profile="other", account_scope="US"),
        ["example-service"],
        required_targets=[target],
    )[0] is False

def test_evaluate_report_accepts_status_stage_and_rejects_failures() -> None:
    policy = ReportPolicy()
    assert evaluate_report(_report(), policy) == (True, "status=ok")
    assert evaluate_report(_report(status=None, summary={"stage": "SUBMITTED"}), policy) == (
        True, "stage=SUBMITTED")
    assert evaluate_report(_report(status="failed"), policy)[0] is False
    assert evaluate_report(_report(status="mystery"), policy) == (
        False, "unaccepted status=mystery stage=-")
    assert evaluate_report(_report(errors=["boom"]), policy) == (
        False, "errors=1 status=ok stage=-")
    assert evaluate_report(_report(summary={"notification_error": True}), policy) == (
        False, "notification delivery failed")
    assert evaluate_report(_report(status=None, summary={}), policy) == (True, "report exists")
    assert evaluate_report(
        _report(status=None, summary={}), ReportPolicy(require_status=True)
    )[0] is False

def test_execution_gate_accepts_expected_guard_and_strictly_rejects_inner_blocks() -> None:
    guarded = _report(summary={
        "execution_status": "blocked",
        "no_op_reason": "pending_orders_detected:2",
        "orders_submitted_count": 0,
    })
    assert evaluate_report(guarded) == (True, "status=ok")
    assert evaluate_report(
        _report(summary={"execution_status": "blocked", "orders_submitted_count": 0})
    )[0] is False
    assert evaluate_report(
        _report(summary={"execution_status": "pending_blocked", "orders_submitted_count": 0}),
        ReportPolicy(execution_gate="strict", execution_gate_first=True),
    ) == (False, "rejected execution_status=pending_blocked")
    with pytest.raises(ValueError):
        ReportPolicy(execution_gate="unknown")

def test_quiet_report_requires_clean_receipts_and_respects_profile_switches() -> None:
    assert is_quiet_report(_report(), now=NOW)
    assert not is_quiet_report(_report(errors=["boom"]), now=NOW)
    assert not is_quiet_report(_report(stage="FUNDING_BLOCKED"), now=NOW)
    assert not is_quiet_report(
        _report(summary={"execution_status": "pending", "orders_submitted_count": 0}),
        now=NOW, execution_statuses=frozenset({"completed"}))
    dry = _report(dry_run=True, summary={
        "execution_status": "dry_run", "orders_submitted_count": 0})
    assert not is_quiet_report(dry, now=NOW)
    assert is_quiet_report(dry, now=NOW, allow_dry_run=True)
    firstrade = _report(summary={"execution_status": "no_action", "order_events_count": 0})
    assert is_quiet_report(firstrade, now=NOW, count_key="order_events_count")

def test_read_report_json_distinguishes_empty_readable_and_failed_reads() -> None:
    assert read_report_json("gs://example-bucket/x.json", project=None, gcloud=lambda args: _completed("{}")) == {}
    assert read_report_json(
        "gs://example-bucket/x.json", project=None, gcloud=lambda args: _completed("not json")
    ) is None
    assert read_report_json(
        "gs://example-bucket/x.json", project=None, gcloud=lambda args: _completed("", "denied", 1)
    ) is None
    seen: list[list[str]] = []
    loaded = read_report_json(
        "gs://example-bucket/x.json",
        project="example-project",
        gcloud=lambda args: (seen.append(list(args)), _completed('{"status":"ok"}'))[1],
    )
    assert loaded == {"status": "ok"}
    assert seen[0][-2:] == ["--project", "example-project"]

def test_list_report_objects_parses_json_and_honors_project() -> None:
    seen: list[list[str]] = []
    payload = json.dumps([_entry("gs://example-bucket/reports/new.json")])
    objects = list_report_objects(
        "gs://example-bucket/reports/*.json",
        project="example-project",
        gcloud=lambda args: (seen.append(list(args)), _completed(payload))[1],
    )
    assert [entry["url"] for entry in objects] == ["gs://example-bucket/reports/new.json"]
    assert seen[0][-2:] == ["--project", "example-project"]
    assert list_report_objects(
        "gs://example-bucket/reports/*.json",
        project=None,
        gcloud=lambda args: _completed("", "no URLs matched", 1),
    ) == []

def test_hydrate_target_schedules_fills_job_and_fails_closed() -> None:
    target = {"service": "example-service", "scheduler": {}}
    job = {"schedule": "5 15 * * *", "timeZone": "UTC"}
    hydrated = hydrate_target_schedules(
        [target], project=None, env={}, describe_job=lambda name, project: job)
    assert hydrated[0]["scheduler"] == {"main_time": "5 15 * * *", "timezone": "UTC"}
    complete = {"service": "example-service", "scheduler": {"main_time": "5 15 * * *"}}
    assert hydrate_target_schedules(
        [complete], project=None, env={}, describe_job=lambda name, project: None) == [complete]
    with pytest.raises(RuntimeError):
        hydrate_target_schedules(
            [target], project=None, env={}, describe_job=lambda name, project: None)

def test_scan_filters_old_objects_tracks_list_and_read_failures() -> None:
    entries = [
        _entry("gs://example-bucket/reports/new.json"),
        _entry("gs://example-bucket/reports/new.json"),
        _entry("gs://example-bucket/reports/old.json", NOW - dt.timedelta(days=3)),
        _entry("gs://example-bucket/reports/unreadable.json")]

    def list_objects(glob, project):
        if "broken" in glob:
            raise RuntimeError("permission denied")
        return entries

    outcome = _scan(
        globs=["gs://example-bucket/reports/*.json", "gs://example-bucket/broken/*.json"],
        list_objects=list_objects,
        read_report=lambda uri, project: _report() if uri.endswith("new.json") else None,
    )
    assert [uri for uri, _updated in outcome.sorted_objects] == [
        "gs://example-bucket/reports/new.json", "gs://example-bucket/reports/unreadable.json"]
    assert outcome.list_errors == ["gs://example-bucket/broken/*.json: permission denied"]
    assert outcome.read_incomplete is True
    assert outcome.accepted[0][0] == "gs://example-bucket/reports/new.json"
    assert any("unreadable" in line for line in outcome.inspected)

def test_scan_rejects_reports_older_than_latest_due_schedule() -> None:
    outcome = _scan(
        list_objects=lambda glob, project: [_entry("gs://example-bucket/reports/new.json")],
        read_report=lambda uri, project: _report(),
        required_due_at={"example-service": NOW + dt.timedelta(minutes=10)},
    )
    assert outcome.accepted == []
    assert any("predates latest due schedule" in line for line in outcome.inspected)

def test_run_heartbeat_success_is_quiet_and_reports_recovery_time() -> None:
    env = {
        "RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
        "RUNTIME_HEARTBEAT_REPORT_PLATFORM": "example_broker",
        "RUNTIME_HEARTBEAT_REQUIRED_SERVICES": "example-service",
    }
    notices = []
    result = run_heartbeat(
        env=env,
        now=NOW,
        hooks=HeartbeatHooks(
            list_objects=lambda glob, project: [_entry("gs://example-bucket/reports/new.json")],
            read_report=lambda uri, project: _report(),
            notify=lambda item: (notices.append(item), 0)[1],
        ),
    )
    assert (result.status, result.exit_code, result.quiet_eligible) == ("ok", 0, True)
    assert result.recovery_at == dt.datetime(2026, 5, 20, 10, 5, tzinfo=dt.timezone.utc)
    assert notices[0].status == "ok"

def test_run_heartbeat_missing_report_alerts_and_fails_workflow() -> None:
    env = {
        "RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
        "RUNTIME_HEARTBEAT_REQUIRED_SERVICES": "example-service",
    }
    result = run_heartbeat(
        env=env,
        now=NOW,
        hooks=HeartbeatHooks(
            list_objects=lambda glob, project: [],
            read_report=lambda uri, project: None,
            notify=lambda item: None,
        ),
    )
    assert (result.status, result.exit_code, result.kind) == ("alert", 1, "receipt_missing")
    assert result.affected_keys == ("example-service",)

def test_run_heartbeat_skips_disabled_targets() -> None:
    result = run_heartbeat(env={"RUNTIME_TARGET_ENABLED": "false"}, now=NOW)
    assert (result.status, result.exit_code) == ("disabled", 0)

def test_run_heartbeat_scheduler_hydration_failure_is_visible() -> None:
    env = {
        "RUNTIME_TARGET_JSON": json.dumps(
            {"service_name": "example-service", "strategy_profile": "core", "scheduler": {}}
        ),
        "RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
    }
    result = run_heartbeat(
        env=env,
        now=NOW,
        hooks=HeartbeatHooks(
            describe_job=lambda name, project: None,
            list_objects=lambda glob, project: [],
            read_report=lambda uri, project: None,
        ),
    )
    assert (result.status, result.exit_code, result.kind) == ("scheduler_error", 1, "real_error")

def test_run_heartbeat_fails_closed_on_bad_configuration() -> None:
    with pytest.raises(HeartbeatConfigurationError):
        run_heartbeat(env={"CLOUD_RUN_SERVICE_TARGETS_JSON": "{"}, now=NOW)
    with pytest.raises(HeartbeatConfigurationError):
        run_heartbeat(
            env={
                "RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
                "RUNTIME_HEARTBEAT_PUBLICATION_GRACE_MINUTES": "-1",
            },
            now=NOW,
        )
    with pytest.raises(HeartbeatConfigurationError):
        run_heartbeat(env={"RUNTIME_HEARTBEAT_REQUIRED_SERVICES": "example-service"}, now=NOW)

def _run_beat(env, *, entries=None, read_report, profile=None, gcloud=None):
    return run_heartbeat(
        profile=profile, env=env, now=NOW,
        hooks=HeartbeatHooks(
            list_objects=lambda glob, project: entries or [],
            read_report=read_report, gcloud=gcloud, notify=lambda item: None,
        ),
    )

def test_latest_identity_conflict_alerts_even_when_older_report_matches():
    env = {"RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
           "RUNTIME_HEARTBEAT_REPORT_PLATFORM": "example_broker",
           "RUNTIME_HEARTBEAT_REQUIRED_SERVICES": "example-service"}
    entries = [_entry("gs://example-bucket/reports/conflict.json"),
               _entry("gs://example-bucket/reports/match.json", NOW - dt.timedelta(minutes=10))]
    result = _run_beat(env, entries=entries, read_report=lambda uri, project: (
        _report(platform="other") if uri.endswith("conflict.json") else _report()))
    assert (result.status, result.exit_code, result.quiet_eligible) == ("alert", 1, False)
    assert result.kind == "receipt_unacceptable"
    assert result.affected_keys == ("example-service",)

def test_unverified_skipped_report_never_quiets_or_sets_recovery():
    unverified = _report(status="skipped", summary={
        "execution_status": "completed", "orders_submitted_count": 0})
    assert not is_quiet_report(unverified, now=NOW)
    verified = _report(status="skipped", market="US", market_calendar="NYSE",
                       market_timezone="America/New_York", diagnostics={"skip_reason": "market_closed"},
                       summary={"execution_status": "no_action", "orders_submitted_count": 0})
    assert is_quiet_report(verified, now=NOW, market_closed_checker=lambda payload: True)
    assert not is_quiet_report(verified, now=NOW, market_closed_checker=lambda payload: False)
    pending = {**verified, "summary": {"execution_status": "no_action", "orders_submitted_count": 0,
                                       "orders_pending_count": 1}}
    assert not is_quiet_report(pending, now=NOW, market_closed_checker=lambda payload: True)
    events = {**verified, "summary": {"execution_status": "no_action", "order_events_count": 2}}
    assert not is_quiet_report(events, now=NOW, count_key="order_events_count",
                               market_closed_checker=lambda payload: True)
    result = _run_beat({"RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
                        "RUNTIME_HEARTBEAT_REQUIRED_SERVICES": "example-service"},
                       entries=[_entry("gs://example-bucket/reports/a.json")],
                       read_report=lambda uri, project: unverified)
    assert (result.status, result.quiet_eligible, result.recovery_at) == ("ok", False, None)

def test_invalid_order_counts_are_not_quiet():
    for key in ("orders_pending_count", "orders_filled_count", "orders_partially_filled_count"):
        report = _report(summary={"execution_status": "completed", "orders_submitted_count": 0, key: -1})
        assert not is_quiet_report(report, now=NOW)
    assert not is_quiet_report(_report(summary={
        "execution_status": "completed", "orders_submitted_count": 0, "orders_filled_count": "0"}), now=NOW)
    result = _run_beat({"RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
                        "RUNTIME_HEARTBEAT_REQUIRED_SERVICES": "example-service"},
                       entries=[_entry("gs://example-bucket/reports/a.json")],
                       read_report=lambda uri, project: _report(summary={
                           "execution_status": "completed", "orders_submitted_count": 0,
                           "orders_pending_count": -1}))
    assert (result.status, result.quiet_eligible) == ("ok", False)

def test_empty_json_is_unusable_for_strict_profiles():
    assert read_report_json("gs://example-bucket/x.json", project=None,
                            gcloud=lambda args: _completed("{}"), allow_empty=False) is None
    assert read_report_json("gs://example-bucket/x.json", project=None,
                            gcloud=lambda args: _completed("{}"), allow_empty=True) == {}
    env = {"RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports"}
    entries = [_entry("gs://example-bucket/reports/empty.json")]
    strict = _run_beat(env, entries=entries, read_report=lambda uri, project: {}, gcloud=lambda args: _completed("{}"))
    assert (strict.status, strict.exit_code) == ("alert", 1)
    relaxed = _run_beat(env, entries=entries, read_report=lambda uri, project: {},
                        profile=HeartbeatProfile(allow_empty_report_json=True),
                        gcloud=lambda args: _completed("{}"))
    assert (relaxed.status, relaxed.quiet_eligible) == ("ok", False)

def test_disabled_only_services_are_not_required():
    env = {"RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
           "CLOUD_RUN_SERVICES": "service-a,service-b",
           "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps([
               {"service": "service-a", "scheduler": {"main_time": "5 11 * * *", "timezone": "UTC"}},
               {"service": "service-b", "runtime_target_enabled": False,
                "scheduler": {"main_time": "5 11 * * *", "timezone": "UTC"}}])}
    result = _run_beat(env, entries=[_entry("gs://example-bucket/reports/a.json")],
                       read_report=lambda uri, project: _report(service_name="service-a"))
    assert (result.status, result.exit_code) == ("ok", 0)

def test_multi_service_result_keeps_affected_keys_and_clears_recovery_at():
    env = {"RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
           "RUNTIME_HEARTBEAT_REQUIRED_SERVICES": "service-a,service-b"}
    reports = {"a.json": _report(service_name="service-a"),
               "b.json": _report(service_name="service-b", summary={"execution_status": "completed"})}
    result = _run_beat(env, entries=[_entry("gs://example-bucket/reports/a.json"),
                                     _entry("gs://example-bucket/reports/b.json")],
                       read_report=lambda uri, project: reports[uri.rsplit("/", 1)[-1]])
    assert (result.status, result.exit_code, result.quiet_eligible) == ("ok", 0, False)
    assert result.affected_keys == ("service-b",)
    assert result.recovery_at is None

def test_expected_day_of_month_window_skips_outside_and_scans_inside():
    env = {"RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
           "RUNTIME_HEARTBEAT_EXPECTED_DAY_OF_MONTH": "1-7",
           "RUNTIME_HEARTBEAT_EXPECTED_TIMEZONE": "America/New_York"}
    outside = run_heartbeat(env=env, now=dt.datetime(2026, 5, 20, 12, tzinfo=dt.timezone.utc),
                            hooks=HeartbeatHooks(list_objects=lambda glob, project: pytest.fail("GCS queried"),
                                                 notify=lambda item: None))
    assert (outside.status, outside.exit_code) == ("no_due", 0)
    assert "outside expected day-of-month window 1-7" in outside.message
    assert "local_date=2026-05-20" in outside.message
    inside = _run_beat({**env, "RUNTIME_HEARTBEAT_EXPECTED_DAY_OF_MONTH": "20-25"},
                       entries=[_entry("gs://example-bucket/reports/a.json")],
                       read_report=lambda uri, project: _report())
    assert (inside.status, inside.quiet_eligible) == ("ok", True)

def test_rolling_schedule_window_is_clamped_to_report_lookback():
    env = {"RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports",
           "RUNTIME_HEARTBEAT_LOOKBACK_HOURS": "1", "RUNTIME_TARGET_JSON": json.dumps({
               "runtime_target_enabled": True, "service_name": "example-service",
               "scheduler": {"main_time": "5 9 * * *", "timezone": "UTC"}})}
    result = _run_beat(env, profile=HeartbeatProfile(schedule_window="rolling"),
                       read_report=lambda uri, project: None)
    assert (result.status, result.exit_code) == ("no_due", 0)


@pytest.mark.parametrize(
    "overrides",
    [
        {"RUNTIME_HEARTBEAT_MAX_REPORTS_TO_READ": "-1"},
        {"RUNTIME_HEARTBEAT_MAX_REPORTS_TO_READ": "0"},
        {"RUNTIME_HEARTBEAT_MAX_REPORTS_TO_READ": "abc"},
        {"RUNTIME_HEARTBEAT_LOOKBACK_HOURS": "0"},
        {"RUNTIME_HEARTBEAT_LOOKBACK_HOURS": "-2"},
        {"RUNTIME_HEARTBEAT_LOOKBACK_HOURS": "nan_str"},
    ],
)
def test_invalid_numeric_scan_limits_fail_closed(overrides):
    env = {"RUNTIME_HEARTBEAT_GCS_URIS": "gs://example-bucket/reports", **overrides}
    with pytest.raises(HeartbeatConfigurationError):
        _run_beat(
            env,
            entries=[
                _entry("gs://example-bucket/reports/new-fail.json", updated=NOW),
                _entry("gs://example-bucket/reports/old-ok.json", updated=NOW - dt.timedelta(hours=1)),
            ],
            read_report=lambda uri, project: _report(status="failed") if "new-fail" in uri else _report(),
        )
