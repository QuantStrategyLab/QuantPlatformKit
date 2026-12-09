"""Ordered notification marker storage and receipt validation primitives.

Pure standard library only: consumers inject their durable store, so this
module stays importable without cloud or transport SDKs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "OrderedMarkerStore",
    "StaleObservation",
    "independent_sender_receipt",
    "parse_iso_timestamp",
]


class StaleObservation(RuntimeError):
    """Raised when a marker already records a newer observation."""


def parse_iso_timestamp(
    value: Any,
    *,
    error_message: str = "notification_time_timezone_missing",
) -> datetime:
    """Parse an ISO-8601 timestamp and reject missing timezone information."""
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(error_message)
        if text.endswith(("Z", "z")):
            text = f"{text[:-1]}+00:00"
        try:
            stamp = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError(error_message) from None
    else:
        raise ValueError(error_message)
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError(error_message)
    return stamp


class OrderedMarkerStore:
    """Wrap a compare-and-set store with observation ordering checks."""

    def __init__(
        self,
        store: Any,
        observed_at: datetime | str,
        *,
        stale_message: str = "notification_observation_out_of_order",
    ) -> None:
        self.store = store
        self.observed_at = parse_iso_timestamp(observed_at)
        self.observed_at_utc = self.observed_at.astimezone(timezone.utc)
        self.observed_at_iso = self.observed_at.isoformat()
        self.stale_message = stale_message

    def read(self, key: str) -> tuple[Any, Any]:
        version, value = self.store.read(key)
        if isinstance(value, Mapping):
            previous = value.get("observed_at")
            if previous and parse_iso_timestamp(previous).astimezone(timezone.utc) > self.observed_at_utc:
                raise StaleObservation(self.stale_message)
        return version, value

    def compare_and_set(
        self,
        key: str,
        version: Any,
        value: Mapping[str, Any],
    ) -> bool:
        return self.store.compare_and_set(
            key,
            version,
            {**value, "observed_at": self.observed_at_iso},
        )

    def advance(self, key: str) -> None:
        version, value = self.read(key)
        if isinstance(value, Mapping) and value.get("observed_at") != self.observed_at_iso:
            if not self.compare_and_set(key, version, value):
                raise RuntimeError("notification_marker_concurrent_update")


def independent_sender_receipt(
    receipt: Any,
    *,
    rejected_ids: Iterable[str | None] = (),
) -> str | None:
    """Return a provider receipt unless it is empty or matches a local ID."""
    if not isinstance(receipt, str):
        return None
    text = receipt.strip()
    if not text:
        return None
    normalized = text.casefold()
    namespaces = normalized.replace("/", ":").split(":")
    if any(part.strip().replace("_", "-") == "transport-ack" for part in namespaces):
        return None
    rejected_exact = {
        rejected.strip().casefold()
        for rejected in rejected_ids
        if isinstance(rejected, str) and rejected.strip()
    }
    if normalized in rejected_exact:
        return None
    return text
