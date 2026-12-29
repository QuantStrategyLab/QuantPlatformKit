# Account identity gate

[The identity gate](../src/quant_platform_kit/common/account_identity.py)
compares `BrokerAccountIdentity` with an `AccountIdentityPolicy`. A runtime
target can carry the policy in `RUNTIME_TARGET_JSON.account_identity`.
Expected account types, modes and ID fingerprints require corresponding
evidence. Keep identifiers and fingerprints in protected configuration.

`evaluate_account_identity` produces a decision with redacted findings.
`AccountIdentityGuardedExecutionPort` uses `broker_write_allowed` to decide
whether to call the wrapped port.

- In `observe`, findings set `would_block` and the identity check allows the
  call to continue to other checks.
- In `enforce`, missing required evidence or a mismatch blocks the call.

A credential label cannot establish the broker account mode. Record
`decision.to_receipt()` without raw account details. Passing this check
does not confer trading authority.
