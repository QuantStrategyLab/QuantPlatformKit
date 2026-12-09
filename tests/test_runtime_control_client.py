"""Unit tests for shared fail-closed runtime-control client."""

from __future__ import annotations

import json
import urllib.error
import pytest

from quant_platform_kit.common.runtime_control_client import (
    CONTROL_ACCOUNT_ENV,
    CONTROL_ENDPOINT_ENV,
    CONTROL_TOKEN_ENV,
    EXPECTED_SCHEMA,
    RuntimeControlDecision,
    apply_runtime_control_gate,
    fetch_runtime_control_config,
    is_control_plane_paused_report,
)


class _FakeResponse:
    def __init__(self, payload: bytes, status: int = 200):
        self._payload = payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit: int = -1) -> bytes:
        return self._payload


class _FakeOpener:
    def __init__(self, payload: dict | bytes | None = None, *, status: int = 200, error: Exception | None = None):
        self._payload = payload
        self._status = status
        self._error = error
        self.requests: list = []

    def open(self, req, timeout: float):
        self.requests.append((req, timeout))
        if self._error is not None:
            raise self._error
        raw = self._payload if isinstance(self._payload, bytes) else json.dumps(self._payload).encode("utf-8")
        return _FakeResponse(raw, status=self._status)


def _valid_payload(**control_overrides):
    control = {
        "found": True,
        "observation_role": "active",
        "execution_mode": "live",
        "strategy_profile": "tqqq_growth_income",
        "trading_enabled": True,
        "risk_tier": "growth_compounding",
        "revision": 3,
    }
    control.update(control_overrides)
    return {"ok": True, "schema_version": EXPECTED_SCHEMA, "control": control}


def test_unconfigured_endpoint_preserves_legacy_passthrough():
    decision = fetch_runtime_control_config(platform="ibkr", account="syn-01", env={})
    assert decision.configured is False
    assert decision.ok is True
    assert decision.trading_enabled is True
    assert decision.reason == "control_plane_not_configured"


def test_active_live_control_allows_trading_and_sends_bearer_token():
    opener = _FakeOpener(_valid_payload())
    env = {
        CONTROL_ENDPOINT_ENV: "https://console.example.com/api/internal/runtime-control-config",
        CONTROL_TOKEN_ENV: "synthetic-read-token",
        CONTROL_ACCOUNT_ENV: "live-syn01",
    }
    decision = fetch_runtime_control_config(platform="IBKR", account="ignored", env=env, opener=opener)
    assert decision.configured is True
    assert decision.ok is True
    assert decision.found is True
    assert decision.trading_enabled is True
    assert decision.risk_tier == "GROWTH_COMPOUNDING"
    assert decision.reason == "control_plane_active"
    req, _timeout = opener.requests[0]
    assert "platform=ibkr" in req.full_url and "account=live-syn01" in req.full_url
    assert req.headers["Authorization"] == "Bearer synthetic-read-token"


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        ({"observation_role": "paused", "execution_mode": "paused", "trading_enabled": False}, "control_plane_paused"),
        ({"found": False, "trading_enabled": False}, "account_not_found_in_control_plane"),
        ({"strategy_profile": "snapshot_only"}, "control_plane_active"),
        ({"execution_mode": "paper"}, "control_plane_active"),
    ],
)
def test_non_live_or_unfound_control_disables_trading(overrides, expected_reason):
    env = {
        CONTROL_ENDPOINT_ENV: "https://console.example.com/api/internal/runtime-control-config",
        CONTROL_TOKEN_ENV: "synthetic-read-token",
    }
    decision = fetch_runtime_control_config(
        platform="schwab", account="live", env=env, opener=_FakeOpener(_valid_payload(**overrides))
    )
    assert decision.ok is True
    assert decision.trading_enabled is False
    assert decision.reason == expected_reason


@pytest.mark.parametrize(
    ("env_overrides", "opener", "expected_reason"),
    [
        ({CONTROL_ENDPOINT_ENV: "http://evil.example.com/cfg"}, _FakeOpener(_valid_payload()), "invalid_control_endpoint"),
        ({CONTROL_TOKEN_ENV: ""}, _FakeOpener(_valid_payload()), "missing_control_token"),
        ({}, _FakeOpener(error=urllib.error.HTTPError("https://console.example.com", 503, "err", {}, None)), "control_http_503"),
        ({}, _FakeOpener(error=RuntimeError("network down")), "control_plane_unreachable"),
        ({}, _FakeOpener(b"not-json"), "invalid_control_json"),
        ({}, _FakeOpener({"ok": True, "schema_version": "wrong", "control": {}}), "invalid_control_payload"),
        ({}, _FakeOpener(_valid_payload(found="true")), "invalid_control_payload"),
        ({}, _FakeOpener(_valid_payload(revision=True)), "invalid_control_payload"),
    ],
)
def test_fail_closed_on_transport_and_schema_errors(env_overrides, opener, expected_reason):
    env = {
        CONTROL_ENDPOINT_ENV: "https://console.example.com/api/internal/runtime-control-config",
        CONTROL_TOKEN_ENV: "synthetic-read-token",
        **env_overrides,
    }
    decision = fetch_runtime_control_config(platform="firstrade", account="live", env=env, opener=opener)
    assert decision.configured is True
    assert decision.ok is False
    assert decision.trading_enabled is False
    assert decision.reason == expected_reason


