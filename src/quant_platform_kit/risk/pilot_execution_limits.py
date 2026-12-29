"""Pure Stage A limits. A passing check grants no execution authority.

Use the pinned policy and cap record, never strategy or request overrides.
The caller verifies provenance, account identity, trading session, complete
broker-day coverage and quote sources before supplying these facts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Context, Decimal, Inexact, ROUND_CEILING, localcontext
import json
from types import MappingProxyType

from quant_platform_kit.common.jsonio import _reject_duplicate_keys, _reject_non_finite_constant
from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.risk._pilot_execution_universe import (
    parse_execution_universe,
    parse_substitution_table,
    substitution_digest as substitution_digest,
)
from quant_platform_kit.risk.capital_scaling import LAMBDA_STEPS
from quant_platform_kit.risk.pilot_live_cap import (
    MAX_LOSS_REACHED,
    PilotCapBinding,
    PilotCapRecord,
    _money,
    _timestamp,
    exact_decimal,
)
from quant_platform_kit.risk.v2_policy import LOSS_LIMIT_BUDGETS, V2PolicySpec

_APPROVAL = "PILOT_APPROVAL_INVALID"
_FACTS = "PILOT_FACTS_INCOMPLETE"
_SYMBOL = "PILOT_SYMBOL_NOT_ALLOWED"
_RECONCILE = "PILOT_RECONCILIATION_REQUIRED"
_POSITION = "PILOT_POSITION_LIMIT"
_TARGET = "PILOT_TARGET_INVALID"
_QUOTE = "PILOT_QUOTE_INVALID"
_ORDER = "ORDER_INVALID"
_UNBOUNDED = "PILOT_NOTIONAL_UNBOUNDED"
_CENT = Decimal("0.01")
_CONTEXT = Context(prec=60)
_CONTEXT.traps[Inexact] = True


class PilotLimitError(ValueError):
    """Non-sensitive refusal code for a failed parse or notional calculation."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class LimitDecision:
    reasons: tuple[str, ...]
    notional_bound: Decimal | None = None
    projected_turnover_usd: Decimal | None = None
    daily_loss_usd: Decimal | None = None
    pilot_loss_usd: Decimal | None = None

    @property
    def allowed(self) -> bool:
        return not self.reasons


@dataclass(frozen=True)
class PilotExecutionLimits:
    """Created by parse_pilot_execution_limits from the protected document."""

    cap_record: PilotCapRecord
    strategy_version: str
    target_id: str
    approval_id: str
    risk_tier: str
    lambda_ref: Decimal
    initial_nav_usd: Decimal
    max_order_notional_usd: Decimal
    max_daily_turnover_usd: Decimal
    max_daily_loss_usd: Decimal
    pnl_tolerance_usd: Decimal
    allowed_symbols: frozenset[str]
    substitution_table: Mapping[str, str]
    substitution_digest: str
    execution_universe: Mapping[str, Mapping[str, str | int]]
    max_position_usd_by_symbol: Mapping[str, Decimal]
    nominal_caps: Mapping[str, Decimal]
    product_leverage_factors: Mapping[str, int]
    total_nominal_exposure_cap: Decimal
    total_effective_exposure_cap: Decimal
    max_positions: int
    cash_reserve_usd: Decimal
    fee_buffer_usd: Decimal
    no_trade_band_bps: Decimal
    max_half_spread_bps: Decimal
    max_limit_deviation_bps: Decimal
    max_quote_age_seconds: Decimal
    max_clock_skew_seconds: Decimal
    max_clock_rtt_ms: Decimal
    max_facts_age_seconds: Decimal
    max_fuse_age_seconds: Decimal
    daily_loss_recovery: str
    max_loss_reapproval: str
    stop_recovery: str
    allowed_quote_sources: frozenset[str]
    fuse_source: str
    calendar_version: str
    risk_acceptance_ids: frozenset[str]
    trend: Mapping[str, str | int] | None = None
    books: frozenset[str] | None = None
    lower_limits: PilotExecutionLimits | None = None

    def _loss_floor(self, floor):
        return floor if self.books and floor is not None else -self.cap_record.max_loss


