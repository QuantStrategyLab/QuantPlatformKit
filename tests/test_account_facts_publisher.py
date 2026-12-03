"""Unit tests for canonical account-facts envelope v2 and shared HTTPS publisher."""

from __future__ import annotations

import http.client
import io
import json
from datetime import datetime
from email.message import Message
from pathlib import Path
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.response import addinfourl

import pytest

from quant_platform_kit.common.account_facts_publisher import (
    ENVELOPE_SCHEMA_V2,
    _NoRedirectHandler,
    build_account_facts_envelope_v2,
    publish_account_facts_envelope,
)


def _sample_envelope() -> dict:
    return build_account_facts_envelope_v2(
        platform="binance",
        target_id="binance:main",
        source_binding_id="b" * 64,
        account_scope="spot+flexible_earn",
        observed_started_at="2026-12-03T15:00:00Z",
        observed_finished_at="2026-12-03T15:01:00Z",
        balances=[{"currency": "USDT", "net_assets": "112.70"}],
        cash=[{"currency": "USDT", "amount": "12.70"}],
        broker_extensions={"completeness": "complete_for_scope"},
    )


def test_build_account_facts_envelope_v2_validates_fields_and_defaults():
    env = _sample_envelope()
    assert env["schema_version"] == ENVELOPE_SCHEMA_V2
    assert env["broker_reported_balances"] == [{"currency": "USDT", "net_assets": "112.70"}]
    assert env["cash"] == [{"currency": "USDT", "amount": "12.70"}]
    assert env["broker_extensions"] == {"completeness": "complete_for_scope"}

    # cash=None defaults to empty list and omits broker_extensions when None.
    minimal = build_account_facts_envelope_v2(
        platform="ibkr",
        target_id="ibkr:main",
        source_binding_id="a" * 64,
        account_scope="live",
        observed_started_at="2026-12-03T15:00:00Z",
        observed_finished_at="2026-12-03T15:00:00Z",
        balances=[{"currency": "USD", "net_assets": "0"}],
        cash=None,
    )
    assert minimal["cash"] == []
    assert "broker_extensions" not in minimal

    # Whitespace identity rejected.
    with pytest.raises(ValueError, match="invalid_platform"):
        build_account_facts_envelope_v2(
            platform="   ",
            target_id="ibkr:main",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T15:00:00Z",
            observed_finished_at="2026-12-03T15:01:00Z",
            balances=[],
        )

    # Reversed or non-UTC timestamps rejected.
    with pytest.raises(ValueError, match="observed_window_reversed"):
        build_account_facts_envelope_v2(
            platform="ibkr",
            target_id="ibkr:main",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T15:05:00Z",
            observed_finished_at="2026-12-03T15:01:00Z",
            balances=[],
        )

    with pytest.raises(ValueError, match="invalid_observed_started_at"):
        build_account_facts_envelope_v2(
            platform="ibkr",
            target_id="ibkr:main",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T15:00:00",
            observed_finished_at="2026-12-03T15:01:00Z",
            balances=[],
        )

    # Non-string amounts, bad decimals, and duplicate currencies rejected.
    with pytest.raises(ValueError, match="invalid_balance_row"):
        build_account_facts_envelope_v2(
            platform="ibkr",
            target_id="ibkr:main",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T15:00:00Z",
            observed_finished_at="2026-12-03T15:01:00Z",
            balances=[{"currency": "USD", "net_assets": 100.5}],  # type: ignore[list-item]
        )

    with pytest.raises(ValueError, match="invalid_cash_row"):
        build_account_facts_envelope_v2(
            platform="ibkr",
            target_id="ibkr:main",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T15:00:00Z",
            observed_finished_at="2026-12-03T15:01:00Z",
            balances=[{"currency": "USD", "net_assets": "10.00"}],
            cash=[{"currency": "USD", "amount": "NaN"}],
        )

    with pytest.raises(ValueError, match="duplicate_balance_currency"):
        build_account_facts_envelope_v2(
            platform="ibkr",
            target_id="ibkr:main",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T15:00:00Z",
            observed_finished_at="2026-12-03T15:01:00Z",
            balances=[
                {"currency": "USD", "net_assets": "10.00"},
                {"currency": "USD", "net_assets": "20.00"},
            ],
        )


