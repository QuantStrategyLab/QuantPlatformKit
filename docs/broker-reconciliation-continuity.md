# Broker reconciliation and recovery

A platform supplies read-only broker observations. The library evaluates
them against an account and target binding. A missing or inconsistent
observation cannot establish a successful reconciliation. Keep submissions
with unknown outcomes blocked while the platform obtains broker evidence.

## Comparing evidence

[Broker reconciliation](../src/quant_platform_kit/common/broker_reconciliation.py)
builds and checks `BrokerReconciliationEvidence`. The evidence identifies
the observation time and binds observed surfaces by digest. Keep raw account
data in protected storage. Compare against a trusted baseline independently
of the observations under review.

## Establishing a baseline

[Enrollment](../src/quant_platform_kit/common/broker_reconciliation_enrollment.py)
checks repeated samples for consistency. A candidate ready for review does
not itself change the baseline. `build_initial_enrollment_candidate` handles
first enrollment separately. It records coverage for review and requires
explicit confirmation before transition.

## Applying a decision

[Recovery](../src/quant_platform_kit/common/reconciliation_recovery.py)
separates source snapshots, independent review, confirmation and a transition
plan. `evaluate_reconciliation_recovery_activation` checks the evidence and
confirmation against the candidate. The platform owns persistence and must
check the expected state before applying a transition. Reconcile a conflicting
or uncertain write before proceeding.

Recovery evidence cannot enable a strategy, clear unrelated locks, release
a reservation or authorize a repeat order. See [pending order evidence](pending-order-evidence-v1.md)
and [IBKR order observations](ibkr-order-outcomes.md).
