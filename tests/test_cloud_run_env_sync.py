from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import pytest

from quant_platform_kit.common.cloud_run_env_sync import (
    coerce_env_value,
    coerce_mapping,
    derive_strategy_env_defaults,
    first_non_empty,
    has_catalog_marker,
    load_platform_config,
    load_target_entries,
    resolve_runtime_target,
    runtime_target_enabled,
    target_env_value,
    target_field,
    validate_managed_control_plane_env,
)


def _completed(stdout: str = "", stderr: str = "", code: int = 0):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def test_coercion_helpers_keep_env_value_shapes() -> None:
    assert coerce_mapping({"a": 1}) == {"a": 1}
    with pytest.raises(ValueError):
        coerce_mapping(["not", "a", "mapping"])
    assert first_non_empty(None, "", "  ", "value") == "value"
    assert first_non_empty(None, "") == ""
    assert coerce_env_value(None) == ""
    assert coerce_env_value(True) == "true"
    assert coerce_env_value({"b": 2, "a": 1}) == '{"a":1,"b":2}'
    assert coerce_env_value("  spaced  ") == "spaced"


def test_target_field_and_env_value_precedence() -> None:
    target = {"env": {"FOO": "target-env", "LOWER": "target-lower"}}
    defaults = {"FOO": "default", "env": {"BAR": "default-env"}}
    root = {"FOO": "root", "BAR": "root", "BAZ": "root", "LOWER": "root-lower"}

    assert target_field(target, "missing", "FOO") == "target-env"
    assert target_env_value(target, defaults, root, "FOO") == "target-env"
    assert target_env_value({}, defaults, root, "BAR") == "default-env"
    assert target_env_value({}, {}, root, "BAZ") == "root"
    assert target_env_value({}, {}, root, "LOWER") == "root-lower"
    assert (
        target_env_value({}, {}, root, "BAZ", allow_root_fallback=False) == ""
    )
    assert (
        target_env_value(
            {},
            {},
            root,
            "BAZ",
            shared_fallback_env={"BAZ"},
            allow_root_fallback=False,
        )
        == "root"
    )


def test_runtime_target_resolution_prefers_service_scoped_env() -> None:
    target = {"service": "svc-a", "runtime_target": {"service_name": "svc-a", "n": 1}}
    env = {
        "CLOUD_RUN_SERVICE_TARGETS_JSON": '{"targets": []}',
        "CLOUD_RUN_SERVICE": "svc-a",
        "RUNTIME_TARGET_JSON": json.dumps({"service_name": "svc-a", "n": 2}),
    }
    assert resolve_runtime_target(target, {}, env)["n"] == 2

    env["CLOUD_RUN_SERVICE"] = "svc-b"
    assert resolve_runtime_target(target, {}, env)["n"] == 1

    assert (
        resolve_runtime_target(
            {},
            {},
            {
                "CLOUD_RUN_SERVICE": "svc-a",
                "RUNTIME_TARGET_JSON": '{"service_name": "svc-a", "n": 3}',
            },
        )["n"]
        == 3
    )

    target_json = {"runtime_target_json": '{"service_name": "svc-c"}'}
    assert resolve_runtime_target(target_json, {}, {})["service_name"] == "svc-c"

    with pytest.raises(ValueError, match="runtime_target is required"):
        resolve_runtime_target({}, {}, {})


def test_runtime_target_enabled_is_strict_and_target_first() -> None:
    assert runtime_target_enabled({}, {"RUNTIME_TARGET_ENABLED": "false"}) is False
    assert runtime_target_enabled(
        {"RUNTIME_TARGET_ENABLED": False},
        {"RUNTIME_TARGET_ENABLED": "true"},
    ) is False
    assert runtime_target_enabled({}, {}) is True
    with pytest.raises(ValueError, match="must be true or false"):
        runtime_target_enabled({}, {"RUNTIME_TARGET_ENABLED": "sometimes"})