_LOWEST = ("CAPITAL_PRESERVATION", "LOSS_LIMIT_15")  # second step of a named tier, of a loss limit


def _valid_trend(value: object, tier: str) -> bool:
    if not isinstance(value, Mapping):
        return False
    floor = value.get("shy_floor_bps")
    floors = (1500, 1000) if tier in LOSS_LIMIT_BUDGETS else (1500,)
    if type(floor) is not int or floor not in floors:
        return False
    terms = {"symbol": "DBMF", "base_bps": 1000, "max_bps": 1000, "shy_floor_bps": floor}
    return value == terms and all(type(value[k]) is type(v) for k, v in terms.items())


def _require(condition: bool, code: str = _APPROVAL) -> None:
    if not condition:
        raise PilotLimitError(code)


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() == value


def _names(values: list[str], *, allow_empty: bool = False) -> frozenset[str]:
    _require(isinstance(values, list) and (allow_empty or bool(values)))
    _require(all(map(_text, values)) and len(set(values)) == len(values))
    return frozenset(values)


def _positive(value: object) -> Decimal:
    number = exact_decimal(value, "number")
    _require(number > 0, _FACTS)
    return number


def _nonnegative(value: object) -> Decimal:
    number = exact_decimal(value, "number")
    _require(number >= 0, _FACTS)
    return number


def _valid_at(record: PilotCapRecord, now: datetime) -> bool:
    return isinstance(now, datetime) and now.utcoffset() is not None and record.signed_at <= now < record.valid_until


def permits(limits: PilotExecutionLimits, now: datetime, *, reduction: bool) -> bool:
    cap = limits.cap_record
    return _valid_at(cap, now) or bool(reduction and cap.lower and cap.signed_at <= now)


def _lower(data, cap, binding, spec, now):
    if not cap.lower:
        _require("lower_limits" not in data and "books" not in data)
        return
    books = data["books"] = _names(data["books"])
    _require(books in ({"full"}, {"full", "simplified"}))
    if cap.step == 2:
        _require("lower_limits" not in data and data["risk_tier"] in _LOWEST)
        return
    raw = data.pop("lower_limits")
    lowest = _LOWEST[data["risk_tier"] in LOSS_LIMIT_BUDGETS]
    _require(data["risk_tier"] != _LOWEST[0] and isinstance(raw, dict) and raw.get("risk_tier") == lowest)
    second = replace(cap, step=2, max_capital=cap.lower[0], max_loss=cap.lower[1])
    data["lower_limits"] = _parse_limits(raw, binding, second, spec, now)


def parse_pilot_execution_limits(
    raw: str, *, binding: PilotCapBinding, cap_record: PilotCapRecord,
    spec: V2PolicySpec, now: datetime,
) -> PilotExecutionLimits:
    """Bind to the already verified cap record. USD fields use fixed-point strings.

    Recovery and evidence references are resolved by the protected runtime.
    Unknown fields (including overrides for policy controls) are rejected.
    """
    try:
        _require(isinstance(raw, str) and isinstance(spec, V2PolicySpec))
        spec.require_frozen()
        data = json.loads(
            raw, parse_float=Decimal, object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite_constant,
        )
        _require(cap_record.step == 1 or cap_record.lower is None)
        return _parse_limits(data, binding, cap_record, spec, now)
    except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError, AttributeError):
        raise PilotLimitError(_APPROVAL) from None


