"""Broker-agnostic helpers for Cloud Run environment sync planning.

The four broker repositories used to carry near-identical copies of these
helpers in ``scripts/build_cloud_run_env_sync_plan.py``.  Keeping them here
gives the planning scripts one precedence contract: an explicit target value
wins over a shared default, which wins over the workflow environment.

This module is pure standard library.  It must not import broker packages,
``quant_platform_kit.cloud``, or ``quant_platform_kit.notifications``.
"""

from __future__ import annotations

import base64
import json
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


TARGETS_JSON_ENV = "CLOUD_RUN_SERVICE_TARGETS_JSON"
PLATFORM_CONFIG_ENV = "PLATFORM_CONFIG_JSON"
CONTROL_ENDPOINT_ENV = "RUNTIME_CONTROL_CONFIG_ENDPOINT"
CONTROL_ACCOUNT_KEY_ENV = "RUNTIME_CONTROL_ACCOUNT_KEY"
CONTROL_READ_TOKEN_ENV = "RUNTIME_CONTROL_CONFIG_READ_TOKEN"

_RUNTIME_TARGET_ENABLED_ENV = "RUNTIME_TARGET_ENABLED"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_PLATFORM_CONFIG_UNAVAILABLE = (
    "platform config unavailable: set PLATFORM_CONFIG_JSON or authenticate gh; "
    "refusing to plan environment removals"
)


def coerce_mapping(value: object) -> dict[str, object]:
    """Return ``value`` as a plain dict or fail with the legacy contract error."""

    if not isinstance(value, Mapping):
        raise ValueError("Expected a JSON object")
    return dict(value)


def has_catalog_marker(candidate: Path, package_name: str, marker: str) -> bool:
    """Whether ``candidate`` holds a package catalog containing ``marker``."""

    catalog_path = candidate / package_name / "catalog.py"
    if not catalog_path.exists():
        return False
    return marker in catalog_path.read_text(encoding="utf-8")


def first_non_empty(*values: object) -> str:
    """Return the first defined, non-blank value as text (``""`` if none)."""

    value = _first_present(*values)
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def coerce_env_value(value: object) -> str:
    """Render a JSON/plan value as an environment string (``""`` if empty)."""

    rendered = _coerce_env_value_optional(value)
    return rendered or ""


def target_field(target: Mapping[str, object], *keys: str) -> object:
    """First non-empty field found on ``target`` or its nested ``env`` object."""

    for source in (target, _mapping_field(target, "env")):
        for key in keys:
            if not isinstance(key, str):
                raise TypeError("field key must be a string")
            value = source.get(key)
            if _is_present(value):
                return value
    return None


def runtime_target_enabled(
    target: Mapping[str, object],
    env: Mapping[str, str],
    *,
    default: bool = True,
) -> bool:
    """Resolve ``RUNTIME_TARGET_ENABLED`` strictly, target before environment."""

    raw = _first_present(
        target_field(
            target, _RUNTIME_TARGET_ENABLED_ENV, _RUNTIME_TARGET_ENABLED_ENV.lower()
        ),
        env.get(_RUNTIME_TARGET_ENABLED_ENV),
    )
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if not text:
        return default
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    raise ValueError(f"{_RUNTIME_TARGET_ENABLED_ENV} must be true or false")


def target_env_value(
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    env: Mapping[str, str],
    key: str,
    *,
    shared_fallback_env: Collection[str] = (),
    allow_root_fallback: bool = True,
) -> str:
    """Resolve one target value using the shared four-layer precedence.

    Target fields (``target`` then ``target["env"]``) win over defaults
    (``defaults`` then ``defaults["env"]``), which win over the workflow
    environment when root fallback is allowed.
    """

    raw = _field_value(target, defaults, key, key.lower())
    if raw is None and (allow_root_fallback or key in shared_fallback_env):
        raw = str(env.get(key, "") or "").strip() or None
    return coerce_env_value(raw)


def resolve_runtime_target(
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    env: Mapping[str, str],
    *,
    targets_json_env: str = TARGETS_JSON_ENV,
) -> dict[str, object]:
    """Resolve a target's ``runtime_target`` object, including JSON strings."""

    configured_service = first_non_empty(
        _field_value(target, defaults, "service", "service_name", "cloud_run_service"),
    ).strip()
    current_service = str(env.get("CLOUD_RUN_SERVICE", "") or "").strip()
    environment_target = str(env.get("RUNTIME_TARGET_JSON", "") or "").strip()
    per_service_mode = bool(
        str(env.get(targets_json_env, "") or "").strip()
    )

    # An environment-scoped switch describes its exact service; sibling
    # services keep using their own inventory entries.
    raw: object | None = (
        environment_target
        if per_service_mode and environment_target and configured_service == current_service
        else _field_value(target, defaults, "runtime_target", "runtime_target_json")
    )
    if raw is None and not per_service_mode:
        raw = environment_target or None
    if raw is None:
        raise ValueError(
            f"{targets_json_env}.targets[].runtime_target is required in per-service mode"
        )
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        loaded = json.loads(raw)
        if not isinstance(loaded, Mapping):
            raise ValueError("runtime_target_json must decode to a JSON object")
        return dict(loaded)
    raise ValueError("runtime_target must be a JSON object or JSON object string")


