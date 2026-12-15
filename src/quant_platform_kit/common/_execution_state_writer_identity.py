"""Stable deployment writer identity for the cloud account writer ownership.

Opt-in. By default the cloud ownership object binds one random process token
plus the PID, is created once and never taken over; that contract is unchanged.
A session given a :class:`DeploymentWriterIdentity` instead binds the ownership
object to a configured deployment principal, so any process presenting the same
identity is the writer. A restart of the same generation recovers only the
write authority and the settlement ability. It never revives a grant: grants
live in the memory of the session object that reserved them, and dispatch still
re-reads the journal and the ownership object before every broker call.

PRECONDITION OUTSIDE THIS MODULE (PR-9b): the deployment must guarantee that at
most one process per physical account writes at a time. A rolling-deploy
overlap, a parallel job or a paused old process that resumes is NOT excluded
here; the ownership object proves the principal, not that only one process
holds it. Per-document CAS cannot close the window around a broker call.

A generation change is refused unless an explicit Owner-approved handover
record is applied with a version-conditional overwrite bound to the old
ownership version (never delete and recreate).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from ._execution_state_submission_models import AccountSubmissionError
from .jsonio import strict_json_loads

# The execution-state session. Typed as Any to avoid an import cycle with the
# session module, which imports this one.
AccountSubmissionSession = Any

_PROCESS_KIND = "WRITER_OWNERSHIP"
_DEPLOYMENT_KIND = "DEPLOYMENT_WRITER_OWNERSHIP"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_UNRESOLVED = frozenset({"PREPARED", "UNKNOWN", "KNOWN_PENDING"})


def _part(name: str, value: object) -> str:
    if not isinstance(value, str) or not _PART.fullmatch(value):
        raise AccountSubmissionError(f"invalid writer identity {name}")
    return value


@dataclass(frozen=True)
class DeploymentWriterIdentity:
    """Validated, immutable account namespace + service name + generation."""

    account_namespace: str
    service_name: str
    generation: str

    def __post_init__(self) -> None:
        for name in ("account_namespace", "service_name", "generation"):
            _part(name, getattr(self, name))

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> DeploymentWriterIdentity:
        """Build from protected configuration; unknown or missing keys fail closed."""
        names = ("account_namespace", "service_name", "generation")
        if not isinstance(config, Mapping) or set(config) != set(names):
            raise AccountSubmissionError("writer identity config requires exactly " + ", ".join(names))
        return cls(**{name: config[name] for name in names})

    def as_dict(self) -> dict[str, str]:
        return {"account_namespace": self.account_namespace,
                "service_name": self.service_name, "generation": self.generation}


_APPROVAL_SCHEMA = "writer-handover.v1"
_APPROVAL_FIELDS = {
    "schema_version", "account_root", "old_identity", "new_identity", "old_version",
    "reconciled_head_sha256", "old_principal_stopped", "account_reconciled",
    "approved_by", "approval_ref",
}


def writer_handover_digest(approval_json: str) -> str:
    """SHA-256 of the canonical Owner approval; pin it in protected configuration."""
    canonical = json.dumps(strict_json_loads(approval_json), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class WriterHandoverApproval:
    """Owner-approved generation change, verified against a pinned digest.

    It binds the physical account (``account_root``), the full old and target
    identities, the old ownership version and the journal head the Owner
    reconciled against. ``old_identity`` is None only for legacy process-token
    ownership. There is no automated recovery for a lost ownership object:
    the session fails closed (manual break-glass, see the PR notes).
    """

    account_root: str
    old_identity: DeploymentWriterIdentity | None
    new_identity: DeploymentWriterIdentity
    old_version: str
    reconciled_head_sha256: str


def _identity_or_none(value: object) -> DeploymentWriterIdentity | None:
    return None if value is None else DeploymentWriterIdentity.from_config(value)  # type: ignore[arg-type]


def _check_pinned(approval_json: str, pinned_digest: str) -> None:
    if (not isinstance(pinned_digest, str) or not _HEX64.fullmatch(pinned_digest)
            or not hmac.compare_digest(writer_handover_digest(approval_json), pinned_digest)):
        raise ValueError("approval digest is not the pinned digest")


def _check_approval_fields(data: Any) -> None:
    if not isinstance(data, dict) or set(data) != _APPROVAL_FIELDS or data["schema_version"] != _APPROVAL_SCHEMA:
        raise ValueError("approval fields")
    for key in ("account_root", "old_version", "approved_by", "approval_ref"):
        if not isinstance(data[key], str) or not data[key].strip():
            raise ValueError(key)


def _check_attestations(data: Mapping[str, Any]) -> None:
    if data["old_principal_stopped"] is not True or data["account_reconciled"] is not True:
        raise ValueError("stopped/reconciled attestation")
    head = data["reconciled_head_sha256"]
    if not isinstance(head, str) or not _HEX64.fullmatch(head):
        raise ValueError("reconciled head")


def verify_handover_approval(approval_json: str, pinned_digest: str) -> WriterHandoverApproval:
    """Accept only an approval whose digest equals the pinned one; refuse anything unverifiable."""
    try:
        _check_pinned(approval_json, pinned_digest)
        data = strict_json_loads(approval_json)
        _check_approval_fields(data)
        _check_attestations(data)
        return WriterHandoverApproval(
            data["account_root"], _identity_or_none(data["old_identity"]),
            DeploymentWriterIdentity.from_config(data["new_identity"]),
            data["old_version"], data["reconciled_head_sha256"])
    except AccountSubmissionError:
        raise
    except Exception as exc:
        raise AccountSubmissionError("handover approval is not verifiable") from exc


def process_payload(token: str) -> str:
    """Legacy process ownership payload, byte-identical to the original contract."""
    return json.dumps({"kind": _PROCESS_KIND, "token": token})


def deployment_payload(identity: DeploymentWriterIdentity, handover: Mapping[str, Any] | None = None) -> str:
    document: dict[str, Any] = {"kind": _DEPLOYMENT_KIND, "deployment": identity.as_dict()}
    if handover is not None:
        document["handover"] = dict(handover)
    return json.dumps(document, sort_keys=True)


def _holds(text: str, identity: DeploymentWriterIdentity | None) -> bool:
    """True if ``text`` is deployment ownership for ``identity`` (None: legacy ownership)."""
    document = json.loads(text)
    if identity is None:
        return isinstance(document, dict) and document.get("kind") == _PROCESS_KIND
    return (isinstance(document, dict) and document.get("kind") == _DEPLOYMENT_KIND
            and document.get("deployment") == identity.as_dict())


@contextmanager
def cloud_writer_guard(session: AccountSubmissionSession, process_token: str) -> Iterator[Callable[[], None]]:
    """Confirm cloud ownership and bind a deployment session to its first verified version."""
    identity = session._deployment_identity
    location = session.store._cloud_uri_for_namespace(session.account_root, "account_writer_ownership")
    payload = process_payload(process_token) if identity is None else deployment_payload(identity)

    def confirm_writer():
        try:
            known = (location, payload)
            if identity is not None:
                text, version = objects.read_text_versioned(location)
                if not isinstance(version, str) or not version or not _holds(text, identity):
                    raise ValueError("different deployment writer or missing version")
                known = (location, payload, version)
            if session._writer_identity is not None and session._writer_identity != known:
                raise ValueError("writer identity or version changed")
            if identity is None and objects.read_text(location) != payload:
                raise ValueError("different writer")
            if session._writer_identity is None:
                object.__setattr__(session, "_writer_identity", known)
        except Exception as exc:
            object.__setattr__(session, "_failed", True)
            raise AccountSubmissionError("exclusive account writer identity lost or unknown") from exc

    try:
        objects: Any = session.store._object_store()
        if identity is None and session._writer_identity is None:
            created = objects.create_text(location, payload, "application/json")
            if created is not True and created is not False:
                raise ValueError("unknown create result")
        confirm_writer()
    except Exception as exc:
        object.__setattr__(session, "_failed", True)
        raise AccountSubmissionError("exclusive account writer not established") from exc
    yield confirm_writer
    confirm_writer()


def initialize_writer_ownership(session: AccountSubmissionSession) -> None:
    """One-time, create-only ownership for a stable identity (Owner ops tooling).

    Never called from reserve or dispatch. Refuses if an ownership object
    already exists; any uncertain outcome latches the session failed.
    """
    identity = session._deployment_identity
    if identity is None or not session.store.cloud_prefix_uri:
        raise AccountSubmissionError("initialisation requires a deployment identity and a cloud store")
    location = session.store._cloud_uri_for_namespace(session.account_root, "account_writer_ownership")
    try:
        objects = session.store._object_store()
        created = objects.create_text(location, deployment_payload(identity), "application/json")
        if created is not True and created is not False:
            raise ValueError("unknown create result")
        if created is False:
            raise AccountSubmissionError("writer ownership already initialised")
        if not _holds(objects.read_text(location), identity):
            raise ValueError("initialisation read-back mismatch")
    except AccountSubmissionError:
        raise
    except Exception as exc:
        object.__setattr__(session, "_failed", True)
        raise AccountSubmissionError("writer ownership initialisation not confirmed") from exc


def _refuse(session: AccountSubmissionSession, message: str, *, uncertain: bool = False) -> AccountSubmissionError:
    if uncertain:
        object.__setattr__(session, "_failed", True)
    return AccountSubmissionError(message)


def _check_approval(session: AccountSubmissionSession, approval: WriterHandoverApproval) -> None:
    new, old = session._deployment_identity, approval.old_identity
    if new is None:
        raise AccountSubmissionError("handover requires a session with a deployment writer identity")
    if approval.account_root != session.account_root or approval.new_identity != new:
        raise AccountSubmissionError("handover approval is bound to another account or target identity")
    if old == new or (old is not None and (old.account_namespace, old.service_name)
                      != (new.account_namespace, new.service_name)):
        raise AccountSubmissionError("handover must change only the deployment generation")


def _versioned_store(session: AccountSubmissionSession, approval: WriterHandoverApproval) -> Any:
    """Return the ObjectStore after the journal and capability gates; refuse otherwise."""
    if not session.store.cloud_prefix_uri:
        raise AccountSubmissionError("writer handover applies to cloud ownership only")
    if session._failed:
        raise AccountSubmissionError("session persistence uncertain")
    objects: Any = session.store._object_store()
    try:
        state = session.read_state()
        # The listing may be stale: the next sequence must not exist either.
        if objects.exists(str(session._location(state["generation"] + 1))):
            raise AccountSubmissionError("handover refused: journal listing incomplete")
    except AccountSubmissionError:
        raise
    except Exception as exc:
        raise AccountSubmissionError("handover refused: journal completeness unconfirmed") from exc
    if any(item["certainty"] in _UNRESOLVED for item in state["attempts"].values()):
        raise AccountSubmissionError("handover refused: unresolved submission")
    if state["head_sha256"] != approval.reconciled_head_sha256:
        raise AccountSubmissionError("handover refused: journal moved since the approved reconciliation")
    if not all(callable(getattr(objects, name, None)) for name in ("read_text_versioned", "write_text_if_version")):
        raise AccountSubmissionError("object store lacks version-conditional write")
    return objects


def _swap_ownership(session: AccountSubmissionSession, objects: Any, location: str,
                    approval: WriterHandoverApproval, payload: str) -> bool:
    """Version-conditional overwrite of an existing ownership object; never create."""
    try:
        text, version = objects.read_text_versioned(location)
        if version != approval.old_version or not _holds(text, approval.old_identity):
            raise AccountSubmissionError("handover refused: stale ownership version or identity")
        return objects.write_text_if_version(location, payload, approval.old_version, "application/json") is True
    except AccountSubmissionError:
        raise
    except Exception as exc:
        raise _refuse(session, "handover outcome unknown; no submission", uncertain=True) from exc


def hand_over_writer_ownership(session: AccountSubmissionSession, approval_json: str, pinned_digest: str) -> None:
    """Hand over ownership; ANY failure latches the session failed (a retry needs a new session)."""
    try:
        _hand_over(session, approval_json, pinned_digest)
    except BaseException:
        object.__setattr__(session, "_failed", True)
        raise


def _hand_over(session: AccountSubmissionSession, approval_json: str, pinned_digest: str) -> None:
    """Move ownership to the session's new generation with a version-conditional write.

    The session carries the NEW identity. ``approval_json`` must be the
    Owner-approved record whose digest equals ``pinned_digest`` (protected
    configuration); it must bind this account, the old and target identities,
    the current ownership version and the reconciled journal head, and the
    journal must hold no unresolved submission. Any uncertain outcome latches
    the session failed, so nothing is submitted from it.
    """
    approval = verify_handover_approval(approval_json, pinned_digest)
    _check_approval(session, approval)
    new = approval.new_identity
    with session._mutex, session._account_mutex:
        objects = _versioned_store(session, approval)
        location = session.store._cloud_uri_for_namespace(session.account_root, "account_writer_ownership")
        payload = deployment_payload(new, {
            "from_version": approval.old_version,
            "from": None if approval.old_identity is None else approval.old_identity.as_dict(),
            "approval_digest": pinned_digest,
        })
        if not _swap_ownership(session, objects, location, approval, payload):
            raise AccountSubmissionError("handover refused: ownership version changed")
        try:
            if not _holds(objects.read_text(location), new):
                raise ValueError("handover read-back mismatch")
        except Exception as exc:
            raise _refuse(session, "handover read-back failed; no submission", uncertain=True) from exc