def _products(data, spec, capital):
    symbols = data["allowed_symbols"] = _names(data["allowed_symbols"])
    if "trend" in data:
        _require(_valid_trend(data["trend"], data["risk_tier"]) and {"DBMF", "SHY"} <= symbols)
        data["trend"] = MappingProxyType(data["trend"])
    table = data["substitution_table"] = parse_substitution_table(
        data["substitution_table"], data["substitution_digest"], spec, trend="trend" in data,
    )
    data["execution_universe"] = parse_execution_universe(data["execution_universe"], symbols, table)
    if "trend" in data:
        _require(len({pin["con_id"] for pin in data["execution_universe"].values()}) == len(symbols))
    symbol_maps = ("max_position_usd_by_symbol", "nominal_caps", "product_leverage_factors")
    for key in symbol_maps:
        _require(isinstance(data[key], dict) and data[key].keys() == symbols)
    for symbol in symbols:
        amount = _money(data["max_position_usd_by_symbol"][symbol], symbol)
        weight = _positive(data["nominal_caps"][symbol])
        factor = data["product_leverage_factors"][symbol]
        _require(0 < amount <= capital and weight <= 1)
        _require(type(factor) is int and factor >= (2 if symbol == "QLD" else 1))
        data["max_position_usd_by_symbol"][symbol] = amount
        data["nominal_caps"][symbol] = weight
    for key in symbol_maps:
        data[key] = MappingProxyType(data[key])
    _require(type(data["max_positions"]) is int and data["max_positions"] > 0)


def _lambda_ref(spec: V2PolicySpec, tier: str) -> Decimal:
    budget = spec.capital_scaling_config(tier).dd_budget
    index = spec.lambda_curve.select(budget)
    _require(index is not None)
    with localcontext(_CONTEXT):
        return Decimal(index) / LAMBDA_STEPS


def _identity(data, binding, cap_record, spec):
    _require(data.pop("schema_version") == "pilot-execution-limits.v1")
    _require(data.pop("stage") == "A" and data["strategy_version"] == spec.spec["spec_version"])
    for key in ("strategy_id", "broker", "account_key", "spec_digest"):
        _require(_text(data[key]) and data.pop(key) == getattr(binding, key))
    _require(data.pop("cap_record_digest") == cap_record.digest)
    _require(type(data["current_step"]) is int and data.pop("current_step") == cap_record.step)
    for key in ("signed_at", "valid_until"):
        _require(_timestamp(data.pop(key), key) == getattr(cap_record, key))
    for key in (
        "approval_id", "target_id", "risk_tier", "daily_loss_recovery",
        "max_loss_reapproval", "stop_recovery", "fuse_source", "calendar_version",
    ):
        _require(_text(data[key]))
    data["lambda_ref"] = _positive(data["lambda_ref"])
    _require(data["lambda_ref"] == _lambda_ref(spec, data["risk_tier"]))


def _parse_limits(data, binding, cap_record, spec, now):
    try:
        _require(isinstance(data, dict) and isinstance(cap_record, PilotCapRecord))
        _lower(data, cap_record, binding, spec, now)
        _require(isinstance(binding, PilotCapBinding) and binding == cap_record.binding)
        _require(binding.spec_digest == spec.spec_digest and cap_record.signed_at <= now)
        _require(cap_record.lower is not None or _valid_at(cap_record, now))
        capital = _positive(cap_record.max_capital)
        _positive(cap_record.max_loss)
        _identity(data, binding, cap_record, spec)
        _products(data, spec, capital)
        for key in ("initial_nav_usd", "max_order_notional_usd", "max_daily_turnover_usd", "max_daily_loss_usd"):
            data[key] = _positive(_money(data[key], key))
        _require((cap_record.lower or data["initial_nav_usd"] <= capital) and data["max_order_notional_usd"] <= capital)
        for key in ("cash_reserve_usd", "fee_buffer_usd", "pnl_tolerance_usd"):
            data[key] = _money(data[key], key)
        for key in (
            "total_nominal_exposure_cap", "total_effective_exposure_cap",
            "max_quote_age_seconds", "max_clock_rtt_ms", "max_facts_age_seconds", "max_fuse_age_seconds",
        ):
            data[key] = _positive(data[key])
        _require(data["total_nominal_exposure_cap"] <= 1)
        for key in ("no_trade_band_bps", "max_half_spread_bps", "max_limit_deviation_bps", "max_clock_skew_seconds"):
            data[key] = _nonnegative(data[key])
        data["allowed_quote_sources"] = _names(data["allowed_quote_sources"])
        data["risk_acceptance_ids"] = _names(data["risk_acceptance_ids"], allow_empty=True)
        limits = PilotExecutionLimits(cap_record=cap_record, **data)
        if limits.lower_limits:
            _validate_lower(limits, limits.lower_limits)
        return limits
    except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
        raise PilotLimitError(_APPROVAL) from None


