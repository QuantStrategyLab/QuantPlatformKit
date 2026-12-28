# Account checks for new risk

[The account gate](../src/quant_platform_kit/risk/account_new_risk_gate.py)
evaluates an injected reconciliation snapshot. It does not query a broker,
clear a breaker or issue an order.

`evaluate_new_risk_admission` requires a complete observation, verified
reconciliation and a closed circuit breaker. It checks the capital envelope,
daily loss inputs, production drift and any supplied fuse evidence. A
blocking reason produces `NEW_RISK_PROHIBITED`.

- Missing equity fails closed. Inspect `risk_input_invalid` and
  `hard_brake_triggered` before interpreting `combined_scale`. An unavailable
  scale is not a zero target.
- Drift marked `review` or `critical` blocks new risk. An invalid status also
  blocks it. An absent status adds no drift reason and proves no health.
- In fuse observation mode, legacy switch failures still block new risk.
  Inspect the fuse decision for the other diagnostics.

`ALLOW_NEW_RISK` clears only this check. Account identity, stop controls,
order limits, pilot reservations and the broker's constraints still apply.
Use [reconciliation](broker-reconciliation-continuity.md) for unresolved
outcomes. Never infer that a sell reduces risk from the order side alone.
