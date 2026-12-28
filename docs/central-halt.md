# Central halt marker

[The halt evaluator](../src/quant_platform_kit/risk/central_halt.py)
accepts a caller-supplied `qsl.central_halt.v1` marker and an aware clock.
The caller owns storage and must obtain a fresh reading before submitting
an order. Treat a failed read as a missing marker.

`evaluate_central_halt` requires a boolean `halted` and a timestamp with
a time zone in `updated_at`. The optional `expires_at` also needs a time
zone. Missing, malformed or invalid markers halt execution. The default
future clock tolerance is five minutes.

An explicit halt persists through age and expiry. A clear marker is valid
only within its age limit (26 hours by default) and before its expiry.
Clearing this gate cannot override a platform pause, loss lock or pilot stop.
