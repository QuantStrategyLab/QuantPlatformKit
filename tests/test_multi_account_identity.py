"""Offline tests for Phase 12 IDENTITY multi-account aggregation."""

from __future__ import annotations

import pytest

from quant_platform_kit.risk import (
    BENCHMARK_ONLY,
    INDEPENDENT_POCKET,
    LAYER_0_EMERGENCY,
    LAYER_1_INVESTABLE,
    BrokerAccountSnapshot,
    CrossAccountCashFlow,
    EstateTaxAlertConfig,
    FlowAdjustedHwmState,
    MultiAccountIdentityError,
    aggregate_multi_account_identity,
)

T0 = "2026-12-05T15:00:00Z"


def _snap(key: str, broker: str, layer: str, equity: float, *, situs: float = 0.0, cash: float = 0.0, ts: str = T0):
    return BrokerAccountSnapshot(
        account_key=key, broker=broker, layer=layer, equity_usd=equity,
        settled_cash_usd=cash, us_situs_equity_usd=situs, observed_at=ts,
    )


def _hwm(eq: float, hwm: float | None = None) -> FlowAdjustedHwmState:
    return FlowAdjustedHwmState(equity_usd=eq, governed_hwm_usd=eq if hwm is None else hwm)


def test_layer0_and_independent_pocket_excluded_from_layer1_hwm():
    snaps = [
        _snap("bank-emergency", "bank", LAYER_0_EMERGENCY, 20_000.0),
        _snap("ibkr-a", "ibkr", LAYER_1_INVESTABLE, 10_500.0, situs=10_500.0, cash=500.0),
        _snap("schwab-b", "schwab", LAYER_1_INVESTABLE, 4_500.0, situs=4_500.0, cash=200.0),
        _snap("firstrade-e", "firstrade", INDEPENDENT_POCKET, 3_000.0, situs=3_000.0, cash=50.0),
        _snap("bench-c", "virtual", BENCHMARK_ONLY, 0.0),
    ]
    report = aggregate_multi_account_identity(
        snapshots=snaps, prior_hwm_state=_hwm(15_000.0), prior_cumulative_net_deposits_usd=15_000.0,
    )
    assert report.layer0_emergency_usd == 20_000.0
    assert report.layer1_investable_nav_usd == 15_000.0
    assert report.layer1_settled_cash_usd == 700.0
    assert report.independent_pockets_nav_usd == 3_000.0
    assert report.total_net_worth_usd == 38_000.0
    assert report.layer1_account_keys == ("ibkr-a", "schwab-b")
    assert report.independent_pocket_keys == ("firstrade-e",)
    assert report.hwm_update.bankroll_drawdown == pytest.approx(0.0)
    assert report.estate_tax_alert_enabled is False
    assert report.estate_tax_alert_triggered is False
    assert report.estate_tax_headroom_usd is None


def test_balanced_layer1_internal_transfer_offsets_to_zero_without_distorting_hwm():
    snaps = [
        _snap("ibkr-a", "ibkr", LAYER_1_INVESTABLE, 12_000.0, situs=12_000.0),
        _snap("schwab-b", "schwab", LAYER_1_INVESTABLE, 8_000.0, situs=8_000.0),
    ]
    flows = [
        CrossAccountCashFlow("ibkr-a", -3_000.0, "internal_transfer", "tx-2026-12-05"),
        CrossAccountCashFlow("schwab-b", 3_000.0, "internal_transfer", "tx-2026-12-05"),
    ]
    report = aggregate_multi_account_identity(
        snapshots=snaps, prior_hwm_state=_hwm(20_000.0), prior_cumulative_net_deposits_usd=20_000.0, flows=flows,
    )
    assert report.internal_transfer_groups_offset == 1
    assert report.layer1_net_external_flow_usd == 0.0
    assert report.layer1_cumulative_net_deposits_usd == 20_000.0
    assert report.hwm_update.session_return == pytest.approx(0.0)