def _validate_lower(first, second):
    changes = {"cap_record", "lower_limits", "risk_tier", "lambda_ref", "books"}
    maps = {"max_position_usd_by_symbol", "nominal_caps"}
    ceilings = {"max_order_notional_usd", "max_daily_turnover_usd", "max_daily_loss_usd",
                "max_positions", "total_nominal_exposure_cap", "total_effective_exposure_cap"}
    for key, value in vars(first).items():
        other = getattr(second, key)
        if key in maps:
            _require(all(other[k] <= v for k, v in value.items()))
        elif key in ceilings:
            _require(other <= value)
        elif key not in changes:
            _require(other == value)


def evaluate_pilot_targets(
    *, targets: Mapping[str, Decimal], frozen_targets: Mapping[str, Decimal],
    is_valid: bool, reason_codes: tuple[str, ...], zero_risk: bool = False,
    target_id: str, risk_tier: str, limits: PilotExecutionLimits, now: datetime,
) -> LimitDecision:
    """Check downshifted weights with the original V2 validity and reason codes.

    Only mark zero_risk for an intentional zero allocation on both sides.
    This does not authorize liquidation.
    """
    try:
        _require(isinstance(limits, PilotExecutionLimits) and permits(limits, now, reduction=True), _APPROVAL)
        _require(target_id == limits.target_id and risk_tier == limits.risk_tier, _APPROVAL)
        _require(is_valid is True and reason_codes == (), _TARGET)
        with localcontext(_CONTEXT):
            for weights in (frozen_targets, targets):
                _require(isinstance(weights, Mapping), _FACTS)
                _require(weights.keys() <= limits.allowed_symbols, _SYMBOL)
                if "DBMF" in weights:
                    _require(limits.trend is not None and _nonnegative(weights["DBMF"]) <= Decimal("0.10"),
                             "PILOT_TARGET_LIMIT")
                total = sum(_nonnegative(w) for w in weights.values())
                _require(total <= 1, _POSITION)
                _require((total == 0) is zero_risk, _TARGET)
            for symbol, weight in targets.items():
                _require(_nonnegative(weight) <= _nonnegative(frozen_targets.get(symbol, 0)), "PILOT_TARGET_LIMIT")
        return LimitDecision(())
    except PilotLimitError as exc:
        return LimitDecision((exc.code,))
    except (TypeError, ValueError, ArithmeticError):
        return LimitDecision((_FACTS,))


@dataclass(frozen=True)
class PilotQuote:
    symbol: str
    bid: Decimal
    ask: Decimal | None
    currency: str
    source: str
    as_of: datetime


@dataclass(frozen=True)
class PilotReservation:
    """One remaining obligation, keyed by the caller's reconciled order identity."""

    order_key: str
    account_key: str
    trade_date: date
    symbol: str
    side: str
    quantity: Decimal
    limit_price: Decimal
    notional_bound: Decimal


@dataclass(frozen=True)
class PilotExposureFacts:
    """Full account snapshot. Filled turnover is the deduplicated gross USD sum."""

    account_key: str
    account_id: str
    trade_date: date
    observed_at: datetime
    nav_usd: Decimal
    holdings: Mapping[str, Decimal]
    quotes: Mapping[str, PilotQuote]
    working: tuple[PilotReservation, ...]
    filled_turnover_usd: Decimal
    reconciled: bool

    def __post_init__(self) -> None:
        for key in ("holdings", "quotes"):
            value = getattr(self, key)
            if isinstance(value, Mapping):
                object.__setattr__(self, key, MappingProxyType(dict(value)))


def _shares(value: object) -> Decimal:
    quantity = _nonnegative(value)
    _require(quantity == quantity.to_integral_value(), _FACTS)
    return quantity


