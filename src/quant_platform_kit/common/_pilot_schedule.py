"""Irreversible loss history inside the account guard CAS."""

from dataclasses import replace
from decimal import Decimal, Inexact, localcontext

from ..risk.pilot_execution_limits import PilotLimitError, _age, _checked_ask
from ..risk.pilot_live_cap import _parse_state
from ..risk.v2_policy import load_v2_policy


def initial(limits):
    if not limits.lower_limits:
        return None
    cfg = load_v2_policy().capital_scaling_config(limits.risk_tier)
    return dict(step=1, index="1", peak="1", flow="0", budget=str(cfg.dd_eff(float(limits.initial_nav_usd))),
                floor=str(-limits.cap_record.max_loss), ended=False)


def active(limits, state):
    return limits.lower_limits if state and state.history and state.history["step"] == 2 else limits


def pnl(basis, initial_nav):
    values = []
    if basis.nav is not None and basis.pilot_flow is not None:
        values.append(basis.nav - initial_nav - basis.pilot_flow)
    if basis.pnl is not None:
        values.append(basis.pnl)
    return min(values, default=None)


def observe(state, limits, basis, day, now, *, close=False):
    if not state.history or basis is None:
        return state
    with localcontext() as ctx:
        ctx.traps[Inexact] = False
        h = state.history.copy()
        if close:
            _close(h, state, limits, basis)
        value = pnl(basis, state.initial_nav_usd)
        if value is None:
            return state
        index, peak, budget = (Decimal(h[k]) for k in ("index", "peak", "budget"))
        if not close and day == state.trade_date:
            index *= (state.initial_nav_usd + Decimal(h["flow"]) + value) / state.day_start_nav_usd
        _first_breach(state, limits, h, day, index, peak, budget, value, close)
        if "breach" in h:
            trigger = Decimal(h["lower_peak"]) * (1 - Decimal(h["lower_budget"]))
            if value <= Decimal(h["floor"]) or close and index <= trigger:
                h["ended"] = True
            if (h["step"] == 1 or h["ended"]) and not state.max_loss_latched_at:
                state = replace(state, guard=replace(_parse_state(state.guard), latched_at=now).dump())
        return replace(state, history=h)


def _first_breach(state, limits, h, day, index, peak, budget, value, close):
    if "breach" not in h and (value <= Decimal(h["floor"]) or close and index <= peak * (1 - budget)):
        reason = "loss" if value <= Decimal(h["floor"]) else "drawdown"
        h["breach"] = dict(day=day.isoformat(), reason=reason, pnl=str(value), index=str(index), budget=str(budget))
        h["floor"] = str(max(value, -limits.cap_record.max_loss) - limits.lower_limits.cap_record.max_loss)
        h["lower_peak"] = str(max(index, peak * (1 - budget)))
        h["lower_budget"] = str(min(budget, _budget(state, limits.lower_limits, h)))


def _budget(state, limits, h):
    cfg = load_v2_policy().capital_scaling_config(limits.risk_tier)
    return Decimal(str(cfg.dd_eff(max(1., float(state.initial_nav_usd + Decimal(h["flow"]))))))


def _close(h, state, limits, basis):
    change = basis.pilot_flow - Decimal(h["flow"])
    index = Decimal(h["index"]) * (basis.nav - change) / state.day_start_nav_usd
    if index <= 0:
        raise ValueError("invalid close")
    h.update(index=str(index), flow=str(basis.pilot_flow))
    for prefix, terms in (("", limits), ("lower_", limits.lower_limits)):
        if prefix + "peak" not in h:
            continue
        peak = Decimal(h[prefix + "peak"])
        budget = _budget(state, terms, h)
        if index <= peak:
            budget = min(budget, Decimal(h[prefix + "budget"]))
        h[prefix + "peak"] = str(max(index, peak))
        h[prefix + "budget"] = str(budget)


def loss_threshold(state, default):
    if state and state.history:
        return Decimal(state.history["floor"])
    return -default


def reached(state, basis, initial_nav, floor, cumulative):
    if state and state.history:
        value = pnl(basis, initial_nav)
        return value is not None and value <= floor
    return cumulative is not None and cumulative >= -floor


def trend(state, facts, limits):
    if not (state.history and state.trade_date == facts.exposure.trade_date and limits.trend and facts.exposure.holdings.get("DBMF")):
        return state
    quote = facts.exposure.quotes.get("DBMF")
    try:
        _checked_ask(quote, "DBMF")
        _age(facts.exposure.observed_at, quote.as_of, limits.max_quote_age_seconds, "PILOT_QUOTE_INVALID")
    except PilotLimitError:
        return state
    if quote.source not in limits.allowed_quote_sources:
        return state
    h = state.history.copy()
    unit = quote.bid * Decimal(h.get("units", "1")) + Decimal(h.get("income", "0"))
    peak = max(unit, Decimal(h.get("trend_peak", "0")))
    h["trend_peak"] = str(peak)
    if unit <= peak * Decimal(".75"):
        h["trend_ended"] = True
    return replace(state, history=h)
