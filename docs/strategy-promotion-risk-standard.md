# Research evidence and promotion

[Lifecycle status](../src/quant_platform_kit/strategy_lifecycle/lifecycle_status.py)
describes a candidate. The recognized states are `research_active`,
`shadow_active`, `paper_active`, `live_candidate` and `live_enabled`.
The legacy value `runtime_enabled` maps to `live_candidate`. Even a
`live_enabled` catalog entry grants no execution permission.

Use `quant-lifecycle evidence --file path/to/package.json --json` to check
a local evidence package. The [evidence gate](../src/quant_platform_kit/strategy_lifecycle/evidence_gate.py)
distinguishes validity from promotion eligibility. Learning-only results
cannot establish readiness. A valid package can still require human review.
The gate reports `live_ready=false` and `no_order=true`.

[Release readiness](../src/quant_platform_kit/strategy_lifecycle/release_readiness.py)
checks promotion eligibility, strategy and source revision, configuration,
risk rules and plugin bundle contents. A release identity binds those inputs.
The platform must independently verify the loaded identity and the active
controls. A review, a successful backtest or completed shadow observations
cannot authorize live orders or increase limits.
