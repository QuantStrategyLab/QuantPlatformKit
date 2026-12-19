# Unified Net Return Research Report

Status: **DEVELOPMENT_ONLY** (`live_ready=False`, `no_order=True`). Computes offline research metrics only and changes no production consumers, dependency pins, thresholds, ledgers, or budgets.

`metric_entries(scenario_multiplier=...)` emits `BacktestReportV1`-compatible `MetricEntry` records without altering the existing schema. Standalone `to_dict()` emits a versioned summary (`qsl.unified_net_report.v1`) and does not substitute for a full `qsl.backtest_report.v1`, data manifest, pre-registration, walk-forward evaluation, or approval record.

## Inputs and missing values

```python
from quant_platform_kit.research_stats.unified_report import (
    TrialEvidence,
    build_unified_net_report,
)

net = (0.01, -0.012, 0.01) * 20
report = build_unified_net_report(net, gross_returns=net)
assert report.live_ready is False and report.no_order is True
assert report.metric("deflated_sharpe_ratio").value is None
```

Net returns must be non-empty, same-frequency, finite simple returns strictly greater than `-1`; invalid inputs raise `ResearchInputError` with no zero-filling, row dropping, date intersection, annualization, or implicit fees. Callers declare frequency in the outer manifest/`TimingSpec` and supply unannualized, same-frequency Sharpe benchmarks and trial variances.

Optional `gross_returns` must match `net` element-for-element with `gross >= net` (allowing only `net - gross <= 4 * ulp(1 + gross)` for floating-point subtraction rounding; such tiny negative log-cost items clamp to zero and are recorded in `details`). Insufficient samples (default structural minimum 30 observations, configurable `>= 3`), zero variance, missing gross/trial evidence, or numerical failures yield `UNCOMPUTABLE` (`value=None`) with an explicit reason while preserving computable descriptive metrics.

## Metric definitions

| Metric | Definition / Unit |
| --- | --- |
| `net_log_growth_per_period` | `sum(log1p(net)) / n`, net log growth per observation period |
| `sharpe_per_period` | Mean net return / sample standard deviation (`ddof=1`), unannualized |
| `probabilistic_sharpe_ratio` | PSR at per-period Sharpe benchmark (default `0`) |
| `deflated_sharpe_ratio` | PSR against expected maximum Sharpe across cumulative trials |
| `minimum_track_record_periods` | Minimum observation periods to reach target confidence under PSR moments |
| `cvar95_return_per_period` | Exact empirical worst 5% probability-mass mean net return (negative = loss) |
| `max_drawdown` | Maximum drawdown of compounded log-NAV path starting at NAV = 1 (negative = loss) |
| `cost_log_drag_per_period` | `sum(log1p(gross) - log1p(net)) / n`, log cost drag per period |

### Cumulative trials (DSR), MinTRL, and CVaR95

- **DSR**: `TrialEvidence(cumulative_total, sharpe_variance, ledger_sha256)` requires a positive integer count including failed/rejected trials, finite non-negative same-frequency `ddof=1` Sharpe variance, and a 64-hex-character ledger digest. The module never reads or attests the real ledger (`caller_supplied_not_attested`).
- **MinTRL**: Uses per-period Sharpe, skewness, and non-excess kurtosis (`V = 1 - skew*SR + (kurtosis - 1)*SR^2/4`) to compute `ceil(1 + V * (Phi^-1(confidence) / (SR - SR*))^2)` for `SR > SR*` and `confidence in (0.5, 1)`, matching Bailey & Lopez de Prado (2012), [*The Sharpe Ratio Efficient Frontier*](https://www.davidhbailey.com/dhbpapers/sharpe-frontier.pdf), eq. (11) and eq. (13), under independent stationary finite-fourth-moment assumptions.
- **CVaR95**: Integrates exactly the worst `0.05` probability mass (`0.05 * n` observations with fractional weight on the boundary observation; equals the worst single observation when `n < 20`).

## Verification

```sh
PYTHONPATH=src python -m pytest -q tests/test_unified_net_report.py tests/test_research_stats_import_boundary.py
ruff check src/quant_platform_kit/research_stats/unified_report.py tests/test_unified_net_report.py
```
