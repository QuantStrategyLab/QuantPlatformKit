from __future__ import annotations

import datetime as dt
import json
import subprocess
from types import SimpleNamespace

import pytest

from quant_platform_kit.cloud import _runtime_guard_checks as checks
from quant_platform_kit.cloud import cloud_run_runtime_guard as guard


def _completed(payload: object = None, code: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    if payload is None:
        stdout = ""
    elif isinstance(payload, str):
        stdout = payload
    else:
        stdout = json.dumps(payload)
    return subprocess.CompletedProcess([], code, stdout, stderr)


class _Fake:
    def __init__(self, logs: object = None, *, revision: str = "2026-01-01T00:00:00Z") -> None:
        self.logs, self.revision, self.calls = logs, revision, []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        if args[1:3] == ["logging", "read"]:
            logs = self.logs
            if callable(logs):
                logs = logs(args[3], len([c for c in self.calls if c[1:3] == args[1:3]]))
            if isinstance(logs, subprocess.CompletedProcess):
                return logs
            return _completed(logs if logs is not None else [])
        if args[1:3] == ["run", "services"]:
            return _completed({"status": {"latestReadyRevisionName": "example-rev"}})
        if args[1:3] == ["run", "revisions"]:
            return _completed({"metadata": {"creationTimestamp": self.revision}})
        if args[1:3] == ["secrets", "versions"]:
            return _completed("example-token")
        return _completed("")


def _hook(send: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        event_id=lambda entry: str(entry.get("insertId") or ""),
        decide=lambda **kwargs: SimpleNamespace(send=send, log_line=lambda: "dedupe"),
        clear_issues=lambda: None,
    )


BASE = {
    "GCP_PROJECT_ID": "example-project",
    "RUNTIME_GUARD_CLOUD_RUN_SERVICES": "example-service",
    "RUNTIME_GUARD_CHECK_SCHEDULER": "false",
    "RUNTIME_GUARD_IGNORE_PRE_READY_REVISION_LOGS": "false",
}


def _run(tmp_path, logs=None, env=None, profile=None, **kwargs):
    out, err = __import__("io").StringIO(), __import__("io").StringIO()
    sent: list[str] = []
    code = guard.run_runtime_guard(
        profile or guard.RuntimeGuardProfile(),
        env={**BASE, **(env or {})},
        gcloud=kwargs.pop("gcloud", _Fake(logs)),
        notifier=sent.append,
        stdout=out,
        stderr=err,
        **kwargs,
    )
    return code, out.getvalue(), err.getvalue(), sent


def test_split_env_bool_and_locale_helpers() -> None:
    assert checks.split_values(" a, b;c\n d ,") == ["a", "b", "c", "d"]
    assert checks.env_bool({}, "X", True) is True
    assert checks.env_bool({"X": "yes"}, "X") is True
    assert checks.env_bool({"X": "0"}, "X", True) is False
    assert checks.notification_locale({"NOTIFY_LANG": "zh"}) == "zh"
    assert "Detected 1 failure" in checks.display_failure_count({}, 1, "Cloud Run")


def test_load_services_merges_targets_and_removes_disabled() -> None:
    env = {
        "CLOUD_RUN_SERVICE": "explicit-service,explicit-two",
        "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps({
            "defaults": {"region": "example-region"},
            "targets": [
                {"service": "enabled-service"},
                {"service": "disabled-service", "runtime_target_enabled": False},
            ],
        }),
    }
    assert checks.load_services(env, guard.RuntimeGuardProfile()) == [
        "explicit-service", "explicit-two", "enabled-service",
    ]
    profile = guard.RuntimeGuardProfile(explicit_services_override_targets=True)
    assert checks.load_services(env, profile) == ["explicit-service", "explicit-two"]


def test_load_services_defaults_and_invalid_json() -> None:
    profile = guard.RuntimeGuardProfile(default_service_names=("default-service",))
    assert checks.load_services({}, profile) == ["default-service"]
    with pytest.raises(RuntimeError, match="invalid"):
        checks.load_services({"CLOUD_RUN_SERVICE_TARGETS_JSON": "{"}, profile)