def _checked_ask(quote: PilotQuote | None, symbol: str) -> Decimal:
    if not isinstance(quote, PilotQuote):
        raise PilotLimitError(_QUOTE)
    _require(quote.symbol == symbol and quote.currency == "USD", _QUOTE)
    _require(_text(quote.source) and isinstance(quote.as_of, datetime) and quote.as_of.utcoffset() is not None, _QUOTE)
    try:
        bid = exact_decimal(quote.bid, "bid")
        ask = exact_decimal(quote.ask, "ask")
        _require(0 < bid <= ask, _QUOTE)
        return ask
    except ValueError:
        raise PilotLimitError(_QUOTE) from None


def _rounded_bound(quantity: Decimal, price: Decimal) -> Decimal:
    cents = (quantity * price * 100).to_integral_value(rounding=ROUND_CEILING)
    return cents * _CENT


def order_notional_bound(
    order: OrderIntent, *, quote: PilotQuote | None, execution_price_upper_bound: Decimal | None = None,
) -> Decimal:
    """Reserve the limit or higher sell ask. The legacy upper bound is ignored."""
    try:
        _require(isinstance(order, OrderIntent) and _text(order.symbol), _ORDER)
        _require(order.side in ("buy", "sell") and order.symbol == order.symbol.upper(), _ORDER)
        _require(order.order_type == "limit" and order.time_in_force == "DAY", _ORDER)
        meta = order.metadata
        _require(isinstance(meta, Mapping), _ORDER)
        _require(not meta.keys() & {
            "notional_usd", "cash_qty", "legs", "right", "strike", "expiration", "underlier", "intent_type",
        }, _ORDER)
        _require(meta.get("asset_class", "equity") in ("equity", "etf", "stock"), _ORDER)
        _require(meta.get("security_type", "STK") == "STK" and meta.get("currency", "USD") == "USD", _ORDER)
        _require(meta.get("outside_rth", False) is False and meta.get("outsideRth", False) is False, _ORDER)
        quantity = exact_decimal(order.quantity, "quantity")
        price = exact_decimal(order.limit_price, "limit_price")
        _require(quantity > 0 and quantity == quantity.to_integral_value() and price > 0, _ORDER)
    except ValueError:
        raise PilotLimitError(_ORDER) from None
    ask = _checked_ask(quote, order.symbol)
    try:
        with localcontext(_CONTEXT):
            if order.side == "sell":
                price = max(price, ask)
            return _rounded_bound(quantity, price)
    except (ValueError, ArithmeticError):
        raise PilotLimitError(_UNBOUNDED) from None


def _age(now: datetime, then: datetime, maximum: Decimal, code: str) -> None:
    _require(isinstance(then, datetime) and then.utcoffset() is not None, code)
    _require(0 <= Decimal(str((now - then).total_seconds())) <= maximum, code)


def _outstanding(
    facts: PilotExposureFacts, pending: Sequence[PilotReservation],
) -> dict[str, PilotReservation]:
    """Count exact overlap once. Partial fills must be reconciled upstream."""
    _require(isinstance(facts.working, tuple) and isinstance(pending, (tuple, list)), _FACTS)
    outstanding = {}
    for item in (*facts.working, *pending):
        _require(isinstance(item, PilotReservation) and _text(item.order_key), _FACTS)
        _require(item.account_key == facts.account_key and item.trade_date == facts.trade_date, _RECONCILE)
        quantity = _shares(item.quantity)
        _require(item.side in ("buy", "sell") and _text(item.symbol) and quantity > 0, _FACTS)
        price = _positive(item.limit_price)
        if item.side == "sell":
            price = max(price, _checked_ask(facts.quotes.get(item.symbol), item.symbol))
        _require(_positive(item.notional_bound) >= _rounded_bound(quantity, price),
                 _RECONCILE if item.side == "sell" else _UNBOUNDED)
        _require(outstanding.setdefault(item.order_key, item) == item, _RECONCILE)
    return outstanding


