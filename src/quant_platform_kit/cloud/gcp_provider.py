"""
Google Cloud 实现 — 完全兼容现有代码行为。
所有 *Provider 均为无状态单例（lazy-init client）。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field


# ══════════════════════════════════════════════════════════════════════
#  Secret Store — GCP Secret Manager
# ══════════════════════════════════════════════════════════════════════

_CONCRETE_SECRET_VERSION = re.compile(
    r"^projects/([^/]+)/secrets/([^/]+)/versions/([1-9][0-9]*)$"
)


@dataclass(frozen=True, slots=True)
class SecretValueWithMetadata:
    """Payload from one read, plus a concrete version name when the response proves it.

    ``value`` is omitted from repr and this object is not serialized or logged here.
    """

    value: str = field(repr=False)
    version_name: str | None


def _concrete_version_name(resource_name: object, secret_name: str) -> str | None:
    """Keep a concrete version resource name; never include a payload in failures."""
    if not isinstance(resource_name, str):
        return None
    match = _CONCRETE_SECRET_VERSION.fullmatch(resource_name)
    if match is None or match.group(2) != secret_name:
        return None
    return resource_name


class GcpSecretStore:
    """Read-only secret access via GCP Secret Manager."""

    def get_secret(self, secret_name: str, *, project_id: str | None = None) -> str:
        import google.cloud.secretmanager_v1 as secret_manager

        pid = project_id or _resolve_project_id()
        client = secret_manager.SecretManagerServiceClient()
        name = f"projects/{pid}/secrets/{secret_name}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        return response.payload.data.decode("utf-8")

    def get_secret_with_metadata(
        self, secret_name: str, *, project_id: str | None = None
    ) -> SecretValueWithMetadata:
        """Read latest once and keep its concrete version name when the response proves it."""
        import google.cloud.secretmanager_v1 as secret_manager

        pid = project_id or _resolve_project_id()
        client = secret_manager.SecretManagerServiceClient()
        name = f"projects/{pid}/secrets/{secret_name}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        value = response.payload.data.decode("utf-8")
        version_name = _concrete_version_name(getattr(response, "name", None), secret_name)
        return SecretValueWithMetadata(value=value, version_name=version_name)


class GcpSecretStoreReadWrite:
    """Read-write secret access for token rotation scenarios."""

    _client = None

    @property
    def client(self):
        if self._client is None:
            import google.cloud.secretmanager_v1 as secret_manager

            self._client = secret_manager.SecretManagerServiceClient()
        return self._client

    def get_secret(self, secret_name: str, *, project_id: str | None = None) -> str:
        pid = project_id or _resolve_project_id()
        name = f"projects/{pid}/secrets/{secret_name}/versions/latest"
        response = self.client.access_secret_version(request={"name": name})
        return response.payload.data.decode("utf-8")

    def create_secret(self, secret_name: str, payload: str, *, project_id: str | None = None) -> str:
        pid = project_id or _resolve_project_id()
        parent = f"projects/{pid}"
        secret = {"replication": {"automatic": {}}}
        created = self.client.create_secret(
            request={"parent": parent, "secret_id": secret_name, "secret": secret}
        )
        version = self.client.add_secret_version(
            request={"parent": created.name, "payload": {"data": payload.encode("utf-8")}}
        )
        return version.name

    def update_secret(self, secret_name: str, payload: str, *, project_id: str | None = None) -> str:
        pid = project_id or _resolve_project_id()
        parent = f"projects/{pid}/secrets/{secret_name}"
        version = self.client.add_secret_version(
            request={"parent": parent, "payload": {"data": payload.encode("utf-8")}}
        )
        return version.name

    def destroy_latest_secret(self, secret_name: str, *, project_id: str | None = None) -> None:
        """销毁所有旧版本，保留 latest（最新且未销毁的版本）。"""
        pid = project_id or _resolve_project_id()
        parent = f"projects/{pid}/secrets/{secret_name}"
        try:
            versions = list(self.client.list_secret_versions(request={"parent": parent}))
            enabled = [v for v in versions if v.state.name == "ENABLED"]
            if len(enabled) <= 1:
                return
            enabled.sort(key=lambda v: v.name, reverse=True)
            for old in enabled[1:]:
                self.client.destroy_secret_version(request={"name": old.name})
        except Exception:
            pass


# ══════════════════════════════════════════════════════════════════════
#  Object Store — GCS
# ══════════════════════════════════════════════════════════════════════

class GcpObjectStore:
    """Google Cloud Storage implementation.

    URI 格式: gs://bucket-name/path/to/blob
    """

    def __init__(self, project_id: str | None = None):
        self._project_id = project_id
        self._client = None

    @property
    def client(self):
        if self._client is None:
            from google.cloud import storage

            kwargs = {}
            if self._project_id:
                kwargs["project"] = self._project_id
            self._client = storage.Client(**kwargs)
        return self._client

    def _parse_uri(self, uri: str) -> tuple:
        """返回 (bucket_name, blob_path)。"""
        if uri.startswith("gs://"):
            path = uri[5:]
        else:
            path = uri
        bucket, _, blob = path.partition("/")
        return bucket, blob

    def read_text(self, uri: str) -> str:
        bucket, blob = self._parse_uri(uri)
        return self.client.bucket(bucket).blob(blob).download_as_text()

    def read_bytes(self, uri: str) -> bytes:
        bucket, blob = self._parse_uri(uri)
        return self.client.bucket(bucket).blob(blob).download_as_bytes()

    def write_text(self, uri: str, data: str, content_type: str = "text/plain") -> str:
        bucket, blob = self._parse_uri(uri)
        self.client.bucket(bucket).blob(blob).upload_from_string(data, content_type=content_type)
        return uri

    def create_text(self, uri: str, data: str, content_type: str = "text/plain") -> bool:
        from google.api_core.exceptions import Conflict, PreconditionFailed
        bucket, blob = self._parse_uri(uri)
        try:
            self.client.bucket(bucket).blob(blob).upload_from_string(
                data, content_type=content_type, if_generation_match=0
            )
            return True
        except (Conflict, PreconditionFailed):
            return False

    def read_text_versioned(self, uri: str) -> tuple[str, str]:
        bucket, blob_name = self._parse_uri(uri)
        blob = self.client.bucket(bucket).get_blob(blob_name)
        if blob is None or not isinstance(blob.generation, int) or blob.generation <= 0:
            raise FileNotFoundError(uri)
        # The generation guard makes the text and its version one pair.
        return blob.download_as_text(if_generation_match=blob.generation), str(blob.generation)

    def write_text_if_version(
        self, uri: str, data: str, version: str, content_type: str = "text/plain",
    ) -> bool:
        from google.api_core.exceptions import PreconditionFailed
        if not str(version).isdigit() or int(version) <= 0:
            raise ValueError("object version must be a positive generation")
        bucket, blob = self._parse_uri(uri)
        try:
            self.client.bucket(bucket).blob(blob).upload_from_string(
                data, content_type=content_type, if_generation_match=int(version)
            )
            return True
        except PreconditionFailed:
            return False

    def write_bytes(self, uri: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        bucket, blob = self._parse_uri(uri)
        self.client.bucket(bucket).blob(blob).upload_from_string(data, content_type=content_type)
        return uri

    def exists(self, uri: str) -> bool:
        bucket, blob = self._parse_uri(uri)
        return self.client.bucket(bucket).blob(blob).exists()

    def list(self, prefix: str) -> list[str]:
        bucket, path = self._parse_uri(prefix)
        return [f"gs://{bucket}/{b.name}" for b in self.client.bucket(bucket).list_blobs(prefix=path)]


# ══════════════════════════════════════════════════════════════════════
#  Document Store — Firestore
# ══════════════════════════════════════════════════════════════════════

class GcpDocumentStore:
    """Firestore implementation (collection/document model)."""

    _client = None

    @property
    def client(self):
        if self._client is None:
            from google.cloud import firestore

            self._client = firestore.Client()
        return self._client

    def get(self, collection: str, document_id: str) -> dict | None:
        doc = self.client.collection(collection).document(document_id).get()
        return doc.to_dict() if doc.exists else None

    def set(self, collection: str, document_id: str, data: dict) -> None:
        self.client.collection(collection).document(document_id).set(data)

    def update(self, collection: str, document_id: str, fields: dict) -> None:
        self.client.collection(collection).document(document_id).update(fields)

    def delete(self, collection: str, document_id: str) -> None:
        self.client.collection(collection).document(document_id).delete()

    def create_if_absent(self, collection: str, document_id: str, data: dict) -> bool:
        """Use Firestore's create precondition, never a read-then-set claim."""
        from google.api_core.exceptions import AlreadyExists

        owner_id = data.get("owner_id")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string")
        try:
            self.client.collection(collection).document(document_id).create(data, retry=None)
        except AlreadyExists:
            return False
        return True

    def delete_if_owner(self, collection: str, document_id: str, owner_id: str) -> bool:
        """Commit the owner check and delete together; propagate uncertain outcomes."""
        from google.cloud import firestore

        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string")
        document = self.client.collection(collection).document(document_id)

        @firestore.transactional
        def delete_owned(transaction):
            snapshot = document.get(transaction=transaction, retry=None)
            if not snapshot.exists or snapshot.to_dict().get("owner_id") != owner_id:
                return False
            transaction.delete(document)
            return True

        # No callback retries or business operations inside this short transaction.
        return delete_owned(self.client.transaction(max_attempts=1))


