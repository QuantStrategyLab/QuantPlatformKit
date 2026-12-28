# Broker and gateway heartbeat

[The heartbeat evaluator](../src/quant_platform_kit/risk/broker_heartbeat.py)
checks caller-supplied observations against the required sources. Collect
fresh observations for the submission attempt. A collection failure leaves
the source unverified.

`build_broker_heartbeat_observation` emits `qsl.broker_heartbeat.v1` under
both `schema` and `schema_version`. If both are present, they must agree.
Each required source needs one observation with a time zone in `observed_at`.
Missing, duplicate, invalid and failed observations block a healthy result.
A degraded result requires explicit `allow_degraded=True` to pass.

`evaluate_broker_heartbeat` defaults to a maximum age of two minutes and
a latency limit of 5,000 milliseconds when latency is supplied. More than
five minutes of future clock skew fails the check. A healthy result cannot
override the [central halt](central-halt.md).
