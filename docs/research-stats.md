# Research statistics

Install the numerical dependencies from the repository root with
`python -m pip install -e ".[research]"`. The core package does not require
NumPy or pandas. [Research statistics](../src/quant_platform_kit/research_stats/)
operate on supplied data. Production code must not import this package.

- Probabilistic and deflated Sharpe calculations use per-period returns and
  sample standard deviation. Record all trials for comparisons.
- Overfitting estimates compare aligned trial histories. Stationary bootstrap
  intervals depend on the seed, block length and sample count.
- Cost stress uses traded notional relative to starting NAV for each period
  and a cost per side. Report the cost assumptions with the result.

Preserve unavailable results and their reason codes. Do not substitute zero.
Use the [report schema](../src/quant_platform_kit/schemas/backtest-report.v1.schema.json)
for research reports. A report cannot authorize trading. See also
[monitoring metrics](window-metrics-semantics.md).
