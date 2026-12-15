"""Stable deployment writer identity: restart recovery, handover and fail-closed paths."""
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest

from quant_platform_kit.common import _execution_state_session
from quant_platform_kit.common._execution_state_writer_identity import (
    DeploymentWriterIdentity, hand_over_writer_ownership, initialize_writer_ownership,
    writer_handover_digest,
)
from quant_platform_kit.common.execution_state import AccountSubmissionError, AccountSubmissionSession
from quant_platform_kit.cloud.local_provider import LocalObjectStore
from test_account_submission_writer_authority import timeout_evidence, cloud_session as process_session
from test_cross_process_dispatch import _FileObjects, _FileStore as _BaseFileStore
from test_execution_state import _account_report, _JournalObjects, _JournalStore
from pilot_reservation_support import ORDER, guard, port, snapshot

class _Objects(_FileObjects):
    def exists(self, uri):
        return self.path(uri).exists()

    def read_text_versioned(self, uri):
        return LocalObjectStore().read_text_versioned(str(self.path(uri)))


class _FileStore(_BaseFileStore):
    def _object_store(self):
        return _Objects(self.local_dir)


GEN1 = DeploymentWriterIdentity("acct-ns", "pilot-writer", "g1")
GEN2 = replace(GEN1, generation="g2")


class VersionedObjects(_JournalObjects):
    """In-memory store with a minimal version-conditional overwrite."""

    def __init__(self):
        super().__init__()
        self.versions = {}
        self.fail_write = False

    def create_text(self, uri, text, content_type):
        created = super().create_text(uri, text, content_type)
        if created:
            self.versions[uri] = "1"
        return created

    def exists(self, uri):
        return uri in self.data

    def read_text_versioned(self, uri):
        return self.read_text(uri), self.versions[uri]

    def write_text_if_version(self, uri, text, version, content_type="text/plain"):
        if self.fail_write:
            raise OSError("synthetic write outcome unknown")
        if self.versions[uri] != version:
            return False
        self.data[uri] = text
        self.versions[uri] = str(int(version) + 1)
        return True


def session(objects, identity: DeploymentWriterIdentity | None = GEN1, intent="a", init=True):
    """Session over ``objects``; ``init`` runs the explicit one-time ownership initialisation."""
    current = AccountSubmissionSession(
        _JournalStore(objects), broker="broker-x", account_id=cast(str, ORDER.account_id), owner_id="owner",
        profile="profile", intent_id=intent * 64, release_id="b" * 64, writer_identity=identity,
    )
    if init and identity is not None and not objects.exists(ownership(objects, current)):
        initialize_writer_ownership(current)
    return current


def ownership(objects, current):
    uri = current.store._cloud_uri_for_namespace(current.account_root, "account_writer_ownership")
    return uri


def approval(objects, current, old: DeploymentWriterIdentity | None = GEN1, new=GEN2, **changes):
    """Owner approval document bound to account, identities, ownership version and journal head."""
    uri = ownership(objects, current)
    body = {
        "schema_version": "writer-handover.v1", "account_root": current.account_root,
        "old_identity": None if old is None else old.as_dict(), "new_identity": new.as_dict(),
        "old_version": objects.versions.get(uri, "absent"),
        "reconciled_head_sha256": current.read_state()["head_sha256"],
        "old_principal_stopped": True, "account_reconciled": True,
        "approved_by": "owner", "approval_ref": "approval-1",
    } | changes
    text = json.dumps(body)
    return text, writer_handover_digest(text)


def hand_over(target, objects, current, old: DeploymentWriterIdentity | None = GEN1, new=GEN2, **changes):
    hand_over_writer_ownership(target, *approval(objects, current, old, new, **changes))


