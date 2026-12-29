# Runtime command gate

[The command gate](../src/quant_platform_kit/common/runtime_command_gate.py)
evaluates a proposed broker action. Its default policy requires a durable
command, a due session and release attestation. Bind the command to the
loaded release before submission.

| Mode | Permitted operations |
| --- | --- |
| `active` | Queries, cancellation and writes that satisfy the policy |
| `reducing` | Queries, cancellation and writes proven to reduce exposure |
| `halted` | Queries and cancellation |

The platform supplies `RuntimeCommandExposureEffect` based on reconciled
positions. An order side alone cannot prove a reduction. Unknown integrity
findings halt writes. Record the decision receipt before calling the broker.

`RuntimeCommandGatePolicy` defaults to `enforce`. In `observe` mode a denied
decision still returns `broker_write_allowed=False`. The receipt records
`would_block=True`. This differs from the [account identity gate](account-identity-gate.md).
