"""Independent account runners over a shared, versioned local store."""

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from quant_platform_kit.cloud import local_provider
from quant_platform_kit.cloud.local_provider import LocalObjectStore
from quant_platform_kit.common import execution_state
from quant_platform_kit.common._account_run_lease import (
    AccountRunLease, LeaseHeldError, LeaseHolder, LeaseJournalAdvancedError,
)
from quant_platform_kit.common._execution_state_writer_identity import (
    DeploymentWriterIdentity, initialize_writer_ownership, writer_handover_digest,
)
from quant_platform_kit.common.execution_state import (
    AccountSubmissionError, AccountSubmissionSession, ExecutionMarkerStore,
)
from quant_platform_kit.common.pilot_cap_guarded_execution_port import PilotCapRejected
from pilot_reservation_support import ORDER, guard, snapshot
from test_persistent_drawdown_breaker import breached_snapshot


@pytest.fixture(autouse=True)
def local_objects(monkeypatch, tmp_path):
    class Objects(LocalObjectStore):
        def list(self, prefix):
            # Cloud journal replay expects object URIs, not local backing paths.
            return [prefix + Path(path).name for path in super().list(prefix)]

    monkeypatch.setattr(local_provider, "STORAGE_DIR", tmp_path)
    monkeypatch.setattr(execution_state, "_get_object_store", lambda **kwargs: Objects())


def session(path, lease=None, account="account-a", *, cloud=False):
    return AccountSubmissionSession(
        ExecutionMarkerStore(local_dir=path, cloud_prefix_uri="gs://example-bucket/journal" if cloud else None),
        broker="broker-x", account_id=account, owner_id="owner", profile="pilot",
        intent_id="a" * 64, release_id="b" * 64, run_lease=lease,
        writer_identity=DeploymentWriterIdentity("account", "service", "g1") if cloud else None,
    )


def runner(path, instance="first", *, cloud=False):
    return AccountRunLease(session(path, cloud=cloud), LeaseHolder("service", "rev-" + instance, instance))


def approval(lease, **changes):
    manager = lease.manager
    body = {
        "schema_version": "account-lease-release.v1", "account": manager.journal.account_root,
        "stale_run_id": lease.run_id, "stale_holder": asdict(manager.holder), "lease_version": lease.version,
        "reconciled_head_sha256": manager.journal.read_state()["head_sha256"],
        "released_by_owner_at": "2026-12-16T12:00:00Z",
        "old_revision_deleted": True,
    } | changes
    text = json.dumps(body)
    return text, writer_handover_digest(text)


@pytest.mark.parametrize("operation", ["create_text", "write_text_if_version"])
def test_two_processes_race_from_same_read(tmp_path, monkeypatch, operation):
    slow, fast = runner(tmp_path), runner(tmp_path, "second")
    if operation == "write_text_if_version":
        initial = slow.acquire("register")
        slow.release(initial)
        assert json.loads(Path(slow.uri).read_text())["run_id"] == initial.run_id
    write = getattr(slow._objects, operation)
    winners = []

    def pause_before_write(*args):
        winners.append(fast.acquire("observe"))
        return write(*args)

    monkeypatch.setattr(slow._objects, operation, pause_before_write)
    with pytest.raises(AccountSubmissionError, match="conflict"):
        slow.acquire("roll")
    winner, = winners
    fast.assert_held(winner)
    stored = json.loads(Path(fast.uri).read_text())
    assert stored["purpose"] == "observe" and stored["holder"] == asdict(fast.holder)
    assert len(winner.run_id) == 32 and stored["acquired_at"]


def test_pause_never_expires_and_stale_release_fences_resume(tmp_path):
    old, new = runner(tmp_path), runner(tmp_path, "second")
    lease = old.acquire("submit")
    with pytest.raises(AccountSubmissionError, match="already held"):
        new.acquire("settle")
    old.assert_held(lease)
    document = approval(lease)
    new.release_stale(*document)
    with pytest.raises(AccountSubmissionError, match="not held"):
        old.assert_held(lease)
    current = new.acquire("settle")
    assert current.run_id != lease.run_id
    with pytest.raises(AccountSubmissionError, match="not held"):
        old.release(lease)
    with pytest.raises(AccountSubmissionError):
        new.release_stale(*document)
    new.assert_held(current)


