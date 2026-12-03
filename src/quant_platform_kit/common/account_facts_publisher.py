"""Canonical account-facts envelope v2 contract and shared HTTP publisher for all brokers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

ENVELOPE_SCHEMA_V2 = "qsl.account_facts_envelope.v2"
DECIMAL_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")


@dataclass(frozen=True)
class AccountFactsPublishResult:
    ok: bool
    status_code: int | None
    error_code: str | None = None


class _NoRedirectHandler(urllib_request.HTTPRedirectHandler):
    """Forbid all HTTP redirects so Bearer tokens never leak cross-origin or downgrade."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib_error.HTTPError(
            req.full_url,
            code,
            "redirect_forbidden",
            headers,
            fp,
        )


def _validate_money_rows(rows: list[dict[str, Any]], *, field: str, kind: str) -> list[dict[str, str]]:
    if not isinstance(rows, list):
        raise ValueError(f"invalid_{kind}_rows")
    normalized: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"invalid_{kind}_row")
        currency = str(row.get("currency") or "").strip()
        amount = str(row.get(field) or "").strip()
        if not currency or not DECIMAL_RE.fullmatch(amount):
            raise ValueError(f"invalid_{kind}_row:{currency!r}")
        normalized.append({"currency": currency, field: amount})
    return normalized


def _validate_https_sync_url(sync_url: str) -> str:
    if not isinstance(sync_url, str):
        raise ValueError("sync_url_invalid")
    trimmed = sync_url.strip()
    if not trimmed or any(ch.isspace() for ch in trimmed):
        raise ValueError("sync_url_invalid")
    parsed = urllib_parse.urlsplit(trimmed)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("sync_url_invalid")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("sync_url_invalid") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("sync_url_invalid")
    return trimmed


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
    norm_balances = _validate_money_rows(balances, field="net_assets", kind="balance")
    norm_cash = _validate_money_rows(cash or [], field="amount", kind="cash")
    payload: dict[str, Any] = {
        "schema_version": ENVELOPE_SCHEMA_V2,
        "platform": platform,
        "target_id": target_id,
        "source_binding_id": source_binding_id,
        "account_scope": account_scope,
        "observed_started_at": observed_started_at,
        "observed_finished_at": observed_finished_at,
        "broker_reported_balances": norm_balances,
        "cash": norm_cash,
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
    """POST a validated account-facts envelope with Bearer auth (no redirects, fail-closed)."""
    if not isinstance(sync_token, str) or not sync_token.strip() or any(ch.isspace() for ch in sync_token):
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="sync_config_invalid")
    try:
        validated_url = _validate_https_sync_url(sync_url)
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        req = urllib_request.Request(
            validated_url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {sync_token.strip()}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
    except Exception:
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="sync_config_invalid")

    send = opener if opener is not None else urllib_request.build_opener(_NoRedirectHandler()).open
    try:
        with send(req, timeout=timeout_seconds) as resp:
            code = getattr(resp, "status", None)
            if not isinstance(code, int):
                return AccountFactsPublishResult(ok=False, status_code=None, error_code="invalid_response_status")
            if 200 <= code < 300:
                return AccountFactsPublishResult(ok=True, status_code=code)
            return AccountFactsPublishResult(ok=False, status_code=code, error_code=f"http_{code}")
    except urllib_error.HTTPError as exc:
        err_code = "redirect_forbidden" if 300 <= exc.code < 400 else f"http_{exc.code}"
        return AccountFactsPublishResult(ok=False, status_code=exc.code, error_code=err_code)
    except Exception:
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="network_error")
