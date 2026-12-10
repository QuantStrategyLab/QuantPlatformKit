"""Tests for the shared archived-report backfill helpers; no external IO."""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from quant_platform_kit.notifications.archive_backfill import (
    extract_order_execution_digest,
    merge_candidate_event_record,
    project_archived_reports,
    reconcile_account_snapshot,
    validate_archived_report_envelope,
    validate_runtime_target,
)
from quant_platform_kit.notifications.unified_classifier import (
    classify_archived_report_kind,
    classify_cycle_kind,
)
from quant_platform_kit.notifications.unified_contract import (
    CandidatePersistenceError,
    order_identity_digest,
)

TARGET = {
    "platform_id": "synthetic",
    "strategy_profile": "core",
    "service_name": "synthetic-service",
    "account_scope": "acc-synthetic-1",
    "account_selector": ["synthetic-selector"],
    "deployment_selector": "target-1",
    "dry_run_only": False,
}
NOW = datetime(2026, 10, 17, 12, tzinfo=timezone.utc)


def report(run_id="run-1", *, started_at="2026-10-17T10:00:00Z", dry_run=False,
           platform="synthetic", status="ok", summary=None, target=None, **extra):
    return {
        "schema_version": "runtime_report.v1", "platform": platform,
        "strategy_profile": "core", "service_name": "synthetic-service",
        "runtime_target": deepcopy(target or TARGET), "dry_run": dry_run,
        "status": status, "run_id": run_id, "started_at": started_at,
        "summary": summary if summary is not None else {
            "execution_status": "no_action",
            "notification_digest": {
                "schema_version": "qsl.notification_cycle.v1", "dry_run": dry_run,
                "routine": True, "order_count": 0, "fill_count": None,
            },
        },
        "errors": [], "error_summary": {}, "diagnostics": {}, **extra,
    }


def classify(row, summary, execution):
    facts = summary.get("notification_digest") or {}
    valid = facts.get("dry_run") is row["dry_run"]
    raw = classify_cycle_kind(execution, dry_run=row["dry_run"])
    return classify_archived_report_kind(row, raw_kind=raw, valid_facts=valid)


def candidate_record(event=None, *, dry_run=False, control_paused=False):
    value = {
        "event": {
            "dedupe_key": "synthetic-key", "source_run_id": "run-1",
            "platform_id": "synthetic", "order_count": None, "fill_count": None,
            "occurred_at": "2026-10-17T10:00:00+00:00", **(event or {}),
        },
        "actually_ran": True, "dry_run": dry_run,
    }
    if control_paused:
        value["control_paused"] = True
    return value


def test_validate_runtime_target_accepts_and_rejects_shape_variants():
    validate_runtime_target(TARGET)
    validate_runtime_target({**TARGET, "dry_run_only": True})
    with pytest.raises(ValueError, match="candidate_target_invalid"):
        validate_runtime_target({**TARGET, "dry_run_only": True}, require_live_only=True)
    for mutation in (
        lambda target: target.pop("platform_id"),
        lambda target: target.update(dry_run_only="false"),
        lambda target: target.update(account_selector=[]),
        lambda target: target.update(account_selector=[1]),
        lambda target: target.update(service_name=" "),
    ):
        target = deepcopy(TARGET)
        mutation(target)
        with pytest.raises(ValueError, match="candidate_target_invalid"):
            validate_runtime_target(target)


def test_validate_archived_report_envelope_returns_aware_started_at():
    stamp = validate_archived_report_envelope(report(), expected_target=TARGET, now=NOW)
    assert stamp == datetime(2026, 10, 17, 10, tzinfo=timezone.utc)


@pytest.mark.parametrize("mutation", [
    lambda row: row.update(schema_version="runtime_report.v2"),
    lambda row: row.update(dry_run="false"),
    lambda row: row.update(platform="other"),
    lambda row: row.update(strategy_profile="other"),
    lambda row: row.update(service_name="other"),
    lambda row: row.update(run_id=""),
    lambda row: row.update(started_at="2026-10-17T10:00:00"),
    lambda row: row.update(started_at=(NOW + timedelta(hours=1)).isoformat()),
    lambda row: row.update(started_at=(NOW - timedelta(hours=37)).isoformat()),
    lambda row: row.update(status="running"),
    lambda row: row["runtime_target"].update(account_scope="other"),
])
def test_validate_archived_report_envelope_rejects_bad_sources(mutation):
    row = report()
    mutation(row)
    with pytest.raises(ValueError, match="candidate_source_invalid"):
        validate_archived_report_envelope(row, expected_target=TARGET, now=NOW)


