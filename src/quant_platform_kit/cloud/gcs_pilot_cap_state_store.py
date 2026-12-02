"""Google Cloud Storage CAS store for the ``PILOT_LIVE`` cap guard.

:class:`GcsPilotCapStateStore` implements
:class:`~quant_platform_kit.common.pilot_cap_guarded_execution_port.PilotCapStateStore`
using object generations as the CAS token.  ``google.cloud.storage`` is
imported lazily, so callers that inject a client factory do not need the
optional cloud package installed.

The store re-raises unexpected backend failures.  A caller that cannot prove
the state was read or written must refuse new risk instead of assuming the
operation succeeded.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

_LOAD_ATTEMPTS = 3
_GCS_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")


def _validate_document(document: object) -> str:
    if not isinstance(document, str):
        raise TypeError("document must be a string")
    if not document:
        raise ValueError("document must not be empty")
    return document


def _status_code(exc: BaseException) -> int | None:
    """Return an HTTP/gRPC status code when the provider exposes one."""

    for attribute in ("code", "status_code"):
        value = getattr(exc, attribute, None)
        if callable(value):
            try:
                value = value()
            except TypeError:
                continue
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _is_not_found(exc: BaseException) -> bool:
    code = _status_code(exc)
    if code is not None:
        return code == 404
    return type(exc).__name__ == "NotFound"


def _is_precondition_failed(exc: BaseException) -> bool:
    code = _status_code(exc)
    if code is not None:
        return code == 412
    return type(exc).__name__ == "PreconditionFailed"


def _positive_generation(blob: Any) -> int:
    generation = getattr(blob, "generation", None)
    if (
        isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation <= 0
    ):
        raise ValueError("GCS object generation must be a positive integer")
    return generation


class GcsPilotCapStateStore:
    """Durable CAS store backed by one GCS object.

    ``uri`` is ``gs://<bucket>/<object>``.  ``version`` is the object's
    generation, passed to ``if_generation_match``: ``0`` creates only when the
    object is absent and a positive generation updates only when it is still
    current.
    """

    def __init__(
        self,
        uri: str,
        *,
        project_id: str | None = None,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._bucket, self._object_name = self._parse_uri(uri)
        if client_factory is not None and not callable(client_factory):
            raise TypeError("client_factory must be callable")
        self._project_id = project_id
        self._client_factory = client_factory
        self._client: Any = None

    @staticmethod
    def _parse_uri(uri: object) -> tuple[str, str]:
        if not isinstance(uri, str):
            raise TypeError("GCS URI must be a string")
        if not uri.startswith("gs://"):
            raise ValueError("GCS URI must start with gs://")
        remainder = uri[5:]
        bucket, separator, object_name = remainder.partition("/")
        if not bucket or not separator or not object_name:
            raise ValueError("GCS URI must contain a bucket and object path")
        if any(character.isspace() for character in uri):
            raise ValueError("GCS URI must not contain whitespace")
        if not _GCS_BUCKET_RE.fullmatch(bucket) or ".." in bucket:
            raise ValueError("GCS bucket name is invalid")
        parts = object_name.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError(
                "GCS object path must not contain empty, current or parent segments"
            )
        return bucket, object_name

    def _get_client(self) -> Any:
        if self._client is None:
            if self._client_factory is not None:
                self._client = self._client_factory()
            else:
                from google.cloud import storage  # type: ignore[import-not-found]

                options = {}
                if self._project_id:
                    options["project"] = self._project_id
                self._client = storage.Client(**options)
        return self._client

    def _blob(self) -> Any:
        return self._get_client().bucket(self._bucket).blob(self._object_name)

    def load(self) -> tuple[str | None, Any]:
        last_error: BaseException | None = None
        for _ in range(_LOAD_ATTEMPTS):
            blob = self._blob()
            try:
                blob.reload()
            except Exception as exc:
                if _is_not_found(exc):
                    return None, 0
                raise
            generation = _positive_generation(blob)
            try:
                # The generation guard makes metadata and text one consistent
                # pair: a concurrent overwrite (404/412) reloads fresh metadata.
                text = blob.download_as_text(
                    encoding="utf-8",
                    if_generation_match=generation,
                )
            except Exception as exc:
                if _is_not_found(exc) or _is_precondition_failed(exc):
                    last_error = exc
                    continue
                raise
            return text, generation
        if last_error is None:  # pragma: no cover - loop always returns or records
            raise RuntimeError("GCS load did not complete")
        raise last_error

    def compare_and_set(self, document: str, version: Any) -> bool:
        document = _validate_document(document)
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise ValueError("version must be a non-negative integer")
        try:
            self._blob().upload_from_string(
                document,
                content_type="application/json",
                if_generation_match=version,
            )
        except Exception as exc:
            if _is_precondition_failed(exc):
                return False
            raise
        return True


__all__ = ("GcsPilotCapStateStore",)
