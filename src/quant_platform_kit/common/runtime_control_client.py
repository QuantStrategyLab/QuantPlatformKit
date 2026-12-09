"""Shared fail-closed client for Console ``GET /api/internal/runtime-control-config``.

Single source of truth consumed by broker platform adapters (IBKR, Schwab,
LongBridge, Firstrade) and digest-candidate projection. Uses stdlib only so it
imposes no broker SDK dependencies.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

CONTROL_ENDPOINT_ENV = "RUNTIME_CONTROL_CONFIG_ENDPOINT"
CONTROL_TOKEN_ENV = "RUNTIME_CONTROL_CONFIG_READ_TOKEN"
CONTROL_ACCOUNT_ENV = "RUNTIME_CONTROL_ACCOUNT_KEY"
EXPECTED_SCHEMA = "qsl.runtime_control_config.v1"
DEFAULT_TIMEOUT_SECONDS = 5.0
USER_AGENT = "QSL-Runtime-Control/1.0"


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
    "RuntimeControlDecision",
    "USER_AGENT",
    "apply_runtime_control_gate",
    "fetch_runtime_control_config",
    "is_control_plane_paused_report",
    "is_explicit_control_plane_pause",
]