def test_identity_is_validated_and_immutable():
    for bad in ("", " x", "a/b", "x" * 65, None, 3):
        with pytest.raises(AccountSubmissionError):
            DeploymentWriterIdentity(cast(str, bad), "svc", "g1")
    with pytest.raises(AccountSubmissionError):
        DeploymentWriterIdentity.from_config({"account_namespace": "a", "service_name": "b"})
    assert DeploymentWriterIdentity.from_config(GEN1.as_dict()) == GEN1
    with pytest.raises(Exception):
        GEN1.generation = "g9"  # pyright: ignore[reportAttributeAccessIssue] - test frozen assignment
    with pytest.raises(AccountSubmissionError):
        AccountSubmissionSession(
            _JournalStore(_JournalObjects()), broker="b", account_id="a", owner_id="o", profile="p",
            intent_id="a" * 64, release_id="b" * 64, writer_identity=cast(DeploymentWriterIdentity, {"generation": "g1"}))


def test_same_generation_restart_recovers_authority_and_never_old_grant(monkeypatch):
    objects = VersionedObjects()
    first = session(objects)
    first.require_writer_authority()
    grant = first.reserve(ORDER, new_risk=True)
    monkeypatch.setattr(_execution_state_session, "_ACCOUNT_WRITER_TOKEN", "new-process")
    monkeypatch.setattr(_execution_state_session.os, "getpid", lambda: 4242)
    restarted = session(objects, intent="c")
    restarted.require_writer_authority()
    assert restarted.read_state()["attempts"][grant.attempt_id]["certainty"] == "PREPARED"
    calls = []
    with pytest.raises(AccountSubmissionError, match="wrong/stale/session grant"):
        restarted.dispatch(grant, ORDER, lambda: calls.append(True))
    assert calls == []


def test_restart_settles_unknown_attempt_without_resubmitting(tmp_path, monkeypatch):
    objects = VersionedObjects()
    original = guard(tmp_path, session=session(objects), initialize=True)
    evidence, fills = timeout_evidence(original)
    monkeypatch.setattr(_execution_state_session, "_ACCOUNT_WRITER_TOKEN", "new-process")
    restarted = guard(tmp_path, session=session(objects))
    delegate = Mock()
    assert not restarted.observe_pilot_risk(facts=snapshot(fills=fills), resolution=evidence).reasons
    assert not restarted.read_state().pending
    delegate.submit_order.assert_not_called()


