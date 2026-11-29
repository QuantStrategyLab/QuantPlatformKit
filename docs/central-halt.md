# Central halt marker

`quant_platform_kit.risk.central_halt` evaluates one organization-wide halt
marker. Callers read the marker immediately before submitting orders and treat
every uncertain result as halted. The module performs no I/O and has no order,
broker, or runtime authority.

## Marker

The operations lane publishes a single JSON object:

```json
{
  "schema": "qsl.central_halt.v1",
  "halted": false,
  "reason": "daily heartbeat",
  "actor": "ops-agent",
  "updated_at": "2026-11-30T00:00:00Z",
  "expires_at": "2026-12-01T00:00:00Z"
}
```

`updated_at` is required. `expires_at` is optional. Both must be RFC 3339 with
a timezone. The marker should live outside every repository (for example a
bucket object or an organization variable read by the deployment job) so that a
code change cannot silently disable the halt.

## Evaluation

```python
from quant_platform_kit.risk import evaluate_central_halt

decision = evaluate_central_halt(marker_text, now=datetime.now(timezone.utc))
if decision.halted:
    raise SystemExit(f"orders blocked: {decision.reason}")
```

Fail-closed rules:

| Condition | `halted` | `reason` |
|---|---|---|
| marker missing / empty | `True` | `MISSING_MARKER` |
| not JSON, wrong type, bad UTF-8 | `True` | `INVALID_MARKER` |
| wrong schema or `halted` not boolean | `True` | `INVALID_SCHEMA` |
| unparseable or timezone-less timestamp | `True` | `INVALID_TIMESTAMP` |
| `updated_at` more than five minutes in the future | `True` | `FUTURE_TIMESTAMP` |
| clear marker older than `max_age` (default 26 hours) | `True` | `STALE_MARKER` |
| clear marker past `expires_at` | `True` | `EXPIRED_MARKER` |
| `halted: true` | `True` | marker `reason` (sticky) |
| fresh, unexpired, `halted: false` | `False` | `CLEAR` |

An explicit `halted: true` is sticky: stale or expired timestamps cannot clear
it. Operators clear a halt only by publishing `halted: false` with a fresh
`updated_at`.

## Integration contract

1. Read the marker once per order-submission attempt, not once per process.
2. Treat read failures, timeouts, and permission errors as `MISSING_MARKER`.
3. Keep the per-repository `RUNTIME_TARGET_ENABLED=false` backstop; the central
   marker is an additional gate, not a replacement.
4. Record the decision (`as_dict()`) in the execution receipt or run report.

The marker grants no ability to start trading: it can only stop it. A missing
marker is a stop, never a permit.