def test_only_one_takeover_can_replace_the_observed_holder(tmp_path, monkeypatch):
    old, slow, fast = runner(tmp_path), runner(tmp_path, "slow"), runner(tmp_path, "fast")
    stale = old.acquire("submit")
    with pytest.raises(LeaseHeldError, match="already held") as held:
        slow.acquire("observe")
    seen = held.value
    assert seen.version == stale.version and seen.record == json.loads(Path(old.uri).read_text())
    write = slow._objects.write_text_if_version
    winners = []

    def pause_before_write(uri, text, version, content_type):
        assert json.loads(text)["state"] == "held"
        winners.append(fast.take_over(seen.version, seen.record["run_id"], "settle"))
        return write(uri, text, version, content_type)

    monkeypatch.setattr(slow._objects, "write_text_if_version", pause_before_write)
    with pytest.raises(AccountSubmissionError, match="conflict"):
        slow.take_over(seen.version, seen.record["run_id"], "observe")
    winner, = winners
    assert winner.run_id != stale.run_id and winner.version != stale.version
    assert json.loads(Path(old.uri).read_text())["purpose"] == "settle"
    with pytest.raises(AccountSubmissionError, match="not held"):
        old.release(stale)
    fast.assert_held(winner)


def test_takeover_requires_exact_held_run_and_version(tmp_path):
    old, new = runner(tmp_path), runner(tmp_path, "second")
    stale = old.acquire("submit")
    with pytest.raises(AccountSubmissionError, match="changed"):
        new.take_over("other", stale.run_id, "observe")
    with pytest.raises(AccountSubmissionError, match="changed"):
        new.take_over(stale.version, "other", "observe")
    old.release(stale)
    released = old._objects.read_text_versioned(old.uri)
    with pytest.raises(AccountSubmissionError, match="changed"):
        new.take_over(released[1], stale.run_id, "observe")
    assert old._objects.read_text_versioned(old.uri) == released


def test_takeover_reads_journal_only_after_replacing_holder(tmp_path, monkeypatch):
    old, new = runner(tmp_path), runner(tmp_path, "second")
    stale = old.acquire("submit")
    head = new._journal_head

    def read_after_takeover(self):
        record = json.loads(Path(old.uri).read_text())
        assert record["state"] == "held" and record["holder"] == asdict(new.holder)
        return head()

    monkeypatch.setattr(AccountRunLease, "_journal_head", read_after_takeover)
    current = new.take_over(stale.version, stale.run_id, "observe")
    assert current.reconciled_head_sha256 == head()
    new.release(current)


@pytest.mark.parametrize("recovery", ["release", "acquire", "take_over"])
@pytest.mark.parametrize("stale_listing", [True, False])
def test_late_prepared_after_recovery_blocks_successor(
    tmp_path, monkeypatch, recovery, stale_listing,
):
    old, new = runner(tmp_path, cloud=True), runner(tmp_path, "second", cloud=True)
    initialize_writer_ownership(old.journal)
    stale = old.acquire("submit")
    writer = session(tmp_path, stale, cloud=True)
    create = LocalObjectStore.create_text
    acquired = []

    def pause_after_lease_check(objects, uri, text, content_type):
        assert uri == str(writer._location(1))
        assert json.loads(text)["kind"] == "PREPARED"
        if recovery == "take_over":
            acquired.append(new.take_over(stale.version, stale.run_id, "settle"))
        else:
            new.release_stale(*approval(stale))
            if recovery == "acquire":
                acquired.append(new.acquire("settle"))
        return create(objects, uri, text, content_type)

    with monkeypatch.context() as pause:
        pause.setattr(LocalObjectStore, "create_text", pause_after_lease_check)
        grant = writer.reserve(ORDER)
    journal = new.journal.read_state()
    assert journal["attempts"][grant.attempt_id]["certainty"] == "PREPARED"
    lease_before = new._objects.read_text_versioned(new.uri)
    with monkeypatch.context() as listing:
        if stale_listing:
            listing.setattr(type(new._objects), "list", lambda self, prefix: [])
        if recovery != "release":
            current, = acquired
            with pytest.raises(LeaseJournalAdvancedError):
                session(tmp_path, current, cloud=True).reserve(ORDER)
            with pytest.raises(LeaseJournalAdvancedError):
                new.release(current)
        else:
            with pytest.raises(LeaseJournalAdvancedError):
                new.acquire("settle")
    assert new.journal.read_state() == journal
    assert new._objects.read_text_versioned(new.uri) == lease_before


