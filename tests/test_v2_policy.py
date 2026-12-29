from __future__ import annotations

import json
from pathlib import Path

import pytest

from quant_platform_kit.risk import (
    V2RegimePolicy,
    build_v2_shadow_candidate,
    load_v2_policy,
    verify_v2_shadow_candidate,
)
from quant_platform_kit.risk.capital_scaling import advance_capital_scaling
from quant_platform_kit.risk.v2_policy import (
    GENESIS_PREV_RECORD_SHA256,
    V2PolicySpecError,
    V2SpecNotFrozenError,
)
from quant_platform_kit.risk import verify_v2_shadow_envelope


def _risk_on_returns(months: int = 12) -> dict[str, list[float]]:
    return {
        "QQQ": [0.03] * months,
        "SPY": [0.02] * months,
        "XLK": [0.01] * months,
        "IEF": [0.005] * months,
        "GLD": [0.0] * months,
        "SHY": [0.001] * months,
    }


def _spy_closes(last: float = 110.0) -> list[float]:
    return [100.0] * 199 + [last]


def _mutated_spec(tmp_path: Path, **changes: object) -> Path:
    payload = json.loads(Path("src/quant_platform_kit/risk/v2_policy_v1.json").read_text())
    for dotted, value in changes.items():
        target = payload
        keys = dotted.split(".")
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value
    path = tmp_path / "v2-policy.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def test_default_spec_matches_the_code_policy() -> None:
    spec = load_v2_policy()
    assert spec.policy == V2RegimePolicy()
    assert spec.status == "frozen"
    assert spec.spec.get("spec_version") == "v2-s0-frozen-2026-12-03"
    assert spec.spec["bucket_b"]["status"] == "frozen"
    assert spec.bucket_b_symbol == "SCHD"
    assert spec.bucket_b_weight == pytest.approx(0.30)
    assert spec.clock_started is False
    assert len(spec.spec_digest) == 64


def test_spec_digest_is_canonical_across_formatting(tmp_path: Path) -> None:
    payload = json.loads(Path("src/quant_platform_kit/risk/v2_policy_v1.json").read_text())
    reformatted = tmp_path / "reformatted.json"
    reformatted.write_text(json.dumps(payload, indent=4, sort_keys=False), encoding="utf-8")
    assert load_v2_policy(reformatted).spec_digest == load_v2_policy().spec_digest


def test_draft_spec_cannot_start_a_clock(tmp_path: Path) -> None:
    spec = load_v2_policy(_mutated_spec(tmp_path, **{"status": "draft_pending_owner_freeze"}))
    spec.require_clock_stopped()
    with pytest.raises(V2SpecNotFrozenError):
        spec.require_frozen()


def test_frozen_spec_requires_frozen_bucket_b(tmp_path: Path) -> None:
    spec = load_v2_policy(
        _mutated_spec(tmp_path, **{"bucket_b.status": "selected_pending_owner_freeze"})
    )
    spec.require_clock_stopped()
    with pytest.raises(V2SpecNotFrozenError, match="bucket_b.status"):
        spec.require_frozen()


def test_frozen_spec_passes_the_clock_gate(tmp_path: Path) -> None:
    spec = load_v2_policy()
    spec.require_frozen()
    spec.require_clock_stopped()
    draft = load_v2_policy(_mutated_spec(tmp_path, **{"status": "draft_pending_owner_freeze"}))
    assert spec.spec_digest != draft.spec_digest


def test_candidate_record_is_deterministic_and_verifiable() -> None:
    spec = load_v2_policy()
    first = build_v2_shadow_candidate(
        spec=spec,
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
        recorded_at_utc="2026-10-30T22:00:00.000Z",
    )
    second = build_v2_shadow_candidate(
        spec=spec,
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
        recorded_at_utc="2026-10-30T22:00:00.000Z",
    )
    assert first.record_sha256 == second.record_sha256
    assert first.as_dict() == second.as_dict()
    verify_v2_shadow_candidate(first.record)


def test_candidate_has_no_order_or_clock_authority() -> None:
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    )
    record = candidate.as_dict()
    assert record["orders_placed"] == 0
    assert record["kelly_applied"] is False
    assert record["clock_started"] is False
    assert record["chain_id"] == "shadow-v2-unstarted"
    assert record["spec_digest"] == load_v2_policy().spec_digest
    assert sum(record["target_weights"].values()) == pytest.approx(1.0)