def _check_positions(
    order: OrderIntent, facts: PilotExposureFacts, outstanding: Sequence[PilotReservation],
    limits: PilotExecutionLimits, now: datetime,
) -> None:
    nav = _positive(facts.nav_usd)
    projected = {symbol: _shares(qty) for symbol, qty in facts.holdings.items()}
    sellable = projected.copy()
    buy_prices = {}
    for item in (*outstanding, order):
        symbol = item.symbol
        _require(symbol in limits.allowed_symbols, _SYMBOL)
        if item.side == "buy":
            projected[symbol] = projected.get(symbol, 0) + _shares(item.quantity)
            buy_prices[symbol] = max(buy_prices.get(symbol, 0), _positive(item.limit_price))
        else:
            sellable[symbol] = sellable.get(symbol, 0) - _shares(item.quantity)
            _require(sellable[symbol] >= 0, _POSITION)

    reduction = order.side == "sell" and limits.cap_record.lower is not None
    nominal = effective = Decimal(0)
    count = 0
    for symbol, quantity in projected.items():
        if not quantity:
            continue
        count += 1
        _require(symbol in limits.allowed_symbols, _SYMBOL)
        quote = facts.quotes.get(symbol)
        ask = _checked_ask(quote, symbol)
        if quote is None or quote.source not in limits.allowed_quote_sources:
            raise PilotLimitError(_QUOTE)
        _age(now, quote.as_of, limits.max_quote_age_seconds, _QUOTE)
        if reduction:
            continue
        value = quantity * max(ask, buy_prices.get(symbol, 0))
        _require(value <= limits.max_position_usd_by_symbol[symbol], _POSITION)
        _require(value <= nav * limits.nominal_caps[symbol], _POSITION)
        nominal += value
        effective += value * limits.product_leverage_factors[symbol]
    _require(reduction or count <= limits.max_positions, _POSITION)
    _require(nominal <= nav * limits.total_nominal_exposure_cap, _POSITION)
    _require(effective <= nav * limits.total_effective_exposure_cap, _POSITION)


def evaluate_symbol_exposure(
    *, order: OrderIntent, facts: PilotExposureFacts, pending: Sequence[PilotReservation],
    limits: PilotExecutionLimits, execution_price_upper_bound: Decimal | None = None, now: datetime,
) -> LimitDecision:
    """Check the order, gross turnover and portfolio against one snapshot.

    Supply all remaining working amounts and uncovered reservations for the
    broker trade date. A conflicting or unknown obligation stops both sides.
    """
    bound = turnover = None
    try:
        _require(isinstance(limits, PilotExecutionLimits) and permits(limits, now, reduction=True), _APPROVAL)
        _require(isinstance(facts, PilotExposureFacts) and type(facts.trade_date) is date, _FACTS)
        _require(isinstance(facts.holdings, Mapping) and isinstance(facts.quotes, Mapping), _FACTS)
        _require(facts.account_key == limits.cap_record.binding.account_key and _text(facts.account_id), _FACTS)
        _age(now, facts.observed_at, limits.max_facts_age_seconds, _FACTS)
        _require(isinstance(order, OrderIntent) and _text(order.symbol), _ORDER)
        _require(permits(limits, now, reduction=order.side == "sell"), _APPROVAL)
        _require(order.account_id in (None, facts.account_id), "ACCOUNT_MISMATCH")
        _require(order.symbol in limits.allowed_symbols, _SYMBOL)
        if order.symbol == "DBMF" and order.side == "buy":
            _require(_valid_trend(limits.trend, limits.risk_tier), _APPROVAL)
        quote = facts.quotes.get(order.symbol)
        bound = order_notional_bound(order, quote=quote, execution_price_upper_bound=execution_price_upper_bound)
        with localcontext(_CONTEXT):
            outstanding = _outstanding(facts, pending)
            filled = _nonnegative(facts.filled_turnover_usd)
            turnover = filled + sum(_positive(i.notional_bound) for i in outstanding.values()) + bound
            _require(facts.reconciled is True, _RECONCILE)
            _require(bound <= limits.max_order_notional_usd, "PILOT_ORDER_LIMIT")
            _require(turnover <= limits.max_daily_turnover_usd, "PILOT_DAILY_TURNOVER_LIMIT")
            _check_positions(order, facts, tuple(outstanding.values()), limits, now)
        return LimitDecision((), bound, turnover)
    except PilotLimitError as exc:
        return LimitDecision((exc.code,), bound, turnover)
    except (ArithmeticError, ValueError, KeyError, TypeError):
        return LimitDecision((_FACTS,), bound, turnover)


