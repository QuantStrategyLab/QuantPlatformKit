# Notification routing policy

Routine cycles, healthy heartbeats, acknowledged orders and fills are daily
digest candidates. Their route does not depend on the platform unified flag or
`QSL_DIGEST_ROUTINE_ORDERS`. A routine fact is deferred only after its bound
identity is known and its candidate write is confirmed. A failed or uncertain
write remains a coverage failure; do not send the normal success message as a
fallback. Consumers must report the failure through their operational incident
path without inventing counts or delivery confirmation.

Unknown order outcomes, reconciliation failures, authentication failures and
other operational errors retain the existing urgent incident path. A broker
acknowledgement does not prove a fill. An expected risk block is routine only
when a producer validates the existing bound structured evidence; a bare event
or evidence string does not establish that proof.

The optional `known_pending` argument to cycle evidence is reserved for a
producer that has validated broker acknowledgement identities, compatible
status and counts, and the absence of unknown or conflicting outcomes. The
default remains false. This notification classification does not change a raw
reconciliation receipt or claim that reconciliation or a fill is complete.
Retain the underlying pending-reconciliation status in the archived summary;
the projection reports an order submission and leaves unproven fills unknown.
When `summary_evidence` receives broker outcome collections, their complete,
unique order identities must match the submitted collection. Missing, duplicate,
or conflicting identities leave fill counts unknown and the cycle non-routine.
Non-empty string and integer order IDs are compared in their string form; boolean
and other values cannot establish identity. Pending outcomes additionally need
producer proof and compatible submitted statuses.
The lower-level legacy digest helper retains its existing mode default;
participating broker integrations explicitly request daily routing.

Routine plugin observations are counted from live signals, where the alert
criteria are available, and stored as bounded route counts in the report
summary before suppressing their individual notifications. Archived plugin
summaries alone omit some error fields and cannot establish that proof. An
unconfirmed archive or candidate write remains an operational coverage failure.
An empty observation count mapping means no routine observations were seen;
an absent mapping means the observation count is unknown. Conflicting mappings
for the same run must remain unknown rather than being added together.
The generic `project_reports` output groups cycles by day and is not a QRS
per-run input: QRS requires a source run identity and one cycle per run. A
consumer that combines archive and event candidates must use a validated
per-run projection and bind observation counts to that same run identity.

## Account facts and delivery

Read-only broker services supply daily balances and positions even when
their strategy schedules are paused. The [account facts publisher](../src/quant_platform_kit/common/account_facts_publisher.py)
validates [version 2 envelopes](../schemas/account-facts-envelope.v2.schema.json)
and requires HTTPS. Keep account bindings and delivery credentials private.

The [routing helper](../src/quant_platform_kit/notifications/digest_routing.py)
defaults to `immediate` for `QSL_ROUTINE_NOTIFICATION_MODE`. The
`daily_digest` setting enables routine deferral. A stored report, a deferred
message and a successful delivery are distinct facts. Never record a
successful delivery marker for a failed or skipped send.