def test_cross_boundary_transfer_from_layer0_counts_as_layer1_deposit():
    snaps = [
        _snap("bank-emergency", "bank", LAYER_0_EMERGENCY, 15_000.0),
        _snap("ibkr-a", "ibkr", LAYER_1_INVESTABLE, 15_000.0, situs=15_000.0),
    ]
    flows = [
        CrossAccountCashFlow("bank-emergency", -5_000.0, "internal_transfer", "fund-l1"),
        CrossAccountCashFlow("ibkr-a", 5_000.0, "internal_transfer", "fund-l1"),
    ]
    report = aggregate_multi_account_identity(
        snapshots=snaps, prior_hwm_state=_hwm(10_000.0), prior_cumulative_net_deposits_usd=10_000.0, flows=flows,
    )
    assert report.layer1_net_external_flow_usd == 5_000.0
    assert report.layer1_cumulative_net_deposits_usd == 15_000.0
    assert report.hwm_update.session_return == pytest.approx(0.0)


def test_opt_in_estate_tax_alert_tracks_cross_broker_us_situs():
    snaps = [
        _snap("ibkr-a", "ibkr", LAYER_1_INVESTABLE, 40_000.0, situs=40_000.0),
        _snap("firstrade-e", "firstrade", INDEPENDENT_POCKET, 10_000.0, situs=10_000.0),
    ]
    report = aggregate_multi_account_identity(
        snapshots=snaps, prior_hwm_state=_hwm(40_000.0), prior_cumulative_net_deposits_usd=40_000.0,
        estate_tax=EstateTaxAlertConfig(enabled=True, threshold_usd=60_000.0, alert_ratio=0.80),
    )
    assert report.total_us_situs_usd == 50_000.0
    assert report.estate_tax_alert_triggered is True
    assert report.estate_tax_headroom_usd == pytest.approx(10_000.0)


def test_pocket_deposit_does_not_affect_layer1_hwm_or_deposits():
    snaps = [
        _snap("ibkr-a", "ibkr", LAYER_1_INVESTABLE, 10_000.0, situs=10_000.0),
        _snap("firstrade-e", "firstrade", INDEPENDENT_POCKET, 1_500.0, situs=1_500.0),
    ]
    report = aggregate_multi_account_identity(
        snapshots=snaps, prior_hwm_state=_hwm(10_000.0), prior_cumulative_net_deposits_usd=10_000.0,
        flows=[CrossAccountCashFlow("firstrade-e", 500.0, "external_deposit")],
    )
    assert report.layer1_net_external_flow_usd == 0.0
    assert report.layer1_cumulative_net_deposits_usd == 10_000.0
    assert report.hwm_update.session_return == pytest.approx(0.0)


def test_fail_closed_validation_errors():
    base = [_snap("ibkr-a", "ibkr", LAYER_1_INVESTABLE, 10_000.0), _snap("schwab-b", "schwab", LAYER_1_INVESTABLE, 5_000.0)]
    with pytest.raises(MultiAccountIdentityError, match="unbalanced_internal_transfer"):
        aggregate_multi_account_identity(
            snapshots=base, prior_hwm_state=_hwm(15_000.0), prior_cumulative_net_deposits_usd=15_000.0,
            flows=[
                CrossAccountCashFlow("ibkr-a", -1_000.0, "internal_transfer", "bad-tx"),
                CrossAccountCashFlow("schwab-b", 900.0, "internal_transfer", "bad-tx"),
            ],
        )
    with pytest.raises(MultiAccountIdentityError, match="stale_account_snapshot_skew"):
        aggregate_multi_account_identity(
            snapshots=[_snap("ibkr-a", "ibkr", LAYER_1_INVESTABLE, 10_000.0, ts="2026-12-01T15:00:00Z"),
                       _snap("schwab-b", "schwab", LAYER_1_INVESTABLE, 5_000.0, ts=T0)],
            prior_hwm_state=_hwm(15_000.0), prior_cumulative_net_deposits_usd=15_000.0,
        )
    with pytest.raises(MultiAccountIdentityError, match="external_reserve_h_must_be_zero"):
        aggregate_multi_account_identity(
            snapshots=base, prior_hwm_state=FlowAdjustedHwmState(15_000.0, 15_000.0, external_reserve_h_usd=1.0),
            prior_cumulative_net_deposits_usd=15_000.0,
        )
    with pytest.raises(MultiAccountIdentityError, match="duplicate_account_key"):
        aggregate_multi_account_identity(
            snapshots=[base[0], base[0]], prior_hwm_state=_hwm(10_000.0), prior_cumulative_net_deposits_usd=10_000.0,
        )
    with pytest.raises(MultiAccountIdentityError, match="us_situs_exceeds_equity"):
        _snap("ibkr-a", "ibkr", LAYER_1_INVESTABLE, 1_000.0, situs=2_000.0)