@dataclass(frozen=True)
class PilotLossFacts:
    """Reconciled USD figures. Flows are deposits less withdrawals."""

    account_key: str
    currency: str
    observed_at: datetime
    first_day: bool
    day_start_nav_usd: Decimal
    nav_usd: Decimal
    day_net_flow_usd: Decimal
    pilot_net_flow_usd: Decimal
    realized_pnl_since_start: Decimal
    unrealized_pnl_since_start: Decimal
    pending_costs_usd: Decimal
    new_costs_usd: Decimal
    reconciled: bool


def evaluate_pilot_losses(
    *, facts: PilotLossFacts, limits: PilotExecutionLimits, now: datetime, floor: Decimal | None = None,
) -> LimitDecision:
    """Report actual losses. Projected costs can block admission without latching."""
    try:
        _require(isinstance(limits, PilotExecutionLimits) and permits(limits, now, reduction=True), _APPROVAL)
        _require(isinstance(facts, PilotLossFacts) and facts.currency == "USD", _FACTS)
        _require(facts.account_key == limits.cap_record.binding.account_key, _FACTS)
        _age(now, facts.observed_at, limits.max_facts_age_seconds, _FACTS)
        _require(type(facts.first_day) is bool and facts.reconciled is True, _RECONCILE)
        nav = exact_decimal(facts.nav_usd, "nav")
        start = exact_decimal(facts.day_start_nav_usd, "day_start_nav")
        day_flow = exact_decimal(facts.day_net_flow_usd, "day_flow")
        pilot_flow = exact_decimal(facts.pilot_net_flow_usd, "pilot_flow")
        if facts.first_day:
            _require(start == limits.initial_nav_usd and day_flow == pilot_flow, _RECONCILE)
        with localcontext(_CONTEXT):
            day_pnl = nav - start - day_flow
            pilot_pnl = nav - limits.initial_nav_usd - pilot_flow
            components = exact_decimal(facts.realized_pnl_since_start, "realized") + exact_decimal(
                facts.unrealized_pnl_since_start, "unrealized"
            )
            daily_loss = max(Decimal(0), -day_pnl)
            pilot_loss = max(Decimal(0), -pilot_pnl)
            reasons = []
            if abs(pilot_pnl - components) > limits.pnl_tolerance_usd:
                reasons.append(_RECONCILE)
            if daily_loss >= limits.max_daily_loss_usd:
                reasons.append("PILOT_DAILY_LOSS_LATCHED")
            worst_pnl = min(pilot_pnl, components)
            threshold = limits._loss_floor(floor)
            if worst_pnl <= threshold:
                reasons.append(MAX_LOSS_REACHED)
            if not reasons and (nav <= 0 or start <= 0):
                reasons.append(_RECONCILE)
            try:
                costs = _nonnegative(facts.pending_costs_usd) + _nonnegative(facts.new_costs_usd)
                if daily_loss < limits.max_daily_loss_usd <= costs - day_pnl:
                    reasons.append("PILOT_DAILY_LOSS_LIMIT")
                if worst_pnl > threshold >= worst_pnl - costs:
                    reasons.append("PILOT_MAX_LOSS_LIMIT")
            except (ArithmeticError, ValueError, TypeError):
                reasons.append(_FACTS)
            return LimitDecision(tuple(reasons), daily_loss_usd=daily_loss, pilot_loss_usd=pilot_loss)
    except PilotLimitError as exc:
        return LimitDecision((exc.code,))
    except (ArithmeticError, ValueError, TypeError):
        return LimitDecision((_FACTS,))
