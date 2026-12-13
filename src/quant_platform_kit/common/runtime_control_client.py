"""Shared fail-closed client for Console ``GET /api/internal/runtime-control-config``.

Single source of truth consumed by broker platform adapters (IBKR, Schwab,
LongBridge, Firstrade) and digest-candidate projection. Uses stdlib only so it
imposes no broker SDK dependencies.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from quant_platform_kit.common.jsonio import strict_json_loads

CONTROL_ENDPOINT_ENV = "RUNTIME_CONTROL_CONFIG_ENDPOINT"
CONTROL_TOKEN_ENV = "RUNTIME_CONTROL_CONFIG_READ_TOKEN"
CONTROL_ACCOUNT_ENV = "RUNTIME_CONTROL_ACCOUNT_KEY"
EXPECTED_SCHEMA = "qsl.runtime_control_config.v1"
DEFAULT_TIMEOUT_SECONDS = 5.0
USER_AGENT = "QSL-Runtime-Control/1.0"

# A Cache-Status list can report a hit at any hop, as a bare or explicit boolean.
_CACHE_STATUS_HIT = re.compile(r";\s*hit\s*(?:=\s*\?1\s*)?(?=[;,]|$)", re.I)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, "redirect_refused", headers, fp)


@dataclass(frozen=True)
class RuntimeControlDecision:
    configured: bool
    ok: bool
    found: bool
    observation_role: str
    execution_mode: str
    strategy_profile: str | None
    trading_enabled: bool
    risk_tier: str | None
    revision: int | None
    reason: str

    def to_diagnostics(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "ok": self.ok,
            "found": self.found,
            "observation_role": self.observation_role,
            "execution_mode": self.execution_mode,
            "strategy_profile": self.strategy_profile,
            "trading_enabled": self.trading_enabled,
            "risk_tier": self.risk_tier,
            "revision": self.revision,
            "reason": self.reason,
        }


def _fail_closed(
    reason: str,
    *,
    found: bool = False,
    role: str = "paused",
    mode: str = "paused",
    profile: str | None = None,
    risk_tier: str | None = None,
    revision: int | None = None,
) -> RuntimeControlDecision:
    return RuntimeControlDecision(
        configured=True,
        ok=False,
        found=found,
        observation_role=role,
        execution_mode=mode,
        strategy_profile=profile,
        trading_enabled=False,
        risk_tier=risk_tier,
        revision=revision,
        reason=reason,
    )


def _valid_endpoint(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme == "https" and bool(parsed.netloc):
        return True
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}:
        return True
    return False


class PilotControlRejected(RuntimeError):
    """A pilot batch must stop. Only the fixed reason code is safe to log."""

    def __init__(self, reason: str = "PILOT_CONTROL_UNAVAILABLE") -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass
class _PilotBatchClock:
    latest_as_of: datetime | None = None


@dataclass(frozen=True)
class PilotControlPermit:
    """One QRS observation, never a substitute for the independent central halt."""

    platform: str
    account: str
    target_id: str
    strategy_profile: str
    risk_tier: str
    revision: int
    risk_revision: int
    stop_revision: int
    as_of: datetime
    updated_at: datetime
    _clock: _PilotBatchClock = field(
        default_factory=_PilotBatchClock, repr=False, compare=False, kw_only=True,
    )


def _pilot_request(
    env: Mapping[str, str], query: dict[str, str],
) -> urllib.request.Request:
    endpoint = env.get(CONTROL_ENDPOINT_ENV, "")
    token = env.get(CONTROL_TOKEN_ENV, "")
    parsed = urllib.parse.urlsplit(endpoint)
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
        or parsed.path != "/api/internal/runtime-control-config"
        or "?" in endpoint or "#" in endpoint
        or not isinstance(token, str) or not token.strip()
        or env.get(CONTROL_ACCOUNT_ENV) != query["account"]
    ):
        raise PilotControlRejected()
    return urllib.request.Request(
        endpoint + "?" + urllib.parse.urlencode(query),
        method="GET",
        headers={
            "Authorization": f"Bearer {token.strip()}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Cache-Control": "no-cache, no-store",
            "Pragma": "no-cache",
        },
    )


def _valid_revision(value: object, *, allow_zero: bool = False) -> bool:
    return type(value) is int and (0 if allow_zero else 1) <= value < 2**53


def _confirmed_stop(data: Mapping[str, Any]) -> bool:
    return data.get("halted") is True and _valid_revision(data.get("stop_revision"))


def _pilot_response(response: Any, url: str) -> dict[str, Any]:
    if response.status == 409:
        error = strict_json_loads(response.read(65536).decode("utf-8"))
        if error.get("ok") is False and error.get("error") == "pilot_stop_active" and _confirmed_stop(error):
            raise PilotControlRejected("PILOT_STOP_ACTIVE")
    if response.status != 200 or response.geturl() != url:
        raise PilotControlRejected()
    directives = {
        part.strip().lower()
        for key, value in response.headers.items() if key.lower() == "cache-control"
        for part in value.split(",")
    }
    if directives != {"private", "no-store"} or any(
        key.lower() == "age"
        or (key.lower() == "cache-status" and _CACHE_STATUS_HIT.search(value))
        or (
            key.lower() in {"x-cache", "cf-cache-status"}
            and value.lower() not in {"miss", "dynamic", "bypass"}
        )
        for key, value in response.headers.items()
    ):
        raise PilotControlRejected()
    raw = response.read(65537)
    if len(raw) > 65536:
        raise PilotControlRejected()
    return strict_json_loads(raw.decode("utf-8"))


def _read_pilot_control(req: urllib.request.Request, opener: Any) -> dict[str, Any]:
    client = opener if opener is not None else urllib.request.build_opener(_NoRedirect())
    started = time.monotonic()
    try:
        response = client.open(req, timeout=DEFAULT_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as exc:
        # urllib exposes the QRS stop receipt as an exception with a readable body.
        response = exc
    with response:
        payload = _pilot_response(response, req.full_url)
    if time.monotonic() - started > DEFAULT_TIMEOUT_SECONDS:
        raise PilotControlRejected()
    return payload


def _pilot_revisions(revision: int, risk_revision: int, stop_revision: int) -> tuple[int, int, int]:
    if not (
        _valid_revision(revision) and _valid_revision(risk_revision, allow_zero=True)
        and _valid_revision(stop_revision)
    ):
        raise PilotControlRejected()
    return revision, risk_revision, stop_revision


def require_pilot_runtime_control(
    *,
    platform: str,
    account: str,
    expected_target_id: str,
    expected_profile: str,
    expected_risk_tier: str,
    now: datetime,
    env: Mapping[str, str],
    batch: PilotControlPermit | None = None,
    opener: Any = None,
) -> PilotControlPermit:
    """Fetch a fresh permit. Reuse the first permit for sequential final checks.

    Each success advances the batch clock while preserving the initial revisions.
    Supply trusted, aware request-start time. A rejection ends the whole batch.
    """
    identity = (platform, account, expected_target_id, expected_profile, expected_risk_tier)
    if (
        any(not isinstance(v, str) or not v or v != v.strip() for v in identity)
        or platform != "ibkr" or not expected_target_id.startswith("ibkr/")
        or expected_target_id.count("/") != 1 or not expected_target_id[5:].strip()
        or expected_profile.lower() == "snapshot_only"
        or not isinstance(now, datetime) or now.utcoffset() is None
    ):
        raise PilotControlRejected()
    query = {"pilot": "1", "platform": platform, "account": account, "target_id": expected_target_id}
    pinned = None
    if batch is not None:
        if not isinstance(batch, PilotControlPermit) or identity != (
            batch.platform, batch.account, batch.target_id, batch.strategy_profile, batch.risk_tier,
        ):
            raise PilotControlRejected()
        pinned = _pilot_revisions(batch.revision, batch.risk_revision, batch.stop_revision)
        query.update(
            expected_revision=str(batch.revision),
            expected_risk_revision=str(batch.risk_revision),
            expected_stop_revision=str(batch.stop_revision),
        )
    try:
        payload = _read_pilot_control(_pilot_request(env, query), opener)
        ctrl = payload["control"]
        if _confirmed_stop(ctrl):
            raise PilotControlRejected("PILOT_STOP_ACTIVE")
        if (
            payload["schema_version"] != "qsl.pilot_runtime_control.v1"
            or payload["configured"] is not True or payload["ok"] is not True
            or (payload["platform"], payload["account"], payload["target_id"],
                ctrl["strategy_profile"], ctrl["risk_tier"]) != identity
            or ctrl["found"] is not True or ctrl["trading_enabled"] is not True
            or ctrl["halted"] is not False or ctrl["observation_role"] != "active"
            or ctrl["execution_mode"] != "live" or ctrl["source"] != "durable_object"
            or ctrl["role_source"] != "account_observation_role"
        ):
            raise PilotControlRejected()
        revisions = _pilot_revisions(ctrl["revision"], ctrl["risk_revision"], ctrl["stop_revision"])
        as_of = datetime.fromisoformat(payload["as_of"].replace("Z", "+00:00"))
        updated_at = datetime.fromisoformat(ctrl["updated_at"].replace("Z", "+00:00"))
        if abs(now - as_of) > timedelta(seconds=DEFAULT_TIMEOUT_SECONDS) or updated_at > as_of:
            raise PilotControlRejected()
        if batch is not None:
            if (
                revisions != pinned or updated_at != batch.updated_at
                or as_of <= (batch._clock.latest_as_of or batch.as_of)
            ):
                raise PilotControlRejected()
            batch._clock.latest_as_of = as_of
            return replace(batch, as_of=as_of)
        return PilotControlPermit(*identity, *revisions, as_of, updated_at)
    except PilotControlRejected:
        raise
    except Exception:
        # Transport and malformed payload exceptions can contain sensitive data.
        raise PilotControlRejected() from None


def fetch_runtime_control_config(
    *,
    platform: str,
    account: str,
    env: Mapping[str, str] | None = None,
    opener: Any = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    allow_null_strategy_profile: bool = False,
) -> RuntimeControlDecision:
    """Query Console runtime-control config for one broker account.

    When ``RUNTIME_CONTROL_CONFIG_ENDPOINT`` is unset, returns
    ``configured=False`` so legacy callers preserve existing behavior.
    When configured, any transport, HTTP, redirect, schema, or type error
    fails closed (``trading_enabled=False``).
    """
    source = os.environ if env is None else env
    endpoint = str(source.get(CONTROL_ENDPOINT_ENV, "") or "").strip()
    if not endpoint:
        return RuntimeControlDecision(
            configured=False,
            ok=True,
            found=False,
            observation_role="unconfigured",
            execution_mode="unconfigured",
            strategy_profile=None,
            trading_enabled=True,
            risk_tier=None,
            revision=None,
            reason="control_plane_not_configured",
        )

    if not _valid_endpoint(endpoint):
        return _fail_closed("invalid_control_endpoint")

    token = str(source.get(CONTROL_TOKEN_ENV, "") or "").strip()
    if not token:
        return _fail_closed("missing_control_token")

    account_key = str(source.get(CONTROL_ACCOUNT_ENV, "") or account or "").strip()
    if not account_key:
        return _fail_closed("missing_account_key")

    query = urllib.parse.urlencode({"platform": platform.strip().lower(), "account": account_key})
    separator = "&" if "?" in endpoint else "?"
    full_url = f"{endpoint}{separator}{query}"
    req = urllib.request.Request(
        full_url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    http_opener = opener if opener is not None else urllib.request.build_opener(_NoRedirect())
    try:
        with http_opener.open(req, timeout=max(1.0, min(float(timeout_seconds), 15.0))) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(65536)
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        return _fail_closed(f"control_http_{code}")
    except Exception:
        return _fail_closed("control_plane_unreachable")

    if status != 200:
        return _fail_closed(f"control_http_{status}")

    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return _fail_closed("invalid_control_json")

    if (
        not isinstance(payload, dict)
        or payload.get("ok") is not True
        or payload.get("schema_version") != EXPECTED_SCHEMA
        or not isinstance(payload.get("control"), dict)
    ):
        return _fail_closed("invalid_control_payload")

    ctrl = payload["control"]
    raw_found = ctrl.get("found")
    raw_role = ctrl.get("observation_role")
    raw_mode = ctrl.get("execution_mode")
    raw_profile = ctrl.get("strategy_profile")
    raw_trading_enabled = ctrl.get("trading_enabled")
    raw_risk_tier = ctrl.get("risk_tier")
    raw_revision = ctrl.get("revision")

    if (
        type(raw_found) is not bool
        or type(raw_trading_enabled) is not bool
        or not isinstance(raw_role, str)
        or not raw_role.strip()
        or not isinstance(raw_mode, str)
        or not raw_mode.strip()
        or (raw_profile is not None and not isinstance(raw_profile, str))
        or (raw_risk_tier is not None and not isinstance(raw_risk_tier, str))
        or (raw_revision is not None and type(raw_revision) is not int)
    ):
        return _fail_closed("invalid_control_payload")

    found = raw_found
    role = raw_role.strip().lower()
    mode = raw_mode.strip().lower()
    profile = raw_profile.strip() or None if isinstance(raw_profile, str) else None
    risk_tier = raw_risk_tier.strip().upper() or None if isinstance(raw_risk_tier, str) else None
    revision = raw_revision
    profile_allowed = (
        (profile is None or profile.lower() != "snapshot_only")
        if allow_null_strategy_profile
        else (profile is not None and profile.lower() != "snapshot_only")
    )
    trading_enabled = bool(
        found
        and raw_trading_enabled
        and role == "active"
        and profile_allowed
        and mode == "live"
    )
    if not found:
        reason = "account_not_found_in_control_plane"
    elif trading_enabled:
        reason = "control_plane_active"
    else:
        reason = f"control_plane_{role}"

    return RuntimeControlDecision(
        configured=True,
        ok=True,
        found=found,
        observation_role=role,
        execution_mode=mode,
        strategy_profile=profile,
        trading_enabled=trading_enabled,
        risk_tier=risk_tier,
        revision=revision,
        reason=reason,
    )


def apply_runtime_control_gate(
    dry_run_only: bool | None,
    *,
    platform: str,
    account: str,
    env: Mapping[str, str] | None = None,
    fetcher: Any = None,
) -> tuple[bool | None, RuntimeControlDecision | None]:
    """Clamp live/default cycles to dry-run when Console control plane disables trading."""
    if dry_run_only is True:
        return True, None
    resolve = fetch_runtime_control_config if fetcher is None else fetcher
    if env is None and fetcher is not None:
        decision = resolve(platform=platform, account=account)
    else:
        decision = resolve(platform=platform, account=account, env=env)
    if decision.configured and not decision.trading_enabled:
        return True, decision
    return dry_run_only, decision


_EXPLICIT_NON_TRADING_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("paused", "control_plane_paused"),
        ("snapshot_only", "control_plane_snapshot_only"),
    }
)


def is_explicit_control_plane_pause(decision: RuntimeControlDecision | None) -> bool:
    """Return True only when Console explicitly set the account to paused or snapshot_only."""
    if not isinstance(decision, RuntimeControlDecision):
        return False
    role = str(decision.observation_role or "").strip().lower()
    reason = str(decision.reason or "").strip()
    return (
        decision.configured is True
        and decision.ok is True
        and decision.found is True
        and decision.trading_enabled is False
        and (role, reason) in _EXPLICIT_NON_TRADING_PAIRS
    )


def is_control_plane_paused_report(report: Mapping[str, Any] | None) -> bool:
    """Return True only when explicit Console paused/snapshot_only clamped dry_run."""
    if not isinstance(report, Mapping) or report.get("dry_run") is not True:
        return False
    diagnostics = report.get("diagnostics") if isinstance(report.get("diagnostics"), Mapping) else {}
    ctrl = diagnostics.get("runtime_control")
    if not isinstance(ctrl, Mapping):
        ctrl = report.get("runtime_control")
    if not isinstance(ctrl, Mapping):
        return False
    role = str(ctrl.get("observation_role") or "").strip().lower()
    reason = str(ctrl.get("reason") or "").strip()
    return (
        ctrl.get("ok") is True
        and ctrl.get("found") is True
        and ctrl.get("trading_enabled") is False
        and (role, reason) in _EXPLICIT_NON_TRADING_PAIRS
    )


__all__ = [
    "CONTROL_ACCOUNT_ENV",
    "CONTROL_ENDPOINT_ENV",
    "CONTROL_TOKEN_ENV",
    "DEFAULT_TIMEOUT_SECONDS",
    "EXPECTED_SCHEMA",
    "PilotControlPermit",
    "PilotControlRejected",
    "RuntimeControlDecision",
    "USER_AGENT",
    "apply_runtime_control_gate",
    "fetch_runtime_control_config",
    "is_control_plane_paused_report",
    "is_explicit_control_plane_pause",
    "require_pilot_runtime_control",
]