# ══════════════════════════════════════════════════════════════════════
#  Compute Discovery — GCE Instance
# ══════════════════════════════════════════════════════════════════════

class GcpComputeDiscovery:
    """Resolve GCE instance IP via Compute Engine API."""

    def resolve_instance_ip(
        self,
        instance_name: str,
        zone: str,
        *,
        project_id: str | None = None,
        prefer_internal: bool = True,
    ) -> str:
        from google.cloud import compute_v1

        pid = project_id or _resolve_project_id()
        client = compute_v1.InstancesClient()
        instance = client.get(project=pid, zone=zone, instance=instance_name)

        for iface in instance.network_interfaces:
            if prefer_internal:
                return iface.network_i_p  # typo preserved from GCE API
            for access_config in iface.access_configs:
                if access_config.nat_i_p:
                    return access_config.nat_i_p
        return instance.network_interfaces[0].network_i_p


# ══════════════════════════════════════════════════════════════════════
#  Deployment Context — Cloud Run
# ══════════════════════════════════════════════════════════════════════

class GcpDeploymentContext:
    """Google Cloud deployment context (Cloud Run, GCE, etc.)."""

    @property
    def project_id(self) -> str:
        return _resolve_project_id()

    @property
    def region(self) -> str | None:
        return os.environ.get("CLOUD_RUN_REGION") or os.environ.get("GOOGLE_CLOUD_REGION")

    def fetch_id_token(self, audience: str) -> str:
        from google.auth.transport.requests import Request
        from google.oauth2 import id_token

        return id_token.fetch_id_token(Request(), audience)


# ══════════════════════════════════════════════════════════════════════
#  Internal helpers
# ══════════════════════════════════════════════════════════════════════

def _resolve_project_id() -> str:
    """从环境或 GCP metadata 获取 project_id。"""
    env = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT")
    if env:
        return env
    try:
        import google.auth

        _, pid = google.auth.default()
        if pid:
            return pid
    except Exception:
        pass
    raise RuntimeError(
        "Cannot resolve GCP project ID. "
        "Set GOOGLE_CLOUD_PROJECT env var or configure application default credentials."
    )