def derive_strategy_env_defaults(
    strategy_config: Mapping[str, object] | None,
) -> dict[str, str]:
    """Map a platform-config strategy entry onto its environment defaults."""

    if not strategy_config:
        return {}
    features = _require_optional_mapping(strategy_config, "features")
    income = _require_optional_mapping(strategy_config, "income_layer_defaults")
    options = _require_optional_mapping(strategy_config, "option_overlay_defaults")
    dca = _require_optional_mapping(strategy_config, "dca_defaults")
    defaults: dict[str, str] = {}

    for feature_key, env_key in (
        ("income_layer", "INCOME_LAYER_ENABLED"),
        ("option_overlay", "OPTION_OVERLAY_ENABLED"),
    ):
        if feature_key in features and features[feature_key] is not None:
            defaults[env_key] = str(features[feature_key]).lower()

    for config_key, env_key in (
        ("start_usd", "INCOME_LAYER_START_USD"),
        ("max_ratio", "INCOME_LAYER_MAX_RATIO"),
    ):
        if config_key in income and income[config_key] is not None:
            defaults[env_key] = str(income[config_key])

    allocations = _mapping_value(income.get("allocations"))
    for symbol in ("QQQI", "SPYI"):
        weight = allocations.get(symbol)
        if weight is not None:
            defaults[f"{symbol}_INCOME_RATIO"] = str(weight)

    for config_key, env_key in (
        ("growth_enabled", "OPTION_GROWTH_OVERLAY_ENABLED"),
        ("income_enabled", "OPTION_INCOME_OVERLAY_ENABLED"),
        ("income_recipe", "OPTION_INCOME_OVERLAY_RECIPE"),
        ("income_start_usd", "OPTION_INCOME_OVERLAY_START_USD"),
        ("nav_risk_ratio", "OPTION_INCOME_OVERLAY_NAV_RISK_RATIO"),
        ("growth_recipe", "OPTION_GROWTH_OVERLAY_RECIPE"),
        ("growth_start_usd", "OPTION_GROWTH_OVERLAY_START_USD"),
        ("nav_budget_ratio", "OPTION_GROWTH_OVERLAY_NAV_BUDGET_RATIO"),
    ):
        if config_key in options and options[config_key] is not None:
            value = options[config_key]
            defaults[env_key] = (
                str(value).lower() if isinstance(value, bool) else str(value)
            )

    for config_key, env_key in (
        ("default_mode", "DCA_MODE"),
        ("default_base_investment_usd", "DCA_BASE_INVESTMENT_USD"),
    ):
        if config_key in dca and dca[config_key] is not None:
            defaults[env_key] = str(dca[config_key])

    return defaults


def load_target_entries(
    env: Mapping[str, str],
    *,
    targets_json_env: str = TARGETS_JSON_ENV,
    strip_services: bool = True,
) -> tuple[list[dict[str, object]], dict[str, object], bool]:
    """Load per-service targets or legacy comma-separated service names."""

    raw_targets = str(env.get(targets_json_env, "") or "").strip()
    if raw_targets:
        payload = json.loads(raw_targets)
        if isinstance(payload, Mapping):
            raw_entries = payload.get("targets")
            defaults = coerce_mapping(payload.get("defaults") or {})
        else:
            raw_entries = payload
            defaults = {}
        if not isinstance(raw_entries, Sequence) or isinstance(
            raw_entries, (str, bytes)
        ):
            raise ValueError(
                f"{targets_json_env} must be a JSON array or object with targets"
            )
        entries = [coerce_mapping(item) for item in raw_entries]
        return entries, defaults, True

    raw_services = str(env.get("CLOUD_RUN_SERVICES", "") or "")
    if strip_services:
        raw_services = raw_services.strip()
    if not raw_services:
        raw_services = str(env.get("CLOUD_RUN_SERVICE", "") or "")
    services = [
        item.strip() if strip_services else item
        for chunk in raw_services.replace(";", ",").replace("\n", ",").split(",")
        for item in [chunk]
        if item.strip()
    ]
    return [{"service": service} for service in services], {}, False


def load_platform_config(
    env: Mapping[str, str],
    *,
    bundled_path: Path | None = None,
    config_env: str = PLATFORM_CONFIG_ENV,
    require_non_empty: bool = False,
    gh_runner: Callable[..., Any] | None = None,
    gh_repo: str | None = None,
) -> dict[str, object]:
    """Load ``platform-config.json`` from env, bundle, or a configured repo.

    ``require_non_empty`` makes planning fail closed when no usable source is
    available; otherwise callers get an empty object and own the fallback.
    """

    raw = str(env.get(config_env, "") or "").strip()
    if raw:
        return _load_config_from_env_value(raw, config_env, require_non_empty)

    if bundled_path is not None and bundled_path.exists():
        loaded = json.loads(bundled_path.read_text(encoding="utf-8"))
        return _finish_config(
            loaded, "bundled platform-config.json", require_non_empty
        )

    repo = (
        str(gh_repo or env.get("PLATFORM_CONFIG_GH_REPO") or "").strip()
    )
    return _load_config_from_gh(require_non_empty, gh_runner, repo)