def test_validate_archived_report_envelope_platform_and_age_rules():
    alias = report(platform="synthetic-alias")
    assert validate_archived_report_envelope(
        alias, expected_target=TARGET, now=NOW, allowed_platforms={"synthetic", "synthetic-alias"}
    )
    with pytest.raises(ValueError, match="candidate_source_invalid"):
        validate_archived_report_envelope(alias, expected_target=TARGET, now=NOW)
    with pytest.raises(ValueError, match="candidate_source_invalid"):
        validate_archived_report_envelope(report(), expected_target=TARGET, now=NOW, max_age_hours=1)
    with pytest.raises(ValueError, match="candidate_source_invalid"):
        validate_archived_report_envelope(
            report(dry_run=False), expected_target={**TARGET, "dry_run_only": True}, now=NOW
        )
    with pytest.raises(ValueError, match="candidate_source_invalid"):
        validate_archived_report_envelope("not-a-report", expected_target=TARGET, now=NOW)


def test_extract_order_execution_digest_uses_sorted_broker_identities():
    summary = {
        "orders_submitted": [{"broker_order_id": "broker-b"}, {"permId": 2}],
        "option_orders_submitted": [{"order_id": "broker-c"}],
    }
    expected = order_identity_digest(json.dumps(sorted(["broker-b", "2", "broker-c"])))
    assert extract_order_execution_digest(summary) == expected
    assert extract_order_execution_digest(
        {"broker_orders": [{"status": "filled", "execution_id": "exec-1"}]},
        order_keys=("broker_orders",),
    ) == order_identity_digest(json.dumps(["exec-1"]))


def test_extract_order_execution_digest_falls_back_only_to_valid_facts():
    facts = {"order_execution_digest": "a" * 64}
    summary = {"notification_digest": facts}
    assert extract_order_execution_digest(summary) is None
    assert extract_order_execution_digest(summary, valid_facts=True) == "a" * 64
    assert extract_order_execution_digest(summary, valid_facts=True, facts=facts) == "a" * 64
    assert extract_order_execution_digest(
        {"notification_digest": {"order_execution_digest": "A" * 64}}, valid_facts=True
    ) is None
    assert extract_order_execution_digest(
        {"orders_submitted": [{}], "notification_digest": facts}, valid_facts=True
    ) == "a" * 64


def test_merge_candidate_event_record_returns_a_copy_and_fills_missing_counts():
    prior = candidate_record({"order_count": None, "fill_count": None})
    new = candidate_record({"order_count": 2, "fill_count": 1})
    merged = merge_candidate_event_record(prior, new, dry_run=False, control_paused=False)
    assert merged["event"]["order_count"] == 2 and merged["event"]["fill_count"] == 1
    assert "conflict" not in merged
    assert prior["event"]["order_count"] is None
    fresh = candidate_record()
    copied = merge_candidate_event_record(None, fresh, dry_run=False, control_paused=False)
    assert copied == fresh and copied is not fresh


def test_merge_candidate_event_record_detects_event_mode_and_count_conflicts():
    differing = merge_candidate_event_record(
        candidate_record({"incident_reason": "routine_cycle"}),
        candidate_record({"incident_reason": "real_error"}),
        dry_run=False,
        control_paused=False,
    )
    assert differing["conflict"] is True
    assert "conflict" in merge_candidate_event_record(
        candidate_record(), candidate_record(), dry_run=True, control_paused=False
    )
    assert "conflict" in merge_candidate_event_record(
        candidate_record(control_paused=True),
        candidate_record(),
        dry_run=False,
        control_paused=False,
    )
    count_conflict = merge_candidate_event_record(
        candidate_record({"order_count": 1}),
        candidate_record({"order_count": 2}),
        dry_run=False,
        control_paused=False,
    )
    assert count_conflict["conflict"] is True
    assert count_conflict["event"]["order_count"] == 1


