# V2 regime target weights

[The regime module](../src/quant_platform_kit/risk/v2_regime.py) computes
offline targets for the monthly core. These weights are internal to the
core. They do not set the intraday or trend allocation.

## Inputs

`compute_v2_bucket_a_target_weights` takes three market and state inputs.

- `monthly_total_returns` supplies at least 12 monthly returns per symbol,
  oldest first, for QQQ, SPY, XLK, IEF, GLD and the cash proxy SHY.
- `spy_daily_closes` ends on the signal date and covers the 200-session average.
- `prior_regime_risk_on` is a boolean from the previous monthly decision or
  the approved initial state. Daily observations do not advance this state.

## Frozen rule

The SPY gate uses a 2% band around its 200-session average. Inside the band
it holds the previous regime. In the risk-on regime the equity allocation
is 35% QLD and 10% QQQ. In the risk-off regime that 45% goes to SHY.

Bucket A also holds 20% GLD and splits 35% equally between two momentum
slots. The score averages compounded returns over 1, 3, 6 and 12 months.
Rank the five non-cash symbols by descending score, breaking ties by symbol.
For each of the top two, substitute SHY if its six-month return is strictly
below SHY's. When both slots and the equity allocation are defensive, the
result is 80% SHY and 20% GLD.

`V2BucketATarget` includes the ranking, selected and defensive slots, regime
and reasons. Check `is_valid` before using `target_weights`. Empty weights on
failure provide no executable target.

`compute_v2_portfolio_target_weights` combines 70% bucket A with 30% SCHD
in bucket B under the [frozen policy](v2-policy-spec.md). It merges duplicate
symbols. Share sizing, admission and broker execution happen separately.