def test_publish_account_facts_envelope_success_and_validation_guards():
    payload = _sample_envelope()
    captured: list[urllib_request.Request] = []

    class _FakeResp:
        status = 200

        def getcode(self):
            return 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _opener(req, timeout=None):
        captured.append(req)
        return _FakeResp()

    res = publish_account_facts_envelope(
        sync_url="https://console.example.invalid/api/account-facts/sync",
        sync_token="tok-123",
        payload=payload,
        opener=_opener,
    )
    assert res.ok is True
    assert res.status_code == 200
    assert len(captured) == 1
    assert captured[0].get_header("Authorization") == "Bearer tok-123"
    assert json.loads(captured[0].data.decode("utf-8")) == payload

    # Invalid/empty/whitespace/non-str tokens fail closed.
    for bad_token in ("", "   ", "tok with space", "tok\nnewline", None):
        r = publish_account_facts_envelope(
            sync_url="https://console.example.invalid/api/account-facts/sync",
            sync_token=bad_token,  # type: ignore[arg-type]
            payload=payload,
            opener=_opener,
        )
        assert r.ok is False
        assert r.error_code == "sync_config_invalid"

    # Malformed / non-HTTPS / credentialed URLs fail closed.
    for bad_url in (
        "http://console.example.invalid/sync",
        "https://",
        "https://user:pass@console.example.invalid/sync",
        "https://console.example.invalid:99999/sync",
        "https://console.example.invalid/sync\nX-Inject: 1",
    ):
        r = publish_account_facts_envelope(
            sync_url=bad_url,
            sync_token="tok-123",
            payload=payload,
            opener=_opener,
        )
        assert r.ok is False
        assert r.error_code == "sync_config_invalid"

    # Wrong schema_version rejected before HTTP.
    bad_schema = publish_account_facts_envelope(
        sync_url="https://console.example.invalid/sync",
        sync_token="tok-123",
        payload={"schema_version": "other.v1"},
        opener=_opener,
    )
    assert bad_schema.ok is False
    assert bad_schema.error_code == "invalid_envelope_schema"

    # Non-JSON-serializable payload returns dedicated serialization error code.
    unserializable = dict(payload)
    unserializable["broker_extensions"] = {"ts": datetime(2026, 12, 3)}
    ser_err = publish_account_facts_envelope(
        sync_url="https://console.example.invalid/sync",
        sync_token="tok-123",
        payload=unserializable,
        opener=_opener,
    )
    assert ser_err.ok is False
    assert ser_err.error_code == "payload_serialization_failed"


