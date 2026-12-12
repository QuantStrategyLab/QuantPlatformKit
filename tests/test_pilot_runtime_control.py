"""Pilot-only QRS reads against an injected transport."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from quant_platform_kit.common.runtime_control_client import (
    CONTROL_ACCOUNT_ENV,
    CONTROL_ENDPOINT_ENV,
    CONTROL_TOKEN_ENV,
    PilotControlRejected,
    apply_runtime_control_gate,
    require_pilot_runtime_control,
)

NOW = datetime(2026, 1, 2, 15, tzinfo=timezone.utc)
ENDPOINT = "https://console.invalid/api/internal/runtime-control-config"
ENV = {
    CONTROL_ENDPOINT_ENV: ENDPOINT,
    CONTROL_ACCOUNT_ENV: "synthetic+key",
    CONTROL_TOKEN_ENV: "synthetic",
}
APPROVAL = dict(
    platform="ibkr", account="synthetic+key", expected_target_id="ibkr/test-target",
    expected_profile="test_profile", expected_risk_tier="BALANCED_COMPOUNDING", now=NOW, env=ENV,
)


def payload():
    return {
        "schema_version": "qsl.pilot_runtime_control.v1",
        "ok": True, "configured": True, "platform": "ibkr",
        "account": "synthetic+key", "target_id": "ibkr/test-target",
        "as_of": "2026-01-02T15:00:00.000Z",
        "control": {
            "found": True, "observation_role": "active", "execution_mode": "live",
            "trading_enabled": True, "halted": False, "strategy_profile": "test_profile",
            "risk_tier": "BALANCED_COMPOUNDING", "revision": 7, "risk_revision": 0,
            "stop_revision": 2, "updated_at": "2025-12-01T11:50:00.000Z",
            "source": "durable_object", "role_source": "account_observation_role",
        },
    }


class Transport:
    def __init__(self):
        self.data = payload()
        self.headers = {"Cache-Control": "private, no-store"}
        self.status = 200
        self.requests = []
        self.error = None
        self.redirect = False

    def open(self, req, *, timeout):
        self.requests.append(req)
        assert timeout == 5
        if self.error:
            raise self.error
        raw = self.data if isinstance(self.data, bytes) else json.dumps(self.data).encode()
        response = BytesIO(raw)
        response.headers = self.headers
        response.status = self.status
        response.geturl = lambda: ENDPOINT if self.redirect else req.full_url
        return response


@pytest.fixture
def transport():
    return Transport()


def read(transport, **kwargs):
    return require_pilot_runtime_control(**{**APPROVAL, **kwargs}, opener=transport)


def refused(transport, reason="PILOT_CONTROL_UNAVAILABLE", **kwargs):
    with pytest.raises(PilotControlRejected) as exc:
        read(transport, **kwargs)
    assert exc.value.reason == str(exc.value) == reason


def test_unconfigured_only_passes_legacy(transport):
    dry_run, decision = apply_runtime_control_gate(False, platform="ibkr", account="test", env={})
    assert dry_run is False and not decision.configured and decision.trading_enabled
    refused(transport, env={})
    assert not transport.requests


@pytest.mark.parametrize("changes", [
    {CONTROL_ENDPOINT_ENV: ""}, {CONTROL_TOKEN_ENV: " "}, {CONTROL_ACCOUNT_ENV: ""},
    {CONTROL_ACCOUNT_ENV: "Synthetic+key"}, {CONTROL_ENDPOINT_ENV: ENDPOINT + "?pilot=1"},
    {CONTROL_ENDPOINT_ENV: ENDPOINT.replace("https:", "http:")},
    {CONTROL_ENDPOINT_ENV: ENDPOINT + "#fragment"},
])
def test_invalid_configuration_never_sends_token(transport, changes):
    refused(transport, env={**ENV, **changes, "ACCOUNT_NEW_RISK_GATE": "0"})
    assert not transport.requests


@pytest.mark.parametrize("changes", [
    {"platform": "other"}, {"expected_target_id": "ibkr/"}, {"expected_target_id": "other/test"},
    {"expected_profile": ""}, {"expected_profile": "snapshot_only"}, {"expected_risk_tier": " "},
    {"now": NOW.replace(tzinfo=None)},
])
def test_invalid_approval(transport, changes):
    refused(transport, **changes)
    assert not transport.requests


def test_each_check_reads_again_with_original_three_revisions(transport):
    batch = read(transport)
    assert (batch.revision, batch.risk_revision, batch.stop_revision) == (7, 0, 2)
    transport.data["as_of"] = "2026-01-02T15:00:01.000Z"
    final = read(transport, batch=batch, now=NOW + timedelta(seconds=1))
    assert final.as_of > batch.as_of and final.updated_at == batch.updated_at
    transport.data["as_of"] = "2026-01-02T15:00:03.000Z"
    next_permit = read(transport, batch=batch, now=NOW + timedelta(seconds=3))
    assert next_permit.as_of > final.as_of
    first, second, third = transport.requests
    base = {"pilot": ["1"], "platform": ["ibkr"], "account": ["synthetic+key"],
            "target_id": ["ibkr/test-target"]}
    for req in (first, second, third):
        assert req.get_method() == "GET"
        assert req.get_header("Authorization") == "Bearer synthetic"
        assert req.get_header("Cache-control") == "no-cache, no-store"
        assert "target_id=ibkr%2Ftest-target" in req.full_url
    assert parse_qs(urlsplit(first.full_url).query) == base
    assert third.full_url == second.full_url
    assert parse_qs(urlsplit(second.full_url).query) == {
        **base, "expected_revision": ["7"], "expected_risk_revision": ["0"],
        "expected_stop_revision": ["2"],
    }
    refused(transport, batch=batch, expected_profile="changed")
    assert len(transport.requests) == 3


@pytest.mark.parametrize("as_of", ["2026-01-02T15:00:01.000Z", "2026-01-02T15:00:00.500Z"])
def test_recheck_must_advance_past_previous_order(transport, as_of):
    batch = read(transport)
    transport.data["as_of"] = "2026-01-02T15:00:01.000Z"
    read(transport, batch=batch, now=NOW + timedelta(seconds=1))
    transport.data["as_of"] = as_of
    refused(transport, batch=batch, now=NOW + timedelta(seconds=3))


@pytest.mark.parametrize("key", ["revision", "risk_revision", "stop_revision"])
def test_changed_version_refuses_even_when_active_again(transport, key):
    batch = read(transport)
    transport.data["as_of"] = "2026-01-02T15:00:01.000Z"
    read(transport, batch=batch, now=NOW + timedelta(seconds=1))
    transport.data["as_of"] = "2026-01-02T15:00:03.000Z"
    transport.data["control"][key] += 2
    refused(transport, batch=batch, now=NOW + timedelta(seconds=3))


def test_replayed_batch_or_inconsistent_stop_timestamp_is_refused(transport):
    batch = read(transport)
    refused(transport, batch=batch)
    transport.data["as_of"] = "2026-01-02T15:00:01.000Z"
    transport.data["control"]["updated_at"] = NOW.isoformat()
    refused(transport, batch=batch)


@pytest.mark.parametrize(("key", "value"), [
    ("schema_version", "qsl.runtime_control_config.v1"), ("platform", "IBKR"),
    ("account", "Synthetic+key"), ("target_id", "ibkr/synthetic+key"),
    ("configured", 1), ("ok", False), ("as_of", "2026-01-02T15:00:00"),
    ("as_of", "2026-01-02T14:59:54Z"), ("as_of", "2026-01-02T15:00:06Z"),
    ("found", 1), ("observation_role", "paused"), ("execution_mode", "paper"),
    ("trading_enabled", 1), ("halted", 0), ("strategy_profile", "wrong"),
    ("risk_tier", "other"), ("revision", True), ("revision", 0), ("risk_revision", -1),
    ("stop_revision", 0), ("stop_revision", 2**53), ("stop_revision", 2.0),
    ("source", "kv"), ("role_source", "default"), ("updated_at", "invalid"),
    ("updated_at", "2026-01-02T15:00:02Z"),
])
def test_invalid_or_mismatched_fields(transport, key, value):
    obj = transport.data if key in transport.data else transport.data["control"]
    obj[key] = value
    refused(transport)


def test_every_field_is_required(transport):
    for section in (None, "control"):
        for key in payload() if section is None else payload()[section]:
            transport.data = payload()
            del (transport.data if section is None else transport.data[section])[key]
            refused(transport)


@pytest.mark.parametrize("status", [201, 204, 302, 304, 400, 401, 409, 503])
def test_non_200_never_permits(transport, status):
    transport.status = status
    refused(transport)


@pytest.mark.parametrize("headers", [
    {}, {"Cache-Control": "private"}, {"Cache-Control": "public, no-store"},
    {"Cache-Control": "private, no-store, max-age=30"},
    {"Cache-Control": "private, no-store", "Age": "1"},
    {"Cache-Control": "private, no-store", "CF-Cache-Status": "HIT"},
    {"Cache-Control": "private, no-store", "Cache-Status": "edge; hit"},
    {"Cache-Control": "private, no-store", "cache-status": "origin; hit=?1; ttl=3, edge; fwd=miss"},
])
def test_cached_or_cacheable_response(transport, headers):
    transport.headers = headers
    refused(transport)


def test_forwarded_cache_miss_is_not_a_hit(transport):
    transport.headers["Cache-Status"] = "edge; fwd=miss"
    assert read(transport).as_of == NOW


@pytest.mark.parametrize("fields", [
    {}, {"halted": True}, {"stop_revision": 3}, {"halted": False, "stop_revision": 0},
    {"halted": False, "stop_revision": 3}, {"halted": 1, "stop_revision": 3},
    *[{"halted": True, "stop_revision": value} for value in (0, -1, True, 2.0, 2**53)],
])
def test_unconfirmed_stop_receipt_is_unavailable(transport, fields):
    transport.status = 409
    transport.data = {"ok": False, "error": "pilot_stop_active", **fields}
    refused(transport)


def test_halted_control_without_valid_stop_revision_is_unavailable(transport):
    transport.data["control"].update(halted=True, stop_revision=0)
    refused(transport)


def test_halted_and_urllib_stop_receipt(transport):
    transport.data["control"]["halted"] = True
    refused(transport, "PILOT_STOP_ACTIVE")
    body = BytesIO(b'{"ok":false,"error":"pilot_stop_active","halted":true,"stop_revision":3}')
    transport.error = HTTPError(ENDPOINT, 409, "conflict", {}, body)
    refused(transport, "PILOT_STOP_ACTIVE")
    assert body.closed


@pytest.mark.parametrize("error", [TimeoutError(), ConnectionError(), HTTPError(ENDPOINT, 307, "", {}, None)])
def test_transport_errors_and_redirects(transport, error):
    transport.error = error
    refused(transport)
    assert len(transport.requests) == 1


def test_already_followed_redirect_and_malformed_payloads(transport):
    transport.redirect = True
    refused(transport)
    transport.redirect = False
    valid = json.dumps(payload()).encode()
    for raw in (b"bad", b'{"ok":false,' + valid[1:], valid.ljust(65537)):
        transport.data = raw
        refused(transport)