def test_candidate_includes_selected_bucket_b_sleeve() -> None:
    record = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    ).as_dict()
    assert record["bucket_b"] == {"symbol": "SCHD", "weight": pytest.approx(0.30)}
    assert record["target_weights"]["SCHD"] == pytest.approx(0.30)


def test_candidate_tamper_is_detected() -> None:
    record = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    ).as_dict()
    record["target_weights"]["SCHD"] = 0.99
    with pytest.raises(V2PolicySpecError):
        verify_v2_shadow_candidate(record)


def test_invalid_market_input_fails_closed_in_the_record() -> None:
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(months=3),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    )
    record = candidate.as_dict()
    assert record["is_valid"] is False
    assert record["target_weights"] == {}
    assert record["reason_codes"]
    verify_v2_shadow_candidate(record)


def test_previous_record_hash_changes_the_digest() -> None:
    kwargs = {
        "spec": load_v2_policy(),
        "signal_date": "2026-10-30",
        "monthly_total_returns": _risk_on_returns(),
        "spy_daily_closes": _spy_closes(),
        "prior_regime_risk_on": True,
    }
    genesis = build_v2_shadow_candidate(**kwargs)
    chained = build_v2_shadow_candidate(**kwargs, prev_record_sha256="a" * 64)
    assert genesis.record_sha256 != chained.record_sha256
    assert chained.as_dict()["prev_record_sha256"] == "a" * 64


def test_bad_previous_hash_is_rejected() -> None:
    with pytest.raises(V2PolicySpecError):
        build_v2_shadow_candidate(
            spec=load_v2_policy(),
            signal_date="2026-10-30",
            monthly_total_returns=_risk_on_returns(),
            spy_daily_closes=_spy_closes(),
            prior_regime_risk_on=True,
            prev_record_sha256="not-a-hash",
        )


def test_unknown_status_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(V2PolicySpecError):
        load_v2_policy(_mutated_spec(tmp_path, **{"status": "running"}))


def test_hardcoded_six_month_gate_cannot_drift(tmp_path: Path) -> None:
    with pytest.raises(V2PolicySpecError):
        load_v2_policy(_mutated_spec(tmp_path, **{"bucket_a.momentum.absolute_gate_months": 3}))


def test_bad_signal_date_is_rejected() -> None:
    with pytest.raises(V2PolicySpecError):
        build_v2_shadow_candidate(
            spec=load_v2_policy(),
            signal_date="2026-13-01",
            monthly_total_returns=_risk_on_returns(),
            spy_daily_closes=_spy_closes(),
            prior_regime_risk_on=True,
        )


def test_generator_inputs_are_accepted() -> None:
    def stream(values: list[float]):
        yield from values

    returns = {symbol: stream(series) for symbol, series in _risk_on_returns().items()}
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=returns,
        spy_daily_closes=stream(_spy_closes()),
        prior_regime_risk_on=True,
    )
    assert candidate.as_dict()["is_valid"] is True
    verify_v2_shadow_candidate(candidate.record)


def test_non_finite_return_is_recorded_as_invalid() -> None:
    returns = _risk_on_returns()
    returns["QQQ"] = [float("nan")] * 12
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=returns,
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    )
    record = candidate.as_dict()
    assert record["is_valid"] is False
    assert record["target_weights"] == {}
    assert record["reason_codes"] == ["INVALID_MONTHLY_RETURNS_QQQ"]
    assert len(record["data_digest"]) == 64
    verify_v2_shadow_candidate(record)


def test_exported_record_is_detached_from_the_candidate() -> None:
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    )
    exported = candidate.as_dict()
    exported["target_weights"]["SCHD"] = 0.99
    assert candidate.as_dict()["target_weights"]["SCHD"] == pytest.approx(0.30)
    verify_v2_shadow_candidate(candidate.record)
    with pytest.raises(V2PolicySpecError):
        verify_v2_shadow_candidate(exported)


def test_genesis_previous_hash_is_used_by_default() -> None:
    record = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    ).as_dict()
    assert record["prev_record_sha256"] == GENESIS_PREV_RECORD_SHA256


