"""Tests for shared notification event classification; no external IO."""
from __future__ import annotations

import pytest

from quant_platform_kit.notifications.unified_classifier import (
    DEFAULT_KNOWN_NO_OP_REASONS,
    build_archived_incident_reason,
    build_control_plane_paused_summary,
    classify_archived_report_kind,
    classify_cycle_kind,
    is_clean_control_paused_block,
    normalize_control_paused_reason,
    validate_control_paused_report,
)


def paused_report(reason="control_plane_paused", role="paused", *, summary=None, report=None):
    value = {
        "dry_run": True,
        "status": "ok",
        "errors": [],
        "summary": {
            "execution_status": "no_op",
            "no_op_reason": reason,
            "notification_digest": {
                "schema_version": "qsl.notification_cycle.v1",
                "dry_run": True,
                "order_count": None,
                "fill_count": None,
            },
        },
        "diagnostics": {
            "runtime_control": {
                "ok": True,
                "found": True,
                "trading_enabled": False,
                "observation_role": role,
                "reason": reason,
            }
        },
    }
    value["summary"].update(summary or {})
    value.update(report or {})
    return value


@pytest.mark.parametrize(("raw", "expected"), [
    (None, "control_plane_paused"),
    ("", "control_plane_paused"),
    ("control_plane_paused", "control_plane_paused"),
    (" control_plane_snapshot_only ", "control_plane_snapshot_only"),
    ("CONTROL_PLANE_SNAPSHOT_ONLY", "control_plane_snapshot_only"),
    ("control_plane_unreachable", "control_plane_paused"),
])
def test_normalize_control_paused_reason_preserves_only_clean_codes(raw, expected):
    assert normalize_control_paused_reason({"no_op_reason": raw}) == expected
    assert normalize_control_paused_reason(None) == "control_plane_paused"


@pytest.mark.parametrize(("code", "expected"), [
    ("control_plane_paused", "control_plane_paused"),
    ("control_plane_snapshot_only", "control_plane_snapshot_only"),
    ("unexpected", "control_plane_paused"),
])
def test_build_control_plane_paused_summary_is_canonical(code, expected):
    summary = build_control_plane_paused_summary(code)
    assert summary == {
        "execution_status": "no_op", "no_op_reason": expected,
        "orders_submitted_count": 0, "orders_pending_count": 0,
        "orders_filled_count": 0, "orders_partially_filled_count": 0,
        "notification_digest": {
            "schema_version": "qsl.notification_cycle.v1", "dry_run": True,
            "routine": False, "order_count": None, "fill_count": None,
        },
    }


@pytest.mark.parametrize(("reason", "role"), [
    ("control_plane_paused", "paused"),
    ("control_plane_snapshot_only", "snapshot_only"),
])
def test_clean_control_paused_block_accepts_both_codes(reason, role):
    assert is_clean_control_paused_block(paused_report(reason, role))
    assert is_clean_control_paused_block(paused_report(reason, role), {"no_op_reason": reason})


@pytest.mark.parametrize(("summary", "report"), [
    ({"error": "synthetic"}, {}),
    ({"errors": ["synthetic"]}, {}),
    ({"auth_expired": True}, {}),
    ({"orders_submitted_count": 1}, {}),
    ({"orders_submitted": [{"status": "submitted"}]}, {}),
    ({"orders_pending_count": 1}, {}),
    ({"broker_submission_done": True}, {}),
    ({"notification_attention_reason_codes": ["synthetic"]}, {}),
    ({"outcome_unknown": True}, {}),
    ({"submission_halted": True}, {}),
    ({"reconciliation_required": True}, {}),
    ({"no_op_reason": "rejected:risk_gate"}, {}),
    ({}, {"errors": ["synthetic"]}),
    ({}, {"error_summary": {"errors": ["synthetic"]}}),
    ({}, {"dry_run": False}),
])
def test_clean_control_paused_block_rejects_urgent_or_contradictory_evidence(summary, report):
    assert not is_clean_control_paused_block(paused_report(summary=summary, report=report))


