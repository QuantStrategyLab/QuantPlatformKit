"""Offline tests for durable PILOT_LIVE cap state stores.

Every GCS interaction uses an in-memory fake; this module performs no network
or cloud calls.  All values are synthetic.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import sys
import threading
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.pilot_cap_guarded_execution_port import (
    PilotAccountFacts,
    PilotCapGuardedExecutionPort,
    PilotCapRejected,
)
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore
from quant_platform_kit.common.pilot_cap_state_store import FilePilotCapStateStore
from quant_platform_kit.risk.pilot_live_cap import (
    PilotCapBinding,
    pilot_cap_record_digest,
)

NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
BINDING = PilotCapBinding("synthetic", "spec-a", "broker-x", "opaque-a")


def record(
    step=1,
    *,
    signed="2026-11-30T00:00:00Z",
    caps=("1000", "2000"),
    losses=("50", "100"),
    **override,
):
    data = {
        "schema_version": "pilot-live-cap.v1",
        "strategy_id": "synthetic",
        "spec_digest": "spec-a",
        "broker": "broker-x",
        "account_key": "opaque-a",
        "signed_by": "owner",
        "signed_at": signed,
        "valid_until": "2027-06-01T00:00:00Z",
        "current_step": step,
        "steps": [
            {"step": i, "max_capital": cap, "max_loss": loss}
            for i, (cap, loss) in enumerate(zip(caps, losses), start=1)
        ],
    }
    data.update(override)
    return json.dumps(data)


def body(text: str) -> dict:
    return json.loads(json.loads(text)["body"])


class Harness:
    """A guarded port over a recording delegate with editable inputs."""

    def __init__(self, store, **kwargs):
        self.record = kwargs.pop("rec", None) or record()
        self.sent: list[OrderIntent] = []
        self.store = store
        self.clock = NOW
        self.facts = dict(
            observed_at=NOW,
            deployed_capital=400.0,
            realized_pnl=0.0,
            unrealized_pnl=0.0,
            sellable={"QQQ": 4},
        )
        delegate = SimpleNamespace(
            submit_order=lambda order: self.sent.append(order) or "report",
            cancel_order=lambda order_id: "cancelled",
        )
        options = dict(
            binding=BINDING,
            account_id="acct-a",
            delegate_account_id="acct-a",
            trusted_record_digest=pilot_cap_record_digest(self.record),
            load_record=lambda: self.record,
            load_facts=lambda: PilotAccountFacts(**self.facts),
            state_store=self.store,
            max_facts_age=timedelta(minutes=1),
            reservation_hold=timedelta(seconds=30),
            now=lambda: self.clock,
        )
        options.update(kwargs)
        self.port = PilotCapGuardedExecutionPort(delegate, **options)

    def refused(self, order: OrderIntent) -> tuple[str, ...]:
        before = len(self.sent)
        with pytest.raises(PilotCapRejected) as caught:
            self.port.submit_order(order)
        assert len(self.sent) == before
        return caught.value.reasons


def buy(quantity=1, price=100.0, **kwargs):
    return OrderIntent("QQQ", "buy", quantity, "limit", price, **kwargs)


def sell(quantity=1, **kwargs):
    return OrderIntent("QQQ", "sell", quantity, **kwargs)


# --- file store -------------------------------------------------------------


def test_file_store_rejects_empty_relative_and_directory_paths(tmp_path):
    with pytest.raises(ValueError):
        FilePilotCapStateStore("")
    with pytest.raises(ValueError):
        FilePilotCapStateStore(Path(""))
    with pytest.raises(ValueError):
        FilePilotCapStateStore("state.json")
    with pytest.raises(ValueError):
        FilePilotCapStateStore(tmp_path)
    with pytest.raises(TypeError):
        FilePilotCapStateStore(123)  # type: ignore[arg-type]


def test_file_store_rejects_symlinked_state_file(tmp_path):
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "state.json"
    link.symlink_to(target)
    with pytest.raises(ValueError):
        FilePilotCapStateStore(link)


def test_file_store_rejects_symlinked_lock_file(tmp_path):
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    path = tmp_path / "state.json"
    Path(f"{path}.lock").symlink_to(target)
    with pytest.raises(ValueError):
        FilePilotCapStateStore(path)


def test_file_store_initial_load_returns_empty_and_creates_private_lock(tmp_path):
    path = tmp_path / "state.json"
    store = FilePilotCapStateStore(path)
    assert store.load() == (None, 0)
    lock = Path(f"{path}.lock")
    assert lock.is_file()
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert not path.exists()


def test_file_store_create_update_and_stale_versions(tmp_path):
    path = tmp_path / "state.json"
    store = FilePilotCapStateStore(path)

    assert store.compare_and_set("first", 0) is True
    text, version = store.load()
    assert text == "first"
    assert version != 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    assert store.compare_and_set("duplicate", 0) is False
    assert store.load() == ("first", version)

    assert store.compare_and_set("second", version) is True
    text, next_version = store.load()
    assert text == "second"
    assert next_version != version
    assert store.compare_and_set("stale", version) is False
    assert store.load() == ("second", next_version)


def test_file_store_nonzero_version_cannot_create_missing_state(tmp_path):
    store = FilePilotCapStateStore(tmp_path / "state.json")
    assert store.compare_and_set("first", 1) is False
    assert store.load() == (None, 0)
    assert store.compare_and_set("first", 0) is True


@pytest.mark.parametrize("document", [None, b"bytes", 1, ["list"]])
def test_file_store_rejects_non_string_documents(tmp_path, document):
    store = FilePilotCapStateStore(tmp_path / "state.json")
    with pytest.raises(TypeError):
        store.compare_and_set(document, 0)  # type: ignore[arg-type]
    assert store.load() == (None, 0)


def test_file_store_rejects_empty_document_and_boolean_version(tmp_path):
    store = FilePilotCapStateStore(tmp_path / "state.json")
    with pytest.raises(ValueError):
        store.compare_and_set("", 0)
    with pytest.raises(ValueError):
        store.compare_and_set("document", False)


def test_file_store_versions_change_for_identical_fast_writes(tmp_path):
    store = FilePilotCapStateStore(tmp_path / "state.json")
    assert store.compare_and_set("same", 0) is True
    versions = []
    for _ in range(10):
        text, version = store.load()
        assert text == "same"
        versions.append(version)
        assert store.compare_and_set("same", version) is True
    assert len(set(versions)) == len(versions)


def test_file_store_symlink_swapped_after_construction_is_refused(tmp_path):
    path = tmp_path / "state.json"
    other = tmp_path / "other.json"
    other.write_text("other", encoding="utf-8")
    store = FilePilotCapStateStore(path)
    assert store.compare_and_set("state", 0) is True
    _, version = store.load()

    path.unlink()
    path.symlink_to(other)
    with pytest.raises(ValueError):
        store.load()
    with pytest.raises(ValueError):
        store.compare_and_set("next", version)

    path.unlink()
    lock = Path(f"{path}.lock")
    lock.unlink()
    lock.symlink_to(other)
    with pytest.raises(ValueError):
        store.load()


def test_file_store_failed_replace_leaves_no_partial_file(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    store = FilePilotCapStateStore(path)
    real_replace = os.replace

    def fail_replace(source, destination):
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        store.compare_and_set("document", 0)
    assert not path.exists()
    assert list(tmp_path.glob(".*.tmp")) == []

    monkeypatch.setattr(os, "replace", real_replace)
    assert store.compare_and_set("document", 0) is True
    assert store.load()[0] == "document"


def _fail_directory_fsync(monkeypatch):
    real_fsync = os.fsync

    def fail_fsync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError(errno.EIO, "synthetic directory fsync failure")
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fail_fsync)


def test_file_store_parent_fsync_failure_propagates(tmp_path, monkeypatch):
    store = FilePilotCapStateStore(tmp_path / "state.json")
    _fail_directory_fsync(monkeypatch)

    with pytest.raises(OSError) as caught:
        store.compare_and_set("document", 0)

    assert caught.value.errno == errno.EIO


def test_file_store_parent_open_failure_propagates(tmp_path, monkeypatch):
    parent = tmp_path
    store = FilePilotCapStateStore(parent / "state.json")
    real_open = os.open

    def fail_open(path, flags, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path) == parent:
            raise OSError(errno.EIO, "synthetic parent open failure")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", fail_open)
    with pytest.raises(OSError) as caught:
        store.compare_and_set("document", 0)

    assert caught.value.errno == errno.EIO


def test_file_store_parent_sync_failure_refuses_buy(tmp_path, monkeypatch):
    harness = Harness(FilePilotCapStateStore(tmp_path / "state.json"))
    _fail_directory_fsync(monkeypatch)

    with pytest.raises(PilotCapRejected) as caught:
        harness.port.submit_order(buy())

    assert caught.value.reasons == ("STATE_UNAVAILABLE",)
    assert harness.sent == []


def test_file_store_only_one_concurrent_creator_wins(tmp_path):
    store = FilePilotCapStateStore(tmp_path / "state.json")
    _, version = store.load()
    writers = 16
    barrier = threading.Barrier(writers)
    results: list[bool] = []
    errors: list[Exception] = []

    def create(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            results.append(store.compare_and_set(f"writer-{index}", version))
        except Exception as exc:  # pragma: no cover - failure detail
            errors.append(exc)

    threads = [
        threading.Thread(target=create, args=(index,)) for index in range(writers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert not any(thread.is_alive() for thread in threads)
    assert results.count(True) == 1
    assert results.count(False) == writers - 1
    assert store.load()[0].startswith("writer-")


def test_file_store_concurrent_read_modify_write_loses_no_updates(tmp_path):
    store = FilePilotCapStateStore(tmp_path / "state.json")
    workers, rounds = 8, 25
    barrier = threading.Barrier(workers)
    errors: list[Exception] = []

    def increment(worker: int) -> None:
        try:
            barrier.wait(timeout=10)
            for _ in range(rounds):
                while True:
                    text, version = store.load()
                    document = (
                        json.loads(text)
                        if text is not None
                        else {"count": 0, "writers": []}
                    )
                    document["count"] += 1
                    document["writers"].append(worker)
                    if store.compare_and_set(json.dumps(document), version):
                        break
        except Exception as exc:  # pragma: no cover - failure detail
            errors.append(exc)

    threads = [
        threading.Thread(target=increment, args=(worker,)) for worker in range(workers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors
    assert not any(thread.is_alive() for thread in threads)
    document = json.loads(store.load()[0])
    assert document["count"] == workers * rounds
    assert len(document["writers"]) == workers * rounds
    assert sorted(document["writers"]) == sorted(
        worker for worker in range(workers) for _ in range(rounds)
    )


def test_file_store_persists_guard_and_reservations_across_port_restart(tmp_path):
    path = tmp_path / "state.json"
    first = Harness(FilePilotCapStateStore(path))
    assert first.port.submit_order(buy()) == "report"

    text, version = FilePilotCapStateStore(path).load()
    assert version != 0
    stored = body(text)
    assert stored["guard"] is not None
    assert len(stored["pending"]) == 1

    restarted = Harness(FilePilotCapStateStore(path))
    # 400 deployed + 600 new + 100 reserved by the previous process exceeds 1000.
    assert restarted.refused(buy(6, 100.0)) == ("CAPITAL_EXCEEDED",)


def test_file_store_persists_max_loss_latch_across_port_restart(tmp_path):
    path = tmp_path / "state.json"
    first = Harness(FilePilotCapStateStore(path))
    assert first.port.submit_order(buy()) == "report"
    first.facts["unrealized_pnl"] = -50.0
    assert first.refused(buy()) == ("MAX_LOSS_REACHED",)
    first.facts["unrealized_pnl"] = 0.0

    restarted = Harness(FilePilotCapStateStore(path))
    assert restarted.refused(buy()) == ("MAX_LOSS_REACHED",)


# --- GCS fake ---------------------------------------------------------------


class FakeNotFound(Exception):
    code = 404


class FakePreconditionFailed(Exception):
    code = 412


class FakeHttpError(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(f"synthetic HTTP {code}")
        self.code = code


class FakeBlob:
    def __init__(self, storage: "FakeStorage") -> None:
        self.storage = storage

    @property
    def generation(self):
        return self.storage.generation

    def reload(self) -> None:
        self.storage.reload_calls += 1
        if self.storage.reload_error is not None:
            raise self.storage.reload_error
        if not self.storage.exists:
            raise FakeNotFound("object does not exist")

    def download_as_text(self, **kwargs):
        self.storage.download_calls += 1
        self.storage.download_kwargs = kwargs
        if self.storage.download_error is not None:
            raise self.storage.download_error
        if not self.storage.exists:
            raise FakeNotFound("object does not exist")
        return self.storage.text

    def upload_from_string(
        self, document, *, content_type=None, if_generation_match=None
    ):
        if self.storage.upload_error is not None:
            raise self.storage.upload_error
        self.storage.uploads.append((document, content_type, if_generation_match))
        if if_generation_match == 0:
            if self.storage.exists:
                raise FakePreconditionFailed("object already exists")
            self.storage.exists = True
            self.storage.generation = 1
        else:
            if self.storage.generation != if_generation_match:
                raise FakePreconditionFailed("generation changed")
            self.storage.generation = if_generation_match + 1
        self.storage.text = document
        return None


class FakeStorage:
    def __init__(self, *, exists=False, generation=None, text="") -> None:
        self.exists = exists
        self.generation = generation
        self.text = text
        self.reload_error: BaseException | None = None
        self.download_error: BaseException | None = None
        self.upload_error: BaseException | None = None
        self.reload_calls = 0
        self.download_calls = 0
        self.download_kwargs: dict = {}
        self.uploads: list[tuple] = []
        self.bucket_name: str | None = None
        self.object_name: str | None = None

    def bucket(self, name: str):
        self.bucket_name = name
        return SimpleNamespace(blob=self._blob)

    def _blob(self, name: str) -> FakeBlob:
        self.object_name = name
        return FakeBlob(self)


def gcs_store(
    storage: FakeStorage, uri="gs://example-bucket/state.json"
) -> GcsPilotCapStateStore:
    return GcsPilotCapStateStore(uri, client_factory=lambda: storage)


# --- GCS validation ---------------------------------------------------------


@pytest.mark.parametrize(
    "uri",
    [
        "",
        "s3://bucket/object",
        "https://bucket/object",
        "gs://example-bucket",
        "gs:///object",
        "gs://example-bucket/",
        "gs://example-bucket//object",
        "gs://example-bucket/./object",
        "gs://example-bucket/a/../b",
        "gs://example-bucket/object name",
        " gs://example-bucket/object",
    ],
)
def test_gcs_rejects_invalid_uris(uri):
    with pytest.raises(ValueError):
        GcsPilotCapStateStore(uri, client_factory=FakeStorage)


def test_gcs_rejects_non_string_uri():
    with pytest.raises(TypeError):
        GcsPilotCapStateStore(42, client_factory=FakeStorage)  # type: ignore[arg-type]


def test_gcs_parses_bucket_and_object():
    store = gcs_store(FakeStorage(), "gs://example-bucket/dir/state.json")
    assert store._bucket == "example-bucket"
    assert store._object_name == "dir/state.json"


def test_gcs_store_is_reexported_from_cloud_package():
    from quant_platform_kit import cloud

    assert cloud.GcsPilotCapStateStore is GcsPilotCapStateStore


def test_gcs_client_is_lazy_and_factory_is_cached():
    storage = FakeStorage()
    calls = []

    def factory():
        calls.append(True)
        return storage

    store = GcsPilotCapStateStore(
        "gs://example-bucket/state.json", client_factory=factory
    )
    assert calls == []
    assert store.load() == (None, 0)
    assert store.compare_and_set("document", 0) is True
    assert len(calls) == 1
    assert storage.bucket_name == "example-bucket"
    assert storage.object_name == "state.json"


def test_gcs_without_factory_imports_storage_only_on_first_use(monkeypatch):
    constructed = []

    class FakeClient:
        def __init__(self, **kwargs):
            constructed.append(kwargs)

    storage_module = types.ModuleType("google.cloud.storage")
    storage_module.Client = FakeClient
    cloud_module = types.ModuleType("google.cloud")
    cloud_module.storage = storage_module
    cloud_module.__path__ = []
    google_module = types.ModuleType("google")
    google_module.cloud = cloud_module
    google_module.__path__ = []
    monkeypatch.setitem(sys.modules, "google", google_module)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud_module)
    monkeypatch.setitem(sys.modules, "google.cloud.storage", storage_module)

    store = GcsPilotCapStateStore(
        "gs://example-bucket/state.json", project_id="synthetic-project"
    )
    assert constructed == []
    assert store._get_client() is not None
    assert constructed and constructed[0] == {"project": "synthetic-project"}


# --- GCS load ---------------------------------------------------------------


def test_gcs_load_missing_object_returns_empty():
    storage = FakeStorage(exists=False)
    assert gcs_store(storage).load() == (None, 0)
    assert storage.reload_calls == 1


def test_gcs_load_http_404_returns_empty():
    storage = FakeStorage(exists=False)
    storage.reload_error = FakeHttpError(404)
    assert gcs_store(storage).load() == (None, 0)


def test_gcs_load_returns_text_and_generation_with_consistency_guard():
    storage = FakeStorage(exists=True, generation=7, text="document")
    assert gcs_store(storage).load() == ("document", 7)
    assert storage.download_kwargs == {"encoding": "utf-8", "if_generation_match": 7}


@pytest.mark.parametrize("generation", [0, -1, None, "3", True, 3.0])
def test_gcs_load_rejects_invalid_generation(generation):
    storage = FakeStorage(exists=True, generation=generation, text="document")
    with pytest.raises(ValueError):
        gcs_store(storage).load()


@pytest.mark.parametrize(
    "error", [FakeHttpError(500), FakeHttpError(403), OSError("network")]
)
def test_gcs_load_propagates_unexpected_errors(error):
    storage = FakeStorage(exists=True, generation=3, text="document")
    storage.download_error = error
    with pytest.raises(type(error)):
        gcs_store(storage).load()


# --- GCS compare-and-set ----------------------------------------------------


def test_gcs_create_uses_generation_zero():
    storage = FakeStorage(exists=False)
    assert gcs_store(storage).compare_and_set("document", 0) is True
    assert storage.uploads == [("document", "application/json", 0)]
    assert storage.exists is True
    assert storage.generation == 1


def test_gcs_update_uses_current_generation():
    storage = FakeStorage(exists=True, generation=4, text="old")
    assert gcs_store(storage).compare_and_set("new", 4) is True
    assert storage.uploads == [("new", "application/json", 4)]
    assert storage.text == "new"
    assert storage.generation == 5


@pytest.mark.parametrize("error", [FakePreconditionFailed("stale"), FakeHttpError(412)])
def test_gcs_precondition_conflict_returns_false(error):
    storage = FakeStorage(exists=True, generation=4, text="old")
    storage.upload_error = error
    assert gcs_store(storage).compare_and_set("new", 4) is False


@pytest.mark.parametrize(
    "error", [FakeHttpError(500), FakeHttpError(403), OSError("network")]
)
def test_gcs_compare_and_set_propagates_unexpected_errors(error):
    storage = FakeStorage(exists=True, generation=4, text="old")
    storage.upload_error = error
    with pytest.raises(type(error)):
        gcs_store(storage).compare_and_set("new", 4)


@pytest.mark.parametrize("version", [None, -1, True, "4", 4.0])
def test_gcs_compare_and_set_rejects_invalid_versions(version):
    storage = FakeStorage(exists=True, generation=4, text="old")
    with pytest.raises(ValueError):
        gcs_store(storage).compare_and_set("new", version)
    assert storage.uploads == []


@pytest.mark.parametrize("document", [None, b"bytes", 1, ["list"]])
def test_gcs_compare_and_set_rejects_non_string_documents(document):
    storage = FakeStorage(exists=False)
    with pytest.raises(TypeError):
        gcs_store(storage).compare_and_set(document, 0)  # type: ignore[arg-type]
    assert storage.uploads == []


def test_gcs_compare_and_set_rejects_empty_document():
    storage = FakeStorage(exists=False)
    with pytest.raises(ValueError):
        gcs_store(storage).compare_and_set("", 0)
    assert storage.uploads == []


def test_gcs_store_persists_guard_and_reservations_across_port_restart():
    storage = FakeStorage(exists=False)
    first = Harness(gcs_store(storage))
    assert first.port.submit_order(buy()) == "report"

    text, version = gcs_store(storage).load()
    assert isinstance(version, int) and version > 0
    stored = body(text)
    assert stored["guard"] is not None
    assert len(stored["pending"]) == 1

    restarted = Harness(gcs_store(storage))
    assert restarted.refused(buy(6, 100.0)) == ("CAPITAL_EXCEEDED",)


def test_gcs_store_persists_max_loss_latch_across_port_restart():
    storage = FakeStorage(exists=False)
    first = Harness(gcs_store(storage))
    assert first.port.submit_order(buy()) == "report"
    first.facts["unrealized_pnl"] = -50.0
    assert first.refused(buy()) == ("MAX_LOSS_REACHED",)
    first.facts["unrealized_pnl"] = 0.0

    restarted = Harness(gcs_store(storage))
    assert restarted.refused(buy()) == ("MAX_LOSS_REACHED",)


def test_gcs_load_retries_reload_when_download_gets_404_after_concurrent_overwrite():
    class ConcurrentOverwriteBlob:
        def __init__(self) -> None:
            self.generation = 7
            self.reloads = 0
            self.downloads = 0
            self.last_download_kwargs: dict[str, object] = {}

        def reload(self) -> None:
            self.reloads += 1
            self.generation = 7 if self.reloads == 1 else 8

        def download_as_text(self, **kwargs):
            self.downloads += 1
            self.last_download_kwargs = kwargs
            if self.downloads == 1:
                raise FakeNotFound("stale generation 7 superseded by 8")
            return '{"rev":8}'

    blob = ConcurrentOverwriteBlob()

    class Client:
        def bucket(self, _name: str):
            return self

        def blob(self, _obj: str):
            return blob

    store = GcsPilotCapStateStore(
        "gs://example-bucket/pilot/state.json", client_factory=Client
    )
    text, version = store.load()
    assert text == '{"rev":8}'
    assert version == 8
    assert blob.reloads == 2
    assert blob.last_download_kwargs == {"encoding": "utf-8", "if_generation_match": 8}


def test_gcs_error_classification_respects_explicit_status_code_over_class_name():
    class BackendNotFound(Exception):
        code = 503

    class CustomPreconditionFailed(Exception):
        code = 500

    storage = FakeStorage(exists=True, generation=1, text="{}")
    storage.reload_error = BackendNotFound("service unavailable")
    with pytest.raises(BackendNotFound):
        gcs_store(storage).load()

    storage.reload_error = None
    storage.upload_error = CustomPreconditionFailed("internal error")
    with pytest.raises(CustomPreconditionFailed):
        gcs_store(storage).compare_and_set('{"v":1}', 1)


@pytest.mark.parametrize(
    "bad_uri",
    [
        "gs://../guard.json",
        "gs://example-user@bucket/guard.json",
        "gs://example-bucketUPPER/guard.json",
        "gs://a/guard.json",
    ],
)
def test_gcs_rejects_invalid_bucket_names(bad_uri: str):
    with pytest.raises(ValueError, match="bucket"):
        GcsPilotCapStateStore(bad_uri, client_factory=FakeStorage)
