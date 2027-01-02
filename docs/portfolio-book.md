# Portfolio book

The `quant_platform_kit.portfolio_book` package reconciles a single account and computes target weights and order intents. A scheduled job can also use the one-order runner with a request/response broker. Consumers opt in at a pinned revision after checking their adapter against the broker port.

## Scheduled runner

Call `portfolio_book.runner.run` once per opportunity, normally every five minutes during the regular session. Use one private journal per account and lane. Seed step zero as described under [Evidence](#evidence). The job must verify the approval provenance and account binding and supply the result of `parse_pilot_execution_limits` for the signed two-step schedule. Keep the same journal through approval renewal. The binding, step, initial value, daily and maximum losses and book choices for both steps must match the stored terms. A mismatch returns `approval_changed`. A renewal preserves the risk history and locks. Replay starts with the first session on or after the journal opening. A session with zero opening value records flows and keeps the return index.

```python
from quant_platform_kit.portfolio_book.runner import Settings, run

status = run(
    journal, broker, limits, Settings("shadow"),
    now=clock, closes=closing_prices, history_key=history_key,
    read_stop=load_stop, read_halt=load_halt_marker,
)
```

- Supply an aware clock, a function returning Decimal closing prices by symbol for a completed market date, and the protected signal history key. Use unadjusted closes for the quantities held on that date. The signal reader separately consumes adjusted history. The runner needs closing prices for skipped sessions as well, for every symbol in the account. For a symbol without a trade that day return its latest earlier close.
- Settings default to USD, NYSE and America/New_York. The shared approval and signal code requires USD products and NYSE signal dates. The adapter must normalize holdings, quotes and cash to that contract, provide whole-share DAY limits and report frozen cash separately from settled cash. The job uses bids for account value and buy limits for deployed capital. Quotes must be fresh, from an approved source, unhalted, positive, uncrossed and within the spread limit. A missing or unusable quote for an approved symbol prevents new orders. It prevents loss observation only when the symbol is held. After the run starts, use the last close for other holdings if the quote is unusable.
- When updating the pin, check the starting amount for each new run, including Shadow. Until the journal has a risk record, the runner requires valid quotes for all holdings and account NAV within 1% of the signed amount. A refusal returns `blocked`, leaves the journal untouched and checks again on the next call. The opening in the journal must be within that range too. If it is not, adjust the account or the approval and provision a new journal.
  - `amount_mismatch` — The approved starting amount does not match the account.
  - `unavailable` — A holding has no valid quote.
- Shadow journals the intent and makes no broker writes. Paper requires a simulated account. Live requires a real account and an enabled console decision from the runtime control client with the approved profile and risk tier. Both sending lanes require an enabled `Stop(enabled, stop_revision, generation)` read from a versioned object and a current central halt marker. A missing or changed permit blocks the write.
- New orders stop 30 minutes before the market closes. The first buy tests one share. Only a proven fill unlocks ordinary buys. A working order can be cancelled after five minutes, or earlier at the cutoff or when a buy loses permission under the schedule. The defaults allow three replacement prices and twenty attempts per symbol per day. The next plan uses actual holdings.
- Run only one job at a time. Only the creator of a reservation can send, within 60 seconds. After refreshing quotes and comparing broker evidence, the runner checks for a successor journal step before reading the stop, console and halt. A successor seen at this probe revokes the reservation. The platform must exclude concurrent writes between that probe and dispatch. The store must provide strongly consistent reads and atomic create-if-absent.
- Never replay a submission. After a timeout, read the order list on the next call. A crash before sending can cost the rest of the session. Retry an unconfirmed or rejected cancellation only after fresh evidence still shows the book's own working order. An accepted cancellation is never repeated. Overdue cancellations do not require usable quotes.
- If complete histories contradict the journal in a session and both following sessions, the runner can reopen from a stable broker account with no working orders of its own. A manual working order does not prevent recovery. The runner books independently verified movements before valuing the remaining difference. The `opening_reset` notice identifies that call. Credits are excluded from profit, losses count, and the signal and loss history survive. An incomplete page, unstable account or outage does not count as a conflict or erase one already observed that session. A missing conflict session breaks the sequence. A successful reconciliation clears it.

The result uses fixed state and reason codes with decimal amounts as strings. `broker_reconciliation` is `exact`, `mismatch` or `unknown`. A cash-only mismatch permits verified reductions. After a lost append race the result contains only `state`, `reason` and `lane`. Retry on the normal schedule after `waiting_for_broker`. The fixed states `manual_stop`, `approval_expired` and `maximum_loss` distinguish operator action from ordinary retries. Inspect the reason for sales after expiry or a loss lock. The holdings and cash describe the broker read preceding any write. Order identifiers and raw broker responses stay out of the result.

## US trading sessions

The job reads `enabled_sessions` from the parsed adapter settings. It defaults to `frozenset({"regular"})` in `runner.Settings`. Choose a nonempty subset of `overnight`, `pre_market`, `regular`, `post_market` and `weekend`. The adapter must declare each supported session in `Capabilities.supported_sessions`, even for Shadow. No adapter currently declares more than regular hours. Only limit orders are allowed. The cutoff applies separately to each session.

With overnight or weekend enabled, the next trade day starts at 20:00 New York time on the preceding trading day. The adapter must supply timestamped fills, closed order history and settled cash on that basis, including holidays. Use only regular closes for valuation at the close and for month-end signals. If an order is still unanswered when the new trade day starts, buys stay locked for that whole trade day. On a rebalancing day this skips the rebalancing, as a daily loss does. Start a new run to change the setting.

## Decisions

Import the decision modules directly. Use `signal_state.fresh_start` at registration and `signal_state.advance` for a session roll. Supply the previous completed session, opening NAV, cumulative flow and ending equity from reconciled evidence. For a scheduled account, also supply the risk history and active limits. The caller owns storage, version checks and the account lease. Read the exact stored text with `signal_state.parse_signal` and write `SignalState.dump(registration)` without reformatting it.

The history reader uses `pandas_market_calendars` for NYSE sessions and `requests` for adjusted closes. Install these in the consuming application and pass the history key from its protected settings. The key is separate from the serialized state.

Build a `models.PilotSnapshot` from current facts. Use `plan.build_scaling_reader` once per cycle and bind `signals.Checkpoint.read_weights` to the approved substitution table and current market date. Pass that reader to `plan.build_pilot_planner` for one-step limits. A `models.ChildLookup` callback supplies the remaining quantity from the caller's order journal. With this callback the planner returns at most one order.

For scheduled limits use `automatic.sized` and check `automatic.mandatory` before evaluating a monthly allocation. On a valid rebalance, pass the full and simplified weights to `automatic.select_book`. It keeps the full book while whole shares leave at most 15% more cash than the target. The simplified weights carry half the exposure of the full ones. Persist the returned choice with the checkpoint before using `automatic.monthly`, and supply that evidence on retries. The caller checks the approval, loss locks and account state before using any intent.

IB adopts these modules with a coordinated pin and image update. Verify existing checkpoint bytes and replay the platform tests before switching imports. Settlement stays with the platform.

## Evidence

Provide an account-specific object store root and create step zero with `Journal.append(State(since, opening_cash, opening_positions))`. Use balances immediately before the inclusive history boundary. Use aware timestamps, Decimal money and quantities, and the configured market zone for the session boundary. Pass the same session start on every call in that session.

Adapters return complete histories with stable IDs or raise. Mark truncated pages incomplete. Value the full quantity of fractional and manual holdings. Round holdings and sellable quantities down to whole shares for the planner and limits. The quantity step limits only the book's own orders. Order history reports the last market date with a complete closed session in `closed_through`. Report cumulative fills on each order. Report a fill fee only when final, including an explicit zero. Use `None` until then. A later correction is an ordinary cash difference. The runner reserves `max_pending_fee` per pending fill for funding and projected losses. Set it to the maximum possible charge even if the broker defers the debit. Supply `Movement.symbol` for attributable dividends so trend income includes distributions per share. Give standalone fees as signed movements and omit charges already included in fills. Report both legs of conversions.

## Reading the result

Call `reconciliation.reconcile(journal, broker, session_start, marks)` with last close, current price and currency for position changes. The two account snapshots must agree. A share-only change by at least half, with the price moving against it so that the value stays within 25% of the previous close or the last observed price, is a split. It is booked at once, also beside an open cash difference. Past closes tell on which side of the split a session lies. Other share-only changes count as flows at the last close. While a working order of the same day can explain new or missing shares, nothing is booked: some brokers list executions only when the order is final.

For profit and loss, add outstanding credits and the signed difference between account value and journal value to booked flows. Value both sides after booking at the same current prices. This keeps unbooked differences neutral while retaining price changes and booked charges. When shares and cash differ together, wait for the same differences in a later session before adjusting opening cash and positions together. Only their net value at the last close enters credits or losses. While this pair is unresolved or an attempt is unknown, defer session closes and send only eligible cancellations. Resume with all missing sessions once settled.

- `exact` means the cash proof balances, or differs by no more than the pending charges. Use `balances(state)` to replay cash and quantities. Only orders linked to attempts belong to the book.
- `waiting_for_broker` means skip orders and retry next call. Unknown attempts stay open until identified or excluded by closed history. Only a returned ID or an echoed tag proves ownership for cancellations and the one-share test. Without tag echo, equal terms can be matched by stable ID only for accounting after the closed list is available in a later session.
- `unexplained` blocks buys. A cash difference that persists into the next session adjusts opening cash once there is no unknown attempt. Exclude outstanding credits from loss room. Losses already reduce cash and must count once. A late posting reverses the corresponding adjustment: a posting from before the last adjustment always, a newer one only as far as it explains what is still open. A withdrawal that the broker lists only after the next session has begun counts as a loss until then.

Each step uses create-only storage. A failed or uncertain write requires a fresh head read. Final orders and known fees fold into opening balances only with exact cash. The movement query reaches back 10 days, or 45 days while an opening difference can still be explained. After that an unexplained gain counts as a flow and an unexplained loss stays a loss. Snapshots retain totals for folded postings. Prior numbered objects stay immutable.
