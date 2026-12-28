# Portfolio book

The `quant_platform_kit.portfolio_book` package reconciles a single account and computes target weights and order intents. The caller owns order submission and cancellation. Consumers opt in at a pinned revision after checking their adapter against the broker port.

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