def test_clean_control_paused_block_honors_attention_and_execution_override():
    assert not is_clean_control_paused_block(paused_report(), attention=True)
    assert is_clean_control_paused_block(
        paused_report(summary={"orders_pending_count": 1}),
        {"no_op_reason": "control_plane_paused"},
    )
    assert not is_clean_control_paused_block(
        paused_report(),
        {"no_op_reason": "control_plane_paused", "orders_submitted_count": 1},
    )


def test_validate_control_paused_report_accepts_clean_reports():
    validate_control_paused_report(paused_report())
    validate_control_paused_report(paused_report("control_plane_snapshot_only", "snapshot_only"))


@pytest.mark.parametrize("mutation", [
    lambda row: row.update(status="error"),
    lambda row: row["summary"].update(broker_submission_done=True),
    lambda row: row["summary"].update(orders_submitted=[{"status": "submitted"}]),
    lambda row: row["summary"].update(orders_submitted_count=1),
    lambda row: row["summary"].update(orders_pending_count=1),
    lambda row: row["summary"].update(orders_pending=[{"status": "pending"}]),
    lambda row: row.update(errors=["synthetic"]),
    lambda row: row.update(error_summary={"errors": ["synthetic"]}),
    lambda row: row["summary"].update(errors=["synthetic"]),
    lambda row: row["summary"].update(notification_digest=[]),
    lambda row: row["summary"]["notification_digest"].update(dry_run=False),
    lambda row: row["summary"]["notification_digest"].update(order_count=1),
    lambda row: row["summary"]["notification_digest"].update(fill_count=1),
])
def test_validate_control_paused_report_rejects_conflicts(mutation):
    row = paused_report()
    mutation(row)
    with pytest.raises(ValueError, match="candidate_non_execution_conflict"):
        validate_control_paused_report(row)


@pytest.mark.parametrize(("execution", "expected"), [
    ({"auth_expired": True}, "auth_failure"),
    ({"auth_failure": True}, "auth_failure"),
    ({"error": "synthetic"}, "real_error"),
    ({"fail_reason": "synthetic"}, "real_error"),
    ({"strategy_plugin_error": "synthetic"}, "real_error"),
    ({"outcome_unknown": True}, "order_status_unknown"),
    ({"submission_halted": True}, "order_status_unknown"),
    ({"reconciliation_required": True}, "order_status_unknown"),
    ({"orders_pending": [{"status": "pending"}]}, "order_status_unknown"),
    ({"execution_status": "pending"}, "order_status_unknown"),
    ({"execution_status": "unknown"}, "order_status_unknown"),
    ({"execution_status": "submitted"}, "order_status_unknown"),
    ({"execution_status": "broker_acknowledged"}, "order_status_unknown"),
    ({"execution_status": "partially_filled"}, "order_status_unknown"),
    ({"execution_status": "error"}, "real_error"),
    ({"execution_status": "failed"}, "real_error"),
    ({"execution_status": "failure"}, "real_error"),
    ({"execution_status": "blocked"}, "blocked_run"),
    ({"execution_status": "strategy_blocked"}, "blocked_run"),
    ({"execution_blocked_reason": "synthetic"}, "blocked_run"),
    ({"notification_attention_reason_codes": ["synthetic"]}, "blocked_run"),
    ({"account_new_risk_buy_blocked": True}, "blocked_run"),
    ({"small_account_buy_blocked": True}, "blocked_run"),
    ({"risk_flags": ["no_execute"]}, "blocked_run"),
    ({"execution_blocked": True}, "blocked_run"),
    ({"execution_blocking_skips": ["synthetic"]}, "blocked_run"),
    ({"risk_gate": "REJECT"}, "blocked_run"),
])
def test_classify_cycle_kind_urgent_branches(execution, expected):
    assert classify_cycle_kind(execution) == expected


