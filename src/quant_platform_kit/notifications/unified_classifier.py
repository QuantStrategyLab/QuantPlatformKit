"""Broker-agnostic notification event classification.

Pure functions only: no broker, transport, storage, or environment IO. Callers
supply the execution summary and any broker-specific reason vocabulary; this
module never infers a fill or turns missing evidence into zero.
"""
from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from typing import Any

from quant_platform_kit.common.runtime_control_client import is_control_plane_paused_report
from quant_platform_kit.notifications.digest_routing import defer_routine_cycle_to_digest

CLEAN_CONTROL_PAUSED_REASONS = frozenset({"control_plane_paused", "control_plane_snapshot_only"})

DEFAULT_KNOWN_NO_OP_REASONS = frozenset({
    "", "no_action", "no_signal", "no_rebalance", "below_threshold", "threshold_not_met",
    "rebalance_diff_below_threshold", "target_diff_below_threshold", "min_notional",
    "quantity_zero", "outside_execution_window", "outside_monthly_execution_window",
    "execution_already_recorded",
})

DEFAULT_NORMAL_SKIP_REASONS = frozenset({
    "min_notional", "quantity_zero", "target_diff_below_threshold",
    "rebalance_diff_below_threshold", "below_threshold", "threshold_not_met",
})

BLOCKED_RISK_GATES = frozenset({"BLOCK", "BLOCKED", "REJECT", "REJECTED", "DENY", "DENIED"})

_ALLOWED_CYCLE_STATUSES = frozenset({
    "no_action", "no_op", "completed", "executed", "dry_run", "dry_run_completed",
})
_PENDING_STATUSES = frozenset({
    "pending", "unknown", "pending_reconciliation", "submitted",
    "broker_acknowledged", "partially_filled",
})
_ERROR_STATUSES = frozenset({"error", "failed", "failure"})
_REASON_CODE = re.compile(r"[a-zA-Z0-9_]{1,100}")
_QUANTITY_REASON_DETAIL = re.compile(r"[A-Z0-9.,_-]{1,100}")

_CONTROL_PAUSED_URGENT_KEYS = (
    "error", "errors", "auth_expired", "orders_submitted_count", "orders_submitted",
    "orders_pending_count", "broker_submission_done",
    "notification_attention_reason_codes", "outcome_unknown", "submission_halted",
    "reconciliation_required",
)


def normalize_control_paused_reason(summary: Mapping[str, Any] | None) -> str:
    """Return the allowlisted Console pause code, defaulting to ``paused``.

    Preserving ``control_plane_snapshot_only`` matters: the code is part of the
    incident reason and therefore of the candidate ``dedupe_key``. Inline and
    archive projections must produce the same key for the same source run.
    """
    raw = summary.get("no_op_reason") if isinstance(summary, Mapping) else None
    reason = str(raw or "").strip().lower()
    return reason if reason in CLEAN_CONTROL_PAUSED_REASONS else "control_plane_paused"


def build_control_plane_paused_summary(reason_code: str = "control_plane_paused") -> dict[str, object]:
    """Build the canonical no-op summary for an explicit Console pause."""
    reason = normalize_control_paused_reason({"no_op_reason": reason_code})
    return {
        "execution_status": "no_op",
        "no_op_reason": reason,
        "orders_submitted_count": 0,
        "orders_pending_count": 0,
        "orders_filled_count": 0,
        "orders_partially_filled_count": 0,
        "notification_digest": {
            "schema_version": "qsl.notification_cycle.v1",
            "dry_run": True,
            "routine": False,
            "order_count": None,
            "fill_count": None,
        },
    }


def is_clean_control_paused_block(
    report: Mapping[str, Any] | None, execution: Mapping[str, Any] | None = None, *,
    attention: bool = False,
) -> bool:
    """A pause must not hide an error, submitted/pending order, or attention.

    When ``execution`` is passed as an inline override, it replaces
    ``report["summary"]`` during validation and the caller owns its completeness.
    """
    if attention or not isinstance(report, Mapping) or report.get("errors"):
        return False
    if not is_control_plane_paused_report(report):
        return False
    error_summary = report.get("error_summary")
    if isinstance(error_summary, Mapping) and error_summary.get("errors"):
        return False
    summary = execution if isinstance(execution, Mapping) else report.get("summary")
    if summary is None:
        summary = {}
    if not isinstance(summary, Mapping):
        return False
    reason = str(summary.get("no_op_reason") or "").strip().lower()
    if reason not in CLEAN_CONTROL_PAUSED_REASONS:
        return False
    try:
        validate_control_paused_report({**report, "summary": summary})
    except ValueError:
        return False
    return not any(summary.get(key) for key in _CONTROL_PAUSED_URGENT_KEYS)