def test_merge_candidate_event_record_observation_settlement_and_block_hooks():
    calls = []

    def merge_observations(left, right):
        calls.append((left, right))
        return {"watch": 3}

    prior = candidate_record({"routine_observation_counts": {"watch": 1}})
    new = candidate_record({"routine_observation_counts": {"watch": 1}})
    merged = merge_candidate_event_record(
        prior, new, dry_run=False, control_paused=False,
        merge_observations=merge_observations, block_reason="synthetic_gate",
    )
    assert merged["event"]["routine_observation_counts"] == {"watch": 3}
    assert merged["block_reason"] == "synthetic_gate"
    assert calls == [({"watch": 1}, {"watch": 1})]
    only_new = candidate_record({"routine_observation_counts": {"watch": 2}})
    merge_candidate_event_record(
        candidate_record(), only_new, dry_run=False, control_paused=False,
        merge_observations=merge_observations,
    )
    assert calls[-1] == ({"watch": 2}, {"watch": 2})

    def settlement(old, incoming):
        return {**old, "settled": incoming["event"]["fill_count"]}

    settled = merge_candidate_event_record(
        prior, candidate_record({"fill_count": 4}), dry_run=False, control_paused=False,
        merge_settlement=settlement,
    )
    assert settled["settled"] == 4


def test_reconcile_account_snapshot_first_snapshot_and_missing_evidence():
    snapshot = {"as_of": "2026-10-17T10:00:05+00:00", "equity": 100.0}
    record = {}
    reconcile_account_snapshot(
        None, record, {}, account_snapshot=snapshot, account_snapshot_borrowed=True,
        source_run_id="run-1",
    )
    assert record == {"account_snapshot": snapshot, "account_snapshot_borrowed": True}
    preserved = {"account_snapshot": snapshot, "account_snapshot_borrowed": True}
    reconcile_account_snapshot(
        {"account_snapshot": snapshot, "account_snapshot_borrowed": True}, preserved, {},
        account_snapshot=None, account_snapshot_borrowed=False, source_run_id="run-1",
    )
    assert preserved["account_snapshot"] == snapshot
    assert preserved["account_snapshot_borrowed"] is True


def test_reconcile_account_snapshot_upgrades_legacy_empty_holdings():
    legacy = {"as_of": "2026-10-17T10:00:05+00:00", "equity": 100.0}
    enriched = {**legacy, "holdings_scope": "stocks_only", "holdings": [], "holdings_complete": True}
    for prior_snapshot, current in ((legacy, enriched), (enriched, legacy)):
        record = {}
        reconcile_account_snapshot(
            {"account_snapshot": prior_snapshot}, record, {}, account_snapshot=current,
            account_snapshot_borrowed=False, source_run_id="run-1",
        )
        assert record["account_snapshot"] == enriched
        assert "account_snapshot_borrowed" not in record


def test_reconcile_account_snapshot_authoritative_upgrade_updates_same_run_events():
    borrowed = {"as_of": "2026-10-17T10:00:05+00:00", "equity": 100.0}
    own = {"as_of": "2026-10-17T10:05:05+00:00", "equity": 110.0}
    prior = {"account_snapshot": borrowed, "account_snapshot_borrowed": True}
    record = {}
    events = {
        "same": {"event": {"source_run_id": "run-1"}, "account_snapshot": borrowed,
                 "account_snapshot_borrowed": True},
        "other": {"event": {"source_run_id": "run-2"}, "account_snapshot": borrowed,
                  "account_snapshot_borrowed": True},
    }
    reconcile_account_snapshot(
        prior, record, events, account_snapshot=own, account_snapshot_borrowed=False,
        source_run_id="run-1",
    )
    assert record["account_snapshot"] == own and "account_snapshot_borrowed" not in record
    assert events["same"]["account_snapshot"] == own
    assert "account_snapshot_borrowed" not in events["same"]
    assert events["other"]["account_snapshot"] == borrowed


