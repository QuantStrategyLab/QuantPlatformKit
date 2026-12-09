"""Focused tests for shared ordered markers and provider receipts."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from quant_platform_kit.notifications.ordered_store import (
    OrderedMarkerStore,
    StaleObservation,
    independent_sender_receipt,
    parse_iso_timestamp,
)

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 9, 12, 1, tzinfo=timezone.utc)


class FakeStore:
    def __init__(self, entries=None):
        self.entries = dict(entries or {})
        self.read_calls = []
        self.cas_calls = []
        self.cas_result = True

    def read(self, key):
        self.read_calls.append(key)
        return self.entries.get(key, (None, None))

    def compare_and_set(self, key, version, value):
        self.cas_calls.append((key, version, value))
        if self.cas_result:
            next_version = version + 1 if isinstance(version, int) else 1
            self.entries[key] = (next_version, dict(value))
        return self.cas_result


def test_read_returns_existing_version_and_value():
    store = FakeStore({"marker": (3, {"state": "open", "observed_at": NOW.isoformat()})})
    version, value = OrderedMarkerStore(store, NOW).read("marker")

    assert (version, value) == (3, {"state": "open", "observed_at": NOW.isoformat()})


def test_compare_and_set_attaches_observed_at():
    store = FakeStore()
    ordered = OrderedMarkerStore(store, NOW)

    assert ordered.compare_and_set("marker", None, {"state": "open"}) is True
    assert store.cas_calls == [
        ("marker", None, {"state": "open", "observed_at": NOW.isoformat()})
    ]


def test_newer_observation_is_rejected_as_stale():
    store = FakeStore({"marker": (2, {"observed_at": LATER.isoformat()})})
    ordered = OrderedMarkerStore(store, NOW, stale_message="custom_stale")

    with pytest.raises(StaleObservation, match="custom_stale"):
        ordered.read("marker")


def test_equal_or_older_observation_is_accepted():
    for observed_at in (NOW.isoformat(), "2026-12-09T11:59:00+00:00"):
        store = FakeStore({"marker": (1, {"observed_at": observed_at})})
        assert OrderedMarkerStore(store, NOW).read("marker")[0] == 1


def test_advance_writes_marker_with_new_observation():
    store = FakeStore({"marker": (4, {"observed_at": "2026-12-09T11:59:00+00:00"})})
    OrderedMarkerStore(store, NOW).advance("marker")

    assert store.cas_calls == [
        (
            "marker",
            4,
            {"observed_at": NOW.isoformat()},
        )
    ]


def test_advance_skips_matching_observation():
    store = FakeStore({"marker": (4, {"observed_at": NOW.isoformat()})})
    OrderedMarkerStore(store, NOW).advance("marker")

    assert store.cas_calls == []


def test_advance_raises_on_cas_conflict():
    store = FakeStore({"marker": (4, {"observed_at": "2026-12-09T11:59:00+00:00"})})
    store.cas_result = False

    with pytest.raises(RuntimeError, match="notification_marker_concurrent_update"):
        OrderedMarkerStore(store, NOW).advance("marker")


@pytest.mark.parametrize(
    "value",
    [
        "2026-12-09T12:00:00Z",
        "2026-12-09T12:00:00+00:00",
        datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc),
    ],
)
def test_parse_iso_timestamp_accepts_aware_values(value):
    assert parse_iso_timestamp(value) == NOW


@pytest.mark.parametrize(
    "value",
    [
        "2026-12-09T12:00:00",
        datetime(2026, 12, 9, 12, 0),
        "",
        None,
        123,
        "not-a-timestamp",
    ],
)
def test_parse_iso_timestamp_rejects_missing_timezone_or_invalid_values(value):
    with pytest.raises(ValueError, match="notification_time_timezone_missing"):
        parse_iso_timestamp(value)


def test_ordered_store_rejects_naive_observation():
    with pytest.raises(ValueError, match="notification_time_timezone_missing"):
        OrderedMarkerStore(FakeStore(), "2026-12-09T12:00:00")


def test_ordered_store_rejects_naive_datetime_observation():
    with pytest.raises(ValueError, match="notification_time_timezone_missing"):
        OrderedMarkerStore(FakeStore(), datetime(2026, 12, 9, 12, 0))


@pytest.mark.parametrize(
    "receipt,expected",
    [
        ("  provider-receipt-1  ", "provider-receipt-1"),
        ("", None),
        ("   ", None),
        (None, None),
        (123, None),
        ("transport-ack:local", None),
        ("transport_ack:local", None),
        ("marker-1", None),
        ("  MARKER-1  ", None),
        ("marker-10", "marker-10"),
        ("prefix-MARKER-1-suffix", "prefix-MARKER-1-suffix"),
    ],
)
def test_independent_sender_receipt(receipt, expected):
    assert independent_sender_receipt(receipt, rejected_ids=["marker-1", None, ""]) == expected


def test_independent_sender_receipt_ignores_unrelated_ids():
    assert independent_sender_receipt(
        "provider-receipt-1", rejected_ids=["other-id"]
    ) == "provider-receipt-1"


def test_ordered_store_rejects_earlier_dst_fold_observation():
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    earlier_edt = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0)
    later_est = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=1)
    store = FakeStore({"marker": (2, {"observed_at": later_est})})

    with pytest.raises(StaleObservation, match="notification_observation_out_of_order"):
        OrderedMarkerStore(store, earlier_edt).read("marker")


def test_advance_populates_observed_at_on_empty_existing_dict():
    store = FakeStore({"marker": (5, {})})
    OrderedMarkerStore(store, NOW).advance("marker")

    assert store.cas_calls == [("marker", 5, {"observed_at": NOW.isoformat()})]