def test_target_configuration_region_and_continuity() -> None:
    env = {
        "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps({
            "defaults": {"region": "default-region"},
            "targets": [{"service": "svc", "region": "target-region"}],
        }),
    }
    profile = guard.RuntimeGuardProfile(default_region="profile-region")
    assert checks.region_for_service("svc", env, profile) == "target-region"
    assert checks.region_for_service("other", {}, profile) == "profile-region"
    assert checks.enabled_runtime_target_configured(env) is True
    assert checks.live_continuity_state(
        {"RUNTIME_TARGET_JSON": json.dumps({"live_continuity": {"state": " ACTIVE_LKG "}})}
    ) == "ACTIVE_LKG"
    custom = guard.RuntimeGuardProfile(project_env_vars=("CUSTOM_PROJECT",),
        service_env_vars=("CUSTOM_SERVICES",), region_env_vars=("CUSTOM_REGION",))
    env2 = {"CUSTOM_PROJECT": "p", "CUSTOM_SERVICES": "svc", "CUSTOM_REGION": "r"}
    assert guard._resolve(custom, env2, guard.GuardOptions()).project == "p"
    assert checks.load_services(env2, custom) == ["svc"]
    assert checks.region_for_service("svc", env2, custom) == "r"
    assert checks.cloud_run_log_filter("s", "t", "r", timestamp_last=True).endswith('timestamp >= "t"')


def test_scheduler_names_pattern_and_matching() -> None:
    assert checks.scheduler_job_names("svc-service") == [
        "svc-service-scheduler", "svc-service-probe-scheduler",
        "svc-service-precheck-scheduler", "svc-scheduler",
        "svc-probe-scheduler", "svc-precheck-scheduler",
    ]
    pattern = checks.scheduler_job_pattern_for_services(["svc"])
    assert checks.job_matches_service("jobs/svc-scheduler", "svc")
    assert pattern.startswith("^(?:") and pattern.endswith(r")\Z")
    assert checks.scheduler_job_pattern_for_services([]) == ""


def test_scheduler_since_and_duplicate_detection() -> None:
    since = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    later = since + dt.timedelta(minutes=5)
    entry = {"resource": {"labels": {"job_id": "svc-scheduler"}}}
    assert checks.scheduler_entry_since(entry, {"svc": later}, since) == later
    assert checks.scheduler_entry_since(entry, {}, since) == since
    cloud = [{"timestamp": "2026-01-01T00:00:55Z"}]
    assert checks.is_duplicate_scheduler_failure(
        {**entry, "timestamp": "2026-01-01T00:01:00Z"}, {"svc": cloud}
    )
    assert not checks.is_duplicate_scheduler_failure(
        {**entry, "timestamp": "2026-01-01T00:05:00Z"}, {"svc": cloud}
    )


def test_timestamp_and_retry_helpers() -> None:
    parsed = checks.parse_timestamp("2026-01-01T00:00:00Z")
    assert parsed == dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    assert checks.format_timestamp(parsed) == "2026-01-01T00:00:00Z"
    assert checks.parse_timestamp("") is None and checks.parse_timestamp("bad") is None
    assert checks.log_query_retry_config({"RUNTIME_GUARD_LOG_QUERY_MAX_ATTEMPTS": "9",
                                          "RUNTIME_GUARD_LOG_QUERY_RETRY_SECONDS": "99"}) == (5, 10.0)
    assert checks.log_query_retry_config({"RUNTIME_GUARD_LOG_QUERY_MAX_ATTEMPTS": "bad"}) == (3, 1.0)
    assert checks.is_retryable_log_query_error("HTTP 503 unavailable")
    assert not checks.is_retryable_log_query_error("HTTP 403 permission_denied")


