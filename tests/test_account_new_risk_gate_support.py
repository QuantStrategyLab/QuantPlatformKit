"""Boundary tests for quant_platform_kit.risk.account_new_risk_gate_support."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from quant_platform_kit.risk import account_new_risk_gate_support as support
from quant_platform_kit.risk.account_new_risk_gate import (
    NewRiskAdmissionResult, NewRiskDisposition,
)
from quant_platform_kit.risk.contracts import RuntimeRiskLimits
from quant_platform_kit.risk.fuse_readback import FuseReadbackDecision

def _decision(**overrides: object) -> FuseReadbackDecision:
    payload = {
        "effective_mode": "observe", "blocks_new_risk": False,
        "would_block": True, "reason_codes": ("FUSE_SESSION_BLOCKED",),
        "stale_or_invalid": False, "legacy_switch_enabled": True,
        "legacy_tighter_block": False, "observe_window_expired": False,
    }
    payload.update(overrides)
    return FuseReadbackDecision(**payload)  # type: ignore[arg-type]


def test_mapping_or_empty_and_alias_exports():
    assert support.mapping_or_empty(None) == {}
    assert support.mapping_or_empty(["not", "a", "mapping"]) == {}
    assert support.mapping_or_empty({"k": 1}) == {"k": 1}
    assert support.AccountNewRiskAdmission is NewRiskAdmissionResult
    for name in support.__all__:
        assert hasattr(support, name), name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None), (True, None), (False, None), ("", None), ("bad", None),
        (float("nan"), None), (float("inf"), None), (float("-inf"), None),
        ("inf", None), ("1e400", None), (0, 0.0), (-12.5, -12.5),
        ("123.45", 123.45), (42, 42.0),
    ],
)
def test_coerce_optional_float_boundaries(raw: object, expected: float | None):
    assert support.coerce_optional_float(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None), (True, None), (False, None), (0, None), (0.0, None),
        (-10.0, None), (float("nan"), None), (float("inf"), None),
        ("0", None), ("250.5", 250.5), (100, 100.0),
    ],
)
def test_coerce_positive_float_and_positive_limit(raw: object, expected: float | None):
    assert support.coerce_positive_float(raw) == expected
    assert support.positive_limit_or_none(raw) == expected


def test_first_env_nonempty_and_first_nonempty_str(monkeypatch):
    env = {"QPK_A": " ", "QPK_B": " synthetic-value ", "QPK_C": "other"}
    assert support.first_env_nonempty(env, "QPK_A", "QPK_B", "QPK_C") == "synthetic-value"
    assert support.first_env_nonempty(env, "QPK_A", "QPK_MISSING") is None
    assert support.first_env_nonempty(123, "QPK_A") is None  # type: ignore[arg-type]
    monkeypatch.setenv("QPK_TEST_ENV", " env-value ")
    assert support.first_env_nonempty(None, "QPK_TEST_ENV") == "env-value"
    assert support.first_env_nonempty("QPK_TEST_ENV") == "env-value"
    assert support.first_nonempty_str(" ", None, " synthetic-profile ") == "synthetic-profile"
    assert support.first_nonempty_str(None, 0) is None
    assert support.first_nonempty_str(0, require_str=False) == "0"
    assert support.first_nonempty_str([], require_str=False) == "[]"


def test_is_account_new_risk_gate_enabled():
    assert support.is_account_new_risk_gate_enabled({}) is True
    assert support.is_account_new_risk_gate_enabled({"ACCOUNT_NEW_RISK_GATE": ""}) is True
    assert support.is_account_new_risk_gate_enabled({"ACCOUNT_NEW_RISK_GATE": " 0 "}) is False
    assert support.is_account_new_risk_gate_enabled({"ACCOUNT_NEW_RISK_GATE": "1"}) is True
    assert support.is_account_new_risk_gate_enabled({"ACCOUNT_NEW_RISK_GATE": "false"}) is True


@pytest.mark.parametrize(
    ("market", "expected"),
    [
        ("US", "America/New_York"), ("us_equity", "America/New_York"),
        ("USA", "America/New_York"), ("NYSE", "America/New_York"),
        ("NASDAQ", "America/New_York"), ("HK", "Asia/Hong_Kong"),
        ("hk_equity", "Asia/Hong_Kong"), ("HONG_KONG", "Asia/Hong_Kong"),
        ("HONGKONG", "Asia/Hong_Kong"), ("", None), (None, None), ("SG", None),
    ],
)
def test_market_to_timezone(market: object, expected: str | None):
    assert support.market_to_timezone(market) == expected


def test_timezone_from_mapping_and_runtime_target():
    assert support.timezone_from_mapping(None) is None
    assert support.timezone_from_mapping("bad") is None
    assert support.timezone_from_mapping({"market": "HK"}) == "Asia/Hong_Kong"
    assert support.timezone_from_mapping(
        {"market_timezone": " Asia/Tokyo ", "market": "HK"}
    ) == "Asia/Tokyo"

    env = {"QSL_RUNTIME_TARGET_JSON": json.dumps({"market_timezone": "Asia/Singapore"})}
    assert support.resolve_runtime_target_timezone_or_market(env) == "Asia/Singapore"
    assert support.resolve_runtime_target_timezone_or_market(
        {"RUNTIME_TARGET_JSON": json.dumps({"market": "HK"})}
    ) == "Asia/Hong_Kong"
    assert support.resolve_runtime_target_timezone_or_market(
        {}, {"market_timezone": "Asia/Tokyo"}
    ) == "Asia/Tokyo"
    assert support.resolve_runtime_target_timezone_or_market({}, "{bad json") is None
    assert support.resolve_runtime_target_timezone_or_market({}, ["not", "mapping"]) is None
    assert support.resolve_runtime_target_timezone_or_market({}) is None


def test_resolve_fuse_market_timezone_precedence():
    resolve = support.resolve_fuse_market_timezone
    assert resolve(env={}) == "America/New_York"
    assert resolve(env={}, default_timezone="") == "America/New_York"
    assert resolve(
        env={"MARKET_TIMEZONE": "Asia/Tokyo"},
        portfolio={"metadata": {"market_timezone": "Asia/Singapore"}},
    ) == "Asia/Singapore"
    assert resolve(env={}, portfolio={"market": "HK"}) == "Asia/Hong_Kong"
    assert resolve(env={}, execution={"market_timezone": "Europe/London"}) == "Europe/London"
    assert resolve(env={"MARKET_TIMEZONE": "Asia/Tokyo"}) == "Asia/Tokyo"
    assert resolve(env={}, runtime_target={"market_timezone": "Asia/Singapore"}) == "Asia/Singapore"
    assert resolve(env={"MARKET": "HK"}) == "Asia/Hong_Kong"
    assert resolve(env={}, runtime_target={"market": "HK"}) == "Asia/Hong_Kong"
    assert resolve(env={}, default_timezone="UTC") == "UTC"
    # Invalid explicit timezones stay verbatim; trade-date resolution fails closed.
    assert resolve(env={}, portfolio={"market_timezone": "Bad/Zone"}) == "Bad/Zone"


def test_resolve_fuse_market_timezone_longbridge_preferences_and_resolver():
    resolve = support.resolve_fuse_market_timezone
    assert resolve(
        env={"MARKET_TIMEZONE": "Asia/Tokyo", "MARKET": "HK"},
        portfolio={"market_timezone": "Asia/Singapore"},
        prefer_env_timezone=True,
    ) == "Asia/Tokyo"
    assert resolve(
        env={"MARKET_TIMEZONE": "Asia/Tokyo"},
        runtime_target={"market_timezone": "Asia/Singapore"},
        prefer_runtime_target=True,
    ) == "Asia/Singapore"
    assert resolve(
        env={"MARKET": "HK"},
        portfolio={"market": "US"},
        prefer_env_market=True,
    ) == "Asia/Hong_Kong"
    def resolver(market: object) -> str | None:
        return "Asia/Singapore" if str(market).upper() == "SG" else None

    assert resolve(env={}, portfolio={"market": "SG"}, market_timezone_resolver=resolver) == "Asia/Singapore"
    assert resolve(
        env={"MARKET": "SG"}, market_timezone_resolver=resolver
    ) == "Asia/Singapore"


def test_current_fuse_trade_date_fail_closed():
    assert support.current_fuse_trade_date(
        now=datetime(2026, 1, 2, 3, 0, tzinfo=timezone.utc),
        market_timezone="America/New_York",
    ) == "2026-01-01"
    assert support.current_fuse_trade_date(
        now=datetime(2026, 1, 2, 3, 0, tzinfo=timezone.utc),
        market_timezone="Asia/Tokyo",
    ) == "2026-01-02"
    assert support.current_fuse_trade_date(
        now=datetime(2026, 1, 2, 3, 0), market_timezone="UTC"
    ) == "2026-01-02"
    assert support.current_fuse_trade_date(
        now=datetime(2026, 1, 2, tzinfo=timezone.utc), market_timezone="Bad/Zone"
    ) == "__INVALID_MARKET_TIMEZONE__"
    assert support.current_fuse_trade_date(
        now=datetime(2026, 1, 2, tzinfo=timezone.utc), market_timezone="Bad/Zone",
        invalid_timezone_result="",
    ) == ""
    assert support.current_fuse_trade_date(
        now=datetime(2026, 1, 2, tzinfo=timezone.utc),
        market_timezone="Bad/Zone",
        invalid_timezone_result="__INVALID_MARKET_TIMEZONE__",
    ) == "__INVALID_MARKET_TIMEZONE__"
    assert support.current_fuse_trade_date(
        now="not-a-datetime", market_timezone="UTC"  # type: ignore[arg-type]
    ) == "__INVALID_MARKET_TIMEZONE__"
    assert support.current_fuse_trade_date(
        now=datetime(2026, 1, 2, tzinfo=timezone.utc),
        env={"MARKET_TIMEZONE": "Asia/Tokyo"},
    ) == "2026-01-02"


def test_attach_snapshot_fuse_metadata_is_pure_and_ordered():
    portfolio = {"account_id": "acc-synthetic-1", "market": "US"}
    metadata = {
        "fuse_enabled": True, "fuse_readback": {"trade_date": "2026-01-02"},
        "market_timezone": "Asia/Hong_Kong", "market": "HK",
        "fuse_mode": "observe", "fuse_trade_date": "2026-01-02",
    }
    attached = support.attach_snapshot_fuse_metadata(portfolio, metadata)
    assert attached["fuse_enabled"] is True
    assert attached["fuse_readback"] == {"trade_date": "2026-01-02"}
    assert attached["market_timezone"] == "Asia/Hong_Kong"
    assert attached["market"] == "US"  # Existing key wins.
    assert "fuse_mode" not in attached and "fuse_trade_date" not in attached
    assert portfolio == {"account_id": "acc-synthetic-1", "market": "US"}

    snapshot = SimpleNamespace(metadata=metadata)
    attached = support.attach_snapshot_fuse_metadata(snapshot)
    assert attached["fuse_enabled"] is True
    assert attached["market"] == "HK"
    broker_style = support.attach_snapshot_fuse_metadata(portfolio, snapshot)
    assert broker_style["fuse_enabled"] is True
    assert support.attach_snapshot_fuse_metadata(portfolio, "bad") == portfolio  # type: ignore[arg-type]


def test_fuse_telemetry_from_admission_and_immutability():
    decision = _decision()
    admission = support.prohibited_admission("FUSE_SESSION_BLOCKED", fuse_decision=decision)
    telemetry = support.fuse_telemetry_from_admission(admission)
    assert telemetry == {
        "fuse_readback_effective_mode": "observe",
        "fuse_readback_would_block": True,
        "fuse_readback_reason_codes": ["FUSE_SESSION_BLOCKED"],
        "fuse_readback_observe_window_expired": False,
    }
    telemetry["fuse_readback_reason_codes"].append("MUTATED")
    assert decision.reason_codes == ("FUSE_SESSION_BLOCKED",)
    assert support.fuse_telemetry_from_admission(SimpleNamespace(fuse_decision=None)) == {}
    assert support.fuse_telemetry_from_admission(
        {"fuse_decision": {"effective_mode": "enforce", "would_block": False,
                           "reason_codes": ["A"], "observe_window_expired": True}}
    )["fuse_readback_observe_window_expired"] is True


def test_copy_fuse_telemetry_filters_and_copies():
    source = {
        "fuse_readback_effective_mode": "enforce",
        "fuse_readback_would_block": True,
        "fuse_readback_reason_codes": ["A"],
        "fuse_readback_observe_window_expired": False,
        "unrelated": "drop-me",
    }
    copied = support.copy_fuse_telemetry(source)
    assert copied == {
        "fuse_readback_effective_mode": "enforce",
        "fuse_readback_would_block": True,
        "fuse_readback_reason_codes": ["A"],
        "fuse_readback_observe_window_expired": False,
    }
    copied["fuse_readback_reason_codes"].append("B")
    assert source["fuse_readback_reason_codes"] == ["A"]

    target = {"kept": 1, "fuse_readback_reason_codes": ["old"]}
    merged = support.copy_fuse_telemetry(target, {"fuse_readback_reason_codes": ["new"]})
    assert merged == {"kept": 1, "fuse_readback_reason_codes": ["new"]}
    assert target == {"kept": 1, "fuse_readback_reason_codes": ["old"]}
    assert support.copy_fuse_telemetry(source, None)["fuse_readback_reason_codes"] == ["A"]
    assert support.copy_fuse_telemetry(target, "bad") == target  # type: ignore[arg-type]


def test_merge_fuse_telemetry_preserves_blocking_evidence():
    assert support.merge_fuse_telemetry(None, None) == {}
    base = {"fuse_readback_effective_mode": "observe", "fuse_readback_would_block": False,
            "fuse_readback_reason_codes": ["A"]}
    assert support.merge_fuse_telemetry(base, None) == base
    assert support.merge_fuse_telemetry(None, base) == base
    incoming = {"fuse_readback_effective_mode": "enforce", "fuse_readback_would_block": True,
                "fuse_readback_reason_codes": ["A", "B"],
                "fuse_readback_observe_window_expired": True}
    merged = support.merge_fuse_telemetry(base, incoming)
    assert merged["fuse_readback_effective_mode"] == "enforce"
    assert merged["fuse_readback_would_block"] is True
    assert merged["fuse_readback_reason_codes"] == ["A", "B"]
    assert merged["fuse_readback_observe_window_expired"] is True
    merged["fuse_readback_reason_codes"].append("C")
    assert base["fuse_readback_reason_codes"] == ["A"]
    assert support.merge_fuse_telemetry(
        {"fuse_readback_effective_mode": "observe"},
        {"fuse_readback_reason_codes": ["B"]},
    )["fuse_readback_effective_mode"] == "observe"


def test_snapshot_has_fuse_signal_variants():
    assert support.snapshot_has_fuse_signal(None) is False
    assert support.snapshot_has_fuse_signal({}) is False
    assert support.snapshot_has_fuse_signal({"fuse_enabled": True}) is True
    assert support.snapshot_has_fuse_signal({"fuse_readback": {}}) is True
    assert support.snapshot_has_fuse_signal({"fuse_trade_date": "2026-01-02"}) is True
    assert support.snapshot_has_fuse_signal({"fuse_observe_until": "2026-01-09"}) is True
    assert support.snapshot_has_fuse_signal({"fuse_mode": "observe"}) is True
    assert support.snapshot_has_fuse_signal({"fuse_mode": "enforce"}) is False
    assert support.snapshot_has_fuse_signal(SimpleNamespace(fuse_enabled=True)) is True


def test_portfolio_has_explicit_fuse_readback_variants():
    assert support.portfolio_has_explicit_fuse_readback(None) is False
    assert support.portfolio_has_explicit_fuse_readback("bad") is False
    assert support.portfolio_has_explicit_fuse_readback({}) is False
    assert support.portfolio_has_explicit_fuse_readback({"fuse_readback": None}) is True
    assert support.portfolio_has_explicit_fuse_readback(
        {"metadata": {"fuse_readback": None}}
    ) is True
    assert support.portfolio_has_explicit_fuse_readback(
        {"account_new_risk_snapshot": {"fuse_readback": None}}
    ) is True


def test_is_fuse_readback_active_and_effective_gate():
    assert support.is_fuse_readback_active({}) is False
    assert support.is_fuse_readback_active({"FUSE_READBACK_MODE": "enforce"}) is True
    assert support.is_fuse_readback_active({}, snapshot={"fuse_mode": "observe"}) is True
    assert support.is_fuse_readback_active({}, portfolio={"fuse_readback": {}}) is True
    assert support.is_fuse_readback_active(
        {}, portfolio={"metadata": {"fuse_readback": {}}}
    ) is True
    assert support.is_fuse_readback_active({}, portfolio={"fuse_enabled": True}) is True
    assert support.is_fuse_readback_active({}, portfolio={"fuse_enabled": False}) is False

    assert support.is_effective_new_risk_gate_enabled({"ACCOUNT_NEW_RISK_GATE": "1"}) is True
    assert support.is_effective_new_risk_gate_enabled(
        {"ACCOUNT_NEW_RISK_GATE": "0"}, snapshot={"fuse_enabled": True}
    ) is True
    assert support.is_effective_new_risk_gate_enabled(
        {"ACCOUNT_NEW_RISK_GATE": "0"}, portfolio={"fuse_readback": {}}, snapshot=None
    ) is True
    assert support.is_effective_new_risk_gate_enabled({"ACCOUNT_NEW_RISK_GATE": "0"}) is False


def test_prohibited_admission_contract_and_reason_ordering():
    result = support.prohibited_admission(["B", "A", "B"])
    assert result.disposition is NewRiskDisposition.NEW_RISK_PROHIBITED
    assert result.reason_codes == ("B", "A")
    assert result.live_authority_granted is False
    assert result.circuit_breaker_reset is False
    assert result.account_enablement_changed is False
    assert support.prohibited_admission("ONLY").reason_codes == ("ONLY",)
    assert support.prohibited_admission([]).reason_codes == ("NEW_RISK_PROHIBITED",)
    assert support.prohibited_admission(None).reason_codes == ("NEW_RISK_PROHIBITED",)
    assert support.prohibited_admission("X", gate_enabled=False).disposition is (
        NewRiskDisposition.NEW_RISK_PROHIBITED
    )
    invalid = support.prohibited_admission("INVALID_DRAWDOWN_FAIL_CLOSED")
    assert invalid.risk_input_invalid is True
    assert support.prohibited_admission("EQUITY_UNKNOWN_FAIL_CLOSED").risk_input_invalid is True
    brake = support.prohibited_admission("DRAWDOWN_BRAKE_TRIPPED")
    assert brake.hard_brake_triggered is True
    explicit = support.prohibited_admission(
        "X", risk_input_invalid=False, hard_brake_triggered=False,
        combined_scale=0.25,
    )
    assert explicit.risk_input_invalid is False and explicit.hard_brake_triggered is False
    assert explicit.combined_scale == 0.25
    decision = _decision()
    assert support.prohibited_admission("X", fuse_decision=decision).fuse_decision is decision

    telemetry = {"fuse_readback_effective_mode": "enforce", "fuse_readback_would_block": True,
                 "fuse_readback_reason_codes": ["FUSE_ORDERS_BLOCKED"]}
    attached = support.prohibited_admission("X", fuse_telemetry=telemetry)
    assert attached.fuse_decision is not None
    assert attached.fuse_decision.effective_mode == "enforce"
    assert attached.fuse_decision.reason_codes == ("FUSE_ORDERS_BLOCKED",)
    assert attached.fuse_decision.blocks_new_risk is True
    assert attached.fuse_decision.stale_or_invalid is False
    healthy_tel = {"fuse_readback_effective_mode": "enforce", "fuse_readback_would_block": False,
                   "fuse_readback_reason_codes": []}
    healthy_attached = support.prohibited_admission("OTHER_REASON", fuse_telemetry=healthy_tel)
    assert healthy_attached.fuse_decision.blocks_new_risk is False
    assert healthy_attached.fuse_decision.stale_or_invalid is False


def test_new_risk_buy_prohibited():
    assert support.new_risk_buy_prohibited(support.prohibited_admission("X")) is True
    allowed = NewRiskAdmissionResult(
        disposition=NewRiskDisposition.ALLOW_NEW_RISK, reason_codes=()
    )
    assert support.new_risk_buy_prohibited(allowed) is False
    assert support.new_risk_buy_prohibited({"disposition": "NEW_RISK_PROHIBITED"}) is True
    with pytest.raises(AttributeError):
        support.new_risk_buy_prohibited(None)


def test_apply_combined_scale_to_allocation_targets():
    admission = support.prohibited_admission("X", combined_scale=0.5)
    scaled = support.apply_combined_scale_to_allocation_targets(
        {"AAPL": 100.0, "MSFT": 50.0}, admission
    )
    assert scaled == {"AAPL": 50.0, "MSFT": 25.0}
    assert support.apply_combined_scale_to_allocation_targets(
        {"AAPL": 100.0}, support.prohibited_admission("X")
    ) == {"AAPL": 100.0}
    assert support.apply_combined_scale_to_allocation_targets(
        {"AAPL": 100.0}, support.prohibited_admission("X", combined_scale=2.0)
    ) == {"AAPL": 100.0}
    for bad_scale in (None, -1.0, float("nan"), float("inf"), True):
        assert support.apply_combined_scale_to_allocation_targets(
            {"AAPL": 100.0}, support.prohibited_admission("X", combined_scale=bad_scale)
        ) == {"AAPL": 100.0}
    assert support.apply_combined_scale_to_allocation_targets(
        {"AAPL": 100.0, "BAD": True, "NAN": float("nan"), "NEG": -1.0, "": 5.0},
        support.prohibited_admission("X", combined_scale=0.5),
    ) == {"AAPL": 50.0}
    assert support.apply_combined_scale_to_allocation_targets(
        None, support.prohibited_admission("X", combined_scale=0.5)
    ) == {}


def test_apply_combined_scale_broker_wrapper_and_ibkr_alias():
    allocation = {"targets": {"AAPL": 100.0}, "cash": 5.0}
    wrapped = support.apply_combined_scale_to_allocation_targets(allocation, 0.5)
    assert wrapped == {"targets": {"AAPL": 50.0}, "cash": 5.0}
    assert allocation == {"targets": {"AAPL": 100.0}, "cash": 5.0}
    assert support.apply_combined_scale_to_allocation_targets(
        {"targets": None, "cash": 5.0}, 0.5
    ) == {"targets": {}, "cash": 5.0}
    assert support.apply_combined_scale_to_allocation_targets(None, 0.5) == {
        "targets": {}
    }
    assert support.apply_combined_scale_to_allocation_targets(
        {"cash": 100.0, "label": "test"}, 0.5
    ) == {"cash": 100.0, "label": "test", "targets": {}}
    assert support.apply_combined_scale_to_allocation_targets(
        {"AAPL": 100.0}, 0.5, allocation=False
    ) == {"AAPL": 50.0}
    tight_adm = NewRiskAdmissionResult(
        disposition=NewRiskDisposition.ALLOW_NEW_RISK, reason_codes=(), combined_scale=0.25
    )
    assert support.apply_combined_scale_to_allocation_targets(
        {"AAPL": 100.0}, tight_adm, combined_scale=1.0
    ) == {"AAPL": 25.0}
    assert support.copy_fuse_telemetry({"status": "ok"}, None) == {"status": "ok"}
    assert support.resolve_fuse_market_timezone(
        portfolio={"market": "HK", "metadata": {"market_timezone": "America/New_York"}}
    ) == "Asia/Hong_Kong"
    assert support.apply_combined_scale_to_allocation_targets(
        {"targets": {"AAPL": 100.0}}, 0.5, allocation=True
    ) == {"targets": {"AAPL": 50.0}}
    assert support.apply_combined_scale_to_allocation_targets(
        {"AAPL": 100.0}, 0.5, allocation=False
    ) == {"AAPL": 50.0}
    admission = support.prohibited_admission("X", combined_scale=0.5)
    assert support.apply_combined_scale_to_allocation_targets(
        {"targets": {"AAPL": 100.0}}, admission, allocation=True
    ) == {"targets": {"AAPL": 50.0}}
    assert support.apply_combined_scale_to_allocation_targets(
        {"targets": {"AAPL": 100.0}, "cash": 5.0}, admission
    ) == {"targets": {"AAPL": 50.0}, "cash": 5.0}
    assert support.apply_combined_scale_to_allocation_targets(
        {"AAPL": 100.0}, admission, combined_scale=0.25
    ) == {"AAPL": 25.0}
    assert support.apply_combined_scale_to_target_weights({"AAPL": 100.0}, 0.25) == {
        "AAPL": 25.0
    }


def test_runtime_risk_limits_for_daily_loss_axis():
    assert support.runtime_risk_limits_for_daily_loss_axis(None) is None
    limits = support.runtime_risk_limits_for_daily_loss_axis(250.0)
    assert isinstance(limits, RuntimeRiskLimits)
    assert limits.allowed_symbols == ("SPY",)
    assert limits.product_leverage_factors["SPY"] == 1
    assert limits.nominal_caps["SPY"] == 1.0
    assert limits.max_positions == 1
    assert limits.max_daily_loss_usd == 250.0
    custom = support.runtime_risk_limits_for_daily_loss_axis(
        100.0, carrier_symbol="QQQ"
    )
    assert custom is not None and custom.allowed_symbols == ("QQQ",)
    for invalid in (0, -1.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            support.runtime_risk_limits_for_daily_loss_axis(invalid)



def test_merge_fuse_telemetry_preserves_implicit_enforce_and_numeric_scale_never_relaxes():
    merged = support.merge_fuse_telemetry(
        {"fuse_readback_would_block": True},
        {"fuse_readback_effective_mode": "observe", "fuse_readback_would_block": False},
    )
    assert merged["fuse_readback_effective_mode"] == "enforce"
    assert merged["fuse_readback_would_block"] is True
    adm = support.prohibited_admission("X", fuse_telemetry=merged)
    assert adm.fuse_decision is not None and adm.fuse_decision.blocks_new_risk is True

    stale_adm = support.prohibited_admission(
        "X",
        fuse_telemetry={
            "fuse_readback_effective_mode": "enforce",
            "fuse_readback_would_block": True,
            "fuse_readback_reason_codes": ["FUSE_STALE_SNAPSHOT"],
        },
    )
    assert stale_adm.fuse_decision is not None and stale_adm.fuse_decision.stale_or_invalid is True

    assert support.apply_combined_scale_to_allocation_targets(
        {"AAPL": 100.0}, 0.25, combined_scale=1.0, allocation=False
    ) == {"AAPL": 25.0}
    assert support.apply_combined_scale_to_allocation_targets(
        {"AAPL": 100.0}, -1.0, combined_scale=0.5, allocation=False
    ) == {"AAPL": 50.0}