def test_reconcile_account_snapshot_never_lets_borrowed_data_win_and_conflicts_stay_none():
    own = {"as_of": "2026-10-17T10:00:05+00:00", "equity": 100.0}
    borrowed_new = {"as_of": "2026-10-17T11:00:05+00:00", "equity": 200.0}
    record = {}
    reconcile_account_snapshot(
        {"account_snapshot": own}, record, {}, account_snapshot=borrowed_new,
        account_snapshot_borrowed=True, source_run_id="run-1",
    )
    assert record["account_snapshot"] == own and "account_snapshot_borrowed" not in record
    conflict = {}
    reconcile_account_snapshot(
        {"account_snapshot": own}, conflict, {}, account_snapshot=borrowed_new,
        account_snapshot_borrowed=False, source_run_id="run-1",
    )
    assert conflict["account_snapshot"] is None
    assert "account_snapshot_borrowed" not in conflict


def test_reconcile_account_snapshot_of_two_borrowed_observations_keeps_latest():
    older = {"as_of": "2026-10-17T10:00:05+00:00", "equity": 100.0}
    newer = {"as_of": "2026-10-17T11:00:05+00:00", "equity": 200.0}
    for current, prior_snapshot in ((newer, older), (older, newer)):
        expected = newer
        prior = {"account_snapshot": prior_snapshot, "account_snapshot_borrowed": True}
        record = {}
        events = {"same": {"event": {"source_run_id": "run-1"}, "account_snapshot": prior["account_snapshot"],
                           "account_snapshot_borrowed": True}}
        reconcile_account_snapshot(
            prior, record, events, account_snapshot=current, account_snapshot_borrowed=True,
            source_run_id="run-1",
        )
        assert record["account_snapshot"] == expected
        assert record["account_snapshot_borrowed"] is True
        assert events["same"]["account_snapshot"] == expected


def test_project_archived_reports_end_to_end_with_probe_snapshot_borrowing():
    probe = report("probe-1", dry_run=True, summary={"probe": True})
    probe["probe"] = True
    execution = report(summary={
        "execution_status": "completed",
        "orders_submitted": [{"status": "filled", "broker_order_id": "broker-1"}],
        "notification_digest": {
            "schema_version": "qsl.notification_cycle.v1",
            "dry_run": False,
            "routine": True,
            "order_count": 1,
            "fill_count": None,
        },
    })
    execution["block_reason_hint"] = "synthetic_gate"
    persisted = []
    classified = []

    def extract_snapshot(row, started, now):
        return {"as_of": started.isoformat(), "equity": 100.0} if row.get("probe") else None

    result = project_archived_reports(
        [probe, execution], expected_target=TARGET, platform_id="synthetic",
        opaque_account_uid="acc-synthetic-1", target_id="target-1", now=NOW,
        is_probe_report=lambda row: row.get("probe") is True,
        classify_report=lambda row, summary, execution: classified.append((row, summary, execution)) or classify(row, summary, execution),
        persist_entry=lambda fact, **kwargs: persisted.append((fact, kwargs)) or True,
        extract_snapshot=extract_snapshot,
        extract_block_reason=lambda row: row.get("block_reason_hint"),
        decorate_fact=lambda fact, row: {**fact, "decorated": True},
    )
    assert result == {"status": "projected", "uploaded": True, "runs": 1}
    fact, kwargs = persisted[0]
    assert fact["event_kind"] == "order_submitted" and fact["decorated"] is True
    assert fact["order_execution_digest"] == order_identity_digest(json.dumps(["broker-1"]))
    assert kwargs["account_snapshot"]["equity"] == 100.0
    assert kwargs["account_snapshot_borrowed"] is True
    assert kwargs["block_reason"] == "synthetic_gate"
    assert kwargs["dry_run"] is False and kwargs["control_paused"] is False
    assert classified[0][1] is execution["summary"]
    assert classified[0][2]["errors"] == []


