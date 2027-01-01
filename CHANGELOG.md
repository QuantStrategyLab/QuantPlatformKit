# Changelog

All notable changes to `QuantPlatformKit` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- [Same-step Owner re-authorization after cumulative loss](docs/pilot-cap-renewal.md#owner-re-authorization-after-cumulative-loss)
  through `PilotReservationGuard.recover` with `PilotRecovery.predecessor_json`.
  Consumers must expose it only as an explicit Owner operation without order
  authority. The daily lock and account history carry forward.
- [Same-step pilot cap renewal](docs/pilot-cap-renewal.md) via
  `PilotReservationGuard.renew_cap` and the optional `replaces` digest.
  IB will opt in after updating its QPK pin. Existing approvals and consumers
  require no migration.
- Credential-free, immutable `NotificationIntent` and report-safe Telegram
  receipts while retaining existing sender interfaces.
- Structured, JSON, token-literal, and chained-exception redaction helpers,
  plus idempotent logging filters and optional stdout/stderr text redaction.

### Changed

- The simplified portfolio book uses half the exposure of the full book, so its
  modelled fall stays within the loss limit of the approval. The full book is kept
  while whole shares leave at most 15% more cash than its target (was 5%).
- Extended default Gitleaks rules with keyword-independent Telegram token
  detection for pre-commit, PR/main checks, and weekly full-history scans.
- Consumer adoption requires a QPK pin update; hand-built Telegram sends will
  be migrated separately.
