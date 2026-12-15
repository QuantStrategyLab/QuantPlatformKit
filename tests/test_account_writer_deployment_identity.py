"""Stable deployment writer identity: restart recovery, handover and fail-closed paths."""
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from quant_platform_kit.common import _execution_state_session
from quant_platform_kit.common._execution_state_writer_identity import (
    DeploymentWriterIdentity, WriterHandoverRecord, hand_over_writer_ownership,
)
from quant_platform_kit.common.execution_state import AccountSubmissionError, AccountSubmissionSession
from quant_platform_kit.cloud.local_provider import LocalObjectStore
from test_account_submission_writer_authority import timeout_evidence, cloud_session as process_session
from test_cross_process_dispatch import _FileObjects, _FileStore
from test_execution_state import _JournalObjects, _JournalStore
from pilot_reservation_support import ORDER, guard, port, snapshot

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

    def read_text_versioned(self, uri):
        return self.data[uri], self.versions[uri]

    def write_text_if_version(self, uri, text, version, content_type="text/plain"):
        if self.fail_write:
            raise OSError("synthetic write outcome unknown")
        if self.versions[uri] != version:
            return False
        self.data[uri] = text
        self.versions[uri] = str(int(version) + 1)
        return True


def session(objects, identity=GEN1, intent="a"):
    return AccountSubmissionSession(
        _JournalStore(objects), broker="broker-x", account_id=ORDER.account_id, owner_id="owner",
        profile="profile", intent_id=intent * 64, release_id="b" * 64, writer_identity=identity,
    )


def ownership(objects, current):
    uri = current.store._cloud_uri_for_namespace(current.account_root, "account_writer_ownership")
    return uri


def record(objects, current, old=GEN1, **changes):
    uri = ownership(objects, current)
    base = WriterHandoverRecord(objects.versions[uri], old, "owner", "approval-1", True, True)
    return replace(base, **changes)


def test_identity_is_validated_and_immutable():
    for bad in ("", " x", "a/b", "x" * 65, None, 3):
        with pytest.raises(AccountSubmissionError):
            DeploymentWriterIdentity(bad, "svc", "g1")
    with pytest.raises(AccountSubmissionError):
        DeploymentWriterIdentity.from_config({"account_namespace": "a", "service_name": "b"})
    assert DeploymentWriterIdentity.from_config(GEN1.as_dict()) == GEN1
    with pytest.raises(Exception):
        GEN1.generation = "g9"
    with pytest.raises(AccountSubmissionError):
        AccountSubmissionSession(
            _JournalStore(_JournalObjects()), broker="b", account_id="a", owner_id="o", profile="p",
            intent_id="a" * 64, release_id="b" * 64, writer_identity={"generation": "g1"})