def test_project_archived_reports_marks_clean_paused_archive_as_control_paused():
    paused = report("paused-1", dry_run=True, summary={
        "execution_status": "no_op",
        "no_op_reason": "control_plane_snapshot_only",
        "notification_digest": {
            "schema_version": "qsl.notification_cycle.v1",
            "dry_run": True,
            "routine": False,
            "order_count": None,
            "fill_count": None,
        },
    })
    paused["diagnostics"] = {"runtime_control": {
        "ok": True, "found": True, "trading_enabled": False,
        "observation_role": "snapshot_only", "reason": "control_plane_snapshot_only",
    }}
    persisted = []
    project_archived_reports(
        [paused], expected_target=TARGET, platform_id="synthetic",
        opaque_account_uid="acc-synthetic-1", target_id="target-1", now=NOW,
        classify_report=classify,
        persist_entry=lambda fact, **kwargs: persisted.append((fact, kwargs)) or True,
    )
    fact, kwargs = persisted[0]
    assert fact["event_kind"] == "routine_cycle"
    assert fact["incident_reason"] == "routine_cycle:control_plane_snapshot_only"
    assert fact["order_count"] is None and fact["fill_count"] is None
    assert kwargs["control_paused"] is True


def test_project_archived_reports_unconfirmed_write_raises_and_probe_only_is_empty():
    with pytest.raises(CandidatePersistenceError, match="notification_candidate_write_unconfirmed"):
        project_archived_reports(
            [report()], expected_target=TARGET, platform_id="synthetic",
            opaque_account_uid="acc-synthetic-1", target_id="target-1", now=NOW,
            classify_report=classify, persist_entry=lambda fact, **kwargs: False,
        )
    probe = report("probe-1", dry_run=True)
    probe["probe"] = True
    result = project_archived_reports(
        [probe], expected_target=TARGET, platform_id="synthetic",
        opaque_account_uid="acc-synthetic-1", target_id="target-1", now=NOW,
        is_probe_report=lambda row: row.get("probe") is True,
        classify_report=classify, persist_entry=lambda fact, **kwargs: pytest.fail("probe persisted"),
        extract_snapshot=lambda row, started, now: {"as_of": started.isoformat(), "equity": 1.0},
    )
    assert result == {"status": "projected", "uploaded": False, "runs": 0}


def test_project_archived_reports_does_not_borrow_probe_for_dry_run_only_target():
    target = {**TARGET, "dry_run_only": True}
    probe = report("probe-1", dry_run=True, target=target)
    probe["probe"] = True
    execution = report("run-1", dry_run=True, target=target)
    persisted = []
    project_archived_reports(
        [probe, execution], expected_target=target, platform_id="synthetic",
        opaque_account_uid="acc-synthetic-1", target_id="target-1", now=NOW,
        is_probe_report=lambda row: row.get("probe") is True,
        classify_report=classify,
        persist_entry=lambda fact, **kwargs: persisted.append(kwargs) or True,
        extract_snapshot=lambda row, started, now: (
            {"as_of": started.isoformat(), "equity": 1.0} if row.get("probe") else None
        ),
    )
    assert persisted[0]["account_snapshot"] is None
    assert persisted[0]["account_snapshot_borrowed"] is False


def test_project_archived_reports_invalid_envelope_and_error_summary_merge():
    bad = report()
    bad["schema_version"] = "runtime_report.v2"
    with pytest.raises(ValueError, match="candidate_source_invalid"):
        project_archived_reports(
            [bad], expected_target=TARGET, platform_id="synthetic",
            opaque_account_uid="acc-synthetic-1", target_id="target-1", now=NOW,
            classify_report=classify, persist_entry=lambda fact, **kwargs: True,
        )
    row = report(error_summary={"errors": ["synthetic"]})
    seen = {}
    project_archived_reports(
        [row], expected_target=TARGET, platform_id="synthetic",
        opaque_account_uid="acc-synthetic-1", target_id="target-1", now=NOW,
        classify_report=lambda report_row, summary, execution: seen.update(execution) or "receipt_unacceptable",
        persist_entry=lambda fact, **kwargs: True,
    )
    assert seen["errors"] == ["synthetic"]



def test_validate_archived_report_envelope_rejects_integer_dry_run_only():
    bad = report()
    bad["runtime_target"] = {**TARGET, "dry_run_only": 0}
    with pytest.raises(ValueError, match="candidate_source_invalid"):
        validate_archived_report_envelope(bad, expected_target=TARGET, now=NOW)


