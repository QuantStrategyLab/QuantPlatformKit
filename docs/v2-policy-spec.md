# Frozen V2 policy and shadow records

[The packaged specification](../src/quant_platform_kit/risk/v2_policy_v1.json)
defines the core allocation. Keep its bytes intact. It includes the
[monthly rule](v2-regime-target-weights.md), the fixed SCHD allocation,
risk tiers, scaling curve and execution assumptions.

```python
from quant_platform_kit.risk import load_v2_policy

spec = load_v2_policy()
spec.require_frozen()
spec.require_clock_stopped()
```

`load_v2_policy()` validates the document and calculates `spec_digest` from
canonical JSON. `require_frozen()` checks both freeze statuses and requires
a validated curve and tier configurations. `capital_scaling_config(tier_name)`
returns the configuration for a named tier. The clock check is independent.

## Shadow evidence

`build_v2_shadow_candidate` accepts the spec, signal date, monthly returns,
daily SPY closes and prior regime. Bind each successor to its predecessor
with `prev_record_sha256`. A malformed date, prior state or digest raises an
error. Insufficient price history produces an invalid target with empty
weights and reason codes. Never interpret that result as a liquidation.

`verify_v2_shadow_candidate(candidate.record)` checks the record and digest.
The record includes input, policy and specification digests. The builder
sets `orders_placed=0`, `kelly_applied=false` and `clock_started=false`.

`candidate.to_ledger_envelope()` converts weights and scores to decimal
strings for storage without floats. The envelope has its own digest and
references the original record through `payload_sha256`. Verify the envelope
with `verify_v2_shadow_envelope` and check the detached record separately.
The caller stores both. Neither artifact starts an observation clock or
permits an order.
