# Operational Shadow and Statistical Edge Dual-Gate Proposal

Status: **PROPOSAL / OWNER_APPROVAL_REQUIRED**. Documentation-only design proposal; changes no active promotion policy, thresholds, budgets, production pins, or trial ledgers. Passing both gates permits human review only and never triggers automatic promotion.

## Relationship to existing contracts

Retains all boundaries in [Strategy promotion and risk standard](strategy-promotion-risk-standard.md) (`live_ready` separate from `kelly_ready`; Kelly may only tighten existing caps; missing or mismatched evidence never defaults to zero or grants execution eligibility) and [Unified net return research report](unified-net-report.md) (`live_ready=False`, `no_order=True`).

The proposal introduces a **252 qualifying operational shadow days** gate subject to explicit owner scope, calendar, coverage, gap-handling, and version-restart rules. It does not alter existing defaults in [`update_policy.py`](../src/quant_platform_kit/strategy_lifecycle/update_policy.py) (`min_shadow_days=5`, `max_shadow_days=10`) or [`forward_observation.py`](../src/quant_platform_kit/strategy_lifecycle/forward_observation.py).

## Gate O: Operational correctness

- Runs on a pre-approved, isolated, no-real-order shadow path (offline reports, historical replays, and monitor heartbeats do not automatically qualify as shadow days).
- Each daily record binds candidate source revision, artifact digests, config/risk digests, dependency versions, target identity, calendar, and window.
- Missing, partial, undated, or unknown-receipt days do not count as qualifying days and must never be zero-filled or skipped.
- Any change to candidate code, parameters, cost/risk settings, or deployment identity halts accumulation for review; never splice 252 days across unapproved version changes.

## Gate S: Statistical edge

Freeze the candidate, metric roles, and pre-registration before evaluating an independent net-of-cost sample. Retains existing walk-forward, purge/embargo, locked OOS, stationary bootstrap/PBO, and risk-veto requirements:

| Item | Proposed evidence | When uncomputable |
| --- | --- | --- |
| PSR | Explicit same-frequency unannualized Sharpe benchmark and owner-approved probability threshold | `UNKNOWN`, fails gate |
| DSR | Cumulative count across all succeeded, failed, rejected, and aborted trials with independently verified same-frequency Sharpe variance and ledger digest | `UNKNOWN`, fails gate |
| MinTRL | Available same-frequency observations meet required track record length under the assumptions of Bailey & Lopez de Prado (2012), [*The Sharpe Ratio Efficient Frontier*](https://www.davidhbailey.com/dhbpapers/sharpe-frontier.pdf) | Uncomputable or insufficient fails gate |
| Net growth and risk | Net log growth, cost drag, CVaR95, initial-NAV max drawdown, and standard risk checks | Missing metrics never default to zero; risk vetoes stay independent |

## Independent decision table

Proposed review labels (not runtime schemas or authority flags):

| Gate O (Operational) | Gate S (Statistical) | Proposed disposition |
| --- | --- | --- |
| PASS | PASS | Eligible for owner review of the exact bound revision (no automatic promotion) |
| PASS | FAIL / UNKNOWN | Operational correctness does not establish edge; candidate remains ineligible |
| FAIL / UNKNOWN | PASS | Return evidence cannot override operational defects; candidate remains ineligible |
| FAIL / UNKNOWN | FAIL / UNKNOWN | Remediate and re-review under the approved protocol |
