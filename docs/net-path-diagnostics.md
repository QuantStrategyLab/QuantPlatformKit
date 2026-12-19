# Same-Frequency Net Return Path Diagnostics

`REPORT_ONLY` / `DEVELOPMENT_ONLY` standalone research summary (`no_order=True`, `live_ready=False`). The pure function reads no data, accounts, ledgers, or configuration, and changes no production pins, budgets, or risk controls.

```python
from quant_platform_kit.research_stats.net_path_diagnostics import (
    build_net_path_diagnostics,
)

# Synthetic example: window NAV path 1.0 -> 0.5 -> 0.5 -> 1.0.
report = build_net_path_diagnostics((-0.5, 0.0, 1.0))
assert report.metric("longest_underwater_run_observations").value == 2
assert report.metric("longest_recovered_drawdown_duration_observations").value == 3
assert report.metric("terminal_underwater_run_observations").value == 0
assert report.metric("longest_negative_net_return_run_observations").value == 1
payload = report.to_dict()
```

## Input and window semantics

Uses `simple_returns` validation: non-empty, same-frequency, net-of-cost, finite simple returns strictly greater than `-1`. Missing, `NaN`, infinite, boolean, or invalid values reject the whole input with `ResearchInputError` without dropping observations, zero-filling, deducting extra fees, aligning dates, or annualizing.

Each call starts from normalized NAV = 1 (`scope=window_only`, `prior_history=unknown`). Truncating a window resets the starting peak; callers must not interpret a truncated window's longest run as an account-lifetime maximum or claim prior drawdowns have recovered.

## Metrics

All four outputs use the fixed unit `return_observations` (not calendar days, trade count, round-trips, or dollar loss) and emit `status`, `value`, `reason_code`, and `details`:

| Metric | Definition |
| --- | --- |
| `longest_underwater_run_observations` | Longest consecutive run where window NAV is strictly below the observed window peak (the recovery observation itself is excluded). |
| `longest_recovered_drawdown_duration_observations` | Maximum `recovery_index - prior_peak_index` across completed recoveries (includes the recovery observation); `UNCOMPUTABLE/no_recovered_drawdown` (`value=None`) when no recovery completed. |
| `terminal_underwater_run_observations` | Consecutive underwater observations at the end of the window (`0` if at peak); `details.right_censored=True` indicates an unrecovered terminal drawdown without forecasting recovery time. |
| `longest_negative_net_return_run_observations` | Longest consecutive run of strictly negative net period returns (zero and positive returns reset the run). |

Exact rational arithmetic (`Fraction`) tracks the wealth ratio relative to the latest peak so tiny negative returns cannot be rounded to a new peak and floating-point comparisons use no epsilon tolerance. On arithmetic failure, the three drawdown metrics report `UNCOMPUTABLE/numerical_failure` while the strict-negative counter remains populated. Schema version: `qsl.net_path_diagnostics.v1`.

## Verification

```sh
PYTHONPATH=src python -m pytest -q tests/test_net_path_diagnostics.py tests/test_research_stats_import_boundary.py
ruff check .
```
