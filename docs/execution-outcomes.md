# Execution claims and outcomes

[ExecutionMarkerStore](../src/quant_platform_kit/common/_execution_state_store.py)
keeps claims and outcomes in separate namespaces.

- Call `claim_marker` before execution. Only a successful create establishes
  the claim. The default namespace is `execution_markers`.
- Call `record_outcome` for the result. The default namespace is
  `execution_outcomes`. A duplicate create returns false and leaves the
  original outcome intact.

A claim without an outcome can indicate interrupted execution. Reconcile
before taking further action. Never overwrite a claim to report success.
For account-level exclusivity, see [account ownership](account-owner-fence-ops.md).