def test_envelope_has_no_floats_and_verifies() -> None:
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    )
    envelope = candidate.to_ledger_envelope()
    assert not any(isinstance(value, float) for value in _walk(envelope.envelope))
    verify_v2_shadow_envelope(envelope.envelope)
    assert envelope.envelope["payload_sha256"] == candidate.record_sha256
    assert envelope.envelope["orders_placed"] == 0
    assert envelope.envelope["clock_started"] is False


def _walk(value: object):
    if isinstance(value, dict):
        for item in value.values():
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)
    else:
        yield value


def test_envelope_weights_are_decimal_strings() -> None:
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    )
    weights = candidate.to_ledger_envelope().envelope["target_weights"]
    assert all(isinstance(value, str) for value in weights.values())
    assert weights["SCHD"] == "0.3"


def test_envelope_tamper_is_detected() -> None:
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    )
    envelope = candidate.to_ledger_envelope().as_dict()
    envelope["target_weights"]["SCHD"] = "0.9"
    with pytest.raises(V2PolicySpecError):
        verify_v2_shadow_envelope(envelope)


def test_envelope_rejects_floats() -> None:
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    )
    envelope = candidate.to_ledger_envelope().as_dict()
    envelope["bucket_b"]["weight"] = 0.3
    with pytest.raises(V2PolicySpecError):
        verify_v2_shadow_envelope(envelope)


def test_invalid_candidate_still_has_a_verifiable_envelope() -> None:
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(months=3),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    )
    envelope = candidate.to_ledger_envelope()
    assert envelope.envelope["is_valid"] is False
    assert envelope.envelope["target_weights"] == {}
    verify_v2_shadow_envelope(envelope.envelope)


def test_candidate_chain_id_can_target_a_drill_lane() -> None:
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
        chain_id="shadow-v2-drill",
    )
    assert candidate.as_dict()["chain_id"] == "shadow-v2-drill"
    assert candidate.to_ledger_envelope().envelope["chain_id"] == "shadow-v2-drill"


def test_valid_envelope_rejects_empty_weights() -> None:
    candidate = build_v2_shadow_candidate(
        spec=load_v2_policy(),
        signal_date="2026-10-30",
        monthly_total_returns=_risk_on_returns(),
        spy_daily_closes=_spy_closes(),
        prior_regime_risk_on=True,
    )
    envelope = candidate.to_ledger_envelope().as_dict()
    envelope["target_weights"] = {}
    envelope["envelope_sha256"] = __import__("hashlib").sha256(
        __import__("quant_platform_kit.common.jsonio", fromlist=["canonical_json_bytes"]).canonical_json_bytes(
            {key: value for key, value in envelope.items() if key != "envelope_sha256"}
        )
    ).hexdigest()
    with pytest.raises(V2PolicySpecError):
        verify_v2_shadow_envelope(envelope)


