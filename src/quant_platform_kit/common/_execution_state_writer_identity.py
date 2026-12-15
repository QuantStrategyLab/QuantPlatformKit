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

import json
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ._execution_state_submission_models import AccountSubmissionError

if TYPE_CHECKING:
    from ._execution_state_session import AccountSubmissionSession

_PROCESS_KIND = "WRITER_OWNERSHIP"
_DEPLOYMENT_KIND = "DEPLOYMENT_WRITER_OWNERSHIP"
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


@dataclass(frozen=True)
class WriterHandoverRecord:
    """Owner-approved generation change, bound to the old ownership version.

    ``old_identity`` is None only when the old ownership is the legacy process
    token. ``old_version`` is the opaque version the Owner read from the
    ownership object; a stale version is refused.
    """

    old_version: str
    old_identity: DeploymentWriterIdentity | None
    approved_by: str
    approval_ref: str
    old_principal_stopped: bool
    account_reconciled: bool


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
    """Establish and keep confirming cloud writer ownership; fail closed on doubt."""
    identity = session._deployment_identity
    location = session.store._cloud_uri_for_namespace(session.account_root, "account_writer_ownership")
    payload = process_payload(process_token) if identity is None else deployment_payload(identity)
    known = (location, payload)

    def confirm_writer():
        try:
            text = objects.read_text(location)
            if (text != payload) if identity is None else not _holds(text, identity):
                raise ValueError("different writer")
        except Exception as exc:
            object.__setattr__(session, "_failed", True)
            raise AccountSubmissionError("exclusive account writer identity lost or unknown") from exc

    try:
        objects = session.store._object_store()
        if session._writer_identity is None:
            created = objects.create_text(location, payload, "application/json")
            if created is not True and created is not False:
                raise ValueError("unknown create result")
        elif session._writer_identity != known:
            raise ValueError("writer identity changed")
        confirm_writer()
    except Exception as exc:
        object.__setattr__(session, "_failed", True)
        raise AccountSubmissionError("exclusive account writer not established") from exc
    object.__setattr__(session, "_writer_identity", known)
    yield confirm_writer
    confirm_writer()


def _refuse(session: AccountSubmissionSession, message: str, *, uncertain: bool = False) -> AccountSubmissionError:
    if uncertain:
        object.__setattr__(session, "_failed", True)
    return AccountSubmissionError(message)


def _check_handover(session: AccountSubmissionSession, record: WriterHandoverRecord) -> DeploymentWriterIdentity:
    new = session._deployment_identity
    old = record.old_identity
    if new is None:
        raise AccountSubmissionError("handover requires a session with a deployment writer identity")
    if not isinstance(record, WriterHandoverRecord) or (old is not None and not isinstance(old, DeploymentWriterIdentity)):
        raise AccountSubmissionError("invalid handover record")
    for value in (record.old_version, record.approved_by, record.approval_ref):
        if not isinstance(value, str) or not value.strip():
            raise AccountSubmissionError("handover record requires version, approver and approval reference")
    if record.old_principal_stopped is not True or record.account_reconciled is not True:
        raise AccountSubmissionError("handover requires old principal stopped and account reconciled")
    if old == new or (old is not None and (old.account_namespace, old.service_name)
                      != (new.account_namespace, new.service_name)):
        raise AccountSubmissionError("handover must change only the deployment generation")
    return new


def _versioned_store(session: AccountSubmissionSession) -> Any:
    """Return the ObjectStore after the journal and capability gates; refuse otherwise."""
    if not session.store.cloud_prefix_uri:
        raise AccountSubmissionError("writer handover applies to cloud ownership only")
    if session._failed:
        raise AccountSubmissionError("session persistence uncertain")
    if any(item["certainty"] in _UNRESOLVED for item in session.read_state()["attempts"].values()):
        raise AccountSubmissionError("handover refused: unresolved submission")
    objects: Any = session.store._object_store()
    if not callable(getattr(objects, "read_text_versioned", None)) or not callable(
            getattr(objects, "write_text_if_version", None)):
        raise AccountSubmissionError("object store lacks version-conditional write")
    return objects


def hand_over_writer_ownership(session: AccountSubmissionSession, record: WriterHandoverRecord) -> None:
    """Move ownership to the session's new generation with a version-conditional write.

    The session carries the NEW identity. Refuses unless the Owner-approved
    record matches the CURRENT ownership version and identity and the journal
    holds no unresolved submission. Any uncertain outcome latches the session
    failed, so nothing is submitted from it.
    """
    new = _check_handover(session, record)
    with session._mutex, session._account_mutex:
        objects = _versioned_store(session)
        location = session.store._cloud_uri_for_namespace(session.account_root, "account_writer_ownership")
        try:
            text, version = objects.read_text_versioned(location)
            current = version == record.old_version and _holds(text, record.old_identity)
        except Exception as exc:
            raise _refuse(session, "handover refused: ownership unreadable", uncertain=True) from exc
        if not current:
            raise AccountSubmissionError("handover refused: stale ownership version or identity")
        payload = deployment_payload(new, {
            "from_version": record.old_version,
            "from": None if record.old_identity is None else record.old_identity.as_dict(),
            "approved_by": record.approved_by, "approval_ref": record.approval_ref,
        })
        try:
            written = objects.write_text_if_version(location, payload, record.old_version, "application/json")
        except Exception as exc:
            raise _refuse(session, "handover outcome unknown; no submission", uncertain=True) from exc
        if written is not True:
            raise AccountSubmissionError("handover refused: ownership version changed")
        try:
            if not _holds(objects.read_text(location), new):
                raise ValueError("handover read-back mismatch")
        except Exception as exc:
            raise _refuse(session, "handover read-back failed; no submission", uncertain=True) from exc