@pytest.mark.parametrize(("entry", "expected"), [
    ({"severity": "ERROR"}, True),
    ({"httpRequest": {"status": 500}}, True),
    ({"textPayload": "DEADLINE_EXCEEDED"}, True),
    ({"httpRequest": {"status": 200}}, False),
    ({"severity": "INFO"}, False),
])
def test_failure_classification(entry, expected) -> None:
    assert checks.is_failure(entry, {}, guard.RuntimeGuardProfile()) is expected


def test_capacity_warning_and_lkg_gate_are_profile_gated() -> None:
    warning = {"httpRequest": {"status": 429, "requestUrl": "https://x/monitor-dispatch"},
               "textPayload": "NO AVAILABLE INSTANCE"}
    assert not checks.is_failure(warning, {}, guard.RuntimeGuardProfile())
    assert checks.is_failure(
        warning, {"RUNTIME_GUARD_IGNORE_MONITOR_DISPATCH_CAPACITY_WARNINGS": "false"},
        guard.RuntimeGuardProfile(),
    )
    env = {"RUNTIME_TARGET_ENABLED": "true",
           "RUNTIME_TARGET_JSON": json.dumps({"live_continuity": {"state": "ACTIVE_LKG"}})}
    gate = {"httpRequest": {"status": 503, "requestUrl": "https://x/reconcile"}}
    assert checks.is_failure(gate, env, guard.RuntimeGuardProfile())
    assert checks.is_failure(
        gate, env, guard.RuntimeGuardProfile(ignore_active_lkg_reconcile_gates=True)
    )
    opt_in = {**env, "RUNTIME_GUARD_IGNORE_ACTIVE_LKG_RECONCILE_GATE_REJECTS": "true"}
    assert not checks.is_failure(
        gate, opt_in, guard.RuntimeGuardProfile(ignore_active_lkg_reconcile_gates=True)
    )


def test_profile_validation_and_immutability() -> None:
    profile = guard.RuntimeGuardProfile(alert_name="Example")
    with pytest.raises(Exception):
        profile.alert_name = "changed"
    for kwargs in ({"alert_name": " "}, {"default_lookback_minutes": 0}, {"success_line_style": "other"}):
        with pytest.raises(ValueError):
            guard.RuntimeGuardProfile(**kwargs)


def test_success_run_uses_revision_boundary_and_cli_override(tmp_path) -> None:
    fake = _Fake([{"httpRequest": {"status": 200}}])
    fake.revision = "2026-01-01T10:00:00Z"
    code, out, _err, _sent = _run(
        tmp_path, env={"RUNTIME_GUARD_REQUIRE_SUCCESS": "true",
                       "RUNTIME_GUARD_IGNORE_PRE_READY_REVISION_LOGS": "true"},
        profile=guard.RuntimeGuardProfile(default_region="example-region"), gcloud=fake,
        now=dt.datetime(2026, 1, 1, 12, tzinfo=dt.timezone.utc),
    )
    assert code == 0 and "successes=1" in out
    assert any(call[1:3] == ["run", "revisions"] for call in fake.calls)
    log_calls = [call for call in fake.calls if call[1:3] == ["logging", "read"]]
    assert 'resource.labels.location="example-region"' in log_calls[0][3]
    assert "2026-01-01T10:00:00Z" in log_calls[0][3]


def test_failure_run_alerts_and_returns_one(tmp_path) -> None:
    entry = {"insertId": "event-1", "severity": "ERROR", "textPayload": "boom",
             "timestamp": "2026-01-01T00:00:00Z"}
    code, out, _err, sent = _run(tmp_path, logs=[entry], dedupe=_hook())
    assert code == 1 and sent and "Cloud Run" in out
    assert "event-1" in out or "failure" in out.lower()


def test_suppressed_repeat_keeps_success_exit_code(tmp_path) -> None:
    entry = {"insertId": "event-1", "severity": "ERROR"}
    code, out, _err, sent = _run(
        tmp_path, logs=[entry], dedupe=_hook(send=False),
        env={"RUNTIME_GUARD_FAIL_WORKFLOW_ON_ALERT": "false"},
    )
    assert code == 0 and not sent and "suppressed" in out


