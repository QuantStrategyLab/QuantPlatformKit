# Same-step pilot cap renewal

An Owner can extend a pilot approval without changing the account's risk
limits. Renewal grants no order authority and never clears a loss lock.

## Approval documents

The optional `replaces` field in `pilot-live-cap.v1` holds the predecessor's
`pilot_cap_record_digest` as 64 lowercase hexadecimal characters. The canonical
SHA-256 covers the entire record, including `replaces` when present. Omit the
field for a legacy record to preserve its digest. An explicit null is invalid.

Keep the predecessor JSON, even after expiry. The persisted guard stores its
digest but omits the full capital schedule and expiry. The successor must name
that digest and match the predecessor's strategy, specification digest, broker,
account key, current step and complete ordered `steps` list, including every
`max_capital` and `max_loss`. Both `signed_at` and `valid_until` must advance
strictly. The successor must satisfy `signed_at <= now < valid_until`.

Bind the successor execution limits to its new `cap_record_digest`, signing
time and expiry. Keep the approval ID, initial NAV, daily loss limit and every
other approved execution setting, including the risk tier, identical to the
stored values.

## Consumer rollout

IB will update its QPK pin and call the transition explicitly before the
day preparation approval check. Consumers that do not opt in need no state
migration or change to their approval flow. Ordinary cap evaluation still
requires a higher step for replacement.

1. Keep the same account and state location. Verify the Owner-pinned cap and
   execution limits together. Deployment pins cover the original file bytes.
   The links between documents use the canonical cap digest.
2. With the account lease and writer authority held, construct
   `PilotReservationGuard` with the successor record loader and parsed
   execution limits. Call `guard.renew_cap(predecessor_json=previous_text)`.
3. On success, the method returns the persisted `PilotRiskState`. One
   version-checked write changes only the embedded guard digest and signing
   time. Baselines, watermark, turnover, fills, reservations, observation
   markers, review and all locks, including `latched_at`, carry forward.
   A valid repeat of the same renewal returns the state without writing.

A missing or corrupt state cannot be initialized by renewal. A rollback,
another successor pointing to the old predecessor, a version conflict or
an uncertain write stops the operation. After an uncertain write, read back
the same state before proceeding. The atomic write may already have succeeded.
Renewal never runs recovery or authorizes a restart after cumulative loss.
