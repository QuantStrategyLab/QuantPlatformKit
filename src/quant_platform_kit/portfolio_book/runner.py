"""One scheduled observation and at most one broker write."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from math import ceil, floor
import os
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

import quant_platform_kit.common._pilot_schedule as schedule
from quant_platform_kit.common._pilot_cap_shared import PilotAccountFacts
from quant_platform_kit.common._pilot_loss_basis import _LossBasis
from quant_platform_kit.common._pilot_loss_lock import _DAILY, reducing_sell
from quant_platform_kit.common.pilot_reservations import PilotRiskFacts
from quant_platform_kit.common.runtime_control_client import CONTROL_ACCOUNT_ENV, fetch_runtime_control_config
from quant_platform_kit.common.session_guarded_execution_port import SessionGuardedExecutionPort, SessionGuardRejected
from quant_platform_kit.risk.central_halt import evaluate_central_halt
from quant_platform_kit.risk.pilot_execution_limits import (
    PilotExecutionLimits, PilotExposureFacts, PilotLimitError, PilotLossFacts, PilotQuote,
    _age, evaluate_pilot_losses, evaluate_pilot_targets, evaluate_symbol_exposure, permits,
)
from quant_platform_kit.risk.pilot_live_cap import _State

from . import automatic, signal_state
from .broker import Broker, Order
from .journal import Amounts, Attempt, Journal, Risk, State
from .models import PilotChild, PilotSnapshot
from .plan import scaling_decision
from .pricing import limit_price
from .reconciliation import ZERO, Mark, _add, _book, _differences, _fold, _index, _movements, _read, _trade, balances
from .signal_inputs import sessions
from .signals import Checkpoint
from .weights import build_v2_simplified_target_weights


@dataclass(frozen=True)
class Settings:
    lane: Literal["shadow", "paper", "live"]
    currency: str = "USD"
    calendar: str = "NYSE"
    timezone: str = "America/New_York"
    cutoff_minutes: int = 30
    cancel_minutes: int = 5
    reprices: int = 3
    children: int = 20
    recovery_sessions: int = 2


@dataclass(frozen=True)
class Stop:
    enabled: bool
    stop_revision: int
    generation: int


def _controls(cfg, limits, read_stop):
    try:
        stop = read_stop()
        if not (type(stop) is Stop and stop.enabled is True and type(stop.stop_revision) is type(stop.generation) is int
                and min(stop.stop_revision, stop.generation) > 0):
            return None
        console = None
        if cfg.lane == "live":
            binding = limits.cap_record.binding
            env = os.environ.copy()
            env.pop(CONTROL_ACCOUNT_ENV, None)
            console = fetch_runtime_control_config(platform=binding.broker, account=binding.account_key, env=env)
            if not (console.ok and console.configured and console.trading_enabled and console.revision is not None
                    and console.strategy_profile == binding.strategy_id and console.risk_tier == limits.risk_tier):
                return None
        return stop, console
    except Exception:
        return None


def _public(order):
    return dict(symbol=order.symbol, side=order.side, quantity=str(order.quantity), limit=str(order.limit))


def _value(held, prices):
    return sum((n * prices[s] for s, n in held.items() if n), ZERO)


def _reopen(state, evidence, prices, currency, now):
    account = evidence[0]
    actual = {s: p.quantity for s, p in account.positions.items() if p.quantity}
    try:
        rows = _index(evidence[-1], state.movement_since or state.since, state.movements)
        recovered = deepcopy(state)
        new = _movements(recovered, rows)
        state = recovered
    except (ValueError, KeyError):
        new = {}
    cash, positions = balances(state)
    money = {c: row.total for c, row in account.cash.items()}
    difference = _value(actual, prices) - _value(positions, prices)
    gaps = _differences(state, cash, account.cash, new, {}, now.date())
    difference += gaps[currency].amount if currency in gaps else ZERO
    _add(state.credits if difference > 0 else state.losses, currency, abs(difference))
    return State(now + timedelta(microseconds=1), money, actual, sequence=state.sequence,
                 risk=state.risk, signal=state.signal, tested=state.tested, flows=state.flows,
                 income=state.income, fees=state.fees, credits=state.credits, losses=state.losses,
                 adjusted=now.date(), reopened=now, prices={s: prices[s] for s in actual})


def _close(state, day, zone, currency, cash, prior, prices):
    """Undo later postings before folding the journal at the session boundary."""
    held, flows, splits, booked = prior
    money, positions, flow = {currency: cash}, held.copy(), flows.get(currency, ZERO)
    credits = state.credits
    if booked:
        since, amounts, changes, credits_before = booked
        if day < since:
            money[currency] -= amounts.get(currency, ZERO)
            credits = credits_before
        else:
            for symbol, n in changes.items():
                _add(positions, symbol, n)
    flow += credits.get(currency, ZERO)
    if currency in state.gaps:
        flow += state.gaps[currency].amount
    for row in state.movements.values():
        if row.currency == currency and row.at.astimezone(zone).date() > day:
            money[currency] -= row.amount
            if row.kind in {"deposit", "withdrawal", "conversion"}:
                flow -= row.amount
    for fill in state.fills.values():
        if fill.at.astimezone(zone).date() > day:
            _trade(state, replace(fill, quantity=-fill.quantity, fee=-(fill.fee or ZERO)), money, positions)
    for symbol, (after, before, old) in splits.items():
        # An unadjusted close shows on which side of the split a past session lies.
        if symbol in positions and abs(prices[symbol] * after - old * before) < abs(prices[symbol] - old) * before:
            positions[symbol] *= after / before
    nav = money.get(currency, ZERO) + _value(positions, prices)
    return _LossBasis(None, None, None, flow, nav, None)


def _history(risk, limits, basis, now, *, close=False):
    if risk.day_start_nav_usd:
        return schedule.observe(risk, limits, basis, risk.trade_date, now, close=close)
    # Observe absolute losses without asking the schedule for a return on zero.
    observed = schedule.observe(replace(risk, trade_date=None), limits, basis, risk.trade_date, now)
    if close:
        observed.history["flow"] = str(basis.pilot_flow)
        observed.history.pop("lower_daily_at", None)
    return replace(observed, trade_date=risk.trade_date)


def _observe(risk, limits, basis, now, currency, pending, day):
    risk = _history(risk, limits, basis, now)
    active = schedule.active(limits, risk)
    loss = PilotLossFacts(active.cap_record.binding.account_key, currency, now, basis.first_day, basis.start,
                          basis.nav, basis.day_flow, basis.pilot_flow, ZERO, schedule.pnl(basis, risk.initial_nav_usd),
                          pending, active.fee_buffer_usd, True)
    decision = evaluate_pilot_losses(facts=loss, limits=active, now=now, floor=D(risk.history["floor"]))
    if _DAILY in decision.reasons and not risk.daily_latched_at:
        risk = replace(risk, daily_latched_at=now, daily_latched_on=day)
    return risk, loss, decision


def _quote_error(q, limits, now):
    if not q or q.halted or q.source not in limits.allowed_quote_sources or not 0 < q.bid <= q.ask:
        return "quote_invalid"
    try:
        _age(now, q.at, limits.max_quote_age_seconds, "quote_age")
    except PilotLimitError as exc:
        return exc.code
    if (q.ask - q.bid) * 10000 > (q.ask + q.bid) * limits.max_half_spread_bps:
        return "spread"


class _Call:
    def __init__(self, journal, broker, limits, cfg, now, closes, key, stop, halt):
        self.journal, self.broker, self.cfg = journal, broker, cfg
        self.approval = self.limits = limits
        self.now, self.closes, self.key, self.stop, self.halt = now, closes, key, stop, halt
        self.zone = ZoneInfo(cfg.timezone)
        self.start = now().astimezone(self.zone).replace(hour=0, minute=0, second=0, microsecond=0)
        self.day, self.currency = self.start.date(), cfg.currency
        self.status = dict(lane=cfg.lane, broker_reconciliation="unknown", last_read=None, notices=[],
                           valid_until=limits.cap_record.valid_until.isoformat(), intended=None)

    def save(self):
        step = self.journal.append(self.state)
        if step is None:
            raise PilotLimitError("head_changed")
        self.state = step

    def read(self):
        self.sampled = self.now()
        self.evidence = _read(self.state, self.broker)
        if self.evidence is None:
            raise PilotLimitError("account_changed")
        self.account = self.evidence[0]
        self.held = {s: p.quantity for s, p in self.account.positions.items() if p.quantity}
        self.cash = self.account.cash[self.currency]
        orders = {r.order.symbol for r in self.evidence[1].rows}
        self.symbols = sorted(self.limits.allowed_symbols | self.held.keys() | balances(self.state)[1].keys() | orders)
        self.last = self.closes(self.days[-2])
        self.quotes()
        self.value(self.now())
        self.status.update(holdings={s: str(n) for s, n in self.held.items()},
                           cash={k: str(v) for k, v in vars(self.cash).items()})

    def quotes(self):
        try:
            self.raw = self.broker.quotes(self.symbols)
        except Exception:
            self.raw = {}

    def value(self, now):
        self.observed, self.errors, self.prices = now, {}, {}
        for s in self.symbols:
            q = self.raw.get(s)
            if error := _quote_error(q, self.limits, now):
                if s in self.limits.allowed_symbols:
                    self.errors[s] = error if self.raw else "unavailable"
                if s in self.last:
                    self.prices[s] = self.last[s]
            else:
                self.prices[s] = q.bid
        self.observable = not self.errors.keys() & self.held.keys()
        self.status.update(last_read=now.isoformat(), values={s: str(n * self.prices[s]) for s, n in self.held.items()})

    def initialize(self):
        state, limits = self.state, self.approval
        cap, nav = limits.cap_record, limits.initial_nav_usd
        terms = dict(binding=vars(cap.binding), step=cap.step, nav=nav,
                     steps=[[step.cap_record.max_loss, step.max_daily_loss_usd, sorted(step.books or ())]
                            for step in (limits, limits.lower_limits) if step])
        if state.risk and state.risk.terms != terms:
            raise PilotLimitError("approval_changed")
        guard = _State(cap.step, cap.signed_at, cap.digest, cap.max_loss, state.risk and state.risk.max_loss_latched_at)
        opening = state.risk.trade_date if state.risk else state.since.astimezone(self.zone).date()
        self.days = sessions(self.day)
        while self.days[0] > opening:
            self.days = sessions(self.days[0])[:-1] + self.days
        if state.risk:
            state.risk.guard = guard.dump()
        else:
            first = next(d for d in self.days if d >= opening)
            state.signal = signal_state.fresh_start(first, limits, self.key).encode()
            state.risk = Risk(first, nav, nav, limits.max_daily_loss_usd, guard.dump(), schedule.initial(limits), terms)

    def book(self):
        state = self.state
        marks = {s: Mark(self.currency, self.last[s], self.prices[s]) for s in self.symbols if s in self.last}
        try:
            result, self.prior = _book(deepcopy(state), self.evidence, self.broker.capabilities, self.start,
                                        marks if self.observable else None)
        except (ValueError, KeyError):
            if not self.observable:
                raise PilotLimitError("unavailable") from None
            if not state.conflicts or state.conflicts[-1] != self.day:
                state.conflicts = (state.conflicts if state.conflicts[-1:] == [self.days[-2]] else []) + [self.day]
            own = {a.broker_id for a in state.attempts.values()}
            if (len(state.conflicts) > self.cfg.recovery_sessions
                    and not any(r.status == "working" and (r.id in own or r.tag in state.attempts) for r in self.evidence[1].rows)):
                self.state = _reopen(state, self.evidence, self.prices, self.currency, self.observed.astimezone(self.zone))
                self.status["notices"].append("opening_reset")
            self.save()
            raise PilotLimitError("incomplete_evidence") from None
        self.state = result.state
        self.state.conflicts.clear()
        self.status["broker_reconciliation"] = {"exact": "exact", "unexplained": "mismatch"}.get(result.status, "unknown")
        self.wait = result.reason if result.status == "waiting_for_broker" or self.state.share_gap else None
        self.exact = result.status == "exact"
        if result.status == "unexplained":
            self.status["notices"].append(result.reason)

    def roll(self):
        state, limits, c = self.state, self.limits, self.currency
        signal, risk = signal_state.SignalState.decode(state.signal), state.risk
        if signal.risk_tier != schedule.active(limits, risk).risk_tier:
            self.wait = self.wait or "approval_changed"  # Watch losses and cancel buys, but place nothing.
        self.pending = self.broker.capabilities.max_pending_fee * sum(f.fee is None for f in state.fills.values())
        if self.wait or not self.observable:
            self.limits, self.signal = schedule.active(limits, risk), signal
            return
        for day in self.days:
            if day <= risk.trade_date:
                continue
            prior = risk.trade_date
            basis = _close(state, prior, self.zone, c, self.cash.total, self.prior, self.closes(prior))
            risk = _history(risk, limits, basis, self.observed, close=True)
            risk = replace(risk, trade_date=day, day_start_nav_usd=basis.nav)
            if risk.daily_latched_on != day:
                risk = replace(risk, daily_latched_at=None, daily_latched_on=None)
            risk.history["previous_session"] = prior.isoformat()
            if day == self.day:
                risk = _observe(risk, limits, self.basis(risk), self.observed, c, self.pending, day)[0]
                h = risk.history
                if (day.month != prior.month and "breach" in h and h["step"] == 1 and not h["ended"]
                        and h["breach"]["day"] < day.isoformat() and self.now() < self.cutoff
                        and permits(limits, self.now(), reduction=False)):
                    risk = schedule.activate(risk, limits.lower_limits)
            equity = signal.hwm.equity_usd
            signal = signal_state.advance(signal, day, prior, day_start_nav_usd=basis.nav, flow=basis.pilot_flow,
                                          ending_equity_usd=float(basis.nav), key=self.key, history=risk.history,
                                          limits=schedule.active(limits, risk))
            if not basis.nav:  # Signal checkpoints require positive equity. Keep the last funded mark.
                signal = replace(signal, hwm=replace(signal.hwm, equity_usd=equity))
        self.limits, self.signal = schedule.active(limits, risk), signal
        state.risk, state.signal = risk, signal.encode()
        _fold(state, self.start, {m.id: m for m in self.evidence[-1].rows})

    def basis(self, risk):
        nav = self.cash.total + _value(self.held, self.prices)
        cash, held = balances(self.state)
        c = self.currency
        provisional = nav - cash.get(c, ZERO) - _value(held, self.prices)
        flow = self.state.flows.get(c, ZERO) + self.state.credits.get(c, ZERO) + provisional
        return _LossBasis(risk.day_start_nav_usd, "previous_session" not in risk.history,
                          flow - D(risk.history["flow"]), flow, nav, None)

    def snapshot(self):
        if not self.observable or self.state.share_gap:
            return None  # Shares that nobody explained yet can be a split.
        state, limits, now = self.state, self.limits, self.observed
        key = limits.cap_record.binding.account_key
        basis = self.basis(state.risk)
        risk, loss, self.loss = _observe(state.risk, self.approval, basis, now, self.currency, self.pending, self.day)
        own = {a.matched for a in state.attempts.values()}
        gross = sum((f.quantity * f.price for f in state.fills.values() if f.order_id in own and f.at >= self.start), ZERO)
        quotes = {s: PilotQuote(s, q.bid, q.ask, self.currency, q.source, q.at)
                  for s in sorted(limits.allowed_symbols - self.errors.keys()) for q in (self.raw[s],)}
        held = {s: D(whole) for s, n in self.held.items() if s in quotes and (whole := floor(n))}
        exposure = PilotExposureFacts(key, key, self.day, now, basis.nav, held, quotes, (), gross, True)
        deployed = _value(held, {s: limit_price(q) for s, q in quotes.items()})
        account = PilotAccountFacts(now, deployed, ZERO, loss.unrealized_pnl_since_start,
                                    {s: D(floor(p.sellable)) for s, p in self.account.positions.items()})
        facts = PilotRiskFacts(account, exposure, loss, (), now)
        state.risk = schedule.trend(risk, facts, limits)
        available = min(self.cash.total, self.cash.settled) - self.cash.frozen
        available -= limits.cash_reserve_usd + limits.fee_buffer_usd + self.pending
        outside = bool(self.held.keys() - quotes.keys())
        snapshot = PilotSnapshot(facts, self.cash.total, self.cash.settled, available, None, outside=outside)
        return automatic.sized(snapshot, limits, self.signal.funds)

    def describe(self):
        risk, orders = self.state.risk, self.state.orders
        attempts = [a for a in self.state.attempts.values() if not a.absent]
        self.today = [(a, orders[a.matched].status if a.matched in orders else a.answer)
                      for a in self.state.attempts.values() if a.at >= self.start and (not a.absent or a.answer == "rejected")]
        self.working = [a for a in attempts if a.broker_id in orders and orders[a.broker_id].status == "working"]
        pending = sum(a.matched not in orders or orders[a.matched].status == "unknown" for a in attempts)
        unknown = pending - sum(a.matched not in orders and a.broker_id is not None for a in attempts)
        total = sum(r.status == "working" for r in orders.values())
        self.status.update(working_orders=total, pilot_working_orders=len(self.working), unknown_attempts=unknown,
                           unresolved_attempts=pending + len(self.working), pending_reservations=pending + len(self.working),
                           orders=[dict(_public(a.order), status=status) for a, status in self.today])
        if risk:
            h, scaling = risk.history, self.state.signal["scaling"]
            self.locked = bool(risk.daily_latched_at or risk.max_loss_latched_at)
            self.expired = self.now() >= self.limits.cap_record.valid_until
            level = {"NORMAL": "NORMAL", "YELLOW": "L2", "PAUSE_NEW_MONEY": "L3", "NO_NEW_RISK": "L4"}
            self.status.update(daily_locked=bool(risk.daily_latched_at), cumulative_locked=bool(risk.max_loss_latched_at),
                               schedule=dict(h, date=h.get("previous_session"), drawdown=scaling["drawdown"],
                                             dd_eff_current=scaling["dd_eff_current"], book=(self.state.signal.get("book") or {}).get("choice"),
                                             level="L4" if self.locked or self.expired else level[scaling["action"]]))

    def child(self, symbol, side, targets):
        rows = [status for a, status in self.today if a.order.symbol == symbol]
        if len(rows) >= self.cfg.children or sum(r in {"cancelled", "rejected"} for r in rows) > self.cfg.reprices:
            return None
        return PilotChild(len(rows) + 1)

    def plan(self, snapshot):
        limits, risk, signal = self.limits, self.state.risk, self.signal
        if plan := automatic.mandatory(snapshot, limits, risk.history, self.child):
            return plan
        scaling = scaling_decision(signal.scaling)
        if not snapshot.sizing_nav or scaling.lambda_eff is None:
            return None
        cp = self.checkpoint
        weights = cp.read_weights(cp.signal_date, scaling, snapshot, limits.substitution_table, self.day)
        if not weights.is_valid:
            raise PilotLimitError("signal_unavailable")
        if not weights.rebalance:
            return None
        simple = build_v2_simplified_target_weights(spec=cp.spec, regime_risk_on=signal.regime_risk_on,
                                                    lambda_eff=scaling.lambda_eff)
        targets, eligible, proof = automatic.select_book(weights.full_target_weights, simple, snapshot, limits,
                                                         risk.history.get("trend_ended"), signal.book)
        self.signal = replace(signal, book=proof)
        self.state.signal = self.signal.encode()
        return automatic.monthly(snapshot, limits, scaling, targets, eligible and not self.locked and self.exact, self.child)

    def select(self, snapshot):
        plan = self.plan(snapshot)
        if not plan or not plan.orders:
            return None
        intent = plan.orders[0]
        if intent.side == "buy" and not self.state.tested and self.cfg.lane != "shadow":
            intent = replace(intent, quantity=1)
        return plan, intent

    def check(self, snapshot, plan, intent, now):
        limits, facts = self.limits, snapshot.risk
        reduction = intent.side == "sell"
        targets = evaluate_pilot_targets(targets=plan.targets, frozen_targets=plan.frozen_targets, is_valid=plan.is_valid,
                                         reason_codes=plan.reason_codes, zero_risk=plan.mandatory, target_id=limits.target_id,
                                         risk_tier=limits.risk_tier, limits=limits, now=now)
        # The planner works with whole shares. A buy must also leave room for the fractions.
        held = {s: D(ceil(n)) for s, n in self.held.items() if s in facts.exposure.quotes}
        exposure = facts.exposure if reduction else replace(facts.exposure, holdings=held)
        decision = evaluate_symbol_exposure(order=intent, facts=exposure, pending=(), limits=limits, now=now)
        if not targets.allowed or not decision.allowed:
            raise PilotLimitError((targets.reasons + decision.reasons)[0])
        if reduction:
            if not reducing_sell(intent, facts, ()):
                raise PilotLimitError("not_sellable")
        elif (self.locked or not self.exact or not self.loss.allowed or not schedule.allowed(self.state.risk, intent)
              or decision.notional_bound > snapshot.available_settled_cash_usd
              or facts.account.deployed_capital + decision.notional_bound > snapshot.sizing_nav):
            raise PilotLimitError("buy_blocked")
        return decision.notional_bound

    def final(self, cancel):
        if not cancel:
            self.quotes()
        self.sampled = self.now()
        if _read(self.state_before, self.broker) != self.evidence:
            self.status["broker_reconciliation"] = "unknown"
            raise PilotLimitError("account_changed")
        if self.journal.store.exists(self.journal.path(self.state.sequence + 1)):
            raise PilotLimitError("head_changed")
        if _controls(self.cfg, self.approval, self.stop) != self.batch:
            self.status["stop"] = None
            raise PilotLimitError("manual_stop")
        if evaluate_central_halt(self.halt(), now=self.now()).halted:
            raise PilotLimitError("central_halt")
        now = self.now()
        if not self.window.is_open_at(now) or not cancel and now >= self.cutoff:
            raise PilotLimitError("session_closed")
        if not cancel:
            self.confirm(now)
        _age(self.now(), self.reserved_at, 60, "reservation_expired")

    def authorize(self, intent, now):
        if not permits(self.limits, now, reduction=intent.side == "sell"):
            raise PilotLimitError("approval_expired")
        _age(now, self.sampled, self.limits.max_facts_age_seconds, "facts_age")

    def confirm(self, now):
        intent = self.intent
        self.authorize(intent, now)
        self.value(now)
        snapshot = self.snapshot()
        if self.observable:
            self.state.prices = {s: self.prices[s] for s in self.held}
        if self.errors:
            raise PilotLimitError(next(iter(self.errors.values())))
        q = self.raw[intent.symbol]
        mid = (q.ask + q.bid) / 2
        if abs(self.attempt.order.limit - mid) * 10000 > mid * self.limits.max_limit_deviation_bps:
            raise PilotLimitError("price_deviation")
        if self.state.risk != self.reserved_risk:
            raise PilotLimitError("risk_changed")
        bound = self.check(snapshot, self.selected, intent, now)
        current = self.select(snapshot)
        if (bound > self.attempt.bound or not current or current[0].targets != self.selected.targets
                or replace(current[1], limit_price=intent.limit_price) != intent
                or self.attempt.smoke and current[1].limit_price > intent.limit_price):
            raise PilotLimitError("order_changed")

    def dispatch(self, cancel=None):
        self.reserved_at = self.now()
        if cancel:
            cancel.cancel = "unknown"
        else:
            self.tag = uuid4().hex
            self.state.attempts[self.tag] = self.attempt
            self.reserved_risk = self.state.risk
        self.save()
        try:
            self.final(cancel)
        except Exception:
            # We know the broker write has not started. A crash leaves the claim in place.
            if cancel:
                cancel.cancel = None
            else:
                del self.state.attempts[self.tag]
            self.save()
            raise
        answer = self.broker.cancel(cancel.matched) if cancel else self.broker.submit(self.attempt.order, self.tag)
        if answer.status not in ("unknown", "accepted", "rejected"):
            raise ValueError
        if cancel:
            cancel.cancel = answer.status
        else:
            self.attempt.answer, self.attempt.broker_id = answer.status, answer.id
        self.save()
        return ("cancel_" if cancel else "order_") + answer.status

    def tend(self, now):
        a = self.working[0]
        row = self.state.orders[a.matched]
        urgent = a.order.side == "buy" and (self.locked or self.expired or self.wait == "approval_changed"
                                             or not schedule.allowed(self.state.risk, a.order))
        if (self.cfg.lane != "shadow" and a.cancel != "accepted" and row.filled < row.order.quantity
                and (urgent or now >= self.cutoff or now - row.at >= timedelta(minutes=self.cfg.cancel_minutes))):
            return self.dispatch(a)
        return "working"

    def choose(self, snapshot):
        previous = self.state.signal
        if self.signal.initial_build == "pending":
            same_month = self.days[-2].month == self.day.month
            self.signal = replace(self.signal, initial_build=self.day.isoformat() if same_month else None)
            self.state.signal = self.signal.encode()
        self.checkpoint = Checkpoint(self.signal, self.key)
        selected = self.select(snapshot)
        if previous != self.state.signal:
            self.save()
        return selected

    def act(self, snapshot):
        cfg, caps, now = self.cfg, self.broker.capabilities, self.now()
        if cfg.lane != "shadow" and (not self.batch or cfg.lane not in ("paper", "live")
                                     or caps.simulated_account is not (cfg.lane == "paper")):
            return "manual_stop"
        if self.working:
            return self.tend(now)
        if self.wait or self.errors:
            return self.wait or next(iter(self.errors.values()))
        if now >= self.cutoff:
            return "window_closed"
        if not (selected := self.choose(snapshot)):
            return "no_order"
        self.selected, intent = selected
        order = Order(intent.symbol, intent.side, D(intent.quantity), D(str(intent.limit_price)), intent.order_type)
        if order.kind not in caps.order_kinds or order.quantity % caps.quantity_step:
            return "unsupported_order"
        now = self.now()
        self.authorize(intent, now)
        bound = self.check(snapshot, *selected, now)
        if cfg.lane == "shadow":
            self.state.intended = order
            self.save()
            self.status["intended"] = _public(order)
            return "shadow"
        self.intent = intent
        self.attempt = Attempt(self.now(), order, smoke=intent.side == "buy" and not self.state.tested, bound=bound)
        return self.dispatch()

    def execute(self):
        cfg = self.cfg
        self.batch = None if cfg.lane == "shadow" else _controls(cfg, self.limits, self.stop)
        self.status["stop"] = vars(self.batch[0]).copy() if self.batch else None
        self.state_before = self.state = self.journal.head()
        self.window = SessionGuardedExecutionPort(self.broker, now=self.now, calendar_name=cfg.calendar,
                                                  timezone_name=cfg.timezone).require_open_now()
        if self.window.market_open.astimezone(self.zone).date() != self.day:
            return "session_closed"
        self.cutoff = self.window.market_close - timedelta(minutes=cfg.cutoff_minutes)
        self.initialize()
        self.read()
        self.book()
        self.roll()
        snapshot = self.snapshot()
        self.state.intended = None
        self.save()
        self.describe()
        if self.status["working_orders"] > len(self.working):
            self.status["notices"].append("manual_order_open")
        return self.act(snapshot)


def run(journal: Journal, broker: Broker, limits: PilotExecutionLimits, settings: Settings, *,
        now: Callable[[], datetime], closes: Callable[[date], Amounts], history_key: str,
        read_stop: Callable[[], Stop], read_halt: Callable[[], object]) -> dict:
    """Run once with protected, parsed two-step limits and a private account journal."""
    call = _Call(journal, broker, limits, settings, now, closes, history_key, read_stop, read_halt)
    try:
        reason = call.execute()
    except PilotLimitError as exc:
        reason = exc.code
    except SessionGuardRejected:
        reason = "session_closed"
    except Exception:
        reason = "unavailable"
    if reason == "head_changed":
        return dict(state="blocked", reason=reason, lane=settings.lane)
    if hasattr(call, "state"):
        call.describe()
    result = call.status
    if reason == "manual_stop":
        state = reason
    elif result.get("schedule", {}).get("ended"):
        state = "maximum_loss"
    elif getattr(call, "expired", False):
        state = "approval_expired"
    elif reason in {"unavailable", "account_changed", "incomplete_evidence", "cancel_unknown", "order_unknown"}:
        state = "waiting_for_broker"
        result["notices"].append(reason)
    else:
        state = "ready" if reason in {"no_order", "working", "shadow", "cancel_accepted", "order_accepted"} else "blocked"
    return dict(result, reason=reason, state=state)
