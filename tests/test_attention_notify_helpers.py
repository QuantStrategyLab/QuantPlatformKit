"""Unit tests for shared attention_notify policy and context helpers."""

from __future__ import annotations

from quant_platform_kit.risk.attention import AttentionDecision, AttentionLevel
from quant_platform_kit.risk.attention_notify import (
    extract_attention_run_context,
    resolve_attention_account_alias,
    should_suppress_dry_run_attention,
)


def test_resolve_attention_account_alias_priority_and_truncation(monkeypatch):
    assert resolve_attention_account_alias(
        {"account_id": "1234567890"},
        env={"ACCOUNT_ALIAS": "fallback"},
    ) == "34567890"
    assert resolve_attention_account_alias(
        {},
        env={"RUNTIME_CONTROL_ACCOUNT_KEY": "live-syn0001"},
    ) == "-syn0001"
    assert resolve_attention_account_alias(
        {},
        env_keys=("IBKR_ACCOUNT_ID", "ACCOUNT_GROUP"),
        env={"ACCOUNT_GROUP": "grp-09"},
    ) == "grp-09"
    assert resolve_attention_account_alias({}, env={}) == "unknown"
    monkeypatch.delenv("ACCOUNT_ALIAS", raising=False)
    monkeypatch.setenv("RUNTIME_CONTROL_ACCOUNT_KEY", "live-env07")
    assert resolve_attention_account_alias({}) == "ve-env07"


def test_should_suppress_dry_run_attention_preserves_halt_and_critical_drift():
    action = AttentionDecision(
        level=AttentionLevel.ACTION,
        reason_codes=("new_risk_prohibited",),
        dd_ratio=None,
        should_notify=True,
        next_step_key="open_console_confirm",
    )
    halt = AttentionDecision(
        level=AttentionLevel.HALT,
        reason_codes=("operational_uncertain",),
        dd_ratio=None,
        should_notify=True,
        next_step_key="open_console_confirm",
    )
    assert should_suppress_dry_run_attention(action, dry_run_only=False) is False
    assert should_suppress_dry_run_attention(action, dry_run_only=True, guard_reason_codes=("PRODUCTION_DRIFT_REVIEW",)) is True
    assert should_suppress_dry_run_attention(action, dry_run_only=True, guard_reason_codes=("PRODUCTION_DRIFT_CRITICAL",)) is False
    assert should_suppress_dry_run_attention(halt, dry_run_only=True, guard_reason_codes=("CIRCUIT_BREAKER_OPEN",)) is False


def test_extract_attention_run_context_validates_https_url():
    ctx = extract_attention_run_context(
        {"started_at": "2026-12-08T20:45:00+00:00", "console_run_url": "http://insecure.example.com/1"},
        {"run_url": "https://console.example.com/runs/syn-01"},
    )
    assert ctx["occurred_at"] == "2026-12-08T20:45:00+00:00"
    assert ctx["run_url"] == "https://console.example.com/runs/syn-01"
