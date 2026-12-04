# Broker and gateway heartbeat

`quant_platform_kit.risk.broker_heartbeat` evaluates one observation per
required source (broker gateway, market-data adapter, VPS probe) immediately
before order submission. It performs no I/O and has no broker or order
authority.

## Observation

```json
{
  "schema": "qsl.broker_heartbeat.v1",
  "source": "ibkr-gateway",
  "status": "ok",
  "observed_at": "2026-11-30T11:59:50Z",
  "latency_ms": 120,
  "detail": "paper gateway"
}
```

`status` is `ok`, `degraded`, or `failed`. `observed_at` must be RFC 3339 with
a timezone (whole seconds or fractional seconds). `latency_ms` is optional (`int`
or finite non-negative `float`).

New collectors built with `build_broker_heartbeat_observation` emit
`"schema_version": "qsl.broker_heartbeat.v1"`. The evaluator accepts either
`schema_version` or legacy `schema` and fails closed (`INVALID_SCHEMA`) if both
keys are present and disagree. Downstream platforms pinned to older
`QuantPlatformKit` commits must upgrade to a commit containing this dual-key
evaluator before switching collectors to `schema_version`-only payloads.

## Evaluation

| Condition | Healthy | Reason |
|---|---|---|
| required source missing | no | `MISSING_SOURCE:<source>` |
| malformed JSON / wrong schema / bad source | no | `INVALID_*` |
| duplicate observation for one source | no | `DUPLICATE_SOURCE:<source>` |
| `observed_at` older than `max_age` (default 2 min) | no | `STALE_SOURCE:<source>` |
| `observed_at` more than 5 minutes in the future | no | `FUTURE_TIMESTAMP:<source>` |
| `latency_ms` above `max_latency_ms` (default 5000) | no | `SLOW_SOURCE:<source>` |
| `status=failed` | no | `FAILED_SOURCE:<source>` |
| `status=degraded` | no unless `allow_degraded=True` | `DEGRADED_SOURCE:<source>` |
| all required sources fresh, fast, and `ok` | yes | none |

`required_sources` must be non-empty and unique. Observations for sources that
are not required are ignored.

## Integration contract

1. Collect observations inside the same execution attempt that will submit the
   order; do not reuse a cached "healthy" result across attempts.
2. Treat collection failures as missing sources.
3. Evaluate the central halt marker as well; both gates must pass.
4. Record `as_dict()` in the execution receipt or run report.

The evaluator can only block orders. It never grants permission to trade.
