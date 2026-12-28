# Paired shadow evidence

[Forward observation](../src/quant_platform_kit/strategy_lifecycle/forward_observation.py)
uses a candidate policy to define the trading window, milestones and recovery
conditions. Shadow is required. A configured paper channel may use simulated
replay or broker paper evidence. Keep the two kinds of evidence distinct.

A [paired record](../src/quant_platform_kit/strategy_lifecycle/paired_shadow_evidence.py)
binds one `forward_observation_receipt.v1` to candidate and baseline outputs
from the same timestamped input. Both legs include signal, hypothetical
order, position, cost and return. Recent production performance alone cannot
establish this comparison.

Keep each candidate and baseline pair on its own chain. Supply both previous
records after the first observation. The validators check identity, sequence,
timestamps and digests. The storage owner must prevent competing appends.

[Non-live bindings](../src/quant_platform_kit/strategy_lifecycle/non_live_execution_evidence.py)
tie evidence to a release, runtime scope and channel. Store references and
digests without raw account details. Completing a window does not grant
order authority.