def test_cloud_run_query_failure_is_fail_closed(tmp_path) -> None:
    fake = _Fake()
    fake.logs = lambda _filter, _attempt: _completed(code=403, stderr="permission_denied")
    code, _out, err, sent = _run(tmp_path, gcloud=fake)
    assert code == 1 and sent and "permission_denied" in err


def test_log_query_retries_then_succeeds(tmp_path) -> None:
    states = iter([_completed(code=503, stderr="HTTP 503"), _completed([{"httpRequest": {"status": 200}}])])
    sleeps: list[float] = []
    fake = _Fake()
    fake.logs = lambda _filter, _attempt: next(states)
    code, _out, _err, _sent = _run(tmp_path, gcloud=fake, sleep=sleeps.append)
    assert code == 0 and sleeps == [1.0]


def test_require_success_reports_missing_requests(tmp_path) -> None:
    code, out, _err, _sent = _run(
        tmp_path, logs=[], env={"RUNTIME_GUARD_REQUIRE_SUCCESS": "true"}
    )
    assert code == 1 and "No successful request" in out


def test_missing_target_services_fail_closed_for_profile(tmp_path) -> None:
    env = {"CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps({"targets": [{"service": ""}]}),
           "RUNTIME_GUARD_CLOUD_RUN_SERVICES": ""}
    profile = guard.RuntimeGuardProfile(fail_on_enabled_targets_without_services=True)
    code, out, _err, _sent = _run(tmp_path, env=env, profile=profile)
    assert code == 1 and "Service configuration could not be read" in out


def test_scheduler_failure_and_duplicate_suppression(tmp_path) -> None:
    scheduler = {
        "insertId": "sched-1", "severity": "ERROR", "timestamp": "2026-01-01T00:00:10Z",
        "resource": {"labels": {"job_id": "example-service-scheduler"}},
    }
    fake = _Fake([scheduler])
    fake.logs = lambda log_filter, _attempt: (
        [] if "cloud_run_revision" in log_filter else [scheduler]
    )
    env = {"RUNTIME_GUARD_CHECK_SCHEDULER": "true"}
    code, out, _err, sent = _run(
        tmp_path, env=env, gcloud=fake, dedupe=_hook(),
        now=dt.datetime(2026, 1, 1, 1, tzinfo=dt.timezone.utc),
    )
    assert code == 1 and sent and "Cloud Scheduler" in out
    cloud_failure = {**scheduler, "insertId": "run-1", "timestamp": "2026-01-01T00:00:20Z"}
    fake = _Fake()
    fake.logs = lambda log_filter, _attempt: (
        [cloud_failure] if "cloud_run_revision" in log_filter else [scheduler]
    )
    code, out, _err, _sent = _run(
        tmp_path, env=env, gcloud=fake, dedupe=_hook(),
        now=dt.datetime(2026, 1, 1, 1, tzinfo=dt.timezone.utc),
    )
    assert "Cloud Scheduler failure" not in out


def test_invalid_scheduler_pattern_fails_closed(tmp_path) -> None:
    env = {"RUNTIME_GUARD_CHECK_SCHEDULER": "true",
           "RUNTIME_GUARD_SCHEDULER_JOB_PATTERN": "[",
           "RUNTIME_GUARD_FAIL_WORKFLOW_ON_ALERT": "false"}
    code, out, _err, _sent = _run(tmp_path, env=env)
    assert code == 1 and "invalid" in out.lower()


def test_localized_alert_and_profile_name_defaults(tmp_path) -> None:
    profile = guard.RuntimeGuardProfile(
        alert_name="ExamplePlatform", default_service_names=("example-service",),
        localize_alert_issues=True, include_project_in_alert_context=False,
        alert_name_from_env=True, success_line_style="count",
    )
    entry = {"severity": "ERROR"}
    code, out, _err, _sent = _run(
        tmp_path, logs=[entry], env={"NOTIFY_LANG": "zh", "GITHUB_REPOSITORY": "example/repo"},
        profile=profile,
    )
    assert code == 1 and "受监控服务" in out and "example/repo" in out


