# 跨资产主线接入计划（历史文档）

> 状态：**HISTORICAL / 历史参考**（2026-12-15 标注）。CN equity（`CnEquityStrategies` / `CnEquitySnapshotPipelines`）与 Crypto（`Crypto*` / `BinancePlatform`）仓库已于 Batch 1 退役归档；本文件仅为保留历史契约与 `docs/registry/cross_asset_strategy_inventory.json` 索引而留存，不再代表现行多资产接入计划。

此前生命周期矩阵主要覆盖美股策略。本清单补上中国股票、港股和加密策略的统一入口，但它是 inventory，不把各仓库已有的 `runtime_enabled` 字样误当成完整 P0-P6 证据。

接入顺序：

1. 将各仓库 catalog 导出到统一 inventory。
2. 为每个策略绑定 owner、数据 manifest、evidence package 和 RiskSnapshot。
3. 先接入 research/shadow，每日记录运行结果。
4. 再按策略自身证据推进 P4/P5。
5. live 权限继续由原有 broker gate 控制，自动系统不能扩大权限。

当前覆盖：CN equity 8 条、HK equity 3 条、crypto 5 条；详见
`docs/registry/cross_asset_strategy_inventory.json`。

P1–P3 生产者统一写出 `research_driver_terminal.v1`，包括正常、等待和失败
分支；具体字段、终态推导和 no-order 边界见
[`cross-asset-research-driver.zh-CN.md`](cross-asset-research-driver.zh-CN.md)。

P4/P5 使用独立的 `forward_risk_terminal.v1` 观察契约绑定 P1–P3 terminal
digest、forward/shadow（或已有 paper）证据与组合 RiskSnapshot；该契约固定
no-order、无 broker 依赖且不产生权限。详见
[`cross-asset-forward-risk-driver.zh-CN.md`](cross-asset-forward-risk-driver.zh-CN.md)。
