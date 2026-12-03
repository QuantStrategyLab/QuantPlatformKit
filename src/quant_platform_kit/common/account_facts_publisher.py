"""Canonical account-facts envelope v2 contract and shared HTTP publisher for all brokers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib import error as urllib_error
from urllib import request as urllib_request

ENVELOPE_SCHEMA_V2 = "qsl.account_facts_envelope.v2"
DECIMAL_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")


@dataclass(frozen=True)
class AccountFactsPublishResult:
    ok: bool
    status_code: int | None
    error_code: str | None = None


def build_account_facts_envelope_v2(
    *,
    platform: str,
    target_id: str,
    source_binding_id: str,
    account_scope: str,
    observed_started_at: str,
    observed_finished_at: str,
    balances: list[dict[str, str]],
    cash: list[dict[str, str]] | None = None,
    broker_extensions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a platform-agnostic v2 account-facts envelope."""
    if not platform or not target_id or not source_binding_id or not account_scope:
        raise ValueError("account_facts_identity_required")
    for row in balances:
        currency = str(row.get("currency") or "")
        net_assets = str(row.get("net_assets") or "")
        if not currency or not DECIMAL_RE.fullmatch(net_assets):
            raise ValueError(f"invalid_balance_row:{currency!r}")
    payload: dict[str, Any] = {
        "schema_version": ENVELOPE_SCHEMA_V2,
        "platform": platform,
        "target_id": target_id,
        "source_binding_id": source_binding_id,
        "account_scope": account_scope,
        "observed_started_at": observed_started_at,
        "observed_finished_at": observed_finished_at,
        "broker_reported_balances": balances,
        "cash": cash or [],
    }
    if broker_extensions:
        payload["broker_extensions"] = dict(broker_extensions)
    return payload


def publish_account_facts_envelope(
    *,
    sync_url: str,
    sync_token: str,
    payload: dict[str, Any],
    timeout_seconds: float = 15.0,
    opener: Callable[..., Any] | None = None,
) -> AccountFactsPublishResult:
    """POST a validated account-facts envelope with Bearer auth (fail-closed)."""
    if not sync_url.startswith("https://") or not sync_token:
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="sync_config_invalid")
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    req = urllib_request.Request(
        sync_url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {sync_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    send = opener or urllib_request.urlopen
    try:
        with send(req, timeout=timeout_seconds) as resp:
            code = getattr(resp, "status", 200)
            return AccountFactsPublishResult(ok=200 <= code < 300, status_code=code)
    except urllib_error.HTTPError as exc:
        return AccountFactsPublishResult(ok=False, status_code=exc.code, error_code=f"http_{exc.code}")
    except Exception:
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="network_error")
