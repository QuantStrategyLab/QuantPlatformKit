# Paper command simulation

[The paper consumer](../src/quant_platform_kit/common/paper_execution_command_consumer.py)
simulates delayed execution commands. It never calls a broker. A simulated
fill cannot establish execution in a broker's practice account or live account.

1. Provide a dedicated [command store](durable-execution-commands.md), a
   `PaperExecutionCommandBinding`, the expected release and its loaded receipt.
   The consumer checks these inputs before claiming work.
2. `consume_due_paper_execution_commands` claims due commands in the queued
   state. It checks admission, release and platform, account and strategy
   bindings. A binding mismatch prevents the reconciliation callback.
3. The platform supplies `reconcile_command`. Return a
   `PaperExecutionReconciliation` with redacted proposals and findings.
   Classify exposure using fresh positions and quotes.
4. The [command gate](runtime-command-gate.md) evaluates the proposals.
   A denial records rejection. Simulated submission and fill events carry
   `paper_simulation: true`.

An interrupted claim can require reconciliation. Never turn a simulation
failure into a new broker order.
