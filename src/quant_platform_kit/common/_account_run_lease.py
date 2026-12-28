"""Non-expiring exclusion for one physical account across service revisions.

Acquire once before observing the account and pass the returned Lease to every
submission session in the run. Release only after all work has stopped.
Callers that prove the old holder cannot submit to the broker may take over
the exact held lease, then must fence conditional state before resuming work.
For a stale release, the Owner must verify termination and reconcile the
account before pinning the release.
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import asdict, dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from ._execution_state_submission_models import AccountSubmissionError, _submission_digest, _submission_text
from ._execution_state_writer_identity import _check_pinned
from .account_domain import _time
from .jsonio import strict_json_loads, utc_now_iso


class LeaseHeldError(AccountSubmissionError):
    def __init__(self, record: dict[str, Any], version: str) -> None:
        super().__init__("account run lease already held")
        self.record = record
        self.version = version


class LeaseJournalAdvancedError(AccountSubmissionError):
    """The approved reconciliation no longer covers the journal. Owner review is required."""


@dataclass(frozen=True)
class LeaseHolder:
    service: str
    revision: str
    instance: str

    def __post_init__(self) -> None:
        for value in (self.service, self.revision, self.instance):
            _submission_text(value)


@dataclass(frozen=True)
class Lease:
    manager: AccountRunLease
    run_id: str
    version: str
    reconciled_head_sha256: str | None = None

    @cached_property
    def _first_held_head(self) -> str:
        # Only the first check precedes this run's own journal writes.
        return self.manager._journal_head()


def _require_reconciled_head(expected: str, actual: str) -> None:
    if actual != expected:
        raise LeaseJournalAdvancedError("account journal changed after stale release, Owner review required")


def lease_uri(store: Any, account_root: str) -> str:
    if store.cloud_prefix_uri:
        return store._cloud_uri_for_namespace(account_root, "account_run_lease")
    return str(Path(str(store.local_dir)).expanduser().resolve() / "account_run_lease" / f"{account_root}.json")


def _validate_record(record: Any, account: str) -> None:
    if not isinstance(record, dict) or record.get("account") != account:
        raise ValueError("wrong lease account")
    if not re.fullmatch("[0-9a-f]{32}", record["run_id"]):
        raise ValueError("invalid lease run id")
    fields = {"account", "state", "run_id"}
    if record["state"] == "released":
        if "reconciled_head_sha256" in record:
            _submission_digest(record["reconciled_head_sha256"])
            fields.add("reconciled_head_sha256")
        if set(record) != fields:
            raise ValueError("invalid released lease")
        return
    if record["state"] != "held" or set(record) != fields | {"holder", "purpose", "acquired_at"}:
        raise ValueError("invalid lease state")
    LeaseHolder(**record["holder"])
    _submission_text(record["purpose"])
    _time(record["acquired_at"])


@dataclass(frozen=True)
class AccountRunLease:
    """Use the account journal's store and stable broker/account root.

    The journal session supplies the read-only reconciliation view. Its object
    provider must implement VersionedObjectStore (local provider in tests).
    """

    journal: Any  # AccountSubmissionSession; typed loosely to avoid an import cycle
    holder: LeaseHolder

    @property
    def uri(self) -> str:
        return lease_uri(self.journal.store, self.journal.account_root)

    @cached_property
    def _objects(self) -> Any:
        return self.journal.store._object_store()

    def _read(self) -> tuple[dict[str, Any], str]:
        try:
            text, version = self._objects.read_text_versioned(self.uri)
            record = strict_json_loads(text)
            _validate_record(record, self.journal.account_root)
            if not isinstance(version, str) or not version.strip():
                raise ValueError("missing lease version")
            return record, version
        except Exception as exc:
            raise AccountSubmissionError("account run lease unreadable or invalid") from exc

    def _write(self, record: dict[str, Any], version: str | None) -> None:
        text = json.dumps(record, sort_keys=True)
        try:
            if version is None:
                written = self._objects.create_text(self.uri, text, "application/json")
            else:
                written = self._objects.write_text_if_version(self.uri, text, version, "application/json")
        except Exception as exc:
            raise AccountSubmissionError("account run lease write unconfirmed") from exc
        if written is not True:
            raise AccountSubmissionError("account run lease write conflict")

    def _journal_head(self) -> str:
        state = self.journal.read_state()
        if self._objects.exists(str(self.journal._location(state["generation"] + 1))):
            raise LeaseJournalAdvancedError("account journal listing incomplete, Owner review required")
        return state["head_sha256"]

    def acquire(self, purpose: str) -> Lease:
        version = None
        reconciled_head = None
        if self._objects.exists(self.uri):
            previous, version = self._read()
            if previous["state"] != "released":
                raise LeaseHeldError(previous, version)
            reconciled_head = previous.get("reconciled_head_sha256")
            if reconciled_head is not None:
                _require_reconciled_head(reconciled_head, self._journal_head())
        run_id, acquired_version = self._write_held(purpose, version)
        return Lease(self, run_id, acquired_version, reconciled_head)

    def take_over(self, version: str, run_id: str, purpose: str) -> Lease:
        """Take over only after the caller proves the old holder cannot submit orders."""
        previous, current_version = self._read()
        if previous["state"] != "held" or previous["run_id"] != run_id or current_version != version:
            raise AccountSubmissionError("account run lease changed before takeover")
        new_run_id, acquired_version = self._write_held(purpose, version)
        return Lease(self, new_run_id, acquired_version, self._journal_head())

    def _write_held(self, purpose: str, version: str | None) -> tuple[str, str]:
        record = {
            "account": self.journal.account_root, "state": "held", "run_id": secrets.token_hex(16),
            "holder": asdict(self.holder), "purpose": _submission_text(purpose), "acquired_at": utc_now_iso(),
        }
        self._write(record, version)
        current, acquired_version = self._read()
        if current != record:
            raise AccountSubmissionError("account run lease acquisition unconfirmed")
        return record["run_id"], acquired_version

    def assert_held(self, lease: Lease) -> None:
        record, version = self._read()
        if (lease.manager is not self or record["state"] != "held" or record["run_id"] != lease.run_id
                or version != lease.version or record["holder"] != asdict(self.holder)):
            raise AccountSubmissionError("account run lease not held")
        # An old create can land after acquisition but before our first write.
        if lease.reconciled_head_sha256 is not None:
            _require_reconciled_head(lease.reconciled_head_sha256, lease._first_held_head)

    def _release(self, run_id: str, version: str, reconciled_head: str | None = None) -> None:
        record = {"account": self.journal.account_root, "state": "released", "run_id": run_id}
        if reconciled_head is not None:
            record["reconciled_head_sha256"] = reconciled_head
        self._write(record, version)

    def release(self, lease: Lease) -> None:
        self.assert_held(lease)
        self._release(lease.run_id, lease.version)

    def release_stale(self, approval_json: str, pinned_digest: str) -> None:
        """Apply a pinned account-lease-release.v1 for this exact run and journal head.

        Break-glass only: the Owner asserts old_revision_deleted (no instance of the stale
        holder can run). A paused-but-alive holder is outside this release's contract.
        """
        try:
            _check_pinned(approval_json, pinned_digest)
            approval = strict_json_loads(approval_json)
            _time(approval["released_by_owner_at"])
            record, version = self._read()
            if record["state"] != "held":
                raise ValueError("no stale holder")
            if approval != {
                "schema_version": "account-lease-release.v1", "account": self.journal.account_root,
                "stale_run_id": record["run_id"], "stale_holder": record["holder"], "lease_version": version,
                "reconciled_head_sha256": self._journal_head(), "released_by_owner_at": approval["released_by_owner_at"],
                # Break-glass precondition: the stale holder's revision is deleted and has no
                # instances, so no paused process can resume and write after the release.
                "old_revision_deleted": True,
            }:
                raise ValueError("approval does not match the lease and reconciled journal")
        except Exception as exc:
            raise AccountSubmissionError("account lease release approval is not verifiable") from exc
        self._release(approval["stale_run_id"], version, approval["reconciled_head_sha256"])
