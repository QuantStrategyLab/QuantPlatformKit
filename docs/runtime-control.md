# Runtime control

## Console reads

[The runtime client](../src/quant_platform_kit/common/runtime_control_client.py)
reads the endpoint, read token and account binding from protected settings
named `RUNTIME_CONTROL_CONFIG_ENDPOINT`, `RUNTIME_CONTROL_CONFIG_READ_TOKEN`
and `RUNTIME_CONTROL_ACCOUNT_KEY`.

`apply_runtime_control_gate` leaves an explicit dry run alone. For other
cycles it checks the console. A configured read failure or disabled target
forces a dry run. An unset endpoint returns `configured=False` on this
compatibility path and leaves the caller's mode intact. Do not infer a
confirmed pause from an unavailable response.

## IBKR pilot

`require_pilot_runtime_control` requires an HTTPS endpoint at
`/api/internal/runtime-control-config` and a matching account key.
It reads a fresh `qsl.pilot_runtime_control.v1` response for the target,
profile and risk tier. Sequential checks bind the control, risk and stop
revisions to the original batch. A confirmed stop or failed check raises
`PilotControlRejected` and ends the batch. A permit cannot override pilot
limits or account locks.

## Local configuration

[RuntimeControl](../src/quant_platform_kit/common/runtime_control.py) parses
a separate [configuration document](../schemas/runtime-control.v1.schema.json).
Its local resolver reads `RUNTIME_CONTROL_JSON`. Emergency overrides through
`RUNTIME_TARGET_ENABLED` and `RUNTIME_CONTROL_MODE_OVERRIDE` can only tighten
the result. `CashPolicy` uses the higher of the configured and strategy
reserve ratios. Local validation does not replace a fresh pilot read.
