# Monitoring windows and return coverage

[compute_window_metrics](../src/quant_platform_kit/strategy_lifecycle/performance_metrics.py)
uses population standard deviation by default. Set `volatility_ddof=1` for
sample standard deviation. Compare Sharpe ratios only after aligning the
return frequency, annualization and standard deviation convention.

`win_rate` counts zero-return days in the denominator.
`daily_win_rate_ex_zero` excludes them and is unavailable if all returns
are zero. Profit factor divides total gains by absolute total losses.
These metrics describe periods. They cannot establish per-trade win rates.
Benchmark metrics use common dates. Inspect the aligned and dropped counts
before comparing windows.

## Interval observations

[The interval calculator](../src/quant_platform_kit/strategy_lifecycle/live_equity.py)
groups checkpoints by UTC date and uses the last equity observation and
destination-day flows. A date label does not establish a midnight valuation.
Use `live_interval_records_to_return_series_result` to retain the explicit
coverage record. A nonempty series cannot prove a complete account history.

The monitor can persist coverage in `strategy_lifecycle.snapshot.coverage.v1`.
Keep this evidence with the series. Incompatible coverage can produce
`not_comparable_interval_coverage`. Missing comparability is not a healthy
drift result.
