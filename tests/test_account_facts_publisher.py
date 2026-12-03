"""Tests for canonical qsl.account_facts_envelope.v2 and shared publisher."""

from __future__ import annotations

import json
import pytest

from quant_platform_kit.common.account_facts_publisher import (
    ENVELOPE_SCHEMA_V2,
    build_account_facts_envelope_v2,
    publish_account_facts_envelope,
)


def test_build_account_facts_envelope_v2_validates_fields() -> None:
    env = build_account_facts_envelope_v2(
        platform="schwab",
        target_id="schwab:live",
        source_binding_id="a" * 64,
        account_scope="live",
        observed_started_at="2026-12-03T16:00:00Z",
        observed_finished_at="2026-12-03T16:00:05Z",
        balances=[{"currency": "USD", "net_assets": "112.70"}],
        broker_extensions={"broker_account_type": "MARGIN"},
    )
    assert env["schema_version"] == ENVELOPE_SCHEMA_V2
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


def test_publish_account_facts_envelope_sends_bearer_json() -> None:
    seen = {}

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

    def fake_open(req, timeout=15.0):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp()

    payload = build_account_facts_envelope_v2(
        platform="binance",
        target_id="binance:main",
        source_binding_id="b" * 64,
        account_scope="spot+flexible_earn",
        observed_started_at="2026-12-03T16:00:00Z",
        observed_finished_at="2026-12-03T16:00:05Z",
        balances=[{"currency": "USDT", "net_assets": "250.50"}],
    )
    res = publish_account_facts_envelope(
        sync_url="https://console.example/api/account-facts",
        sync_token="tok-123",
        payload=payload,
        opener=fake_open,
    )
    assert res.ok is True
    assert res.status_code == 200
    assert seen["auth"] == "Bearer tok-123"
    assert seen["body"]["schema_version"] == ENVELOPE_SCHEMA_V2
