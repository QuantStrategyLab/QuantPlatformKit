# V2 regime target weights

`quant_platform_kit.risk.v2_regime` is a pure, offline target-weight helper for
the V2 `Regime_SPYSMA200_Mod135` bucket-A specification. It reads monthly total
returns and daily SPY closes, applies the documented regime and momentum gates,
and returns target weights. It has no broker connection, account access, order
path, or runtime authority.

## Inputs

- `monthly_total_returns`: mapping from symbol to month-end total returns,
  oldest to newest. Required symbols are the five-symbol momentum pool
  (`QQQ`, `SPY`, `XLK`, `IEF`, `GLD`) plus the `SHY` cash proxy. Each series
  needs at least the longest configured momentum lookback (`12` months by
  default).
- `spy_daily_closes`: daily SPY closes ending at the signal date. The causal
  `SMA200 +/- 2%` hysteresis gate uses the last `200` values.
- `prior_regime_risk_on`: for the frozen monthly strategy, the regime of the
  last completed month-end decision, or the approved genesis prior. Daily
  observations must not advance that decision state. Inside the hysteresis band
  the prior state is held.

## Output

`compute_v2_bucket_a_target_weights` returns a `V2BucketATarget` with:

- `target_weights`: bucket-A weights that sum to `1.0`.
- `regime_risk_on` and `regime_reason`: the SPY gate result.
- `momentum_ranking`, `momentum_scores`, `selected_slots`, and
  `defensive_slots`: the signal evidence behind the weights.
- `all_defensive`: `True` only when the equity core and both momentum slots are
  defensive; the output is then `80% SHY + 20% GLD`.

`compute_v2_portfolio_target_weights` combines a valid bucket-A target with a
fixed bucket-B sleeve. Duplicate tickers are merged before returning. When
`bucket_b_weight` is omitted, the weight carried on the bucket-A result (from
the policy) is used; pass an explicit value only for a documented override.

## Fail-closed contract

Invalid, missing, short, or non-finite inputs return `is_valid=False` with
empty `target_weights` and a stable `reason_codes` value. Callers must treat
that as zero exposure. The helper never substitutes synthetic prices, never
backfills a missed signal, and never changes a runtime switch.

## Example

```python
from quant_platform_kit.risk import (
    compute_v2_bucket_a_target_weights,
    compute_v2_portfolio_target_weights,
)

bucket_a = compute_v2_bucket_a_target_weights(
    monthly_total_returns=monthly_total_returns,
    spy_daily_closes=spy_daily_closes,
    prior_regime_risk_on=prior_regime_risk_on,
)
if not bucket_a.is_valid:
    raise RuntimeError(bucket_a.reason_codes)

portfolio = compute_v2_portfolio_target_weights(
    bucket_a=bucket_a,
    bucket_b_symbol="SCHD",
    bucket_b_weight=0.30,
)
```

The generic function accepts other symbols, but that does not authorize a
strategy change. The frozen specification uses `bucket_b_symbol="SCHD"` and
`bucket_b_weight=0.30`.

`V2RegimePolicy.as_spec()` returns a canonical, JSON-serializable policy
document and `V2RegimePolicy.policy_digest()` returns its SHA-256. Use the
digest when pinning a shadow-lane record or an evidence artifact.

## Boundary

This helper does not decide whether the V2 strategy is admissible, does not
size whole shares, and does not authorize Paper or Live. Admission remains an
Owner decision under the private operations gate.
