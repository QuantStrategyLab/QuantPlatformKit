"""Canonical account-facts envelope v2 contract and shared HTTP publisher for all brokers."""

from __future__ import annotations

import http.client
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

ENVELOPE_SCHEMA_V2 = "qsl.account_facts_envelope.v2"
DECIMAL_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")
_RFC3339_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$"
)
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_ALLOWED_ENVELOPE_KEYS = frozenset(
    {
        "schema_version",
        "platform",
        "target_id",
        "source_binding_id",
        "account_scope",
        "observed_started_at",
        "observed_finished_at",
        "broker_reported_balances",
        "cash",
        "broker_extensions",
    }
)


@dataclass(frozen=True)
class AccountFactsPublishResult:
    ok: bool
    status_code: int | None
    error_code: str | None = None


class _NoRedirectHandler(urllib_request.HTTPRedirectHandler):
    """Forbid all HTTP redirects (including Location-less 3xx) so Bearer tokens never leak."""

    def _forbid_redirect(self, req, fp, code, headers):
        if fp is not None:
            try:
                fp.close()
            except OSError:
                pass
        raise urllib_error.HTTPError(
            req.full_url,
            code,
            "redirect_forbidden",
            headers,
            None,
        )

    def http_error_302(self, req, fp, code, msg, headers):
        self._forbid_redirect(req, fp, code, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._forbid_redirect(req, fp, code, headers)


def _require_non_empty_str(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid_{field}")
    return value.strip()


def _parse_rfc3339_utc(value: Any, *, field: str) -> tuple[str, datetime]:
    """Validate strict RFC 3339 date-time and normalize to canonical UTC 'Z' format."""
    text = _require_non_empty_str(value, field=field)
    match = _RFC3339_RE.fullmatch(text)
    if not match:
        raise ValueError(f"invalid_{field}")
    date_part, time_part, frac_part, tz_part = match.groups()
    micros = f".{frac_part[:6].ljust(6, '0')}" if frac_part else ""
    tz_norm = "+00:00" if tz_part == "Z" else tz_part
    try:
        parsed = datetime.fromisoformat(f"{date_part}T{time_part}{micros}{tz_norm}")
    except ValueError as exc:
        raise ValueError(f"invalid_{field}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"invalid_{field}")
    utc_dt = parsed.astimezone(timezone.utc)
    if utc_dt.microsecond:
        frac = f".{utc_dt.microsecond:06d}".rstrip("0")
    else:
        frac = ""
    normalized = f"{utc_dt.strftime('%Y-%m-%dT%H:%M:%S')}{frac}Z"
    return normalized, utc_dt


def _has_control_char(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _is_valid_sync_token(sync_token: Any) -> bool:
    return (
        isinstance(sync_token, str)
        and bool(sync_token)
        and all(0x21 <= ord(ch) <= 0x7E for ch in sync_token)
    )


def _validate_money_rows(rows: list[dict[str, Any]], *, field: str, kind: str) -> list[dict[str, str]]:
    if not isinstance(rows, list):
        raise ValueError(f"invalid_{kind}_rows")
    normalized: list[dict[str, str]] = []
    seen_currencies: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row.keys()) != {"currency", field}:
            raise ValueError(f"invalid_{kind}_row")
        raw_currency = row.get("currency")
        raw_amount = row.get(field)
        if not isinstance(raw_currency, str) or not isinstance(raw_amount, str):
            raise ValueError(f"invalid_{kind}_row:{raw_currency!r}")
        currency = raw_currency.strip()
        amount = raw_amount.strip()
        if not currency or not DECIMAL_RE.fullmatch(amount):
            raise ValueError(f"invalid_{kind}_row:{currency!r}")
        if currency in seen_currencies:
            raise ValueError(f"duplicate_{kind}_currency:{currency!r}")
        seen_currencies.add(currency)
        normalized.append({"currency": currency, field: amount})
    return normalized


def _validate_https_sync_url(sync_url: str) -> str:
    if not isinstance(sync_url, str) or not sync_url.isascii() or _has_control_char(sync_url):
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
    """Build a platform-agnostic v2 account-facts envelope with UTC RFC 3339 timestamps.

    Empty-dict ``broker_extensions`` is omitted from the emitted envelope (same as ``None``).
    """
    norm_platform = _require_non_empty_str(platform, field="platform")
    norm_target_id = _require_non_empty_str(target_id, field="target_id")
    norm_binding_id = _require_non_empty_str(source_binding_id, field="source_binding_id")
    norm_scope = _require_non_empty_str(account_scope, field="account_scope")
    started_str, started_dt = _parse_rfc3339_utc(observed_started_at, field="observed_started_at")
    finished_str, finished_dt = _parse_rfc3339_utc(observed_finished_at, field="observed_finished_at")
    if finished_dt < started_dt:
        raise ValueError("observed_window_reversed")
    norm_balances = _validate_money_rows(balances, field="net_assets", kind="balance")
    norm_cash = _validate_money_rows(cash if cash is not None else [], field="amount", kind="cash")
    payload: dict[str, Any] = {
        "schema_version": ENVELOPE_SCHEMA_V2,
        "platform": norm_platform,
        "target_id": norm_target_id,
        "source_binding_id": norm_binding_id,
        "account_scope": norm_scope,
        "observed_started_at": started_str,
        "observed_finished_at": finished_str,
        "broker_reported_balances": norm_balances,
        "cash": norm_cash,
    }
    if broker_extensions is not None:
        if not isinstance(broker_extensions, dict):
            raise ValueError("invalid_broker_extensions")
        if broker_extensions:
            payload["broker_extensions"] = dict(broker_extensions)
    return payload


def validate_account_facts_envelope_v2(payload: Any) -> None:
    """Validate an envelope dict strictly against the v2 account-facts contract."""
    if not isinstance(payload, dict):
        raise ValueError("invalid_envelope_schema")
    if payload.get("schema_version") != ENVELOPE_SCHEMA_V2:
        raise ValueError("invalid_envelope_schema")
    if not set(payload.keys()).issubset(_ALLOWED_ENVELOPE_KEYS):
        raise ValueError("invalid_envelope_schema")
    _require_non_empty_str(payload.get("platform"), field="platform")
    _require_non_empty_str(payload.get("target_id"), field="target_id")
    _require_non_empty_str(payload.get("source_binding_id"), field="source_binding_id")
    _require_non_empty_str(payload.get("account_scope"), field="account_scope")
    _s_str, started_dt = _parse_rfc3339_utc(payload.get("observed_started_at"), field="observed_started_at")
    _f_str, finished_dt = _parse_rfc3339_utc(payload.get("observed_finished_at"), field="observed_finished_at")
    if finished_dt < started_dt:
        raise ValueError("observed_window_reversed")
    _validate_money_rows(payload.get("broker_reported_balances"), field="net_assets", kind="balance")
    _validate_money_rows(payload.get("cash"), field="amount", kind="cash")
    if "broker_extensions" in payload and not isinstance(payload["broker_extensions"], dict):
        raise ValueError("invalid_broker_extensions")


def publish_account_facts_envelope(
    *,
    sync_url: str,
    sync_token: str,
    payload: dict[str, Any],
    timeout_seconds: float = 15.0,
    opener: Callable[..., Any] | None = None,
) -> AccountFactsPublishResult:
    """POST a validated v2 account-facts envelope with Bearer auth (no redirects, fail-closed).

    When ``opener`` is omitted, a redirect-forbidding HTTPS opener is used. Callers supplying
    a custom ``opener`` (primarily for unit tests) assume responsibility for disabling redirects.
    """
    if not _is_valid_sync_token(sync_token):
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="sync_config_invalid")
    try:
        validate_account_facts_envelope_v2(payload)
    except ValueError:
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="invalid_envelope_schema")
    try:
        validated_url = _validate_https_sync_url(sync_url)
    except ValueError:
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="sync_config_invalid")
    try:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    except (TypeError, ValueError):
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="payload_serialization_failed")
    try:
        req = urllib_request.Request(
            validated_url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {sync_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
    except ValueError:
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="sync_config_invalid")

    send = opener if opener is not None else urllib_request.build_opener(_NoRedirectHandler()).open
    try:
        with send(req, timeout=timeout_seconds) as resp:
            code = resp.getcode() if callable(getattr(resp, "getcode", None)) else getattr(resp, "status", None)
            if isinstance(code, bool) or not isinstance(code, int):
                return AccountFactsPublishResult(ok=False, status_code=None, error_code="invalid_response_status")
            if 200 <= code < 300:
                return AccountFactsPublishResult(ok=True, status_code=code)
            return AccountFactsPublishResult(ok=False, status_code=code, error_code=f"http_{code}")
    except urllib_error.HTTPError as exc:
        if getattr(exc, "fp", None) is not None:
            try:
                exc.fp.close()
            except OSError:
                pass
        err_code = "redirect_forbidden" if exc.code in _REDIRECT_STATUS_CODES else f"http_{exc.code}"
        return AccountFactsPublishResult(ok=False, status_code=exc.code, error_code=err_code)
    except (urllib_error.URLError, http.client.HTTPException, TimeoutError, OSError):
        return AccountFactsPublishResult(ok=False, status_code=None, error_code="network_error")