def test_classify_cycle_kind_known_pending_never_implies_fill():
    for execution in (
        {"execution_status": "pending"},
        {"execution_status": "partially_filled"},
        {"orders_pending": [{"status": "submitted"}]},
        {"orders_partially_filled": [{"status": "partially_filled"}]},
    ):
        assert classify_cycle_kind(execution, known_pending=True) == "order_submitted"


@pytest.mark.parametrize("reason", sorted(DEFAULT_KNOWN_NO_OP_REASONS))
def test_classify_cycle_kind_accepts_default_no_op_reasons(reason):
    assert classify_cycle_kind({"execution_status": "no_op", "no_op_reason": reason}) == "routine_cycle"


@pytest.mark.parametrize("reason", [
    "outside_execution_window 2026-10-17",
    "outside_monthly_execution_window 2026-10",
    "execution_already_recorded:cycle-1",
    "min_notional:TQQQ",
    "quantity_zero:TQQQ",
])
def test_classify_cycle_kind_accepts_bounded_reason_suffixes(reason):
    assert classify_cycle_kind({"execution_status": "no_action", "no_op_reason": reason}) == "routine_cycle"


@pytest.mark.parametrize("reason", [
    "min_notional:unknown order result",
    "min_notional:",
    "min_notional:lowercase",
    "quantity_zero:bad!",
    "unknown_reason",
    "rejected:risk_gate",
])
def test_classify_cycle_kind_rejects_invalid_reason_suffixes(reason):
    assert classify_cycle_kind({"execution_status": "no_op", "no_op_reason": reason}) == "real_error"


def test_classify_cycle_kind_status_skips_and_extra_vocabulary():
    assert classify_cycle_kind({"execution_status": "ok", "no_op_reason": "no_signal"}) == "real_error"
    assert classify_cycle_kind({"execution_status": "no_op", "skipped_reasons": ["submit_failed:X"]}) == "real_error"
    assert classify_cycle_kind(
        {"execution_status": "no_op", "skipped_reasons": ["submit_failed:X"]},
        extra_normal_skips={"submit_failed"},
    ) == "routine_cycle"
    assert classify_cycle_kind(
        {"execution_status": "no_op", "no_op_reason": "custom_skip"},
        extra_known_reasons={"custom_skip"},
    ) == "routine_cycle"


def test_classify_cycle_kind_order_and_fill_checks():
    filled = {"execution_status": "completed", "orders_submitted": [{"status": "filled"}]}
    assert classify_cycle_kind(filled) == "order_submitted"
    assert classify_cycle_kind(
        {**filled, "orders_submitted": [{"status": "rejected"}]}
    ) == "order_status_unknown"
    assert classify_cycle_kind({"execution_status": "completed", "orders_filled": [{}]}) == "fill"
    assert classify_cycle_kind(
        {"execution_status": "completed", "broker_submission_done": True}
    ) == "order_status_unknown"
    assert classify_cycle_kind(
        {"execution_status": "completed", "orders_submitted_count": 1}
    ) == "order_status_unknown"
    assert classify_cycle_kind(
        {"execution_status": "completed", "broker_orders": [{"status": "filled"}]},
        order_keys=("broker_orders",),
    ) == "order_submitted"


def test_classify_cycle_kind_dry_run_strips_preview_orders_only():
    preview = {
        "execution_status": "dry_run_completed",
        "orders_submitted": [{"status": "rejected"}],
        "orders_filled": [{"status": "filled"}],
    }
    assert classify_cycle_kind(preview, dry_run=True) == "routine_cycle"
    assert classify_cycle_kind(preview) == "order_status_unknown"
    assert classify_cycle_kind({**preview, "error": "synthetic"}, dry_run=True) == "real_error"


def test_classify_cycle_kind_final_guard_keeps_other_urgent_evidence_immediate():
    assert classify_cycle_kind(
        {"execution_status": "no_action", "no_op_reason": "no_signal", "market_data_retry_required": True}
    ) == "real_error"
    assert classify_cycle_kind(
        {"execution_status": "no_action", "no_op_reason": "no_signal", "account_new_risk_buy_blocked": False}
    ) == "routine_cycle"
    assert classify_cycle_kind({"execution_status": "no_action", "no_op_reason": "no_signal"}) == "routine_cycle"


