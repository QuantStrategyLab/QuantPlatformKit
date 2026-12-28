# Capital base for monetary targets

A `target_value` is an amount. To compare it with a weight limit, use the
same verified capital base for normalization and risk evaluation.

[CapitalBaseBinding](../src/quant_platform_kit/common/capital_base.py)
defines the expected account, runtime, strategy, currency, valuation basis
and maximum age. `CapitalBaseSnapshot` supplies the observed equity, currency,
conversion rate, observation time and source digest.

- For `account` scope, use broker net liquidation or a full account valuation.
- For `allocated_sleeve` scope, use the allocated sleeve ledger. Do not
  substitute the whole account's value.

`validate_capital_base` checks the binding and observation. Missing, stale,
nonpositive or mismatched evidence cannot support strict value admission.
Keep deposits and withdrawals separate from investment returns.
