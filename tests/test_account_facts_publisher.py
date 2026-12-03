"""Tests for canonical qsl.account_facts_envelope.v2 and shared publisher."""

from __future__ import annotations

import io
import json
from urllib import error as urllib_error
import pytest

from quant_platform_kit.common.account_facts_publisher import (
    ENVELOPE_SCHEMA_V2,
    _NoRedirectHandler,
    build_account_facts_envelope_v2,
    publish_account_facts_envelope,
)


def _sample_payload() -> dict:
    return build_account_facts_envelope_v2(
        platform="schwab",
        target_id="schwab:live",
        source_binding_id="a" * 64,
        account_scope="live",
        observed_started_at="2026-12-03T16:00:00Z",
        observed_finished_at="2026-12-03T16:00:05Z",
        balances=[{"currency": "USD", "net_assets": "112.70"}],
        cash=[{"currency": "USD", "amount": "12.50"}],
        broker_extensions={"broker_account_type": "MARGIN"},
    )


def test_build_account_facts_envelope_v2_validates_balances_and_cash() -> None:
    env = _sample_payload()
    assert env["schema_version"] == ENVELOPE_SCHEMA_V2
    assert env["cash"] == [{"currency": "USD", "amount": "12.50"}]
    assert env["broker_extensions"] == {"broker_account_type": "MARGIN"}

    with pytest.raises(ValueError):
        build_account_facts_envelope_v2(
            platform="schwab",
            target_id="schwab:live",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T16:00:00Z",
            observed_finished_at="2026-12-03T16:00:05Z",
            balances=[{"currency": "USD", "net_assets": "bad"}],
        )

    with pytest.raises(ValueError):
        build_account_facts_envelope_v2(
            platform="schwab",
            target_id="schwab:live",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T16:00:00Z",
            observed_finished_at="2026-12-03T16:00:05Z",
            balances=[{"currency": "USD", "net_assets": "100.00"}],
            cash=[{"currency": "USD", "amount": "NaN"}],
        )


def test_publish_account_facts_envelope_sends_bearer_json_and_requires_explicit_2xx() -> None:
    seen = {}

    class _Resp:
        def __init__(self, status):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

    def fake_open(req, timeout=15.0):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp(201)

    res = publish_account_facts_envelope(
        sync_url="https://console.example/api/account-facts",
        sync_token="tok-123",
        payload=_sample_payload(),
        opener=fake_open,
    )
    assert res.ok is True
    assert res.status_code == 201
    assert seen["auth"] == "Bearer tok-123"
    assert seen["body"]["schema_version"] == ENVELOPE_SCHEMA_V2

    # Missing integer status fails closed
    no_status = publish_account_facts_envelope(
        sync_url="https://console.example/api/account-facts",
        sync_token="tok-123",
        payload=_sample_payload(),
        opener=lambda _req, timeout=15.0: _Resp(None),
    )
    assert no_status.ok is False
    assert no_status.error_code == "invalid_response_status"


def test_publish_rejects_malformed_urls_redirects_http_and_network_errors() -> None:
    payload = _sample_payload()
    for bad_url in (
        "http://console.example/api/account-facts",
        "https://user:pass@console.example/api/account-facts",
        "https://console.example:99999/api/account-facts",
        "https://console.example/api/account facts",
        "https:///no-host",
    ):
        res = publish_account_facts_envelope(
            sync_url=bad_url,
            sync_token="tok-123",
            payload=payload,
            opener=lambda *_a, **_kw: pytest.fail("must not open invalid URL"),
        )
        assert res.ok is False
        assert res.error_code == "sync_config_invalid"

    # Redirect handler forbids 3xx redirects so Bearer token never leaks
    handler = _NoRedirectHandler()
    with pytest.raises(urllib_error.HTTPError) as exc_info:
        handler.redirect_request(
            type("_Req", (), {"full_url": "https://console.example/api"})(),
            io.BytesIO(b""),
            302,
            "Found",
            {},
            "http://evil.example/",
        )
    assert exc_info.value.code == 302

    def raise_redirect(_req, timeout=15.0):
        raise urllib_error.HTTPError("https://console.example/api", 302, "Found", {}, None)

    redir = publish_account_facts_envelope(
        sync_url="https://console.example/api/account-facts",
        sync_token="tok-123",
        payload=payload,
        opener=raise_redirect,
    )
    assert redir.ok is False
    assert redir.status_code == 302
    assert redir.error_code == "redirect_forbidden"

    def raise_503(_req, timeout=15.0):
        raise urllib_error.HTTPError("https://console.example/api", 503, "Unavailable", {}, None)

    http_err = publish_account_facts_envelope(
        sync_url="https://console.example/api/account-facts",
        sync_token="tok-123",
        payload=payload,
        opener=raise_503,
    )
    assert http_err.ok is False
    assert http_err.status_code == 503
    assert http_err.error_code == "http_503"

    def raise_net(_req, timeout=15.0):
        raise OSError("connection refused")

    net_err = publish_account_facts_envelope(
        sync_url="https://console.example/api/account-facts",
        sync_token="tok-123",
        payload=payload,
        opener=raise_net,
    )
    assert net_err.ok is False
    assert net_err.status_code is None
    assert net_err.error_code == "network_error"