def test_derive_strategy_env_defaults_maps_catalog_fields() -> None:
    assert derive_strategy_env_defaults(None) == {}
    defaults = derive_strategy_env_defaults(
        {
            "features": {"income_layer": True, "option_overlay": False},
            "income_layer_defaults": {
                "start_usd": 1000,
                "max_ratio": 0.4,
                "allocations": {"QQQI": 0.6, "SPYI": 0.4},
            },
            "option_overlay_defaults": {"growth_enabled": True, "income_recipe": "wheel"},
            "dca_defaults": {"default_mode": "fixed", "default_base_investment_usd": 250},
        }
    )
    assert defaults["INCOME_LAYER_ENABLED"] == "true"
    assert defaults["OPTION_OVERLAY_ENABLED"] == "false"
    assert defaults["QQQI_INCOME_RATIO"] == "0.6"
    assert defaults["OPTION_GROWTH_OVERLAY_ENABLED"] == "true"
    assert defaults["OPTION_INCOME_OVERLAY_RECIPE"] == "wheel"
    assert defaults["DCA_MODE"] == "fixed"


def test_load_target_entries_supports_json_and_legacy_services() -> None:
    payload = json.dumps(
        {"targets": [{"service": "svc-a"}], "defaults": {"NOTIFY_LANG": "en"}}
    )
    entries, defaults, per_service = load_target_entries(
        {"CLOUD_RUN_SERVICE_TARGETS_JSON": payload}
    )
    assert entries == [{"service": "svc-a"}]
    assert defaults == {"NOTIFY_LANG": "en"}
    assert per_service is True

    stripped, _, per_service = load_target_entries(
        {"CLOUD_RUN_SERVICES": "svc-a, svc-b;\nsvc-c"}
    )
    assert [entry["service"] for entry in stripped] == ["svc-a", "svc-b", "svc-c"]
    assert per_service is False

    raw, _, _ = load_target_entries(
        {"CLOUD_RUN_SERVICES": "svc-a, svc-b"}, strip_services=False
    )
    assert [entry["service"] for entry in raw] == ["svc-a", " svc-b"]

    with pytest.raises(ValueError, match="must be a JSON array"):
        load_target_entries({"CLOUD_RUN_SERVICE_TARGETS_JSON": '{"targets": "svc"}'})


def test_load_platform_config_sources_and_fail_closed(tmp_path: Path) -> None:
    assert load_platform_config({"PLATFORM_CONFIG_JSON": '{"strategies": {}}'}) == {
        "strategies": {}
    }

    config_path = tmp_path / "platform-config.json"
    config_path.write_text('{"from": "file"}', encoding="utf-8")
    assert load_platform_config({"PLATFORM_CONFIG_JSON": str(config_path)}) == {
        "from": "file"
    }
    with pytest.raises(FileNotFoundError):
        load_platform_config({"PLATFORM_CONFIG_JSON": str(tmp_path / "absent.json")})

    bundled = tmp_path / "bundled.json"
    bundled.write_text('{"from": "bundle"}', encoding="utf-8")
    assert load_platform_config({}, bundled_path=bundled) == {"from": "bundle"}

    encoded = base64.b64encode(b'{"from": "gh"}').decode()
    assert load_platform_config(
        {},
        bundled_path=tmp_path / "absent.json",
        gh_repo="example-org/example-settings",
        gh_runner=lambda *args, **kwargs: _completed(encoded),
    ) == {"from": "gh"}

    assert load_platform_config({}, bundled_path=tmp_path / "absent.json") == {}

    with pytest.raises(RuntimeError, match="platform config unavailable"):
        load_platform_config(
            {},
            bundled_path=tmp_path / "absent.json",
            require_non_empty=True,
            gh_repo="example-org/example-settings",
            gh_runner=lambda *args, **kwargs: _completed("", "denied", code=1),
        )