def validate_control_paused_report(report: Mapping[str, Any]) -> None:
    """Reject a paused report that contradicts its own non-execution claim."""
    summary = report.get("summary") if isinstance(report.get("summary"), Mapping) else {}
    error_summary = report.get("error_summary") if isinstance(report.get("error_summary"), Mapping) else {}
    if report.get("status") not in {"ok", "completed", "success", "skipped"}:
        raise ValueError("candidate_non_execution_conflict")
    submission_keys = (
        "broker_submission_done", "orders_submitted", "option_orders_submitted",
        "orders_submitted_count", "option_orders_submitted_count", "orders_pending",
        "option_orders_pending", "orders_pending_count", "option_orders_pending_count",
    )
    for scope in (report, summary):
        if any(scope.get(key) for key in submission_keys):
            raise ValueError("candidate_non_execution_conflict")
    if (report.get("error") or report.get("errors") or error_summary.get("errors")
            or summary.get("error") or summary.get("errors")):
        raise ValueError("candidate_non_execution_conflict")
    digest = summary.get("notification_digest")
    if digest is not None and (not isinstance(digest, Mapping) or digest.get("dry_run") is not True
                               or digest.get("order_count") not in (None, 0)
                               or digest.get("fill_count") not in (None, 0)):
        raise ValueError("candidate_non_execution_conflict")


def _has_any(execution: Mapping[str, Any], keys: Collection[str]) -> bool:
    return any(execution.get(key) for key in keys)


