# Execution receipts

[Execution receipts](../src/quant_platform_kit/common/execution_receipts.py)
describe one decision with `qsl_execution_receipt.v1`. The receipt binds the
platform, strategy profile and revision, execution mode, outcome, broker
confirmation and observation time. Keep order IDs, prices, quantities,
account details and credentials out of this summary.

`build_execution_receipt` derives the receipt ID. `validate_execution_receipt`
checks the fields, outcome and confirmation pairing, and ID.
`attach_execution_receipt` checks the binding to the runtime report.

A submission can have no observed confirmation. Broker acknowledgement
does not establish a fill. A timeout cannot prove the order was never sent.
Preserve uncertainty and reconcile before retrying. Simulation, a healthy
heartbeat or a delivered Telegram message cannot establish a broker outcome.
