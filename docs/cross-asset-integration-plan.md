# Cross-Asset Integration Plan (Historical)

> Status: **HISTORICAL / reference only** (marked 2026-12-15). CN equity (`CnEquityStrategies` / `CnEquitySnapshotPipelines`) and Crypto (`Crypto*` / `BinancePlatform`) repositories were retired and archived in Batch 1. This file is retained solely for contract traceability and the `docs/registry/cross_asset_strategy_inventory.json` index.

Historical integration sequence:

1. Export each repository catalog into a unified inventory (`docs/registry/cross_asset_strategy_inventory.json`).
2. Bind owner, data manifest, evidence package, and `RiskSnapshot` per strategy.
3. Onboard research/shadow observation first before advancing P4/P5 evidence.
4. Keep live authority strictly under broker-specific execution gates.

For active no-order terminal contracts, see [`cross-asset-research-driver.md`](cross-asset-research-driver.md) (`research_driver_terminal.v1`) and [`cross-asset-forward-risk-driver.md`](cross-asset-forward-risk-driver.md) (`forward_risk_terminal.v1`).
