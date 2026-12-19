# B1/B2 Continuous Volatility and Drawdown Scaling Pre-Registration Proposal

Status: **PROPOSAL / NOT_FROZEN / OWNER_APPROVAL_REQUIRED**. Offline cross-library measurement draft only; contains no research code, real-data computation, holdout freeze, or ledger writes. All future outputs stay `DEVELOPMENT_ONLY`, `live_ready=False`, `no_order=True`, and may only tighten or cap budgets.

## Provenance and dependency binding

Prior approvals (such as RS-04) apply only to their original candidates, windows, and revisions and do not authorize B1/B2. Before any formal run, pin immutable commits/locks for the QPK execution/cost models, UES adapter, window metrics, and [Unified net return research report](unified-net-report.md); unverified or missing dependencies stay `PARKED`.

## B1: Continuous volatility targeting vs. fractional Kelly

Question: under identical strategy paths, timing, windows, cash handling, and cost schedules, does continuous volatility scaling improve net log growth and tail risk relative to fixed 50% or fractional Kelly? Evaluate each strategy separately (never stitch symbols or split joint-account results).

| Candidate / Control | Proposed definition and boundary |
| --- | --- |
| Fixed 50% | `0.5` capital exposure target, remainder cash; subject to the same approved risk caps |
| Quarter / Half Kelly | RS-04 shrunk mean / sample variance with `c in {0.25, 0.5}`; applied once without renormalizing to full investment |
| EWMA volatility target | Causal zero-mean recursion `v_next = lambda * v_current + (1 - lambda) * r_t^2` ([RiskMetrics Technical Document](https://www.msci.com/documents/10199/5915b101-4206-4ba0-aee2-3449d5c7e95a), Section 5.2.1); initialization, warmup, and `lambda` pending approval |
| HAR-RV volatility target | Daily/weekly/monthly realized variance regression ([Corsi 2009](https://doi.org/10.1093/jjfinec/nbp001)); requires licensed intraday RV or an explicitly named daily proxy, otherwise `PARKED` |
| Volatility target + Kelly cap | `w = min(existing_cap, clip(target_vol / forecast_vol, 0, 1), clip(c * f_star, 0, 1))`; units follow [Kelly contract v2](kelly-contract-v2.md) |

All hyperparameters (`target_vol`, EWMA decay, HAR windows/refit cadence) remain **PENDING** owner pre-registration and must never be chosen using holdout or primary comparison outcomes. Invalid, non-finite, or non-positive volatility forecasts fail closed to no-new-risk/cash and count toward failure metrics.

## B2: Continuous drawdown / cushion scaling

Question: under the same strategy, base sizing, and hard caps, does continuous drawdown scaling reduce boundary turnover/friction and improve net growth and tail risk relative to the existing `{0, 0.5, 1}` step ladder? Let `W > 0` be known net NAV, `M >= W` running peak including initial NAV, `d = 1 - W/M`, and `alpha = 1 - D_max` using the scope's existing approved `D_max`:

| Candidate | Proposed offline scaling factor |
| --- | --- |
| Existing ladder | Retain existing threshold semantics unchanged |
| Linear drawdown scaling | `clip(1 - d / D_max, 0, 1)` |
| Normalized cushion | `clip((W - alpha * M) / (D_max * W), 0, 1)` (discrete variant inspired by [Grossman & Zhou 1993](https://onlinelibrary.wiley.com/doi/10.1111/j.1467-9965.1993.tb00044.x)) |

Discrete fills, overnight gaps, costs, and missing data can breach the floor; report breaches explicitly and never claim hard drawdown guarantees. Existing production hard gates and caps in [`assessment.py`](../src/quant_platform_kit/risk/gate/assessment.py) and [`position_sizing.py`](../src/quant_platform_kit/position_sizing.py) remain untouched.

## Data, timing, endpoints, and stop rules

- Proposed baseline protocol (pending approval): XNYS calendar, 252/63/5 train/test/purge windows, 5/10/15 bps one-way costs, completed-close signal -> `next_close` fills (no forward-filled fills; record unfilled/deferred exits separately).
- Primary endpoint: paired session net log-growth difference versus fixed 50%, accompanied by all eight metrics from [Unified net return research report](unified-net-report.md), turnover, prediction error, and parked/unfilled counts.
- All candidates, parameter variants, failures, and rejections must be recorded in the cumulative trial ledger for DSR; never drop failed variants or reuse development data as holdout.
- Any identity drift, unapproved data, cost/timing reconciliation error, or contract breach stops the study (`PARKED/UNCOMPUTABLE`) and requires a newly approved revision rather than editing frozen candidates.
