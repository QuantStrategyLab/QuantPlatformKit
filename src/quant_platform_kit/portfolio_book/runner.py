"""One scheduled observation and at most one broker write."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

import quant_platform_kit.common._pilot_schedule as schedule
from quant_platform_kit.common._pilot_cap_shared import PilotAccountFacts
from quant_platform_kit.common._pilot_loss_basis import _LossBasis
from quant_platform_kit.common._pilot_loss_lock import _DAILY, reducing_sell
from quant_platform_kit.common.pilot_reservations import PilotRiskFacts
from quant_platform_kit.common.runtime_control_client import fetch_runtime_control_config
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
from .reconciliation import ZERO, Mark, _add, _book, _fold, _read, _trade, balances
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
            console = fetch_runtime_control_config(platform=binding.broker, account=binding.account_key)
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


def _reopen(state, account, prices, currency, now):
    cash, positions = balances(state)
    actual = {s: p.quantity for s, p in account.positions.items() if p.quantity}
    money = {c: row.total for c, row in account.cash.items()}
    difference = _value(actual, prices) - _value(positions, prices)
    difference += money[currency] - cash.get(currency, ZERO)
    _add(state.credits if difference > 0 else state.losses, currency, abs(difference))
    return State(now + timedelta(microseconds=1), money, actual, sequence=state.sequence,
                 risk=state.risk, signal=state.signal, tested=state.tested, flows=state.flows,
                 income=state.income, fees=state.fees, credits=state.credits, losses=state.losses,
                 adjusted=now.date(), reopened=now)


def _close(state, day, zone, currency, cash, held, flow, prices):
    """Undo later postings before folding the journal at the session boundary."""
    money, positions = {currency: cash}, held.copy()
    for row in state.movements.values():
        if row.currency == currency and row.at.astimezone(zone).date() > day:
            money[currency] -= row.amount
            if row.kind in {"deposit", "withdrawal", "conversion"}:
                flow -= row.amount
    for fill in state.fills.values():
        if fill.at.astimezone(zone).date() > day:
            _trade(state, replace(fill, quantity=-fill.quantity, fee=-(fill.fee or ZERO)), money, positions)
    nav = money.get(currency, ZERO) + _value(positions, prices(day))
    return _LossBasis(None, None, None, flow, nav, None)


def _observe(risk, limits, basis, now, currency):
    risk = schedule.observe(risk, limits, basis, risk.trade_date, now)
    active = schedule.active(limits, risk)
    loss = PilotLossFacts(active.cap_record.binding.account_key, currency, now, basis.first_day, basis.start,
                          basis.nav, basis.day_flow, basis.pilot_flow, ZERO, schedule.pnl(basis, risk.initial_nav_usd),
                          ZERO, active.fee_buffer_usd, True)
    decision = evaluate_pilot_losses(facts=loss, limits=active, now=now, floor=D(risk.history["floor"]))
    if _DAILY in decision.reasons and not risk.daily_latched_at:
        risk = replace(risk, daily_latched_at=now, daily_latched_on=risk.trade_date)
    return risk, loss, decision


class _Call:
    def __init__(self, journal, broker, limits, cfg, now, closes, key, stop, halt):
        self.journal, self.broker, self.approval, self.cfg = journal, broker, limits, cfg
        self.limits = limits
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
        self.symbols = sorted(self.limits.allowed_symbols | self.held.keys() | balances(self.state)[1].keys())
        self.last = self.closes(sessions(self.day)[-2])
        self.quotes()
        self.validate_quotes(self.observed)
        self.status.update(last_read=self.observed.isoformat(), holdings={s: str(n) for s, n in self.held.items()},
                           values={s: str(n * self.prices[s]) for s, n in self.held.items()},
                           cash={k: str(v) for k, v in vars(self.cash).items()})

    def quotes(self):
        self.raw = self.broker.quotes(self.symbols)
        self.observed = self.now()
        # Holdings outside the approval are only valued. Their quotes must never stop the book.
        self.prices = {s: self.raw[s].bid if s in self.limits.allowed_symbols or s in self.raw and self.raw[s].bid > 0
                       else self.last[s] for s in self.symbols}

    def book(self):
        state, days = self.state, sessions(self.day)
        marks = {s: Mark(self.currency, self.last[s], self.prices[s]) for s in self.symbols if s in self.last}
        try:
            result, self.prior = _book(deepcopy(state), self.evidence, self.broker.capabilities, self.start, marks)
        except (ValueError, KeyError):
            if not state.conflicts or state.conflicts[-1] != self.day:
                state.conflicts = (state.conflicts if state.conflicts[-1:] == [days[-2]] else []) + [self.day]
            own = {key for a in state.attempts.values() for key in (a.broker_id, a.matched)}
            if (len(state.conflicts) > self.cfg.recovery_sessions
                    and not any(r.status == "working" and r.id in own for r in self.evidence[1].rows)):
                self.state = _reopen(state, self.account, self.prices, self.currency, self.observed.astimezone(self.zone))
                self.status["notices"].append("opening_reset")
            self.save()
            raise PilotLimitError("incomplete_evidence") from None
        self.state = result.state
        self.state.conflicts.clear()
        self.status["broker_reconciliation"] = {"exact": "exact", "unexplained": "mismatch"}.get(result.status, "unknown")
        self.wait = result.status == "waiting_for_broker"
        self.exact = result.status == "exact"
        if result.status == "unexplained":
            self.status["notices"].append(result.reason)

    def roll(self):
        state, limits, c = self.state, self.limits, self.currency
        cap, nav = limits.cap_record, limits.initial_nav_usd
        if state.risk is None:
            guard = _State(cap.step, cap.signed_at, cap.digest, cap.max_loss, None).dump()
            state.signal = signal_state.fresh_start(self.day, limits, self.key).encode()
            state.risk = Risk(self.day, nav, nav, limits.max_daily_loss_usd, guard, schedule.initial(limits))
        signal, risk = signal_state.SignalState.decode(state.signal), state.risk
        credit = state.credits.get(c, ZERO) + (max(ZERO, state.gaps[c].amount) if c in state.gaps else ZERO)
        self.flow = state.flows.get(c, ZERO) + credit
        held, flows = self.prior
        for day in sessions(self.day):
            if day <= risk.trade_date:
                continue
            prior = risk.trade_date
            basis = _close(state, prior, self.zone, c, self.cash.total, held, flows.get(c, ZERO) + credit, self.closes)
            risk = schedule.observe(risk, limits, basis, prior, self.observed, close=True)
            risk = replace(risk, trade_date=day, day_start_nav_usd=basis.nav, daily_latched_at=None, daily_latched_on=None)
            risk.history["previous_session"] = prior.isoformat()
            if day == self.day:
                risk = _observe(risk, limits, self.basis(risk), self.observed, c)[0]
                h = risk.history
                if (day.month != prior.month and "breach" in h and h["step"] == 1 and not h["ended"]
                        and not self.wait and h["breach"]["day"] < day.isoformat() and self.now() < self.cutoff
                        and permits(limits, self.now(), reduction=False)):
                    risk = schedule.activate(risk, limits.lower_limits)
            signal = signal_state.advance(signal, day, prior, day_start_nav_usd=basis.nav, flow=basis.pilot_flow,
                                          ending_equity_usd=float(basis.nav), key=self.key, history=risk.history,
                                          limits=schedule.active(limits, risk))
        self.limits = schedule.active(limits, risk)
        state.risk, state.signal = risk, signal.encode()
        self.signal = signal
        _fold(state, self.start, {m.id: m for m in self.evidence[-1].rows})

    def basis(self, risk):
        nav = self.cash.total + _value(self.held, self.prices)
        return _LossBasis(risk.day_start_nav_usd, "previous_session" not in risk.history,
                          self.flow - D(risk.history["flow"]), self.flow, nav, None)

    def snapshot(self):
        state, limits, now = self.state, self.limits, self.observed
        key = limits.cap_record.binding.account_key
        basis = self.basis(state.risk)
        risk, loss, self.loss = _observe(state.risk, self.approval, basis, now, self.currency)
        own = {a.matched for a in state.attempts.values()}
        gross = sum((f.quantity * f.price for f in state.fills.values() if f.order_id in own and f.at >= self.start), ZERO)
        quotes = {s: PilotQuote(s, q.bid, q.ask, self.currency, q.source, q.at)
                  for s in sorted(limits.allowed_symbols) for q in (self.raw[s],)}
        held = {s: n for s, n in self.held.items() if s in quotes}
        exposure = PilotExposureFacts(key, key, self.day, now, basis.nav, held, quotes, (), gross, True)
        deployed = _value(held, {s: limit_price(q) for s, q in quotes.items()})
        account = PilotAccountFacts(now, deployed, ZERO, loss.unrealized_pnl_since_start,
                                    {s: p.sellable for s, p in self.account.positions.items()})
        facts = PilotRiskFacts(account, exposure, loss, (), now)
        state.risk = schedule.trend(risk, facts, limits)
        available = min(self.cash.total, self.cash.settled) - self.cash.frozen
        available -= limits.cash_reserve_usd + limits.fee_buffer_usd
        snapshot = PilotSnapshot(facts, self.cash.total, self.cash.settled, available, None, outside=held != self.held)
        return automatic.sized(snapshot, limits, self.signal.funds)

    def describe(self):
        risk, orders = self.state.risk, self.state.orders
        attempts = [a for a in self.state.attempts.values() if not a.absent]
        self.today = [(a, orders[a.matched].status if a.matched in orders else a.answer)
                      for a in self.state.attempts.values() if a.at >= self.start and (not a.absent or a.answer == "rejected")]
        self.working = [a for a in attempts if a.matched in orders and orders[a.matched].status == "working"]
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
        _age(now, self.sampled, limits.max_facts_age_seconds, "facts_age")
        if not permits(limits, now, reduction=reduction):
            raise PilotLimitError("approval_expired")
        targets = evaluate_pilot_targets(targets=plan.targets, frozen_targets=plan.frozen_targets, is_valid=plan.is_valid,
                                         reason_codes=plan.reason_codes, zero_risk=plan.mandatory, target_id=limits.target_id,
                                         risk_tier=limits.risk_tier, limits=limits, now=now)
        decision = evaluate_symbol_exposure(order=intent, facts=facts.exposure, pending=(), limits=limits, now=now)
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
        self.sampled = self.now()
        if _read(self.state_before, self.broker) != self.evidence:
            self.status["broker_reconciliation"] = "unknown"
            raise PilotLimitError("account_changed")
        if not cancel:
            self.quotes()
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
        # Contiguous create-only steps make one successor probe sufficient.
        if self.journal.store.exists(self.journal.path(self.state.sequence + 1)):
            raise PilotLimitError("head_changed")

    def validate_quotes(self, now):
        limits = self.limits
        for symbol in limits.allowed_symbols:
            q = self.raw[symbol]
            _age(now, q.at, limits.max_quote_age_seconds, "quote_age")
            if q.halted or q.source not in limits.allowed_quote_sources or not 0 < q.bid <= q.ask:
                raise PilotLimitError("quote_invalid")
            if (q.ask - q.bid) * 10000 > (q.ask + q.bid) * limits.max_half_spread_bps:
                raise PilotLimitError("spread")

    def confirm(self, now):
        limits, intent = self.limits, self.intent
        self.validate_quotes(now)
        q = self.raw[intent.symbol]
        mid = (q.ask + q.bid) / 2
        if abs(self.attempt.order.limit - mid) * 10000 > mid * limits.max_limit_deviation_bps:
            raise PilotLimitError("price_deviation")
        snapshot = self.snapshot()
        if self.state.risk != self.reserved_risk:
            raise PilotLimitError("risk_changed")
        bound = self.check(snapshot, self.selected, intent, now)
        current = self.select(snapshot)
        if (bound > self.attempt.bound or not current or current[0].targets != self.selected.targets
                or replace(current[1], limit_price=intent.limit_price) != intent
                or self.attempt.smoke and current[1].limit_price > intent.limit_price):
            raise PilotLimitError("order_changed")

    def dispatch(self, cancel=None):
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

    def act(self, snapshot):
        cfg, caps, now = self.cfg, self.broker.capabilities, self.now()
        if cfg.lane != "shadow" and (not self.batch or cfg.lane not in ("paper", "live")
                                     or caps.simulated_account is not (cfg.lane == "paper")):
            return "manual_stop"
        if self.working:
            a = self.working[0]
            row = self.state.orders[a.matched]
            urgent = a.order.side == "buy" and (self.locked or self.expired or not schedule.allowed(self.state.risk, a.order))
            if (cfg.lane != "shadow" and a.cancel != "accepted" and row.filled < row.order.quantity
                    and (urgent or now >= self.cutoff or now - row.at >= timedelta(minutes=cfg.cancel_minutes))):
                return self.dispatch(a)
            return "working"
        # The cash and shares of a manual order are frozen by the broker, so it does not hold up the book.
        if now >= self.cutoff:
            return "window_closed"
        previous = self.state.signal
        if self.signal.initial_build == "pending":
            build = self.day.isoformat() if sessions(self.day)[-2].month == self.day.month else None
            self.signal = replace(self.signal, initial_build=build)
            self.state.signal = self.signal.encode()
        self.checkpoint = Checkpoint(self.signal, self.key)
        selected = self.select(snapshot)
        if previous != self.state.signal:
            self.save()
        if not selected:
            return "no_order"
        self.selected, intent = selected
        order = Order(intent.symbol, intent.side, D(intent.quantity), D(str(intent.limit_price)), intent.order_type)
        if order.kind not in caps.order_kinds or order.quantity % caps.quantity_step:
            return "unsupported_order"
        bound = self.check(snapshot, *selected, self.now())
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
        self.read()
        self.book()
        self.roll()
        snapshot = self.snapshot()
        self.state.intended = None
        self.save()
        self.describe()
        if self.status["working_orders"] > len(self.working):
            self.status["notices"].append("manual_order_open")
        return "order_unknown" if self.wait else self.act(snapshot)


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
