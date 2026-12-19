# Platform, Strategy, and Plugin Development Standard (v1.0 Reference)

See [Specification index](README.md) and [Strategy-platform configuration](strategy-platform-spec.md) for current interfaces. Treat legacy plugin mount examples as historical under [Legacy plugin runtime contract](strategy-plugin-runtime-contract.md).

## 1. Repository responsibilities

- **Platform repositories** (`InteractiveBrokersPlatform`, `CharlesSchwabPlatform`, `FirstradePlatform`, `LongBridgePlatform`): broker connectivity, runtime settings, order execution, portfolio reconciliation, notifications, and HTTP entry points (`/run`, `/dry-run`, `/probe`, `/health`, `/monitor-dispatch`).
- **Strategy repositories** (`UsEquityStrategies`, `HkEquityStrategies`): pure strategy rules, catalog metadata (`StrategyCatalog`), compatibility declarations, and runtime adapters.
- **Shared library** (`QuantPlatformKit`): broker-neutral models, risk gates, execution state/lease primitives, notification formatting, and research/backtest helpers.

## 2. Interface and configuration rules

- Declare `PlatformCapabilityMatrix` in each platform registry and derive runtime-enabled profiles from the strategy catalog.
- In Python dataclasses, place required fields before fields with defaults.
- Use `RUNTIME_TARGET_JSON` as the structured runtime target source; do not set deprecated standalone `STRATEGY_PROFILE` independently.
- `signal_effective_after_trading_days=1` denotes next-session effectiveness; `0` denotes same-day effectiveness.
- Health routes must verify critical module imports; dry-run routes must never place broker orders.

## 3. Scheduling and market timezones

Bind Cloud Scheduler timezones to the traded market rather than the Cloud Run region:

- US equities: `America/New_York` (NYSE / XNYS)
- HK equities: `Asia/Hong_Kong` (SEHK / XHKG)
- UTC-scheduled tasks: `UTC`

## 4. Security and deployment checklists

- Store all credentials, tokens, account IDs, and private endpoints in Secret Manager or GitHub Environment Secrets—never in Git, logs, or PR descriptions.
- Use dedicated least-privilege service accounts with OIDC / Workload Identity Federation (`0` static service account keys) and private Cloud Run services (never `allUsers`).
- Prefer `--update-env-vars` (or full verified `--env-vars-file`) over ad-hoc `--set-env-vars` to avoid wiping unrelated variables.
- Verify environment completeness, strategy/platform consistency, health checks, and dry-run readbacks before enabling schedules or traffic.