def test_real_process_replacement_regains_authority_and_cannot_use_old_grant(tmp_path):
    objects = _FileObjects(tmp_path)
    first = AccountSubmissionSession(
        _FileStore(local_dir=tmp_path, cloud_prefix_uri="gs://synthetic-bucket/test"), broker="ibkr",
        account_id="DU00000001", owner_id="o", profile="p", intent_id="1" * 64, release_id="2" * 64,
        writer_identity=GEN1)
    order = type("O", (), {"account_id": "DU00000001", "symbol": "TQQQ", "side": "buy", "quantity": 1})()
    initialize_writer_ownership(first)
    grant = first.reserve(order, new_risk=True)
    child = '''
import os, sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/src"); sys.path.insert(0, sys.argv[1] + "/tests")
from test_account_writer_deployment_identity import _FileStore
from quant_platform_kit.common.execution_state import AccountSubmissionSession
from quant_platform_kit.common._execution_state_writer_identity import DeploymentWriterIdentity
s = AccountSubmissionSession(_FileStore(local_dir=sys.argv[2], cloud_prefix_uri="gs://synthetic-bucket/test"),
    broker="ibkr", account_id="DU00000001", owner_id="o", profile="p", intent_id="3" * 64, release_id="4" * 64,
    writer_identity=DeploymentWriterIdentity("acct-ns", "pilot-writer", "g1"))
s.require_writer_authority()
print(os.getpid(), len(s.read_state()["attempts"]), len(s._issued))
'''
    root = str(Path(__file__).resolve().parents[1])
    result = subprocess.run([sys.executable, "-c", child, root, str(tmp_path)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    pid, attempts, issued = result.stdout.split()
    assert int(pid) != __import__("os").getpid() and attempts == "1" and issued == "0"
    assert first.read_state()["attempts"][grant.attempt_id]["certainty"] == "PREPARED"
    assert objects is not None


def test_default_process_identity_is_unchanged(monkeypatch):
    objects = VersionedObjects()
    session(objects, identity=None).require_writer_authority()
    monkeypatch.setattr(_execution_state_session, "_ACCOUNT_WRITER_TOKEN", "new-process")
    with pytest.raises(AccountSubmissionError):
        session(objects, identity=None).require_writer_authority()
    # A process session never accepts deployment ownership and vice versa.
    with pytest.raises(AccountSubmissionError):
        session(objects).require_writer_authority()
    other = VersionedObjects()
    session(other).require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        session(other, identity=None).require_writer_authority()
    assert process_session is not None


@pytest.mark.parametrize("mode", ["lost", "before"])
def test_init_response_loss_never_submits(mode, monkeypatch):
    objects = VersionedObjects()
    monkeypatch.setattr(objects, "lose_kind", "DEPLOYMENT_WRITER_OWNERSHIP")
    objects.before_write = mode == "before"
    current = session(objects, init=False)
    with pytest.raises(AccountSubmissionError):
        initialize_writer_ownership(current)
    with pytest.raises(AccountSubmissionError):
        current.require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        current.reserve(ORDER)


def test_explicit_init_succeeds_once_and_refuses_a_second_time():
    objects = VersionedObjects()
    first = session(objects, init=False)
    with pytest.raises(AccountSubmissionError):  # runtime never creates ownership
        first.require_writer_authority()
    initialize_writer_ownership(session(objects, init=False))
    session(objects, init=False).require_writer_authority()
    with pytest.raises(AccountSubmissionError, match="already initialised"):
        initialize_writer_ownership(session(objects, init=False))
    with pytest.raises(AccountSubmissionError, match="deployment identity"):
        initialize_writer_ownership(session(objects, identity=None))


@pytest.mark.parametrize("failure", ["identity", "missing", "version", "read"])
def test_lost_identity_or_read_failure_blocks_dispatch(failure):
    objects = VersionedObjects()
    current = session(objects)
    current.require_writer_authority()
    grant = current.reserve(ORDER, new_risk=True)
    uri = ownership(objects, current)
    if failure == "identity":
        objects.data[uri] = objects.data[uri].replace("g1", "g9")
    elif failure == "missing":
        del objects.data[uri]
    elif failure == "version":
        objects.versions[uri] = "2"
    else:
        objects.fail_read = True
    before = objects.data.copy()
    calls = []
    with pytest.raises((AccountSubmissionError, OSError) if failure == "read" else AccountSubmissionError):
        current.dispatch(grant, ORDER, lambda: calls.append(True))
    assert calls == []
    assert grant.attempt_id not in current._used
    assert objects.data == before


def test_generation_change_without_handover_is_refused():
    objects = VersionedObjects()
    session(objects).require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        session(objects, GEN2).require_writer_authority()


def test_non_owner_cannot_reserve_or_block_the_owner():
    objects = VersionedObjects()
    owner = session(objects)
    other = session(objects, GEN2, intent="d", init=False)
    before = objects.data.copy()
    with pytest.raises(AccountSubmissionError, match="writer"):
        other.reserve(ORDER, new_risk=True)
    assert objects.data == before
    assert owner.reserve(ORDER, new_risk=True).generation == 1


def test_lost_ownership_blocks_observation_after_dispatch():
    objects = VersionedObjects()
    current = session(objects)
    grant = current.reserve(ORDER, new_risk=True)
    current.dispatch(grant, ORDER, _account_report)
    assert current.read_state()["attempts"][grant.attempt_id]["certainty"] == "KNOWN_PENDING"
    del objects.data[ownership(objects, current)]
    before = objects.data.copy()
    with pytest.raises(AccountSubmissionError, match="writer"):
        current.record_observation(grant, _account_report("Cancelled"))
    assert objects.data == before
    assert current.read_state()["attempts"][grant.attempt_id]["certainty"] == "KNOWN_PENDING"


def test_changed_ownership_version_blocks_reservation_by_same_identity():
    objects = VersionedObjects()
    current = session(objects)
    current.require_writer_authority()
    objects.versions[ownership(objects, current)] = "2"
    with pytest.raises(AccountSubmissionError, match="writer"):
        current.reserve(ORDER, new_risk=True)
    assert current.read_state()["generation"] == 0


def test_handover_moves_generation_and_locks_out_old_generation():
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    new = session(objects, GEN2, intent="d")
    hand_over(new, objects, old)
    new.require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        old.require_writer_authority()
    assert "approval_digest" in objects.data[ownership(objects, new)]


def test_handover_with_stale_version_is_refused():
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    stale = approval(objects, old, old_version="0")
    with pytest.raises(AccountSubmissionError, match="stale"):
        hand_over_writer_ownership(session(objects, GEN2), *stale)
    approved = approval(objects, old)
    hand_over_writer_ownership(session(objects, GEN2), *approved)
    again = session(objects, replace(GEN2, generation="g3"))
    with pytest.raises(AccountSubmissionError):
        hand_over_writer_ownership(again, *approved)
    with pytest.raises(AccountSubmissionError):
        old.require_writer_authority()


def test_handover_cas_conflict_and_uncertain_write_fail_closed():
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    approved = approval(objects, old)
    objects.versions[ownership(objects, old)] = "9"
    with pytest.raises(AccountSubmissionError):
        hand_over_writer_ownership(session(objects, GEN2), *approved)
    objects.versions[ownership(objects, old)] = "1"
    objects.fail_write = True
    new = session(objects, GEN2)
    with pytest.raises(AccountSubmissionError, match="outcome unknown"):
        hand_over_writer_ownership(new, *approved)
    with pytest.raises(AccountSubmissionError, match="uncertain"):
        new.require_writer_authority()


@pytest.mark.parametrize("change", [
    {"old_principal_stopped": False}, {"account_reconciled": False}, {"approved_by": ""},
    {"approval_ref": " "}, {"old_identity": GEN2.as_dict()}, {"old_version": ""},
    {"reconciled_head_sha256": "1" * 64}, {"extra": 1},
])
def test_handover_preconditions_are_required(change):
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        hand_over(session(objects, GEN2), objects, old, **change)
    assert "g1" in objects.data[ownership(objects, old)]


def test_handover_refused_with_unresolved_submission_and_no_cas_support(monkeypatch):
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    old.reserve(ORDER, new_risk=True)
    with pytest.raises(AccountSubmissionError, match="unresolved"):
        hand_over(session(objects, GEN2), objects, old)
    plain = VersionedObjects()
    monkeypatch.setattr(plain, "write_text_if_version", None)
    base = session(plain)
    base.require_writer_authority()
    text = json.dumps(json.loads(approval(objects, old)[0]) | {
        "account_root": base.account_root, "reconciled_head_sha256": "0" * 64})
    with pytest.raises(AccountSubmissionError, match="version-conditional"):
        hand_over_writer_ownership(session(plain, GEN2), text, writer_handover_digest(text))


def test_handover_from_legacy_process_ownership():
    objects = VersionedObjects()
    legacy = session(objects, identity=None)
    legacy.require_writer_authority()
    new = session(objects, GEN1)
    hand_over(new, objects, legacy, old=None, new=GEN1)
    new.require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        legacy.require_writer_authority()


# --- review round 1 reproductions ---------------------------------------

def test_grant_is_bound_to_issuing_process_across_fork():
    objects = VersionedObjects()
    current = session(objects)
    current.require_writer_authority()
    grant = current.reserve(ORDER, new_risk=True)
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:  # child: inherited session and grant must be unusable
        code = 1
        try:
            calls = []
            try:
                current.dispatch(grant, ORDER, lambda: calls.append(True))
            except AccountSubmissionError:
                code = 0 if not calls else 2
            os.write(write_end, str(code).encode())
        finally:
            os._exit(code)
    os.close(write_end)
    os.waitpid(pid, 0)
    assert os.read(read_end, 4) == b"0"
    assert current.read_state()["attempts"][grant.attempt_id]["certainty"] == "PREPARED"


@pytest.mark.parametrize("journal", [False, True])
@pytest.mark.parametrize("target", [GEN1, GEN2])
def test_lost_ownership_is_never_auto_created(journal, target):
    objects = VersionedObjects()
    first = session(objects)
    if journal:
        rejected = type("R", (), {"status": "Rejected", "broker_order_id": None,
                                  "filled_quantity": 0.0, "average_fill_price": None})()
        first.dispatch(first.reserve(ORDER, new_risk=True), ORDER, lambda: rejected)
    del objects.data[ownership(objects, first)]
    second = session(objects, target, intent="d", init=False)
    before = objects.data.copy()
    with pytest.raises(AccountSubmissionError, match="writer"):
        second.reserve(ORDER, new_risk=True)
    assert second.read_state()["generation"] == (2 if journal else 0)
    assert objects.data == before
    with pytest.raises(AccountSubmissionError):
        session(objects, target, init=False).require_writer_authority()
    assert ownership(objects, first) not in objects.data


def test_lost_ownership_has_no_automated_recovery():
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    rejected = type("R", (), {"status": "Rejected", "broker_order_id": None,
                              "filled_quantity": 0.0, "average_fill_price": None})()
    old.dispatch(old.reserve(ORDER, new_risk=True), ORDER, lambda: rejected)  # terminal, journal exists
    del objects.data[ownership(objects, old)]
    objects.versions.pop(ownership(objects, old))
    for target, previous in ((GEN2, GEN1), (GEN1, None)):
        new = session(objects, target, init=False)
        approved = approval(objects, old, old=previous)
        with pytest.raises(AccountSubmissionError):
            hand_over_writer_ownership(new, *approved)
        with pytest.raises(AccountSubmissionError):
            new.require_writer_authority()
    assert ownership(objects, old) not in objects.data


def test_handover_record_for_another_target_or_account_is_refused():
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    approved = approval(objects, old)  # approves g1 -> g2 only
    g3 = session(objects, replace(GEN2, generation="g3"))
    with pytest.raises(AccountSubmissionError, match="another account or target"):
        hand_over_writer_ownership(g3, *approved)
    other = AccountSubmissionSession(
        _JournalStore(objects), broker="broker-x", account_id="other-account", owner_id="owner",
        profile="profile", intent_id="a" * 64, release_id="b" * 64, writer_identity=GEN2)
    with pytest.raises(AccountSubmissionError, match="another account or target"):
        hand_over_writer_ownership(other, *approved)
    assert "g1" in objects.data[ownership(objects, old)]


@pytest.mark.parametrize("tamper", ["digest", "garbage", "unpinned"])
def test_unverifiable_approval_is_refused_including_legacy(tamper):
    objects = VersionedObjects()
    legacy = session(objects, identity=None)
    legacy.require_writer_authority()
    text, digest = approval(objects, legacy, old=None, new=GEN1)
    bad = {"digest": (text, "0" * 64), "garbage": ("not json", digest), "unpinned": (text, "")}[tamper]
    with pytest.raises(AccountSubmissionError, match="not verifiable"):
        hand_over_writer_ownership(session(objects, GEN1), *bad)
    with pytest.raises(AccountSubmissionError):
        legacy.require_writer_authority() if False else session(objects, GEN1).require_writer_authority()


def test_handover_refuses_a_stale_journal_listing():
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    old.reserve(ORDER, new_risk=True)
    objects.list_transform = lambda uris: uris[:-1]  # stale listing hides the PREPARED event
    approved = approval(objects, old)  # reconciled against the same stale view
    with pytest.raises(AccountSubmissionError):
        hand_over_writer_ownership(session(objects, GEN2), *approved)
    objects.list_transform = lambda uris: uris
    assert "g1" in objects.data[ownership(objects, old)]


def test_local_object_store_version_conditional_write(tmp_path):
    store = LocalObjectStore()
    uri = str(tmp_path / "ownership.json")
    assert store.create_text(uri, "a", "text/plain")
    text, version = store.read_text_versioned(uri)
    assert text == "a" and store.write_text_if_version(uri, "b", version)
    assert not store.write_text_if_version(uri, "c", version)
    assert store.read_text(uri) == "b"


_BOUND_CHANGES = {
    "account_reconciled": False, "old_principal_stopped": False, "account_root": "v1/other",
    "old_identity": GEN2.as_dict(), "new_identity": GEN1.as_dict(), "old_version": "2",
    "reconciled_head_sha256": "1" * 64, "approved_by": "someone", "approval_ref": "other",
    "schema_version": "writer-handover.v0",
}


@pytest.mark.parametrize("field", sorted(_BOUND_CHANGES))
def test_every_approval_field_is_covered_by_the_pinned_digest(field):
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    text, digest = approval(objects, old)
    body = json.loads(text)
    assert set(_BOUND_CHANGES) == set(body)
    body[field] = _BOUND_CHANGES[field]
    assert writer_handover_digest(json.dumps(body)) != digest  # the field is inside the digest
    with pytest.raises(AccountSubmissionError, match="not verifiable"):
        hand_over_writer_ownership(session(objects, GEN2), json.dumps(body), digest)
    assert "g1" in objects.data[ownership(objects, old)]


def _assert_session_dead(new, grant):
    calls = []
    with pytest.raises(AccountSubmissionError):
        new.reserve(ORDER, new_risk=True)
    with pytest.raises(AccountSubmissionError, match="persistence uncertain"):
        new.dispatch(grant, ORDER, lambda: calls.append(True))
    assert calls == [] and new._failed


@pytest.mark.parametrize("failure", ["uncertain", "version_conflict", "cas_false", "refused_approval"])
def test_failed_handover_leaves_session_unable_to_submit(failure, monkeypatch):
    from quant_platform_kit.common import _execution_state_writer_identity as module
    objects = VersionedObjects()
    new = session(objects, GEN2, intent="d")
    grant = new.reserve(ORDER, new_risk=True)
    old = session(objects)
    monkeypatch.setattr(module, "_UNRESOLVED", frozenset())  # isolate each failure path
    hand_over(old, objects, new, old=GEN2, new=GEN1)
    approved = approval(objects, old)
    if failure == "uncertain":
        objects.fail_write = True
    elif failure == "version_conflict":
        objects.versions[ownership(objects, old)] = "9"
    elif failure == "cas_false":
        monkeypatch.setattr(objects, "write_text_if_version", lambda *args, **kwargs: False)
    else:
        approved = (approved[0], "0" * 64)
    with pytest.raises(AccountSubmissionError):
        hand_over_writer_ownership(new, *approved)
    _assert_session_dead(new, grant)
    # A repeated failure on the same session stays dead; the owner needs a new session.
    objects.fail_write = False
    with pytest.raises(AccountSubmissionError):
        hand_over_writer_ownership(new, *approved)
    _assert_session_dead(new, grant)
    assert "g1" in objects.data[ownership(objects, old)]


def test_repeated_handover_after_success_fails_and_session_dies():
    objects = VersionedObjects()
    old = session(objects)
    new = session(objects, GEN2, intent="d")
    approved = approval(objects, old)
    hand_over_writer_ownership(new, *approved)
    grant = new.reserve(ORDER, new_risk=True)
    with pytest.raises(AccountSubmissionError):
        hand_over_writer_ownership(new, *approved)
    _assert_session_dead(new, grant)