def test_success_line_styles(tmp_path) -> None:
    _code, out, _err, _sent = _run(tmp_path, logs=[{"httpRequest": {"status": 200}}])
    assert "services=example-service" in out
    profile = guard.RuntimeGuardProfile(success_line_style="count")
    _code, out, _err, _sent = _run(tmp_path, logs=[], profile=profile)
    assert out.startswith("Runtime guard OK: monitored_services=1")


def test_cli_parser_and_main(tmp_path) -> None:
    parser = guard.build_parser(guard.RuntimeGuardProfile(alert_name="Example"))
    args = parser.parse_args(["--project", "p", "--service", "a", "--service", "b,c",
                              "--lookback-minutes", "5", "--no-check-scheduler",
                              "--require-success"])
    assert args.project == "p" and args.service == ["a", "b,c"]
    assert args.check_scheduler is False and args.require_success is True
    out = __import__("io").StringIO()
    code = guard.main(
        guard.RuntimeGuardProfile(), ["--project", "example-project",
                                      "--service", "example-service",
                                      "--no-check-scheduler",
                                      "--no-ignore-pre-ready-logs"],
        env={}, gcloud=_Fake([{"httpRequest": {"status": 200}}]),
        notifier=lambda _message: None, stdout=out, stderr=__import__("io").StringIO(),
    )
    assert code == 0 and "Runtime guard OK" in out.getvalue()
    with pytest.raises(SystemExit) as exc:
        guard.main(guard.RuntimeGuardProfile(), [], env={}, stdout=out,
                   stderr=__import__("io").StringIO())
    assert exc.value.code == 2


def test_default_telegram_fallback_loads_secret_and_redacts_errors(monkeypatch) -> None:
    calls: list[list[str]] = []
    sent_payloads: list[tuple[str, str]] = []

    def fake_send_telegram(message, *, env, disable_link_preview=False, token_loader=None):
        token = token_loader("example-telegram-secret") if token_loader else ""
        sent_payloads.append((token, message))
        return bool(token)

    monkeypatch.setattr(guard, "send_telegram", fake_send_telegram)

    def ok_runner(cmd):
        calls.append(list(cmd))
        if cmd[:2] == ["gcloud", "secrets"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="example-token\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"severity": "ERROR"}]), stderr="")

    out, err = __import__("io").StringIO(), __import__("io").StringIO()
    code = guard.run_runtime_guard(
        guard.RuntimeGuardProfile(verbose_gcloud_errors=False),
        env={"GCP_PROJECT_ID": "env-project", "CLOUD_RUN_SERVICE": "example-service"},
        options=guard.GuardOptions(project="cli-project", check_scheduler=False, ignore_pre_ready_logs=False),
        gcloud=ok_runner, stdout=out, stderr=err,
    )
    assert code == 1
    assert any(c[:5] == ["gcloud", "secrets", "versions", "access", "latest"] and "--project=cli-project" in c for c in calls)
    assert sent_payloads and sent_payloads[0][0] == "example-token"

    def fail_runner(cmd):
        if cmd[:2] == ["gcloud", "secrets"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="RAW_INTERNAL_SECRET_DETAIL")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"severity": "ERROR"}]), stderr="")

    out2, err2 = __import__("io").StringIO(), __import__("io").StringIO()
    code2 = guard.run_runtime_guard(
        guard.RuntimeGuardProfile(verbose_gcloud_errors=False),
        env={"GCP_PROJECT_ID": "env-project", "CLOUD_RUN_SERVICE": "example-service"},
        options=guard.GuardOptions(check_scheduler=False, ignore_pre_ready_logs=False),
        gcloud=fail_runner, stdout=out2, stderr=err2,
    )
    assert code2 == 1
    assert "Failed to load Telegram bot token from Secret Manager" in err2.getvalue()
    assert "RAW_INTERNAL_SECRET_DETAIL" not in err2.getvalue()
