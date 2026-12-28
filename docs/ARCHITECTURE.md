# Portfolio architecture

QuantPlatformKit runs inside other applications. It supplies typed inputs,
risk decisions, broker helpers, durable state and reporting contracts.
A package install starts no scheduler, web server or trading loop.

## One portfolio

The **core** applies frozen V2 rules to a monthly fund allocation.
**Intraday** uses ordinary leveraged ETFs for long or short exposure to the
Nasdaq 100 and closes out each evening. **Trend** holds a single trend-following
fund. Intraday and trend each have a fixed small share.

All three parts use the same lanes.

| Lane | Effect |
| --- | --- |
| Off | The part is disabled. |
| Shadow | Record observations without broker orders. |
| Paper | Use the broker's practice account. |
| Live | Submit only within the approved scope and limits. |

A deterministic gate decides whether to proceed. AI review supplies advice.
A lifecycle label, successful simulation or fresh account snapshot cannot
change the lane. A local dry run does not establish broker paper execution.

## Ownership

- UsEquityStrategies supplies strategy code. UsEquitySnapshotPipelines
  produces research inputs and shadow records. QuantAdvisorResearch supplies
  research ideas without trading authority.
- QuantRuntimeSettings owns settings and the web console. The private
  operations repository holds operational procedures and protected decisions.
- InteractiveBrokersPlatform, LongBridgePlatform, CharlesSchwabPlatform and
  FirstradePlatform each integrate one broker. IBKRGatewayManager manages
  the IBKR gateway. Platforms own credentials, service routes and broker calls.
- Cloud schedulers trigger services. The website and shared organization
  workflows have no role in order admission.

## From input to outcome

1. A service resolves its target and loads the strategy. The shared
   [loader](../src/quant_platform_kit/common/platform_runner/loader.py)
   resolves definitions, entry points and runtime adapters.
2. A strategy computes a decision from market inputs. The core uses the
   [frozen V2 policy](v2-policy-spec.md). Historical prices, execution quotes
   and account facts have [different roles](decision-data-binding.md).
3. The platform checks the selected lane, account identity, control state
   and reconciled account facts. An [account gate](account-new-risk-gate.md)
   can block new risk. Passing it leaves order and pilot limits in effect.
4. The writer protects the account and records submission state before
   sending an order. An uncertain result requires broker reconciliation.
   A timeout does not establish rejection or release a reservation.
5. The service records the outcome and reports account facts. Operators see
   the state in the console and Telegram. A notification receipt describes
   delivery. It cannot establish a fill.

## Core and pilot

The [regime calculation](v2-regime-target-weights.md) returns weights.
The broker service owns paper and live execution, monitoring, snapshots and
stop handling. The pilot checks fresh control data and enforces approved
limits through [reservations](../src/quant_platform_kit/common/pilot_reservations.py).
The [state store](../src/quant_platform_kit/cloud/gcs_pilot_cap_state_store.py)
persists versioned pilot state. A restart must respect outstanding reservations
and loss locks. [Renewal and recovery](pilot-cap-renewal.md) are separate operations.

## Read-only services

Older per-strategy services have paused strategy schedules. They still run
daily balance and position reports for the digest. They need deployment,
settings synchronization, broker access for reads and notification routing.
A scheduled report must never reopen a strategy schedule.

## Package boundaries

- `common` supplies models, ports, execution state and compatibility loaders.
  Import focused APIs from `execution`, `reconciliation` or the owning module.
- `risk` evaluates supplied facts. `execution_kernel` provides shared platform
  entry and guard helpers. Broker and cloud modules handle external systems.
- `strategy_spec` validates research specifications. `strategy_lifecycle`
  handles monitoring, evidence and review. `research_stats` provides offline
  calculations with optional numerical dependencies.
- `notifications` builds and routes messages. Keep account details and
  delivery credentials out of public artifacts.

## Dependency boundary

Read contracts at the installed revision. The pin workflows stage a candidate
and prepare downstream changes. A consumer picks up library changes when it
updates its pin and rebuilds. See [pin automation](qpk-repo-sync-auth.md).
