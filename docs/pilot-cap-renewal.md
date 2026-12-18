# Same-step pilot cap renewal and Owner re-authorization

An Owner can extend a pilot approval without changing the account's risk
limits. Renewal grants no order authority and never clears a loss lock.

## Renewal documents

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

## Renewal rollout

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

## Owner re-authorization after cumulative loss

Consumers must expose this operation only through an explicit Owner action
that cannot place orders. Never construct the proof in a scheduled cycle,
day roll or renewal. Changing the pinned documents alone leaves the lock in
place. Resuming normal operation requires separate permission.

1. Hold the account lease and writer authority. Read the persisted state and
   retain the original cap JSON. Verify the Owner-pinned successor and its
   matching execution limits together. The successor's `replaces` and the
   original's canonical digest must both match the stored guard digest.
2. Require a new `approval_id`, the same binding and current step, and
   `latched_at < signed_at <= now < valid_until`. The successor may remove
   trailing steps. Each retained step's capital and cumulative loss ceilings
   may stay equal or decrease. The historical `initial_nav_usd` must stay
   fixed and fit within the new capital cap.
3. Keep or reduce the daily loss limit and execution ceilings, including
   per-symbol caps, turnover, order size, exposure, position count, P&L
   tolerance, spread, price deviation and timing limits. Keep all other
   settings identical, including reserves, leverage factors and risk tier.
4. Call `guard.recover(facts=fresh_facts, recovery=proof)` with a protected
   `PilotRecovery`. Supply the persisted trade date and watermark as
   `previous_trade_date` and `previous_watermark`, the original text as
   `predecessor_json`, and the successor's `approval_id` and verified
   `max_loss_reapproval` reference. Omitting the optional predecessor field
   retains the existing recovery behavior, including higher-step recovery.

Recovery checks current NAV, flows, P&L, projected costs and deployed capital
against the successor. The reconciled snapshot must match the stored trading
day, working orders, fills and turnover. Resolve discrepancies separately.
On success the version-checked write installs the successor terms and clears
only the cumulative lock. The daily lock, baselines, watermark, reservations,
fills, turnover, observation markers and review state carry forward.

Check the returned state and remaining stop reasons. Reconcile outstanding
reservations separately. Never reuse an old reservation for a new grant.
Run new orders through `reserve_order` under the successor limits.

A repeat, rollback or fork cannot clear a lock. A version conflict or uncertain
write stops recovery. Read back the account before deciding how to proceed.