def test_publish_account_facts_envelope_blocks_redirects_via_real_opener_and_handles_errors(monkeypatch):
    payload = _sample_envelope()

    # Exercise the real urllib_request.build_opener(_NoRedirectHandler()) pipeline with a 302 response.
    closed_fps: list[bool] = []

    class _TrackingBytesIO(io.BytesIO):
        def close(self):
            closed_fps.append(True)
            super().close()

    class _FakeHTTPSHandler(urllib_request.HTTPSHandler):
        def https_open(self, req):
            headers = Message()
            headers["Location"] = "https://attacker.example.invalid/steal"
            resp = addinfourl(_TrackingBytesIO(b""), headers, req.full_url, code=302)
            resp.msg = "Found"
            return resp

    real_build_opener = urllib_request.build_opener

    def _build_with_fake_https(*handlers):
        return real_build_opener(_FakeHTTPSHandler(), *handlers)

    monkeypatch.setattr(urllib_request, "build_opener", _build_with_fake_https)

    redir_res = publish_account_facts_envelope(
        sync_url="https://console.example.invalid/api/account-facts/sync",
        sync_token="tok-secret",
        payload=payload,
    )
    assert redir_res.ok is False
    assert redir_res.status_code == 302
    assert redir_res.error_code == "redirect_forbidden"
    assert closed_fps, "blocked redirect must close the underlying response stream"

    # Non-redirect 304 is reported as http_304, not redirect_forbidden.
    def _http_304(req, timeout=None):
        raise urllib_error.HTTPError(req.full_url, 304, "Not Modified", Message(), None)

    r304 = publish_account_facts_envelope(
        sync_url="https://console.example.invalid/sync",
        sync_token="tok-123",
        payload=payload,
        opener=_http_304,
    )
    assert r304.ok is False
    assert r304.status_code == 304
    assert r304.error_code == "http_304"

    # Network error maps to network_error; programming errors (TypeError) are NOT swallowed.
    def _net_err(req, timeout=None):
        raise urllib_error.URLError("connection refused")

    rnet = publish_account_facts_envelope(
        sync_url="https://console.example.invalid/sync",
        sync_token="tok-123",
        payload=payload,
        opener=_net_err,
    )
    assert rnet.ok is False
    assert rnet.error_code == "network_error"

    # Non-ASCII URL/token rejected cleanly, and http.client.HTTPException maps to network_error.
    assert publish_account_facts_envelope(
        sync_url="https://console.example.invalid/sync",
        sync_token="tok-中文",
        payload=payload,
        opener=_http_304,
    ).error_code == "sync_config_invalid"

    assert publish_account_facts_envelope(
        sync_url="https://console.example.invalid/sync/中文",
        sync_token="tok-123",
        payload=payload,
        opener=_http_304,
    ).error_code == "sync_config_invalid"

    def _http_exc(req, timeout=None):
        raise http.client.BadStatusLine("bad status line")

    assert publish_account_facts_envelope(
        sync_url="https://console.example.invalid/sync",
        sync_token="tok-123",
        payload=payload,
        opener=_http_exc,
    ).error_code == "network_error"

    # Schema file is valid Draft 2020-12 and builder output validates end-to-end.
    jsonschema = pytest.importorskip("jsonschema")
    schema_path = Path(__file__).resolve().parents[1] / "schemas" / "account-facts-envelope.v2.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    validator.validate(payload)

    # Offset RFC 3339 timestamps are normalized to canonical UTC 'Z' and validate against schema.
    offset_env = build_account_facts_envelope_v2(
        platform="schwab",
        target_id="schwab:live",
        source_binding_id="c" * 64,
        account_scope="live",
        observed_started_at="2026-12-03T23:00:00+08:00",
        observed_finished_at="2026-12-03T23:01:00.500+08:00",
        balances=[{"currency": "USD", "net_assets": "50.00"}],
        broker_extensions={},
    )
    assert offset_env["observed_started_at"] == "2026-12-03T15:00:00Z"
    assert offset_env["observed_finished_at"] == "2026-12-03T15:01:00.5Z"
    assert "broker_extensions" not in offset_env
    validator.validate(offset_env)

    # Non-RFC3339 timestamps (space separator, basic format, colon-less offset) fail closed.
    for bad_ts in (
        "2026-12-03 15:00:00Z",
        "20261203T150000Z",
        "2026-12-03T15:00:00+0000",
        "2026-12-03T15:00:00+00:00:00",
    ):
        with pytest.raises(ValueError, match="invalid_observed_started_at"):
            build_account_facts_envelope_v2(
                platform="ibkr",
                target_id="ibkr:main",
                source_binding_id="a" * 64,
                account_scope="live",
                observed_started_at=bad_ts,
                observed_finished_at="2026-12-03T15:01:00Z",
                balances=[],
            )

    # Non-list balance/cash rows and non-dict broker_extensions fail closed.
    with pytest.raises(ValueError, match="invalid_balance_rows"):
        build_account_facts_envelope_v2(
            platform="ibkr",
            target_id="ibkr:main",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T15:00:00Z",
            observed_finished_at="2026-12-03T15:01:00Z",
            balances="not-a-list",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="invalid_cash_rows"):
        build_account_facts_envelope_v2(
            platform="ibkr",
            target_id="ibkr:main",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T15:00:00Z",
            observed_finished_at="2026-12-03T15:01:00Z",
            balances=[],
            cash={"currency": "USD"},  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="invalid_broker_extensions"):
        build_account_facts_envelope_v2(
            platform="ibkr",
            target_id="ibkr:main",
            source_binding_id="a" * 64,
            account_scope="live",
            observed_started_at="2026-12-03T15:00:00Z",
            observed_finished_at="2026-12-03T15:01:00Z",
            balances=[],
            broker_extensions=["bad"],  # type: ignore[arg-type]
        )

    # publish_account_facts_envelope rejects hand-crafted schema-invalid payloads even with v2 schema_version.
    for invalid_payload in (
        {"schema_version": ENVELOPE_SCHEMA_V2},
        {**payload, "unexpected_key": 1},
        {**payload, "broker_reported_balances": [{"currency": "USD", "net_assets": "NaN"}]},
        {**payload, "observed_started_at": "2026-12-03 15:00:00Z"},
    ):
        res_bad = publish_account_facts_envelope(
            sync_url="https://console.example.invalid/sync",
            sync_token="tok-123",
            payload=invalid_payload,
            opener=_http_304,
        )
        assert res_bad.ok is False
        assert res_bad.error_code == "invalid_envelope_schema"

    # Control characters (e.g. NUL) in token or URL fail closed as sync_config_invalid.
    assert publish_account_facts_envelope(
        sync_url="https://console.example.invalid/sync",
        sync_token="tok\x00evil",
        payload=payload,
        opener=_http_304,
    ).error_code == "sync_config_invalid"
    assert publish_account_facts_envelope(
        sync_url="https://console.example.invalid/sync\x00evil",
        sync_token="tok-123",
        payload=payload,
        opener=_http_304,
    ).error_code == "sync_config_invalid"

    # Location-less 302 and 308 redirects through real opener fail closed and close stream.
    for status_code in (302, 308):
        closed_edge: list[bool] = []

        class _EdgeBytesIO(io.BytesIO):
            def close(self):
                closed_edge.append(True)
                super().close()

        class _EdgeHTTPSHandler(urllib_request.HTTPSHandler):
            def https_open(self, req):
                headers = Message()
                if status_code == 308:
                    headers["Location"] = "https://attacker.example.invalid/steal"
                resp = addinfourl(_EdgeBytesIO(b""), headers, req.full_url, code=status_code)
                resp.msg = "Redirect"
                return resp

        monkeypatch.setattr(
            urllib_request,
            "build_opener",
            lambda *handlers, _h=_EdgeHTTPSHandler: real_build_opener(_h(), *handlers),
        )
        edge_res = publish_account_facts_envelope(
            sync_url="https://console.example.invalid/api/account-facts/sync",
            sync_token="tok-secret",
            payload=payload,
        )
        assert edge_res.ok is False
        assert edge_res.status_code == status_code
        assert edge_res.error_code == "redirect_forbidden"
        assert closed_edge

    def _buggy_opener(req, timeout=None):
        raise TypeError("unexpected_signature_bug")

    with pytest.raises(TypeError, match="unexpected_signature_bug"):
        publish_account_facts_envelope(
            sync_url="https://console.example.invalid/sync",
            sync_token="tok-123",
            payload=payload,
            opener=_buggy_opener,
        )
