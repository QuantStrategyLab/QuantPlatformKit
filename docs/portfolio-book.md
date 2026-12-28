# Portfolio book

The `quant_platform_kit.portfolio_book` package reconciles a single account and computes target weights and order intents. A scheduled job can also use the one-order runner with a request/response broker. Consumers opt in at a pinned revision after checking their adapter against the broker port.

## Scheduled runner

Call `portfolio_book.runner.run` once per opportunity, normally every five minutes during the regular session. Use one private journal per account and lane. Seed step zero as described under [Evidence](#evidence). The job must verify the approval provenance and account binding and supply the result of `parse_pilot_execution_limits` for the signed two-step schedule. Keep the same journal through approval renewal.

```python
from quant_platform_kit.portfolio_book.runner import Settings, run

status = run(
    journal, broker, limits, Settings("shadow"),
    now=clock, closes=closing_prices, history_key=history_key,
    read_stop=load_stop, read_halt=load_halt_marker,
)
```

- Supply an aware clock, a function returning Decimal closing prices by symbol for a completed market date, and the protected signal history key. Use unadjusted closes for the quantities held on that date. The signal reader separately consumes adjusted history. The runner needs closing prices for skipped sessions as well, for every symbol in the account. For a symbol without a trade that day return its latest earlier close.
- Settings default to USD, NYSE and America/New_York. The shared approval and signal code requires USD products and NYSE signal dates. The adapter must normalize holdings, quotes and cash to that contract, provide whole-share DAY limits and report frozen cash separately from settled cash. The job uses bids for account value and buy limits for deployed capital.
- Shadow journals the intent and makes no broker writes. Paper requires a simulated account. Live requires a real account and an enabled console decision from the runtime control client with the approved profile and risk tier. Both sending lanes require an enabled `Stop(enabled, stop_revision, generation)` read from a versioned object and a current central halt marker. A missing or changed permit blocks the write.
- New orders stop 30 minutes before the market closes. The first buy tests one share. Only a proven fill unlocks ordinary buys. A working order can be cancelled after five minutes, or earlier at the cutoff or when a buy loses permission under the schedule. The defaults allow three replacement prices and twenty attempts per symbol per day. The next plan uses actual holdings.
- A reservation belongs to the call that created it. A later journal step revokes it. After a timeout, read the order list on the next call. A crash before sending can cost the rest of the session. Never replay an old submission or cancellation request. The store must provide strongly consistent reads and atomic create-if-absent.
- If complete histories contradict the journal in a session and both following sessions, the runner can reopen from a stable broker account with no working orders. The `opening_reset` notice identifies that call. Credits are excluded from profit, losses count, and the signal and loss history survive. An incomplete page, unstable account or broker outage interrupts the sequence.

The result uses fixed state and reason codes with decimal amounts as strings. `broker_reconciliation` is `exact`, `mismatch` or `unknown`. A mismatch permits only verified reductions. Retry on the normal schedule after `waiting_for_broker`. The fixed states `manual_stop`, `approval_expired` and `maximum_loss` distinguish operator action from ordinary retries. Inspect the reason for sales after expiry or a loss lock. The holdings and cash describe the broker read preceding any write. Order identifiers and raw broker responses stay out of the result.

## Decisions

Import the decision modules directly. Use `signal_state.fresh_start` at registration and `signal_state.advance` for a session roll. Supply the previous completed session, opening NAV, cumulative flow and ending equity from reconciled evidence. For a scheduled account, also supply the risk history and active limits. The caller owns storage, version checks and the account lease. Read the exact stored text with `signal_state.parse_signal` and write `SignalState.dump(registration)` without reformatting it.

The history reader uses `pandas_market_calendars` for NYSE sessions and `requests` for adjusted closes. Install these in the consuming application and pass the history key from its protected settings. The key is separate from the serialized state.

Build a `models.PilotSnapshot` from current facts. Use `plan.build_scaling_reader` once per cycle and bind `signals.Checkpoint.read_weights` to the approved substitution table and current market date. Pass that reader to `plan.build_pilot_planner` for one-step limits. A `models.ChildLookup` callback supplies the remaining quantity from the caller's order journal. With this callback the planner returns at most one order.

For scheduled limits use `automatic.sized` and check `automatic.mandatory` before evaluating a monthly allocation. On a valid rebalance, pass the full and simplified weights to `automatic.select_book`. Persist the returned choice with the checkpoint before using `automatic.monthly`, and supply that evidence on retries. The caller checks the approval, loss locks and account state before using any intent.

IB adopts these modules with a coordinated pin and image update. Verify existing checkpoint bytes and replay the platform tests before switching imports. Settlement stays with the platform.

## Evidence

Provide an account-specific object store root and create step zero with `Journal.append(State(since, opening_cash, opening_positions))`. Use balances immediately before the inclusive history boundary. Use aware timestamps, Decimal money and quantities, and the configured market zone for the session boundary. Pass the same session start on every call in that session.

Adapters return complete histories with stable IDs or raise. Mark truncated pages incomplete. Fractional and manual holdings are ordinary evidence. The quantity step limits only the book's own orders. Order history reports the last market date with a complete closed session in `closed_through`. Report cumulative fills on each order. A pending next-day fee is `None` until the fill carries a charge, including an explicit zero. A listed charge may be corrected later. `max_pending_fee` is the largest charge per fill that can already be in the cash before the broker lists it. Give standalone fees as signed movements and omit charges already included in fills. Report both legs of conversions.

## Reading the result

Call `reconciliation.reconcile(journal, broker, session_start, marks)` with last close, current price and currency for position changes. The two account snapshots must agree. A change in shares that preserves value within 2% is a split. Other changes count as flows at the last close. While shares and cash differ together, the change waits until the next session, because it is usually a fill that is not listed yet.

- `exact` means the cash proof balances, or differs by no more than the pending charges. Use `balances(state)` to replay cash and quantities. Only orders linked to attempts belong to the book.
- `waiting_for_broker` means skip orders and retry next call. Unknown attempts stay open until identified or excluded by closed history. Without tag echo, equal candidates are assigned by stable ID after the session closes.
- `unexplained` blocks buys. A difference that persists into the next session adjusts opening cash. Exclude outstanding credits from loss room. Losses already reduce cash and must count once. A late posting reverses the corresponding adjustment.

Each step uses create-only storage. A failed or uncertain write requires a fresh head read. Final orders and known fees fold into opening balances only with exact cash. The movement query reaches back 10 days, or 45 days while an opening difference can still be explained. After that an unexplained gain counts as a flow and an unexplained loss stays a loss. Snapshots retain totals for folded postings. Prior numbered objects stay immutable.