def classify_cycle_kind(  # noqa: C901 - explicit branch order is the contract
    execution: Mapping[str, Any],
    *,
    dry_run: bool = False,
    known_pending: bool = False,
    extra_known_reasons: Collection[str] = (),
    extra_normal_skips: Collection[str] = (),
    order_keys: tuple[str, ...] = ("orders_submitted", "option_orders_submitted"),
    filled_keys: tuple[str, ...] = ("orders_filled", "option_orders_filled"),
    pending_keys: tuple[str, ...] = (
        "orders_pending", "option_orders_pending", "orders_partially_filled",
        "option_orders_partially_filled", "orders_pending_count",
        "option_orders_pending_count", "pending_reconciliation", "reconciliation_required",
    ),
) -> str:
    """Classify a cycle; ``known_pending`` requires producer proof and is not a fill.

    Control-plane paused summaries intentionally classify as ``real_error`` here
    unless pre-handled inline or rescued via ``classify_archived_report_kind``.
    """
    if execution.get("auth_expired") or execution.get("auth_failure"):
        return "auth_failure"
    if _has_any(execution, (
        "error", "errors", "fail_reason", "plugin_error", "persistence_error",
        "report_persistence_error", "notification_error", "strategy_plugin_error",
    )):
        return "real_error"
    if _has_any(execution, ("outcome_unknown", "submission_halted", "reconciliation_required")):
        return "order_status_unknown"
    if not known_pending and _has_any(execution, pending_keys):
        return "order_status_unknown"

    status = str(execution.get("execution_status") or "").lower()
    if status in _PENDING_STATUSES and not known_pending:
        return "order_status_unknown"
    if status in _ERROR_STATUSES:
        return "real_error"
    raw_risk_flags = execution.get("risk_flags")
    effective_risk_flags = (
        tuple(flag for flag in raw_risk_flags if flag != "risk_gate:passed")
        if isinstance(raw_risk_flags, (list, tuple, set, frozenset))
        else raw_risk_flags
    )
    if (status == "blocked" or status.endswith("_blocked")
            or bool(effective_risk_flags)
            or _has_any(execution, (
                "execution_blocked_reason", "notification_attention_reason_codes",
                "account_new_risk_buy_blocked", "small_account_buy_blocked",
                "execution_blocked", "execution_blocking_skips",
            ))
            or str(execution.get("risk_gate") or "").upper() in BLOCKED_RISK_GATES):
        return "blocked_run"
    if known_pending:
        return "order_submitted"

    raw_reason = str(execution.get("no_op_reason") or "")
    reason = raw_reason.split(":", 1)[0]
    for window_reason in ("outside_execution_window", "outside_monthly_execution_window"):
        if raw_reason.startswith(window_reason + " "):
            reason = window_reason
            break
    known_reasons = DEFAULT_KNOWN_NO_OP_REASONS | set(extra_known_reasons)
    if reason not in known_reasons or status not in _ALLOWED_CYCLE_STATUSES:
        return "real_error"
    if ":" in raw_reason:
        if reason in {"min_notional", "quantity_zero"}:
            if not _QUANTITY_REASON_DETAIL.fullmatch(raw_reason.split(":", 1)[1]):
                return "real_error"
        elif reason not in {
            "outside_execution_window", "outside_monthly_execution_window",
            "execution_already_recorded",
        }:
            return "real_error"
    normal_skips = DEFAULT_NORMAL_SKIP_REASONS | set(extra_normal_skips)
    raw_skips = execution.get("skipped_reasons")
    if raw_skips is not None and not isinstance(raw_skips, (list, tuple, set, frozenset)):
        return "real_error"
    if any(str(skip).partition(":")[0] not in normal_skips for skip in (raw_skips or ())):
        return "real_error"

    orders: list[Any] = []
    for key in order_keys:
        raw_orders = execution.get(key)
        if raw_orders is None:
            continue
        if not isinstance(raw_orders, (list, tuple)):
            return "order_status_unknown" if not dry_run else "real_error"
        orders.extend(raw_orders)
    if not dry_run and orders:
        if any(not isinstance(order, Mapping)
               or str(order.get("status") or "").lower() not in {"filled", "completed", "executed"}
               for order in orders):
            return "order_status_unknown"
        return "order_submitted"
    if not dry_run and any(execution.get(key) for key in filled_keys):
        return "fill"
    if not dry_run and (execution.get("broker_submission_done") or execution.get("orders_submitted_count")):
        return "order_status_unknown"

    guard = {
        **execution,
        "execution_status": "no_action",
        "no_op_reason": "",
        "broker_submission_done": False,
        "risk_flags": effective_risk_flags,
    }
    if dry_run:
        # Preview orders are not broker events. Urgent/error evidence above
        # still takes precedence over this routing-only copy.
        preview_keys = {
            *order_keys, *filled_keys, "orders_pending", "orders_partially_filled",
            "option_orders_pending", "option_orders_partially_filled",
            "orders_submitted_count", "option_orders_submitted_count",
        }
        preview_keys.update(f"{key}_count" for key in (*order_keys, *filled_keys))
        for key in preview_keys:
            guard.pop(key, None)
    if not defer_routine_cycle_to_digest(guard, submitted_order_count=0, mode="daily_digest"):
        return "real_error"
    return "routine_cycle"


def classify_archived_report_kind(
    report: Mapping[str, Any],
    *,
    raw_kind: str,
    valid_facts: bool,
    verified_order_submitted: bool = False,
) -> str:
    """Apply canonical archived-report overrides to a cycle classification."""
    if verified_order_submitted:
        raw_kind = "order_submitted"
    if report.get("status") in {"error", "aborted", "failed"}:
        return "real_error"
    if not valid_facts:
        return "receipt_unacceptable"
    if raw_kind in {"blocked_run", "real_error"} and is_clean_control_paused_block(report):
        return "routine_cycle"
    return raw_kind


def build_archived_incident_reason(kind: str, summary: Mapping[str, Any] | None) -> str:
    """Append a bounded structured reason code when one is present."""
    raw = (summary or {}).get("no_op_reason") if isinstance(summary, Mapping) else None
    reason_code = str(raw or "").split(":", 1)[0]
    return f"{kind}:{reason_code}" if _REASON_CODE.fullmatch(reason_code) else kind
