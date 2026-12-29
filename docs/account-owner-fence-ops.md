# Account ownership and handoff

[claim_account_owner](../src/quant_platform_kit/common/execution_state.py)
uses a create-only marker keyed by broker and physical account. The key
omits the strategy profile. All writers for the same account must use the
same account identity and durable store prefix. Different prefixes allow
independent claims.

The first writer creates the marker. The same owner can repeat the claim
without rewriting it. A different owner receives a contested result. An
unreadable marker after a lost create race raises an error. In either case,
stop before submission. A successful claim does not replace the
[per-execution claim](execution-outcomes.md).

Markers have no expiry or automatic takeover. For an authorized handoff,
stop all writers and triggers first. Reconcile in-flight and unknown orders.
Verify the owner and exact marker in protected storage. Only the authorized
operator may retire that marker. Never clear the execution history. Verify
exclusive ownership by the designated writer before resuming. Keep handoff
evidence private.