def test_merge_candidate_event_record_validates_observations_on_first_write():
    record = {"event": {"event_kind": "routine_cycle", "routine_observation_counts": {"watch": -1}}}
    with pytest.raises(ValueError, match="notification_observation_counts_invalid"):
        merge_candidate_event_record(None, record, dry_run=False, control_paused=False)


def test_reconcile_account_snapshot_upgrades_siblings_even_when_equal_to_prior():
    events = {
        "k1": {"event": {"source_run_id": "run-1"}, "account_snapshot": {"equity": 2}, "account_snapshot_borrowed": True},
        "k2": {"event": {"source_run_id": "run-1"}, "account_snapshot": {"equity": 1}, "account_snapshot_borrowed": True},
    }
    rec = {"event": {"source_run_id": "run-1"}}
    reconcile_account_snapshot(
        events["k1"], rec, events,
        account_snapshot={"equity": 2}, account_snapshot_borrowed=False, source_run_id="run-1",
    )
    assert "account_snapshot_borrowed" not in rec
    assert events["k2"]["account_snapshot"] == {"equity": 2}
    assert "account_snapshot_borrowed" not in events["k2"]


def test_project_archived_reports_preserves_summary_errors_and_picks_newer_probe_without_as_of():
    older_probe = report(run_id="probe-1", dry_run=True, started_at="2026-10-17T08:00:00+00:00", diagnostics={"probe": True})
    newer_probe = report(run_id="probe-2", dry_run=True, started_at="2026-10-17T10:00:00+00:00", diagnostics={"probe": True})
    exec_row = report(
        run_id="exec-1", errors=[],
        summary={"execution_status": "no_action", "no_op_reason": "no_signal", "errors": ["summary_err"],
                 "notification_digest": {"schema_version": "qsl.notification_cycle.v1", "dry_run": False, "routine": True, "order_count": 0, "fill_count": 0}},
    )
    persisted = []
    project_archived_reports(
        [older_probe, newer_probe, exec_row],
        expected_target=TARGET, platform_id="synthetic",
        opaque_account_uid="acc-synthetic-1", target_id="target-1", now=NOW,
        is_probe_report=lambda r: bool((r.get("diagnostics") or {}).get("probe")),
        extract_snapshot=lambda r, stamp, now: {"equity": 200 if r["run_id"] == "probe-2" else 100} if (r.get("diagnostics") or {}).get("probe") else None,
        classify_report=classify,
        persist_entry=lambda fact, **kwargs: persisted.append((fact, kwargs)) or True,
    )
    assert persisted[0][0]["event_kind"] == "real_error"
    assert persisted[0][1]["account_snapshot"] == {"equity": 200}



def test_project_archived_reports_empty_own_snapshot_marks_borrowed_and_threads_order_keys():
    probe = report(run_id="probe-1", dry_run=True, diagnostics={"probe": True})
    exec_row = report(
        run_id="exec-1",
        summary={
            "execution_status": "completed",
            "broker_orders": [{"broker_order_id": "b-9", "status": "filled"}],
            "notification_digest": {
                "schema_version": "qsl.notification_cycle.v1",
                "dry_run": False, "routine": True, "order_count": 1, "fill_count": 1,
            },
        },
    )
    persisted = []
    project_archived_reports(
        [probe, exec_row],
        expected_target=TARGET, platform_id="synthetic",
        opaque_account_uid="acc-synthetic-1", target_id="target-1", now=NOW,
        is_probe_report=lambda r: bool((r.get("diagnostics") or {}).get("probe")),
        extract_snapshot=lambda r, stamp, now: {"equity": 500} if (r.get("diagnostics") or {}).get("probe") else {},
        classify_report=lambda r, s, e: "order_submitted",
        persist_entry=lambda fact, **kw: persisted.append((fact, kw)) or True,
        order_keys=("broker_orders",),
    )
    assert persisted[0][1]["account_snapshot"] == {"equity": 500}
    assert persisted[0][1]["account_snapshot_borrowed"] is True
    assert persisted[0][0]["order_execution_digest"] == order_identity_digest(json.dumps(["b-9"]))