def test_apply_runtime_control_gate_supports_bool_and_optional_override():
    paused = RuntimeControlDecision(
        configured=True, ok=True, found=True, observation_role="paused", execution_mode="paused",
        strategy_profile="core", trading_enabled=False, risk_tier=None, revision=1, reason="control_plane_paused",
    )
    active = RuntimeControlDecision(
        configured=True, ok=True, found=True, observation_role="active", execution_mode="live",
        strategy_profile="core", trading_enabled=True, risk_tier=None, revision=2, reason="control_plane_active",
    )
    assert apply_runtime_control_gate(True, platform="ibkr", account="syn", fetcher=lambda **_kw: pytest.fail("no call")) == (True, None)
    assert apply_runtime_control_gate(None, platform="ibkr", account="syn", fetcher=lambda **_kw: paused) == (True, paused)
    assert apply_runtime_control_gate(False, platform="longbridge", account="hk", fetcher=lambda **_kw: paused) == (True, paused)
    assert apply_runtime_control_gate(None, platform="ibkr", account="syn", fetcher=lambda **_kw: active) == (None, active)
    assert apply_runtime_control_gate(False, platform="firstrade", account="live", fetcher=lambda **_kw: active) == (False, active)


def test_is_control_plane_paused_report_is_strict():
    paused_diag = {
        "ok": True,
        "found": True,
        "trading_enabled": False,
        "observation_role": "paused",
        "reason": "control_plane_paused",
    }
    assert is_control_plane_paused_report({"dry_run": True, "diagnostics": {"runtime_control": paused_diag}}) is True
    assert is_control_plane_paused_report({"dry_run": True, "runtime_control": paused_diag}) is True
    assert is_control_plane_paused_report({"dry_run": False, "diagnostics": {"runtime_control": paused_diag}}) is False
    assert is_control_plane_paused_report({"dry_run": True, "diagnostics": {"runtime_control": {**paused_diag, "ok": False}}}) is False
    assert is_control_plane_paused_report({"dry_run": True, "diagnostics": {"runtime_control": {**paused_diag, "reason": "control_plane_unreachable"}}}) is False
    assert is_control_plane_paused_report({"dry_run": True}) is False


def test_no_redirect_handler_refuses_redirects():
    import urllib.request
    from quant_platform_kit.common.runtime_control_client import _NoRedirect

    handler = _NoRedirect()
    req = urllib.request.Request("https://console.example.com/api/internal/runtime-control-config")
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        handler.redirect_request(req, None, 302, "Found", {}, "https://other.example.com/steal")
    assert exc_info.value.code == 302
    assert "redirect_refused" in str(exc_info.value.reason)


def test_allow_null_strategy_profile_policy_is_opt_in():
    env = {
        CONTROL_ENDPOINT_ENV: "https://console.example.com/api/internal/runtime-control-config",
        CONTROL_TOKEN_ENV: "synthetic-read-token",
    }
    null_live = _valid_payload(strategy_profile=None)
    strict = fetch_runtime_control_config(platform="firstrade", account="live", env=env, opener=_FakeOpener(null_live))
    assert strict.ok is True
    assert strict.trading_enabled is False

    permissive = fetch_runtime_control_config(
        platform="longbridge",
        account="hk",
        env=env,
        opener=_FakeOpener(null_live),
        allow_null_strategy_profile=True,
    )
    assert permissive.ok is True
    assert permissive.trading_enabled is True
    assert permissive.reason == "control_plane_active"

    snapshot_only = fetch_runtime_control_config(
        platform="longbridge",
        account="hk",
        env=env,
        opener=_FakeOpener(_valid_payload(strategy_profile="snapshot_only")),
        allow_null_strategy_profile=True,
    )
    assert snapshot_only.trading_enabled is False


def test_explicit_control_plane_pause_accepts_paused_and_snapshot_only():
    from quant_platform_kit.common.runtime_control_client import (
        RuntimeControlDecision,
        is_control_plane_paused_report,
        is_explicit_control_plane_pause,
    )

    paused = RuntimeControlDecision(
        configured=True,
        ok=True,
        found=True,
        observation_role="paused",
        execution_mode="paused",
        strategy_profile="core",
        trading_enabled=False,
        risk_tier=None,
        revision=1,
        reason="control_plane_paused",
    )
    snapshot = RuntimeControlDecision(
        configured=True,
        ok=True,
        found=True,
        observation_role="snapshot_only",
        execution_mode="snapshot_only",
        strategy_profile="core",
        trading_enabled=False,
        risk_tier=None,
        revision=2,
        reason="control_plane_snapshot_only",
    )
    active = RuntimeControlDecision(
        configured=True,
        ok=True,
        found=True,
        observation_role="active",
        execution_mode="live",
        strategy_profile="core",
        trading_enabled=True,
        risk_tier=None,
        revision=3,
        reason="control_plane_active",
    )
    assert is_explicit_control_plane_pause(paused) is True
    assert is_explicit_control_plane_pause(snapshot) is True
    assert is_explicit_control_plane_pause(active) is False
    assert is_explicit_control_plane_pause(None) is False
    assert is_control_plane_paused_report({"dry_run": True, "diagnostics": {"runtime_control": paused.to_diagnostics()}}) is True
    assert is_control_plane_paused_report({"dry_run": True, "diagnostics": {"runtime_control": snapshot.to_diagnostics()}}) is True
    assert is_control_plane_paused_report({"dry_run": False, "diagnostics": {"runtime_control": snapshot.to_diagnostics()}}) is False
    assert is_control_plane_paused_report({"dry_run": True, "diagnostics": {"runtime_control": active.to_diagnostics()}}) is False
