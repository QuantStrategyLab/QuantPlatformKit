# Portfolio evidence harness

`quant_platform_kit.risk.portfolio_evidence` evaluates one portfolio window
against a volatility-matched benchmark. It is a pure research helper: it never
fetches prices, connects to a broker, places an order, or changes a runtime
switch.

## Inputs

- `dates`: strictly increasing observation dates.
- `portfolio_returns`, `benchmark_returns`: aligned daily total returns. Pass
  TWR returns already adjusted for external cash flows; the harness does not
  reconstruct them from raw NAV.
- `weights`: target weights for the window, summing to `1.0`. All weights must
  be non-negative; use the average weights when the window rebalanced.
- `equity_betas`: `symbol -> equity beta` for every weight. `QLD` is `2.0`,
  ordinary equity ETFs are `1.0`, and bonds, gold, and cash proxies are `0.0`.
  The caller owns these assumptions; the harness does not infer them.

## Report

| Field | Definition |
|---|---|
| `max_drawdown` | minimum of `nav / running_peak - 1`, non-positive |
| `cagr` | compounded return over the calendar span |
| `annualized_volatility` | sample daily standard deviation × `sqrt(252)` |
| `sharpe` | `(cagr - risk_free_rate) / annualized_volatility`, `None` at zero volatility |
| `effective_equity_exposure` | `sum(weight × beta)` |
| `hhi` / `effective_holdings` | concentration and `1 / hhi` |
| `top1_weight` / `top3_weight` | largest single and three-asset weight |
| `matched_*` | benchmark returns scaled by `portfolio_volatility / benchmark_volatility` |
| `excess_cagr` | portfolio CAGR minus matched-benchmark CAGR |
| `information_ratio` | annualized mean/stdev of daily differences, `None` when the difference is constant |

The matched benchmark is a **research reference**, not an investable portfolio:
scaling returns by a constant implies leverage or cash, and it does not model
borrowing costs, taxes, or rebalancing.

## Example

```python
from quant_platform_kit.risk import evaluate_portfolio_evidence

report = evaluate_portfolio_evidence(
    dates=dates,
    portfolio_returns=portfolio_returns,
    benchmark_returns=spy_returns,
    benchmark_name="SPY",
    weights={"QLD": 0.35, "QQQ": 0.10, "GLD": 0.20, "SHY": 0.35},
    equity_betas={"QLD": 2.0, "QQQ": 1.0, "GLD": 0.0, "SHY": 0.0},
)
assert report.max_drawdown <= 0.0
```

## Fail-closed contract

Length mismatches, non-increasing dates, non-finite or `<= -100%` returns,
weights that do not sum to `1.0`, negative weights, missing betas, fewer than
`60` observations, or a zero-volatility benchmark raise
`PortfolioEvidenceError`. A rejected window produces no report rather than a
partially valid one.

## Limits

- Static weights only; a rebalancing path needs a daily weight series.
- Volatility matching is not risk-parity and does not match drawdown tails.
- Protected data is the caller's responsibility; the harness records no source,
  license, or provenance. Pair it with the dataset digest when publishing.