def test_has_catalog_marker_reads_package_catalog(tmp_path: Path) -> None:
    catalog = tmp_path / "example_pkg" / "catalog.py"
    catalog.parent.mkdir()
    catalog.write_text('MARKER = "golden_path"', encoding="utf-8")
    assert has_catalog_marker(tmp_path, "example_pkg", "golden_path") is True
    assert has_catalog_marker(tmp_path, "example_pkg", "missing") is False
    assert has_catalog_marker(tmp_path, "absent_pkg", "golden_path") is False


def test_managed_control_plane_validation() -> None:
    assert validate_managed_control_plane_env({}) == []

    valid = {
        "RUNTIME_CONTROL_CONFIG_ENDPOINT": "https://control.example.test/config",
        "RUNTIME_CONTROL_ACCOUNT_KEY": "acct-example",
        "RUNTIME_CONTROL_CONFIG_READ_TOKEN": "token",
    }
    assert validate_managed_control_plane_env(valid, managed=True) == []
    assert (
        validate_managed_control_plane_env(
            {
                "RUNTIME_CONTROL_CONFIG_ENDPOINT": "http://localhost:8080/config",
                "RUNTIME_CONTROL_ACCOUNT_KEY": "acct-example",
            },
            {"RUNTIME_CONTROL_CONFIG_READ_TOKEN"},
            managed=True,
        )
        == []
    )

    errors = validate_managed_control_plane_env(
        {
            "RUNTIME_CONTROL_CONFIG_ENDPOINT": "http://control.example.test/config",
            "RUNTIME_CONTROL_ACCOUNT_KEY": " ",
        },
        managed=True,
    )
    assert len(errors) == 3
    assert any("RUNTIME_CONTROL_CONFIG_ENDPOINT" in error for error in errors)
    assert any("RUNTIME_CONTROL_ACCOUNT_KEY" in error for error in errors)
    assert any("RUNTIME_CONTROL_CONFIG_READ_TOKEN" in error for error in errors)

    no_host_errors = validate_managed_control_plane_env(
        {
            "RUNTIME_CONTROL_CONFIG_ENDPOINT": "https://:443/config",
            "RUNTIME_CONTROL_ACCOUNT_KEY": "acct-example",
            "RUNTIME_CONTROL_CONFIG_READ_TOKEN": "token",
        },
        managed=True,
    )
    assert len(no_host_errors) == 1 and "RUNTIME_CONTROL_CONFIG_ENDPOINT" in no_host_errors[0]


def test_codex_review_regressions() -> None:
    assert runtime_target_enabled({"runtime_target_enabled": False}, {}) is False

    custom_env = {
        "CUSTOM_TARGETS_JSON": '[{"service": "svc-b"}]',
        "CLOUD_RUN_SERVICE": "svc-a",
        "RUNTIME_TARGET_JSON": '{"service_name": "svc-a"}',
    }
    with pytest.raises(ValueError, match="CUSTOM_TARGETS_JSON"):
        resolve_runtime_target(
            {"service": "svc-b"},
            {},
            custom_env,
            targets_json_env="CUSTOM_TARGETS_JSON",
        )

    with pytest.raises(TypeError, match="features"):
        derive_strategy_env_defaults({"features": None})

    # None/blank fields skip through source precedence cleanly
    assert target_env_value({"FOO": None}, {"FOO": "default"}, {"FOO": "root"}, "FOO") == "default"
    assert runtime_target_enabled(
        {"RUNTIME_TARGET_ENABLED": None, "env": {"RUNTIME_TARGET_ENABLED": False}},
        {"RUNTIME_TARGET_ENABLED": "true"},
    ) is False
    assert derive_strategy_env_defaults({"features": {"income_layer": None}}) == {}

    bad_port_errors = validate_managed_control_plane_env(
        {
            "RUNTIME_CONTROL_CONFIG_ENDPOINT": "https://control.example.test:99999/config",
            "RUNTIME_CONTROL_ACCOUNT_KEY": "acct-example",
            "RUNTIME_CONTROL_CONFIG_READ_TOKEN": "token",
        },
        managed=True,
    )
    assert len(bad_port_errors) == 1 and "RUNTIME_CONTROL_CONFIG_ENDPOINT" in bad_port_errors[0]