def test_e3_freeze_package_matches_calibrated_tiers_and_capital_scaling() -> None:
    spec = load_v2_policy()
    assert spec.status == "frozen"
    spec.require_frozen()
    assert spec.lambda_curve is not None
    expected_curve = {
        63: (
            0.0379, 0.0444, 0.0568, 0.0767, 0.0982,
            0.1205, 0.1426, 0.1670, 0.1914, 0.2173,
            0.2411, 0.2639, 0.2853, 0.3079, 0.3286,
            0.3504, 0.3738, 0.3952, 0.4162, 0.4360,
        ),
        126: (
            0.0472, 0.0549, 0.0645, 0.0794, 0.1010,
            0.1223, 0.1444, 0.1668, 0.1900, 0.2118,
            0.2327, 0.2546, 0.2767, 0.2996, 0.3212,
            0.3431, 0.3640, 0.3841, 0.4028, 0.4227,
        ),
        252: (
            0.0600, 0.0682, 0.0777, 0.0884, 0.1003,
            0.1148, 0.1342, 0.1546, 0.1758, 0.1970,
            0.2171, 0.2367, 0.2558, 0.2734, 0.2930,
            0.3118, 0.3301, 0.3496, 0.3701, 0.3869,
        ),
    }
    for block, values in expected_curve.items():
        assert spec.lambda_curve.p80_by_block[block] == values

    expected = {
        "CAPITAL_PRESERVATION": (0.15, 0.35),
        "BALANCED_COMPOUNDING": (0.30, 0.65),
        "GROWTH_COMPOUNDING": (0.50, 1.00),
    }
    for tier_name, (budget, lam) in expected.items():
        cfg = spec.capital_scaling_config(tier_name)
        assert cfg.dd_budget == pytest.approx(budget)
        assert cfg.nav_ref == pytest.approx(50_000.0)
        assert cfg.k == pytest.approx(0.10)
        assert cfg.f_min == pytest.approx(0.50)
        assert spec.lambda_curve.select(cfg.dd_eff(50_000.0)) == round(lam * 20)
    # At 32x NAV_ref, conservative DD_eff = 7.5%: combined max(L-061, L-062) binds at L-061's 7.77% -> lambda=0.10.
    cons_cfg = spec.capital_scaling_config("CAPITAL_PRESERVATION")
    assert spec.lambda_curve.select(cons_cfg.dd_eff(32 * cons_cfg.nav_ref)) == 2
    with pytest.raises(TypeError):
        spec.tier_scaling_configs["CAPITAL_PRESERVATION"] = spec.capital_scaling_config("GROWTH_COMPOUNDING")  # type: ignore[index]
    with pytest.raises(TypeError):
        spec.spec["drawdown_action_table"]["full"]["sticky_hold"] = False  # type: ignore[index]
    assert spec.spec["drawdown_action_table"]["full"]["sticky_hold"] is True
    assert spec.spec["tax_config"]["default_enabled"] is False


@pytest.mark.parametrize("percent,exposure", [(15, .35), (20, .45), (25, .55), (30, .65), (35, .75), (40, .90)])
def test_loss_limit_ignores_deposits(percent, exposure):
    spec = load_v2_policy()
    cfg = spec.capital_scaling_config(f"LOSS_LIMIT_{percent}")
    state = None
    for nav in (2_000, 50_000, 500_000, 3_200_000):
        assert cfg.dd_eff(nav) == percent / 100
        decision = advance_capital_scaling(
            state, config=cfg, curve=spec.lambda_curve, nav_s=nav, twr_index=1., rebalance=True,
            initial_peak_index=1., initial_peak_nav_s=2_000,
        )
        assert decision.lambda_eff == exposure
        state = decision.state
    assert spec.capital_scaling_config("BALANCED_COMPOUNDING").dd_eff(100_000) == pytest.approx(.27)
    assert spec.tier_scaling_configs.keys() == spec.spec["risk_tiers"].keys()


