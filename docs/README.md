# Specification index

[English README](../README.md)

Read documents at the library revision used by your consumer. These are source-level specifications and design references, not evidence of deployed versions or permission to trade.

## Architecture and implementation

- [Architecture](ARCHITECTURE.md): [layers](ARCHITECTURE.md#2-layer-descriptions), [data flow](ARCHITECTURE.md#3-data-flow), [design patterns](ARCHITECTURE.md#4-design-patterns), [naming](ARCHITECTURE.md#5-naming-conventions), [dependencies](ARCHITECTURE.md#6-dependency-graph) and [cross-cutting concerns](ARCHITECTURE.md#7-cross-cutting-concerns).
- [Development standard overview](design-spec-overview.md) · [v1.0 development standard](design-spec.md): platform/strategy development, configuration, monitoring, security and checklists. The v1.0 plugin examples are historical; see the compatibility section below before reading mount examples.
- [Developer guide](developer-guide.md): local development, testing, and package conventions.
- [ADRs](adr/0001-record-architecture-decisions.md): [0001 Architecture decisions](adr/0001-record-architecture-decisions.md), [0002 Combo merge](adr/0002-combo-merge-into-strategy-packages.md), [0003 Shared QPK pin mechanism](adr/0003-shared-qpk-pin-mechanism.md), [0004 Strategy loader unification](adr/0004-strategy-loader-unification.md), [0005 Research control plane](adr/0005-research-control-plane.md).
- [Data dictionary](data-dictionary.md) and [Unified metric catalog](unified-metric-catalog.md): shared schema and metric definitions.
- [Market data standard](market-data-standard.md), [Market data access layer design](market-data-access-layer-design.md), and [Market data inventory](market-data-inventory.md): shared market-data contracts and sources.
- [Quant strategy spec contract](quant-strategy-spec-contract.md), [Parameter grammar (N1)](qpk-vnext-n1-param-grammar.md), and [US equity execution translation spec](us-equity-execution-translation-spec.md): strategy spec and translation boundaries.
- [Strategy-platform configuration](strategy-platform-spec.md): [source of truth](strategy-platform-spec.md#single-source-of-truth), [strategies](strategy-platform-spec.md#adding-a-new-strategy), [platforms](strategy-platform-spec.md#adding-a-new-platform), [validation](strategy-platform-spec.md#configuration-validation) and [scheduler timezones](strategy-platform-spec.md#scheduler-timezone-rules). Legacy plugin/config-sync examples must be read with the historical boundary below.
- [Lifecycle AI task service migration (V2)](ai-service/task-service-v2.md): `TaskClient` V2 routing, idempotency, pending recovery and drift-review inputs.
- [QPK downstream pin automation token configuration](qpk-repo-sync-auth.md): GitHub App installation tokens, failover, secret inventory and Binance separation.
- [Strategy–M0 research coverage catalog](strategy-context-coverage-catalog.md): explicit profile mapping to M0 research subject types and `not_mapped` defaults.

## Runtime contracts

- [Cloud Run revision tags](cloud-run-tags.md): pinned offline allocation, exact-target warmup policy and caller restore requirements.
- [Strategy release and runtime receipt contract (v1)](strategy-release-runtime-contract.md) and [one-time setup intent](strategy-release-runtime-contract.md#one-time-setup-intent): release identity receipts and immutable, non-executing owner setup scope without runtime activation authority.
- [Strategy release readiness gate](strategy-release-readiness.md): pre-release checks, content-hashed plugin bundles and findings.
- [Runtime execution environment contract](runtime-execution-environment.md): `dry_run`, `paper` and `live` side-effect boundaries.
- [Runtime-selectable allowlist v1](runtime-selectable-allowlist-v1.md): platform-selectable profiles without lifecycle or live authority.
- [Account identity gate](account-identity-gate.md): read-only account metadata verification and `observe`/`enforce` boundaries.
- [Account new-risk gate](account-new-risk-gate.md): reconciliation health axes, capital envelope, Policy A drift gate and persistent `CIRCUIT_BREAKER_OPEN` log.
- [Same-step pilot cap renewal and Owner re-authorization](pilot-cap-renewal.md) covers renewal, cumulative loss recovery and consumer rollout.
- [Account owner fence operations](account-owner-fence-ops.md): `claim_account_owner` exclusive fence and manual handoff steps.
- [Immutable execution outcomes](execution-outcomes.md): create-only `execution_markers/` and `execution_outcomes/` separation.
- [Execution receipt contract v1](execution-receipt-contract.md): redacted `qsl_execution_receipt.v1` outcomes attached to runtime reports.
- [Broker reconciliation continuity contract](broker-reconciliation-continuity.md): `RECONCILE_ONLY` recovery, v2 baseline enrollment and CAS activation plan.
- [Decision data binding (v1)](decision-data-binding.md): separation of verified historical data artifacts, live quotes and order entry.
- [Multisource daily bar data assurance gate](multisource-data-assurance.md): independent market-data consistency checks (`VERIFIED` / `DEGRADED` / `PARKED`).
- [Capital envelope target scaling and attention budget](capital-envelope-target-scale-v1.md): single-path `combined_scale` and drawdown budget resolution.
- [Actionable attention thresholds v1](operational-attention-v1.md): `AttentionLevel` grading and transition-deduplicated Telegram alerts.
- [Platform notification outcomes](platform-notification-outcomes.md): credential-free intents, receipts and log redaction.
- [Unified operator format](unified-operator-format.md): five sections, count semantics and display-only rollout.
- [Notification routing policy](notification-routing-policy.md) and [Routine notification delivery](routine-daily-digest.md): durable daily facts, routine deferral, and urgent incidents.
- [Runtime control](runtime-control.md), [Runtime control checks](runtime-control-checks.md), [Runtime command gate](runtime-command-gate.md), and [Durable execution commands](durable-execution-commands.md): runtime switch, command admission, and fail-closed control contracts.
- [Capital base contract](capital-base-contract.md), [Interval return coverage](interval-return-coverage.md), [Security drawdown reference](security-drawdown-reference.md), [Strategy risk state contract](strategy-risk-state-contract.md), and [Strategy lifecycle benchmark catalog](strategy-lifecycle-benchmark-catalog.md): accounting, drawdown, and risk-state primitives.
- [Alpaca public market data collection](alpaca-public-market-data.md): manual, read-only workflow and its secrets.
- [Platform repository boundaries](platform-repo-boundaries.md).
- [Lifecycle policy](strategy-lifecycle-policy.md).
- [Strategy lifecycle terminology](strategy-lifecycle-terminology.md): canonical lifecycle states and legacy status compatibility.
- [Pending order evidence v1](pending-order-evidence-v1.md): optional journal evidence without budget release.
- [Paper execution consumer](paper-execution-command-consumer.md), [portfolio action matrix](strategy-portfolio-action-matrix.md) and [evidence package](evidence-package-template.md).
- [IBKR read-only order outcomes](ibkr-order-outcomes.md): identity-bound terminal observations without execution authority.
- [Account-facts envelope v2 schema](../schemas/account-facts-envelope.v2.schema.json): additive, platform-agnostic `qsl.account_facts_envelope.v2` schema and fail-closed HTTPS publisher (`quant_platform_kit.common.account_facts_publisher`); existing broker v1 sync payloads remain unchanged until downstream repos opt in.

## Research, backtesting, and promotion

- [Strategy promotion and risk standard](strategy-promotion-risk-standard.md): `live_ready` vs. `kelly_ready`, Paper observation period, risk metrics and `v2`/`v3` evidence packages.
- [QSL backtest standard v1](backtest-standard-v1.md): required research metrics, cost scenarios, causal timing and walk-forward rules.
- [V2 regime target weights](v2-regime-target-weights.md): pure bucket-A `Regime_SPYSMA200_Mod135` target weights, fail-closed inputs, and policy digest; no order or runtime authority.
- [V2 policy spec and shadow candidate record](v2-policy-spec.md): machine-readable V2-S0 spec, draft/frozen gate, and a read-only candidate record with `orders_placed=0` and `clock_started=false`.
- [Portfolio evidence harness](portfolio-evidence-harness.md): total-NAV drawdown, effective equity exposure, concentration, and a volatility-matched benchmark for one research window.
- [Central halt marker](central-halt.md): one organization-wide stop marker with fail-closed evaluation, sticky halts, and a read-before-order contract.
- [Broker and gateway heartbeat](broker-heartbeat.md): per-source freshness and latency evaluation with fail-closed aggregation.
- [`research_stats` reference](research-stats.md): PSR, DSR, PBO, stationary bootstrap and cost-stress primitives.
- [Research execution and cost models v1](research-execution-models-v1.md): `FillModel` and `CostModel` pure helpers.
- [Kelly contract v2](kelly-contract-v2.md): `bet_loss_risk_share` vs. `capital_exposure` units and fail-closed gates.
- [Window metrics semantics](window-metrics-semantics.md): `qpk.window_metrics.v2` `ddof`, daily win-rate semantics, benchmark alignment and `qpk.net_compounding.v1`.
- [Forward observation runtime contract](forward-observation-runtime-contract.md): `ForwardObservationPolicy`, shadow/paper channels and `forward_observation_receipt.v1`.
- [P2 real paired shadow evidence contract](paired-shadow-evidence.md): `paired_shadow_evidence.v1` chained receipts and report artifacts.
- [Non-live execution evidence binding](non-live-execution-evidence-binding.md): `non_live_execution_evidence_binding.v1` across shadow and paper channels.
- [Adaptive allocation control plane](adaptive-allocation-control-plane.md): shadow-only `qsl.selection_decision.v1` and boundary with advisor research.
- [Cross-asset research driver contract](cross-asset-research-driver.md): P1–P3 `research_driver_terminal.v1` across US, CN, HK and Crypto.
- [Cross-asset P4/P5 forward-risk observation contract](cross-asset-forward-risk-driver.md): `forward_risk_terminal.v1` pure observation adapter.
- [Synthetic combo evidence](synthetic-combo-evidence.md): `learning_only` correlated-group haircut evidence.
- [Unified net return research report](unified-net-report.md): B3 `build_unified_net_report` specification.
- [Same-frequency net return path diagnostics](net-path-diagnostics.md): `qsl.net_path_diagnostics.v1` underwater and loss-run metrics.
- [B1/B2 continuous volatility and drawdown scaling preregistration proposal](b1-b2-preregistration-proposal.md): offline study proposal.
- [Operational shadow and statistical edge dual-gate proposal](promotion-dual-gate-proposal.md): proposed O/S review gates.

## Historical compatibility

- [Cross-asset integration plan](cross-asset-integration-plan.md): **HISTORICAL / no authority effect**. CN and Crypto repositories were retired in Batch 1; retained for contract and inventory traceability only.
- [Legacy plugin runtime contract](strategy-plugin-runtime-contract.md): **HISTORICAL / no authority effect**. Retained for replay and migration troubleshooting; not the current platform-mount specification.
- Automatic name-based `latest_signal.json` mounts are retired. V2 observation/notification evidence does not enable Paper/Live or establish P4–P6 eligibility. A runnable composite candidate needs its own bound revisions, inputs, portfolio rules and P1–P3/target-channel evidence, as stated in the linked contract.

Provider rights, credential restrictions, risk controls and the repository [license](../LICENSE) remain applicable.