def _load_config_from_env_value(
    raw: str,
    config_env: str,
    require_non_empty: bool,
) -> dict[str, object]:
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        path = Path(raw)
        if not path.exists():
            raise FileNotFoundError(f"{config_env} file not found: {raw}") from None
        loaded = json.loads(path.read_text(encoding="utf-8"))
    return _finish_config(loaded, config_env, require_non_empty)


def _load_config_from_gh(
    require_non_empty: bool,
    gh_runner: Callable[..., Any] | None,
    gh_repo: str,
) -> dict[str, object]:
    if not gh_repo:
        if require_non_empty:
            raise RuntimeError(_PLATFORM_CONFIG_UNAVAILABLE)
        return {}
    runner = gh_runner or subprocess.run
    try:
        result = runner(
            [
                "gh",
                "api",
                f"repos/{gh_repo}/contents/platform-config.json",
                "--jq",
                ".content",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if require_non_empty:
            raise RuntimeError(_PLATFORM_CONFIG_UNAVAILABLE) from exc
        return {}
    if result.returncode != 0 or not str(result.stdout or "").strip():
        if require_non_empty:
            raise RuntimeError(_PLATFORM_CONFIG_UNAVAILABLE)
        return {}
    try:
        loaded = json.loads(
            base64.b64decode(str(result.stdout).strip()).decode("utf-8")
        )
    except (ValueError, UnicodeDecodeError) as exc:
        if require_non_empty:
            raise RuntimeError("platform config response is invalid") from exc
        return {}
    if not isinstance(loaded, Mapping):
        if require_non_empty:
            raise RuntimeError("platform config response is invalid")
        return {}
    return _finish_config(loaded, "platform config response", require_non_empty)


def _finish_config(
    config: object,
    source: str,
    require_non_empty: bool,
) -> dict[str, object]:
    result = _require_config_object(config, source)
    if require_non_empty and not result:
        raise RuntimeError(_PLATFORM_CONFIG_UNAVAILABLE)
    return result


def validate_managed_control_plane_env(
    target_env: Mapping[str, str],
    secret_env: Mapping[str, str] | Collection[str] = (),
    *,
    managed: bool = False,
) -> list[str]:
    """Return missing/invalid managed control-plane fields (empty when valid)."""

    if not managed:
        return []

    errors: list[str] = []
    endpoint = str(target_env.get(CONTROL_ENDPOINT_ENV) or "").strip()
    if not endpoint:
        errors.append(f"{CONTROL_ENDPOINT_ENV} is required")
    elif not _valid_control_endpoint(endpoint):
        errors.append(
            f"{CONTROL_ENDPOINT_ENV} must be an https:// URL "
            "or a local http:// URL"
        )

    account_key = str(target_env.get(CONTROL_ACCOUNT_KEY_ENV) or "").strip()
    if not account_key:
        errors.append(f"{CONTROL_ACCOUNT_KEY_ENV} is required")

    secret_names = set(secret_env)
    read_token = str(target_env.get(CONTROL_READ_TOKEN_ENV) or "").strip()
    if not read_token and CONTROL_READ_TOKEN_ENV not in secret_names:
        errors.append(
            f"{CONTROL_READ_TOKEN_ENV} is required in secret_env or target_env"
        )
    return errors


def _valid_control_endpoint(endpoint: str) -> bool:
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    if parsed.scheme == "https":
        return bool(parsed.hostname)
    if parsed.scheme == "http":
        return (parsed.hostname or "").lower() in _LOCAL_HTTP_HOSTS
    return False


def _require_config_object(config: object, source: str) -> dict[str, object]:
    if not isinstance(config, Mapping):
        raise ValueError(f"{source} must contain a JSON object")
    return dict(config)


def _require_optional_mapping(
    source: Mapping[str, object],
    key: str,
) -> Mapping[str, object]:
    if key not in source:
        return {}
    value = source[key]
    if not isinstance(value, Mapping):
        raise TypeError(f"{key} must be a mapping")
    return value


def _mapping_value(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _mapping_field(source: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = source.get(key) or {}
    return coerce_mapping(value)


def _field_value(
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    *names: str,
) -> object | None:
    for source in (
        target,
        _mapping_field(target, "env"),
        defaults,
        _mapping_field(defaults, "env"),
    ):
        for name in names:
            if not isinstance(name, str):
                raise TypeError("field name must be a string")
            value = source.get(name)
            if _is_present(value):
                return value
    return None


def _is_present(value: object | None) -> bool:
    if value is None:
        return False
    if isinstance(value, str) and not value.strip():
        return False
    return True


def _first_present(*values: object | None) -> object | None:
    for value in values:
        if _is_present(value):
            return value
    return None


def _coerce_env_value_optional(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, separators=(",", ":"), sort_keys=True)
    text = str(value).strip()
    return text or None