def test_e3_spec_rejects_invalid_mutations_and_stripped_freeze_sections(tmp_path: Path) -> None:
    with pytest.raises(V2PolicySpecError, match="lambda_ref"):
        load_v2_policy(_mutated_spec(tmp_path, **{"risk_tiers.BALANCED_COMPOUNDING.lambda_ref": 0.70}))
    with pytest.raises(V2PolicySpecError, match="lambda_ref"):
        load_v2_policy(_mutated_spec(tmp_path, **{"risk_tiers.GROWTH_COMPOUNDING.lambda_ref": 1.0000000005}))
    with pytest.raises(V2PolicySpecError, match="dd_budget"):
        load_v2_policy(_mutated_spec(tmp_path, **{"risk_tiers.CAPITAL_PRESERVATION.dd_budget": 0.0}))
    with pytest.raises(V2PolicySpecError, match="dd_budget"):
        load_v2_policy(
            _mutated_spec(
                tmp_path,
                **{
                    "risk_tiers.CAPITAL_PRESERVATION.dd_budget": 0.50,
                    "risk_tiers.CAPITAL_PRESERVATION.lambda_ref": 1.00,
                },
            )
        )
    # OD-12 permits k = 0 (constant budget) and rejects negative k.
    assert load_v2_policy(_mutated_spec(tmp_path, **{"capital_scaling.k": 0.0})).capital_scaling_config(
        "BALANCED_COMPOUNDING"
    ).k == 0.0
    with pytest.raises(V2PolicySpecError, match="k >= 0"):
        load_v2_policy(_mutated_spec(tmp_path, **{"capital_scaling.k": -0.01}))
    with pytest.raises(V2PolicySpecError, match="spec_version"):
        load_v2_policy(_mutated_spec(tmp_path, **{"spec_version": []}))
    with pytest.raises(V2PolicySpecError, match="smoothing_mode"):
        load_v2_policy(_mutated_spec(tmp_path, **{"capital_scaling.smoothing_mode": []}))
    with pytest.raises(V2PolicySpecError, match="auto_liquidate"):
        load_v2_policy(_mutated_spec(tmp_path, **{"drawdown_action_table.full.auto_liquidate": True}))
    with pytest.raises(V2PolicySpecError, match="sticky_hold"):
        load_v2_policy(_mutated_spec(tmp_path, **{"drawdown_action_table.full.sticky_hold": False}))
    with pytest.raises(V2PolicySpecError, match="default_enabled"):
        load_v2_policy(_mutated_spec(tmp_path, **{"tax_config.default_enabled": True}))
    with pytest.raises(V2PolicySpecError, match="public tax_config"):
        load_v2_policy(_mutated_spec(tmp_path, **{"tax_config.selected_preset": "CN"}))
    with pytest.raises(V2PolicySpecError, match="implementation_fidelity_required"):
        load_v2_policy(_mutated_spec(tmp_path, **{"admission_criteria.implementation_fidelity_required": False}))
    with pytest.raises(V2PolicySpecError, match="simplified_fallback"):
        load_v2_policy(_mutated_spec(tmp_path, **{"whole_share_representability.simplified_fallback": {}}))

    # Missing spec_version or stripping all 7 E3 sections from the E3 spec version must fail closed.
    payload = json.loads(Path("src/quant_platform_kit/risk/v2_policy_v1.json").read_text())
    missing_ver = dict(payload)
    missing_ver.pop("spec_version")
    missing_ver_path = tmp_path / "missing_ver.json"
    missing_ver_path.write_text(json.dumps(missing_ver), encoding="utf-8")
    with pytest.raises(V2PolicySpecError, match="spec_version"):
        load_v2_policy(missing_ver_path)

    for key in (
        "risk_tiers",
        "lambda_curve",
        "capital_scaling",
        "drawdown_action_table",
        "whole_share_representability",
        "tax_config",
        "admission_criteria",
    ):
        payload.pop(key)
    stripped = tmp_path / "stripped.json"
    stripped.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(V2PolicySpecError, match="required"):
        load_v2_policy(stripped)


def test_e3_simplified_fallback_reduces_small_account_whole_share_deviation() -> None:
    """§4 representability check including idle cash weight: simplified fallback cuts whole-share L1 deviation."""
    prices = {"QLD": 105.0, "QQQ": 520.0, "GLD": 245.0, "XLK": 235.0, "SCHD": 28.0, "SHY": 82.0}
    full_target = {
        "QLD": 0.65 * 0.70 * 0.35,
        "QQQ": 0.65 * 0.70 * (0.10 + 0.175),
        "GLD": 0.65 * 0.70 * 0.20,
        "XLK": 0.65 * 0.70 * 0.175,
        "SCHD": 0.65 * 0.30,
        "SHY": 0.35,
    }
    simplified_target = {
        "QLD": 0.65 * 0.70,
        "SCHD": 0.65 * 0.30,
        "SHY": 0.35,
    }

    def whole_share_dev_pp(nav: float, target: dict[str, float]) -> float:
        shares = {s: int((nav * w) // prices[s]) for s, w in target.items()}
        actual = {s: (shares[s] * prices[s]) / nav for s in target}
        idle_cash_weight = (nav - sum(shares[s] * prices[s] for s in target)) / nav
        return (sum(abs(actual[s] - target[s]) for s in target) + abs(idle_cash_weight)) * 100.0

    # At $1,500 balanced (lambda=0.65), simplified fallback materially reduces total L1 deviation including cash.
    full_dev_1500 = whole_share_dev_pp(1500.0, full_target)
    simp_dev_1500 = whole_share_dev_pp(1500.0, simplified_target)
    assert full_dev_1500 > 10.0
    assert simp_dev_1500 < full_dev_1500
    # At $3,500, full target still breaches 10 pp including cash while simplified fallback brings deviation under 10 pp.
    assert whole_share_dev_pp(3500.0, full_target) > 10.0
    assert whole_share_dev_pp(3500.0, simplified_target) < 10.0
