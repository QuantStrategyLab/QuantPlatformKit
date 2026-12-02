"""Durable compare-and-set store for the ``PILOT_LIVE`` cap guard.

:class:`FilePilotCapStateStore` implements
:class:`~quant_platform_kit.common.pilot_cap_guarded_execution_port.PilotCapStateStore`
using process/thread-safe local POSIX storage.  A sidecar ``flock`` serializes
readers and writers, and the state file is replaced atomically.

The store re-raises unexpected backend failures, including parent-directory
``fsync`` failures.  A caller that cannot prove the state was written must
refuse new risk instead of assuming the operation succeeded.

Cloud-backed stores live in the edge :mod:`quant_platform_kit.cloud` package so
this module carries no cloud SDK dependency.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def _validate_document(document: object) -> str:
    if not isinstance(document, str):
        raise TypeError("document must be a string")
    if not document:
        raise ValueError("document must not be empty")
    return document


class FilePilotCapStateStore:
    """Durable local POSIX store.

    ``path`` must be an absolute, regular-file path.  The sidecar
    ``<path>.lock`` is created on first use with mode ``0o600``.  Symlinks are
    refused for both files because following one would let a writer escape the
    intended state location.
    """

    def __init__(self, path: str | Path) -> None:
        if isinstance(path, str) and not path:
            raise ValueError("state path must not be empty")
        if not isinstance(path, (str, os.PathLike)):
            raise TypeError("state path must be a string or Path")
        target = Path(path)
        if not target.is_absolute():
            raise ValueError("state path must be absolute")
        if target.exists() and not target.is_file():
            raise ValueError("state path must be a regular file")
        if target.is_symlink():
            raise ValueError("state path must not be a symlink")
        lock_path = Path(f"{target}.lock")
        if lock_path.is_symlink():
            raise ValueError("lock path must not be a symlink")
        if lock_path.exists() and not lock_path.is_file():
            raise ValueError("lock path must be a regular file")
        self._path = target
        self._lock_path = lock_path

    def load(self) -> tuple[str | None, Any]:
        with self._locked():
            return self._read_locked()

    def compare_and_set(self, document: str, version: Any) -> bool:
        document = _validate_document(document)
        if isinstance(version, bool):
            raise ValueError("version must not be a boolean")
        with self._locked():
            _, current = self._read_locked()
            if version != current:
                return False
            self._write_locked(document)
            return True

    def _assert_paths_safe(self) -> None:
        # These checks catch a path that became a symlink after construction.
        # ``O_NOFOLLOW`` closes the remaining check-to-open race.
        if self._path.is_symlink():
            raise ValueError("state path must not be a symlink")
        if self._path.exists() and not self._path.is_file():
            raise ValueError("state path must be a regular file")
        if self._lock_path.is_symlink():
            raise ValueError("lock path must not be a symlink")
        if self._lock_path.exists() and not self._lock_path.is_file():
            raise ValueError("lock path must be a regular file")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        import fcntl

        self._assert_paths_safe()
        try:
            descriptor = os.open(
                self._lock_path,
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                0o600,
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("lock path must not be a symlink") from exc
            raise
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("lock path must be a regular file")
            os.fchmod(descriptor, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def _read_locked(self) -> tuple[str | None, Any]:
        try:
            descriptor = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None, 0
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("state path must not be a symlink") from exc
            raise
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("state path must be a regular file")
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                data = handle.read()
        finally:
            os.close(descriptor)
        token = (
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            hashlib.sha256(data).hexdigest(),
        )
        return data.decode("utf-8"), token

    def _write_locked(self, document: str) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=self._path.parent,
            prefix=f".{self._path.name}.",
            suffix=".tmp",
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = -1
                os.fchmod(handle.fileno(), 0o600)
                handle.write(document.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            if self._path.is_symlink():
                raise ValueError("state path must not be a symlink")
            os.replace(temporary, self._path)
        except BaseException:
            if descriptor != -1:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)
            raise
        self._fsync_parent()

    def _fsync_parent(self) -> None:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        descriptor = os.open(self._path.parent, flags)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


__all__ = ("FilePilotCapStateStore",)