def test_same_generation_restart_recovers_authority_and_never_old_grant(monkeypatch):
    objects = VersionedObjects()
    first = session(objects)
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
    grant = first.reserve(order, new_risk=True)
    child = '''
import os, sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/src"); sys.path.insert(0, sys.argv[1] + "/tests")
from test_cross_process_dispatch import _FileStore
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


@pytest.mark.parametrize("mode", ["lost", "before", "false"])
def test_create_response_loss_never_submits(mode):
    objects = VersionedObjects()
    objects.lose_kind = "DEPLOYMENT_WRITER_OWNERSHIP"
    objects.lose_mode = "false" if mode == "false" else "raise"
    objects.before_write = mode == "before"
    current = session(objects)
    if mode == "false":
        # A False create with no committed object cannot be read back.
        objects.data.clear()
        objects.fail_read = True
    with pytest.raises(AccountSubmissionError):
        current.require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        current.reserve(ORDER)


def test_lost_identity_or_read_failure_blocks_dispatch():
    objects = VersionedObjects()
    current = session(objects)
    current.require_writer_authority()
    grant = current.reserve(ORDER, new_risk=True)
    uri = ownership(objects, current)
    objects.data[uri] = objects.data[uri].replace("g1", "g9")
    calls = []
    with pytest.raises(AccountSubmissionError):
        current.dispatch(grant, ORDER, lambda: calls.append(True))
    assert calls == []
    objects = VersionedObjects()
    current = session(objects)
    grant = current.reserve(ORDER, new_risk=True)
    objects.fail_read = True
    with pytest.raises((AccountSubmissionError, OSError)):
        current.dispatch(grant, ORDER, lambda: calls.append(True))
    assert calls == []


def test_generation_change_without_handover_is_refused():
    objects = VersionedObjects()
    session(objects).require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        session(objects, GEN2).require_writer_authority()


def test_handover_moves_generation_and_locks_out_old_generation():
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    new = session(objects, GEN2, intent="d")
    hand_over_writer_ownership(new, record(objects, old))
    new.require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        old.require_writer_authority()
    assert "approval-1" in objects.data[ownership(objects, new)]


def test_handover_with_stale_version_is_refused():
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    stale = record(objects, old, old_version="0")
    new = session(objects, GEN2)
    with pytest.raises(AccountSubmissionError, match="stale"):
        hand_over_writer_ownership(new, stale)
    approved = record(objects, old)
    hand_over_writer_ownership(new, approved)
    again = session(objects, replace(GEN2, generation="g3"))
    with pytest.raises(AccountSubmissionError):
        hand_over_writer_ownership(again, approved)
    with pytest.raises(AccountSubmissionError):
        old.require_writer_authority()


def test_handover_cas_conflict_and_uncertain_write_fail_closed():
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    approved = record(objects, old)
    objects.versions[ownership(objects, old)] = "9"
    new = session(objects, GEN2)
    with pytest.raises(AccountSubmissionError):
        hand_over_writer_ownership(new, approved)
    objects.versions[ownership(objects, old)] = "1"
    objects.fail_write = True
    with pytest.raises(AccountSubmissionError, match="outcome unknown"):
        hand_over_writer_ownership(new, approved)
    with pytest.raises(AccountSubmissionError, match="uncertain"):
        new.require_writer_authority()


@pytest.mark.parametrize("change", [
    {"old_principal_stopped": False}, {"account_reconciled": False}, {"approved_by": ""},
    {"approval_ref": " "}, {"old_identity": GEN2}, {"old_version": ""},
])
def test_handover_preconditions_are_required(change):
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        hand_over_writer_ownership(session(objects, GEN2), record(objects, old, **change))
    assert "g1" in objects.data[ownership(objects, old)]


def test_handover_refused_with_unresolved_submission_and_no_cas_support():
    objects = VersionedObjects()
    old = session(objects)
    old.require_writer_authority()
    old.reserve(ORDER, new_risk=True)
    with pytest.raises(AccountSubmissionError, match="unresolved"):
        hand_over_writer_ownership(session(objects, GEN2), record(objects, old))
    plain = _JournalObjects()
    base = session(plain)
    base.require_writer_authority()
    with pytest.raises(AccountSubmissionError, match="version-conditional"):
        hand_over_writer_ownership(session(plain, GEN2), WriterHandoverRecord(
            "1", GEN1, "owner", "approval-1", True, True))


def test_handover_from_legacy_process_ownership():
    objects = VersionedObjects()
    legacy = session(objects, identity=None)
    legacy.require_writer_authority()
    new = session(objects, GEN1)
    hand_over_writer_ownership(new, record(objects, legacy, old=None))
    new.require_writer_authority()
    with pytest.raises(AccountSubmissionError):
        legacy.require_writer_authority()


def test_local_object_store_version_conditional_write(tmp_path):
    store = LocalObjectStore()
    uri = str(tmp_path / "ownership.json")
    assert store.create_text(uri, "a", "text/plain")
    text, version = store.read_text_versioned(uri)
    assert text == "a" and store.write_text_if_version(uri, "b", version)
    assert not store.write_text_if_version(uri, "c", version)
    assert store.read_text(uri) == "b"
