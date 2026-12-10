"""Broker-agnostic canonical archived-report backfill helpers.

No broker, transport, or storage IO lives here. Broker adapters inject report
classification, snapshot extraction, fact decoration, and persistence, so the
skeleton can be reused without copying the archive pipeline.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from quant_platform_kit.common.runtime_control_client import is_control_plane_paused_report
from quant_platform_kit.notifications.unified_classifier import build_archived_incident_reason
from quant_platform_kit.notifications.unified_contract import (
    CandidatePersistenceError,
    NotificationEvent,
    order_identity_digest,
)

_REQUIRED_TARGET_KEYS = (
    "platform_id",
    "strategy_profile",
    "service_name",
    "account_scope",
    "account_selector",
    "deployment_selector",
    "dry_run_only",
)
_ALLOWED_REPORT_STATUSES = frozenset(
    {"ok", "completed", "success", "error", "aborted", "failed", "skipped"}
)
_ALLOWED_OBSERVATION_ROUTES = frozenset(
    {"watch", "opportunity_watch", "panic_reversal", "taco_rebound"}
)
_ORDER_IDENTITY_KEYS = ("broker_order_id", "permId", "orderId", "order_id", "execution_id")
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
_EMPTY_STOCK_SPEC = {"holdings_scope": "stocks_only", "holdings": [], "holdings_complete": True}


def validate_runtime_target(target: Mapping[str, Any], *, require_live_only: bool = False) -> None:
    """Validate the protected runtime target shape used by archive projection."""
    if not isinstance(target, Mapping) or any(key not in target for key in _REQUIRED_TARGET_KEYS):
        raise ValueError("candidate_target_invalid")
    if type(target["dry_run_only"]) is not bool:
        raise ValueError("candidate_target_invalid")
    if any(
        not isinstance(target[key], str) or not target[key].strip()
        for key in _REQUIRED_TARGET_KEYS
        if key not in {"account_selector", "dry_run_only"}
    ):
        raise ValueError("candidate_target_invalid")
    selector = target["account_selector"]
    if (not isinstance(selector, list) or not selector
            or any(not isinstance(value, str) or not value.strip() for value in selector)):
        raise ValueError("candidate_target_invalid")
    if require_live_only and target["dry_run_only"] is not False:
        raise ValueError("candidate_target_invalid")


def validate_archived_report_envelope(
    report: Mapping[str, Any],
    *,
    expected_target: Mapping[str, Any],
    now: datetime,
    allowed_platforms: Collection[str] | None = None,
    max_age_hours: int = 36,
) -> datetime:
    """Validate an archived report envelope and return its aware start time."""
    try:
        validate_runtime_target(expected_target)
    except ValueError:
        raise ValueError("candidate_source_invalid") from None
    platforms = (
        {expected_target["platform_id"]}
        if allowed_platforms is None
        else set(allowed_platforms)
    )
    if (
        not isinstance(report, Mapping)
        or report.get("schema_version") != "runtime_report.v1"
        or type(report.get("dry_run")) is not bool
        or report.get("platform") not in platforms
        or report.get("strategy_profile") != expected_target["strategy_profile"]
        or report.get("service_name") != expected_target["service_name"]
        or not isinstance(report.get("run_id"), str)
        or not report["run_id"]
        or report.get("status") not in _ALLOWED_REPORT_STATUSES
        or (expected_target["dry_run_only"] is True and report.get("dry_run") is False)
    ):
        raise ValueError("candidate_source_invalid")
    source_target = report.get("runtime_target")
    if (
        not isinstance(source_target, Mapping)
        or type(source_target.get("dry_run_only")) is not bool
        or any(source_target.get(key) != expected_target[key] for key in _REQUIRED_TARGET_KEYS)
    ):
        raise ValueError("candidate_source_invalid")
    try:
        stamp = datetime.fromisoformat(str(report.get("started_at", "")).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("candidate_source_invalid")
        age = now - stamp
    except (TypeError, ValueError, AttributeError, OverflowError):
        raise ValueError("candidate_source_invalid") from None
    if not timedelta(0) <= age <= timedelta(hours=max_age_hours):
        raise ValueError("candidate_source_invalid")
    return stamp


def extract_order_execution_digest(
    summary: Mapping[str, Any], *, valid_facts: bool = False,
    facts: Mapping[str, Any] | None = None,
    order_keys: tuple[str, ...] = ("orders_submitted", "option_orders_submitted"),
) -> str | None:
    """Return a sorted broker-order identity digest, or a validated stored one."""
    orders: list[Any] = []
    for key in order_keys:
        values = summary.get(key)
        if isinstance(values, (list, tuple)):
            orders.extend(values)
    identities: list[str] = []
    for order in orders:
        if not isinstance(order, Mapping):
            identities = [""]
            break
        identity = next(
            (order.get(key) for key in _ORDER_IDENTITY_KEYS if order.get(key) is not None),
            None,
        )
        identities.append(str(identity) if identity is not None else "")
    if identities and all(identities):
        return order_identity_digest(json.dumps(sorted(identities)))
    if valid_facts:
        source = facts if facts is not None else summary.get("notification_digest")
        digest = source.get("order_execution_digest") if isinstance(source, Mapping) else None
        if isinstance(digest, str) and _HEX_DIGEST.fullmatch(digest):
            return digest
    return None


def _default_merge_observations(left: Any, right: Any) -> dict[str, int | None]:
    """Merge known routine observation maps without losing a category conflict."""
    for value in (left, right):
        if (not isinstance(value, Mapping) or not set(value).issubset(_ALLOWED_OBSERVATION_ROUTES)
                or any(count is not None and (type(count) is not int or count < 0)
                       for count in value.values())):
            raise ValueError("notification_observation_counts_invalid")
    result: dict[str, int | None] = {}
    for key in left.keys() | right.keys():
        before, after = left.get(key, 0), right.get(key, 0)
        result[key] = before if before is not None and before == after else None
    return result


def merge_candidate_event_record(
    prior: Mapping[str, Any] | None, record: dict[str, Any], *, dry_run: bool, control_paused: bool,
    merge_observations: Callable[[Any, Any], Any] | None = None,
    merge_settlement: Callable[[Mapping[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    block_reason: Any = None,
) -> dict[str, Any]:
    """Merge evidence by dedupe key; a mismatch keeps the prior record and conflict."""
    merge = merge_observations or _default_merge_observations
    if prior is None:
        new_event = record.get("event")
        if isinstance(new_event, Mapping) and new_event.get("routine_observation_counts") is not None:
            obs = new_event["routine_observation_counts"]
            normalized = dict(new_event)
            normalized["routine_observation_counts"] = merge(obs, obs)
            return {**record, "event": normalized}
        return {**record}
    if merge_settlement is not None:
        return merge_settlement(prior, record)

    count_fields = ("order_count", "fill_count")

    def comparable(value: Mapping[str, Any]) -> dict[str, Any]:
        event = value.get("event") or {}
        return {key: item for key, item in event.items()
                if key not in ("occurred_at", "routine_observation_counts", *count_fields)}

    if (comparable(prior) != comparable(record) or prior.get("dry_run") != dry_run
            or bool(prior.get("control_paused")) != bool(control_paused)):
        return {**prior, "conflict": True}

    merged = dict(prior.get("event") or {})
    new_event = record.get("event") or {}
    conflict = prior.get("conflict") is True
    for field in count_fields:
        before, after = merged.get(field), new_event.get(field)
        conflict = conflict or (before is not None and after is not None and before != after)
        if before is None:
            merged[field] = after

    old_observations = merged.get("routine_observation_counts")
    new_observations = new_event.get("routine_observation_counts")
    if old_observations is not None and new_observations is not None:
        merged["routine_observation_counts"] = merge(old_observations, new_observations)
    elif new_observations is not None:
        merged["routine_observation_counts"] = merge(new_observations, new_observations)
    result = {**prior, "event": merged}
    if conflict: result["conflict"] = True
    if block_reason: result["block_reason"] = block_reason
    return result


def _snapshot_as_of(snapshot: Mapping[str, Any]) -> datetime | None:
    raw = snapshot.get("as_of") if isinstance(snapshot, Mapping) else None
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def reconcile_account_snapshot(  # noqa: C901 - branch order is the merge contract
    prior: Mapping[str, Any] | None, record: dict[str, Any], events: dict[str, Any], *,
    account_snapshot: dict[str, Any] | None, account_snapshot_borrowed: bool,
    source_run_id: str | None,
    snapshot_as_of_fn: Callable[[Mapping[str, Any]], datetime | None] | None = None,
    empty_stock_spec: Mapping[str, Any] | None = None,
) -> None:
    """Upgrade borrowed data to authoritative data; differing authoritative snapshots conflict."""
    as_of = snapshot_as_of_fn or _snapshot_as_of
    empty_stock = dict(empty_stock_spec) if empty_stock_spec is not None else dict(_EMPTY_STOCK_SPEC)
    prior_map = prior if isinstance(prior, Mapping) else {}
    prior_has_snapshot = "account_snapshot" in prior_map
    prior_snapshot = prior_map.get("account_snapshot")
    prior_borrowed = bool(prior_map.get("account_snapshot_borrowed"))

    if account_snapshot is None:
        if prior_has_snapshot:
            record["account_snapshot"] = prior_snapshot
            if prior_borrowed and prior_snapshot is not None:
                record["account_snapshot_borrowed"] = True
            else:
                record.pop("account_snapshot_borrowed", None)
        return

    previous_snapshot = prior_snapshot
    if isinstance(previous_snapshot, dict):
        for enriched, legacy in (
            (account_snapshot, previous_snapshot),
            (previous_snapshot, account_snapshot),
        ):
            # The old archive projection dropped this explicit empty list.
            if (isinstance(enriched, dict) and isinstance(legacy, dict)
                    and all(enriched.get(key) == value for key, value in empty_stock.items())
                    and legacy == {key: value for key, value in enriched.items()
                                   if key not in empty_stock}):
                previous_snapshot = account_snapshot = enriched
                break

    if not prior_has_snapshot:
        record["account_snapshot"] = account_snapshot
        if account_snapshot_borrowed:
            record["account_snapshot_borrowed"] = True
        else:
            record.pop("account_snapshot_borrowed", None)
    elif previous_snapshot is None:
        # Preserve an already-recorded authoritative snapshot conflict.
        record["account_snapshot"] = None
        record.pop("account_snapshot_borrowed", None)
    elif previous_snapshot == account_snapshot:
        record["account_snapshot"] = account_snapshot
        if prior_borrowed and account_snapshot_borrowed:
            record["account_snapshot_borrowed"] = True
        else:
            record.pop("account_snapshot_borrowed", None)
            if not account_snapshot_borrowed:
                for key_id, entry in list(events.items()):
                    if (isinstance(entry, dict) and entry.get("account_snapshot_borrowed") is True
                            and (entry.get("event") or {}).get("source_run_id") == source_run_id):
                        updated = {**entry, "account_snapshot": account_snapshot}
                        updated.pop("account_snapshot_borrowed", None)
                        events[key_id] = updated
    elif prior_borrowed and not account_snapshot_borrowed:
        record["account_snapshot"] = account_snapshot
        record.pop("account_snapshot_borrowed", None)
        for key_id, entry in list(events.items()):
            if (isinstance(entry, dict) and entry.get("account_snapshot_borrowed") is True
                    and (entry.get("event") or {}).get("source_run_id") == source_run_id):
                updated = {**entry, "account_snapshot": account_snapshot}
                updated.pop("account_snapshot_borrowed", None)
                events[key_id] = updated
    elif not prior_borrowed and account_snapshot_borrowed:
        record["account_snapshot"] = previous_snapshot
        record.pop("account_snapshot_borrowed", None)
    elif prior_borrowed and account_snapshot_borrowed:
        previous_stamp = as_of(previous_snapshot)
        current_stamp = as_of(account_snapshot)
        chosen = (account_snapshot if previous_stamp is None
                  or (current_stamp is not None and current_stamp >= previous_stamp)
                  else previous_snapshot)
        record["account_snapshot"] = chosen
        record["account_snapshot_borrowed"] = True
        for key_id, entry in list(events.items()):
            if (isinstance(entry, dict) and entry.get("account_snapshot_borrowed") is True
                    and (entry.get("event") or {}).get("source_run_id") == source_run_id):
                events[key_id] = {**entry, "account_snapshot": chosen}
    else:
        record["account_snapshot"] = None
        record.pop("account_snapshot_borrowed", None)


def project_archived_reports(
    reports: Sequence[Mapping[str, Any]], *, expected_target: Mapping[str, Any],
    platform_id: str, opaque_account_uid: str | None, target_id: str | None, now: datetime,
    allowed_platforms: Collection[str] | None = None,
    is_probe_report: Callable[[Mapping[str, Any]], bool] | None = None,
    classify_report: Callable[[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]], str],
    persist_entry: Callable[..., bool],
    extract_snapshot: Callable[..., dict[str, Any] | None] | None = None,
    extract_block_reason: Callable[[Mapping[str, Any]], Any] | None = None,
    decorate_fact: Callable[[dict[str, Any], Mapping[str, Any]], dict[str, Any]] | None = None,
    snapshot_as_of_fn: Callable[[Mapping[str, Any]], datetime | None] | None = None,
    order_keys: tuple[str, ...] = ("orders_submitted", "option_orders_submitted"),
) -> dict[str, Any]:
    """Project archived reports; broker callbacks classify, extract, decorate, and persist."""
    validate_runtime_target(expected_target)
    probe_reports: list[tuple[Mapping[str, Any], datetime]] = []
    exec_reports: list[tuple[Mapping[str, Any], datetime]] = []
    for report in reports:
        stamp = validate_archived_report_envelope(
            report, expected_target=expected_target, now=now, allowed_platforms=allowed_platforms)
        if is_probe_report is not None and is_probe_report(report):
            probe_reports.append((report, stamp))
        else:
            exec_reports.append((report, stamp))

    as_of = snapshot_as_of_fn or _snapshot_as_of
    probe_snapshot: dict[str, Any] | None = None
    probe_snapshot_stamp: datetime | None = None
    if expected_target.get("dry_run_only") is not True and extract_snapshot is not None:
        for report, stamp in probe_reports:
            snapshot = extract_snapshot(report, stamp, now)
            if snapshot:
                cand_stamp = as_of(snapshot) or stamp
                if probe_snapshot is None or probe_snapshot_stamp is None or cand_stamp > probe_snapshot_stamp:
                    probe_snapshot = snapshot
                    probe_snapshot_stamp = cand_stamp

    for report, stamp in exec_reports:
        raw_summary = report.get("summary")
        summary = raw_summary if isinstance(raw_summary, Mapping) else {}
        raw_facts = summary.get("notification_digest")
        facts = raw_facts if isinstance(raw_facts, Mapping) else {}
        raw_errors = report.get("error_summary")
        error_summary = raw_errors if isinstance(raw_errors, Mapping) else {}
        execution = {
            **summary,
            "errors": error_summary.get("errors") or summary.get("errors") or report.get("errors"),
        }
        kind = classify_report(report, summary, execution)
        valid_facts = (facts.get("schema_version") == "qsl.notification_cycle.v1"
                       and facts.get("dry_run") is report["dry_run"])
        digest = (extract_order_execution_digest(
            summary, valid_facts=valid_facts, facts=facts, order_keys=order_keys)
            if kind in {"order_submitted", "fill"} else None)
        event = NotificationEvent(
            kind, stamp, platform_id=platform_id, opaque_account_uid=opaque_account_uid,
            target_id=target_id, strategy_profile=expected_target["strategy_profile"],
            source_run_id=report["run_id"], incident_reason=build_archived_incident_reason(kind, summary),
            order_execution_digest=digest,
            order_count=facts.get("order_count") if valid_facts and not report["dry_run"] else None,
            fill_count=facts.get("fill_count") if valid_facts and not report["dry_run"] else None,
        )
        block_reason = extract_block_reason(report) if extract_block_reason is not None else None
        raw_own = extract_snapshot(report, stamp, now) if extract_snapshot is not None else None
        own_snapshot = raw_own if raw_own else None
        snapshot = own_snapshot if own_snapshot is not None else probe_snapshot
        borrowed = own_snapshot is None and snapshot is not None
        archived_paused = is_control_plane_paused_report(report) and kind == "routine_cycle"
        fact = event.to_candidate()
        if decorate_fact is not None:
            fact = decorate_fact(fact, report)
        persisted = persist_entry(
            fact, actually_ran=True, dry_run=report["dry_run"], control_paused=archived_paused,
            block_reason=block_reason, account_snapshot=snapshot,
            account_snapshot_borrowed=borrowed,
        )
        if persisted is not True:
            raise CandidatePersistenceError("notification_candidate_write_unconfirmed")
    return {"status": "projected", "uploaded": bool(exec_reports), "runs": len(exec_reports)}