def test_stale_release_preserves_approval_and_allows_successor_writes(tmp_path):
    old, new = runner(tmp_path), runner(tmp_path, "second")
    stale = old.acquire("observe")
    session(tmp_path, stale).record_circuit_breaker_open(snapshot=breached_snapshot())
    text, pin = approval(stale)
    old.release_stale(text, pin)
    released = json.loads(Path(old.uri).read_text())
    assert released["run_id"] == stale.run_id
    assert released["reconciled_head_sha256"] == json.loads(text)["reconciled_head_sha256"]
    current = new.acquire("submit")
    writer = session(tmp_path, current)
    grant = writer.reserve(ORDER, new_risk=False)
    assert grant.attempt_id in writer.read_state()["attempts"]
    new.release(current)
    assert "reconciled_head_sha256" not in json.loads(Path(new.uri).read_text())


def test_normal_acquire_and_release_do_not_read_journal(tmp_path, monkeypatch):
    old, new = runner(tmp_path), runner(tmp_path, "second")
    monkeypatch.setattr(AccountSubmissionSession, "read_state", lambda self: pytest.fail("unexpected journal read"))
    old.release(old.acquire("observe"))
    new.release(new.acquire("settle"))


@pytest.mark.parametrize("stale", [False, True])
def test_release_cas_loses_to_changed_version_even_with_identical_content(tmp_path, monkeypatch, stale):
    manager = runner(tmp_path)
    lease = manager.acquire("submit")
    objects = manager._objects
    write = objects.write_text_if_version

    def race(uri, text, version, content_type):
        raced = write(uri, objects.read_text(uri), version)
        assert raced
        return write(uri, text, version, content_type)

    monkeypatch.setattr(objects, "write_text_if_version", race)
    with pytest.raises(AccountSubmissionError, match="conflict"):
        if stale:
            manager.release_stale(*approval(lease))
        else:
            manager.release(lease)
    with pytest.raises(AccountSubmissionError, match="not held"):
        manager.assert_held(lease)
    assert json.loads(objects.read_text(manager.uri))["state"] == "held"


@pytest.mark.parametrize("bad_pin", ["", None, "a" * 64])
def test_stale_release_requires_pinned_digest(tmp_path, bad_pin):
    manager = runner(tmp_path)
    lease = manager.acquire("roll")
    text, _ = approval(lease)
    with pytest.raises(AccountSubmissionError):
        manager.release_stale(text, bad_pin)
    manager.assert_held(lease)


@pytest.mark.parametrize("changes", [
    {"schema_version": "other"}, {"account": "other"}, {"stale_run_id": "a" * 32},
    {"stale_holder": {"service": "service", "revision": "rev-first", "instance": "other"}},
    {"lease_version": "old"}, {"reconciled_head_sha256": "b" * 64},
    {"released_by_owner_at": "invalid"}, {"unexpected": True}, {"old_revision_deleted": False},
])
def test_pinned_approval_must_match_exactly(tmp_path, changes):
    manager = runner(tmp_path)
    lease = manager.acquire("roll")
    with pytest.raises(AccountSubmissionError):
        manager.release_stale(*approval(lease, **changes))
    manager.assert_held(lease)


def test_approval_rejects_duplicate_fields_and_journal_movement(tmp_path):
    manager = runner(tmp_path)
    lease = manager.acquire("submit")
    text, pin = approval(lease)
    with pytest.raises(AccountSubmissionError):
        manager.release_stale('{"account":"other",' + text[1:], pin)
    session(tmp_path, lease).reserve(ORDER)
    with pytest.raises(AccountSubmissionError):
        manager.release_stale(text, pin)
    manager.assert_held(lease)


