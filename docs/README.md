# Documentation

[Installation and local checks](../README.md#quick-start)

## System and maintenance

- [Portfolio components, service ownership and execution boundaries](ARCHITECTURE.md)
- [Downstream pin automation and credential separation](qpk-repo-sync-auth.md)
- [Revision tag allocation, ownership and restore requirements](cloud-run-tags.md)

## Core and controls

- [Frozen core policy and shadow record verification](v2-policy-spec.md)
- [Monthly regime, momentum and fund weights](v2-regime-target-weights.md)
- [Console reads, IBKR pilot permits and local settings](runtime-control.md)
- [Pilot approval renewal and recovery after cumulative loss](pilot-cap-renewal.md)
- [Stop marker validity and expiry](central-halt.md)
- [Broker and gateway freshness checks](broker-heartbeat.md)
- [Account type, mode and identity checks](account-identity-gate.md)
- [Reconciliation health, loss limits, drift and fuse decisions](account-new-risk-gate.md)
- [Valuation scope for monetary targets](capital-base-contract.md)
- [Strategy state continuity across sessions](strategy-risk-state-contract.md)

## Orders and reconciliation

- [Exclusive writers and account handoff](account-owner-fence-ops.md)
- [Execution claims and immutable outcomes](execution-outcomes.md)
- [Command admission and exposure classification](runtime-command-gate.md)
- [Delayed commands, recovery and reduce-only orders](durable-execution-commands.md)
- [Broker-free command simulation](paper-execution-command-consumer.md)
- [Execution reports and broker confirmation](execution-receipt-contract.md)
- [Broker evidence, baseline enrollment and recovery](broker-reconciliation-continuity.md)
- [Read-only IBKR order and fill observations](ibkr-order-outcomes.md)
- [Pending orders and journal watermarks](pending-order-evidence-v1.md)
- [Portfolio book for API brokers: evidence, account journal and recovery](portfolio-book.md)
- [Portfolio job: settings, deployment and access rights](portfolio-job.md)

## Reporting and research

- [Daily account facts, digest coverage and urgent alerts](notification-routing-policy.md)
- [Shadow plugin inputs and reporting limits](strategy-plugin-runtime-contract.md)
- [Historical decision prices and execution quotes](decision-data-binding.md)
- [Research and optimization specification validation](quant-strategy-spec-contract.md)
- [Evidence validation and the limits of promotion](strategy-promotion-risk-standard.md)
- [Paired observations and non-live receipt chains](paired-shadow-evidence.md)
- [Offline research statistics and numerical dependencies](research-stats.md)
- [Monitoring windows, coverage and comparable returns](window-metrics-semantics.md)

## Architecture decisions

- [ADR 0001 — Recording architectural decisions](adr/0001-record-architecture-decisions.md)
- [ADR 0002 — Merging combo strategies into the domain packages](adr/0002-combo-merge-into-strategy-packages.md)
- [ADR 0003 — Staging dependency pins](adr/0003-shared-qpk-pin-mechanism.md)
- [ADR 0004 — Sharing the platform strategy loader](adr/0004-strategy-loader-unification.md)
- [ADR 0005 — Research isolation and authorization](adr/0005-research-control-plane.md)
