# Strategy risk state

[StrategyRiskStateStore](../src/quant_platform_kit/common/strategy_risk_state.py)
records a chain of immutable transitions for a strategy rule. Use a separate
store from execution commands. Restarting a process cannot reset the chain.

Every transition binds a logical `strategy_profile`, `account_scope`, frozen
`candidate_id`, and `config_sha256`. It also binds one frozen input digest,
one effective session, the prior transition digest (or `null` at chain root),
and the strategy-produced state object.

The complete payload is canonical JSON and content-addressed by
`transition_sha256`. A replay must use the same strategy/config identity and a
strictly later session. Missing, altered, duplicate-session, or cross-candidate
state is rejected.

`account_scope` is a logical label, never a broker account identifier. State
objects must contain only bounded, non-secret strategy diagnostics; never raw
broker responses, credentials, account numbers, or order IDs.