@pytest.mark.parametrize(("reason", "role"), [
    ("control_plane_paused", "paused"),
    ("control_plane_snapshot_only", "snapshot_only"),
])
@pytest.mark.parametrize("raw_kind", ["real_error", "blocked_run"])
def test_classify_archived_report_kind_rescues_clean_paused_blocks(reason, role, raw_kind):
    report = paused_report(reason, role)
    assert classify_archived_report_kind(
        report, raw_kind=raw_kind, valid_facts=True
    ) == "routine_cycle"
    assert classify_archived_report_kind(
        paused_report(summary={"orders_submitted_count": 1}),
        raw_kind=raw_kind,
        valid_facts=True,
    ) == raw_kind


def test_classify_archived_report_kind_overrides():
    report = paused_report()
    assert classify_archived_report_kind(
        report, raw_kind="real_error", valid_facts=False
    ) == "receipt_unacceptable"
    assert classify_archived_report_kind(
        {**report, "status": "failed"}, raw_kind="routine_cycle", valid_facts=True
    ) == "real_error"
    assert classify_archived_report_kind(
        report, raw_kind="real_error", valid_facts=True, verified_order_submitted=True
    ) == "order_submitted"
    assert classify_archived_report_kind(
        report, raw_kind="fill", valid_facts=True
    ) == "fill"


@pytest.mark.parametrize(("kind", "summary", "expected"), [
    ("routine_cycle", {"no_op_reason": "no_signal"}, "routine_cycle:no_signal"),
    ("order_status_unknown", {"no_op_reason": "min_notional:TQQQ"}, "order_status_unknown:min_notional"),
    ("real_error", {"no_op_reason": "bad reason"}, "real_error"),
    ("real_error", {"no_op_reason": ""}, "real_error"),
    ("real_error", None, "real_error"),
    ("real_error", {"no_op_reason": "a" * 101}, "real_error"),
])
def test_build_archived_incident_reason_parity(kind, summary, expected):
    assert build_archived_incident_reason(kind, summary) == expected



def test_classify_cycle_kind_allows_risk_gate_passed_flag():
    execution = {
        "execution_status": "no_action",
        "no_op_reason": "no_signal",
        "risk_gate": "APPROVE",
        "risk_flags": ["risk_gate:passed"],
    }
    assert classify_cycle_kind(execution) == "routine_cycle"
    assert classify_cycle_kind({**execution, "risk_flags": ["risk_gate:passed", "concentration_limit"]}) == "blocked_run"


def test_control_paused_rejects_top_level_orders_digest_fill_and_singular_error():
    base = paused_report()
    assert is_clean_control_paused_block(base) is True

    with_top_orders = {**base, "orders_submitted_count": 1}
    assert is_clean_control_paused_block(with_top_orders) is False

    bad_digest = {
        **base,
        "summary": {
            **base["summary"],
            "notification_digest": {**base["summary"]["notification_digest"], "fill_count": 2},
        },
    }
    assert is_clean_control_paused_block(bad_digest) is False

    singular_error = {**base, "summary": {**base["summary"], "error": "synthetic failure"}}
    assert is_clean_control_paused_block(singular_error) is False
    with pytest.raises(ValueError, match="candidate_non_execution_conflict"):
        validate_control_paused_report(singular_error)



def test_classify_cycle_kind_malformed_iterables_and_paused_layering():
    assert classify_cycle_kind({"execution_status": "no_action", "skipped_reasons": 123}) == "real_error"
    assert classify_cycle_kind({"execution_status": "completed", "orders_submitted": 123}) == "order_status_unknown"
    assert classify_cycle_kind(build_control_plane_paused_summary(), dry_run=True) == "real_error"
