# V2 policy spec and shadow candidate record

`quant_platform_kit.risk.v2_policy` turns the documented V2 policy into a
machine-readable specification with a stable digest, and builds a read-only
shadow candidate record from one signal date. It is the V2-S0/S2 skeleton: it
does not write a ledger, connect to a broker, or start a clock.

## Why a spec file

`QPK#827` merged the V2-S1 pure functions before the V2-S0 freeze. Without a
spec artifact, the Python constants become the de facto specification and a
later edit cannot be distinguished from a documentation change. The packaged
`v2_policy_v1.json` records the intended weights, gates, frozen bucket-B allocation
to `SCHD`, notional bankroll, execution assumptions, and evaluation budget, and
`spec_digest` pins that document for the ledger and for downstream consumers.

The current status is `frozen` (`v2-s0-frozen-2026-12-03`, owner-approved);
bucket B is frozen to `SCHD` (`bucket_b.status == "frozen"`). A caller that
needs a forward observation clock must obtain an owner-frozen spec whose
top-level `status` is `frozen` and whose `bucket_b.status` is `frozen`;
`clock.started` remains `false` until separate owner clock-start authorization.

## Loading

```python
from quant_platform_kit.risk import load_v2_policy

spec = load_v2_policy()            # packaged frozen V2-S0 spec
spec.status                        # "frozen"
spec.spec_digest                   # sha256 of the canonical JSON
spec.require_clock_stopped()       # passes while the clock is off
spec.require_frozen()              # passes when frozen; raises if spec or bucket B is unfrozen
```

`load_v2_policy` rejects an unknown schema, an unknown status, a missing clock
block, an absolute-momentum gate other than six months, and any weight set that
`V2RegimePolicy` rejects.

## Candidate record

```python
from quant_platform_kit.risk import build_v2_shadow_candidate, verify_v2_shadow_candidate

candidate = build_v2_shadow_candidate(
    spec=spec,
    signal_date="2026-10-30",
    monthly_total_returns=monthly_total_returns,
    spy_daily_closes=spy_daily_closes,
    prior_regime_risk_on=True,
    prev_record_sha256=previous_record_sha256,
)
verify_v2_shadow_candidate(candidate.record)
```

The record carries `orders_placed=0`, `kelly_applied=false`,
`clock_started=false`, the bucket-A and portfolio target weights, the regime and
momentum evidence, the spec and policy digests, the input data digest, the
previous record hash, and its own `record_sha256`. Invalid or short market
inputs produce `is_valid=false` with empty target weights and a stable reason
code; the record is still hashable and verifiable.

`verify_v2_shadow_candidate` recomputes the canonical digest and rejects a
record that claims order or clock authority.

## Ledger envelope

`ShadowResearch` canonical bodies forbid floats, while the candidate record
uses float weights and its own canonical digest. `V2ShadowCandidate.to_ledger_envelope()`
bridges the two without weakening either contract:

- the envelope renders weights and momentum scores as exact decimal strings;
- it carries `payload_sha256` (the candidate's `record_sha256`) so the detached
  float payload can be verified separately;
- `envelope_sha256` is computed with the same canonical JSON rules that
  `ShadowResearch` uses, so the ledger can re-verify it byte for byte;
- `orders_placed=0`, `kelly_applied=false`, and `clock_started=false` are
  restated in the envelope and checked again by
  `verify_v2_shadow_envelope`.

A lane appends the envelope to its chain and stores the payload beside it. The
envelope digest protects the ledger body; the payload digest protects the
original float evidence. Neither grants order or clock authority.

## Freeze record

S0 is complete. The owner selected bucket B `SCHD` and confirmed the notional
bankroll, and the spec was frozen as `v2-s0-frozen-2026-12-03`. The approved,
immutable specification and its `spec_digest` are the reference, so do not edit
the frozen file. The digest is the value to pin in the shadow lane genesis and
in `QuantInternalOps/docs/strategy-admission-docket.md`.

S4 independently counts authorized verified observations. Candidate and envelope
records always retain `clock_started=false` and `orders_placed=0`.

Until a separate owner clock-start authorization is recorded, this module
produces candidates only. It grants no order, capital, deployment, or
runtime-switch authority.