@pytest.mark.parametrize("text", ["{", "null", '{"state":"released"}', '{"state":"held","state":"released"}'])
def test_never_overwrite_bad_object(tmp_path, text):
    manager = runner(tmp_path)
    manager._objects.write_text(manager.uri, text)
    with pytest.raises(AccountSubmissionError):
        manager.acquire("register")
    assert manager._objects.read_text(manager.uri) == text


def test_unconfirmed_acquisition_leaves_no_permission_to_take_over(tmp_path, monkeypatch):
    manager = runner(tmp_path)

    def unavailable(uri):
        raise OSError("unavailable")

    monkeypatch.setattr(manager._objects, "read_text_versioned", unavailable)
    with pytest.raises(AccountSubmissionError, match="unreadable"):
        manager.acquire("observe")
    with pytest.raises(AccountSubmissionError, match="already held"):
        runner(tmp_path, "second").acquire("observe")


def test_local_read_pairs_text_and_version_across_replace(tmp_path, monkeypatch):
    objects = LocalObjectStore()
    path = tmp_path / "lease"
    uri = str(path)
    objects.create_text(uri, "released")
    previous = objects.read_text_versioned(uri)
    original = Path.open

    def replace_after_open(self, *args, **kwargs):
        handle = original(self, *args, **kwargs)
        if self == path:
            assert objects.write_text_if_version(uri, "held", previous[1])
        return handle

    monkeypatch.setattr(Path, "open", replace_after_open)
    assert objects.read_text_versioned(uri) == previous
    assert not objects.write_text_if_version(uri, "other", previous[1])


@pytest.mark.parametrize("cloud", [False, True])
def test_lost_lease_blocks_writer_authority_and_journal(tmp_path, cloud):
    manager = runner(tmp_path, cloud=cloud)
    if cloud:
        initialize_writer_ownership(manager.journal)
    lease = manager.acquire("submit")
    current = session(tmp_path, lease, cloud=cloud)
    current.require_writer_authority()
    manager.release(lease)
    with pytest.raises(AccountSubmissionError, match="not held"):
        current.require_writer_authority()
    with pytest.raises(AccountSubmissionError, match="not held"):
        current.reserve(ORDER)
    assert current.read_state()["generation"] == 0


def test_session_rejects_other_account_and_legacy_remains_opt_in(tmp_path):
    lease = runner(tmp_path).acquire("submit")
    with pytest.raises(AccountSubmissionError, match="binding"):
        session(tmp_path, lease, account="account-b")
    legacy = session(tmp_path)
    assert legacy.reserve(ORDER).attempt_id in legacy.read_state()["attempts"]


def test_no_dispatch_after_stale_release(tmp_path):
    manager = runner(tmp_path)
    lease = manager.acquire("submit")
    current = session(tmp_path, lease)
    grant = current.reserve(ORDER)
    manager.release_stale(*approval(lease))
    with pytest.raises(AccountSubmissionError, match="not held"):
        current.dispatch(grant, ORDER, lambda: pytest.fail("stale submission"))
    assert current.read_state()["generation"] == 1


def test_lost_lease_blocks_reservation_observation_and_fallback_writes(tmp_path):
    manager = runner(tmp_path)
    lease = manager.acquire("observe")
    risk = guard(tmp_path, session=session(tmp_path, lease), initialize=True)
    before = risk._store.load()
    manager.release(lease)
    with pytest.raises(PilotCapRejected):
        risk.observe_pilot_risk(facts=snapshot())
    with pytest.raises(PilotCapRejected):
        risk.reserve_order(ORDER, facts=snapshot())
    assert risk._store.load() == before
    assert risk.session.read_state()["generation"] == 0


def test_lease_rechecked_after_loading_initialization_marker(tmp_path, monkeypatch):
    manager = runner(tmp_path)
    lease = manager.acquire("register")
    risk = guard(tmp_path, session=session(tmp_path, lease))
    load = risk._initialized.load

    def pause():
        marker = load()
        manager.release(lease)
        return marker

    monkeypatch.setattr(risk._initialized, "load", pause)
    with pytest.raises(PilotCapRejected):
        risk.initialize(approval_id="approval-a", facts=snapshot())
    assert load()[0] is None and risk._store.load()[0] is None
