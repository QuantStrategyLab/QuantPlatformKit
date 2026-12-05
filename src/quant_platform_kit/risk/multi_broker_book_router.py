"""Pure, fail-closed Phase 13 BOOK router: quarterly hysteresis, multi-broker A/B split, Bucket D CTA gate.
Composes ``bucket_capital_ladder`` only. No broker, network, filesystem, cloud or order side effects.
"""

from __future__ import annotations
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
import math
import quant_platform_kit.risk.bucket_capital_ladder as _b

TIER_BELOW, TIER_1, TIER_2, TIER_3 = _b.TIER_BELOW, _b.TIER_1, _b.TIER_2, _b.TIER_3
VALID_TIERS = frozenset({TIER_BELOW, TIER_1, TIER_2, TIER_3})
ALLOWED_BUCKET_D_CTA_SYMBOLS = frozenset({"DBMF", "KMLM"})
DEFAULT_EXIT_RATIO = 0.90
MIN_EXIT_RATIO = 0.80
BUCKET_D_MAX_WEIGHT = 0.20
_RANK = {TIER_BELOW: 0, TIER_1: 1, TIER_2: 2, TIER_3: 3}
TIER_REASON_HELD = "QUARTERLY_REVIEW_HELD"
TIER_REASON_ENTERED = "QUARTERLY_REVIEW_ENTERED"
TIER_REASON_EXITED = "QUARTERLY_REVIEW_EXITED"
TIER_REASON_CLASSIFIED = "QUARTERLY_REVIEW_CLASSIFIED"
TIER_REASON_PRESERVED = "OUTSIDE_QUARTERLY_REVIEW_PRESERVED_PRIOR_TIER"
TIER_REASON_RAW = "NO_PRIOR_TIER_RAW_CLASSIFICATION"
SPLIT_REASON_ALLOWED = "PHYSICAL_SPLIT_ALLOWED"
SPLIT_REASON_DISABLED = "PHYSICAL_SPLIT_DISABLED"
SPLIT_REASON_TIER_TOO_LOW = "PHYSICAL_SPLIT_REQUIRES_TIER2_OR_TIER3"
SPLIT_REASON_SINGLE_VENUE = "PHYSICAL_SPLIT_SINGLE_CONFIGURED_VENUE"
BUCKET_D_REASON_ACTIVE = "ACTIVE_APPROVED"
BUCKET_D_REASON_DISABLED = "GATE_DISABLED"
BUCKET_D_REASON_SYMBOL = "SYMBOL_NOT_ALLOWED_1X_CTA_ETF"
BUCKET_D_REASON_TIER = "REQUIRES_TIER3"
BUCKET_D_REASON_NAV = "REQUIRES_MIN_NAV_50K"
BUCKET_D_REASON_OWNER = "REQUIRES_OWNER_APPROVAL"
BUCKET_D_REASON_FORWARD = "REQUIRES_FORWARD_OBSERVATION"
BUCKET_D_REASON_WEIGHT = "REQUESTED_WEIGHT_OUT_OF_BOUNDS"
BUCKET_D_REASON_COMBINED = "COMBINED_A_B_D_BUDGET_EXCEEDED"
BUCKET_D_REASON_DD = "EFFECTIVE_DD_BUDGET_NONPOSITIVE"

def _number(value: object, label: str, *, allow_zero: bool = True, allow_negative: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    num = float(value)
    if not math.isfinite(num) or (num < 0.0 and not allow_negative) or (not allow_zero and num == 0.0):
        if not allow_negative and not allow_zero:
            raise ValueError(f"{label} must be a finite positive number")
        if not allow_negative:
            raise ValueError(f"{label} must be a finite non-negative number")
        if not allow_zero:
            raise ValueError(f"{label} must be a finite non-zero number")
        raise ValueError(f"{label} must be a finite number")
    return num

@dataclass(frozen=True)
class TierHysteresisDecision:
    investable_nav_usd: float
    prior_tier: str | None
    raw_tier: str
    resolved_tier: str
    is_quarterly_review: bool
    changed: bool
    tier2_eligible: bool
    tier3_eligible: bool
    exit_ratio: float
    reason_code: str
    tier = property(lambda self: self.resolved_tier)
    capital_tier = property(lambda self: self.resolved_tier)

def _quarterly_tier(nav: float, prior: str, cfg: _b.BucketLadderConfig, ratio: float) -> str:
    if prior == TIER_3 and nav >= cfg.tier3_min_usd * ratio:
        return TIER_3
    if prior in (TIER_2, TIER_3) and nav >= cfg.tier2_min_usd * ratio:
        return TIER_3 if nav >= cfg.tier3_min_usd else TIER_2
    return _b.classify_capital_tier(nav, cfg)

def resolve_tier_with_hysteresis(
    investable_nav_usd: float,
    prior_tier: str | None = None,
    is_quarterly_review: bool = False,
    config: _b.BucketLadderConfig | None = None,
    exit_ratio: float = DEFAULT_EXIT_RATIO,
) -> TierHysteresisDecision:
    cfg = config or _b.BucketLadderConfig()
    nav = _number(investable_nav_usd, "investable_nav_usd")
    ratio = _number(exit_ratio, "exit_ratio", allow_zero=False)
    if ratio < MIN_EXIT_RATIO or ratio > 1.0:
        raise ValueError(f"exit_ratio must be in [{MIN_EXIT_RATIO}, 1.0]")
    if not isinstance(is_quarterly_review, bool):
        raise ValueError("is_quarterly_review must be a boolean")
    if prior_tier is not None and prior_tier not in VALID_TIERS:
        raise ValueError(f"invalid capital tier: {prior_tier!r}")
    raw = _b.classify_capital_tier(nav, cfg)
    if prior_tier is None:
        resolved, reason = raw, TIER_REASON_RAW
    elif not is_quarterly_review:
        resolved, reason = prior_tier, TIER_REASON_PRESERVED
    else:
        resolved = _quarterly_tier(nav, prior_tier, cfg, ratio)
        if resolved == prior_tier:
            reason = TIER_REASON_HELD
        elif raw == resolved:
            reason = TIER_REASON_CLASSIFIED
        else:
            reason = TIER_REASON_ENTERED if _RANK[resolved] > _RANK[prior_tier] else TIER_REASON_EXITED
    return TierHysteresisDecision(
        investable_nav_usd=nav, prior_tier=prior_tier, raw_tier=raw, resolved_tier=resolved,
        is_quarterly_review=is_quarterly_review, changed=prior_tier is not None and resolved != prior_tier,
        tier2_eligible=_RANK[resolved] >= 2, tier3_eligible=_RANK[resolved] >= 3,
        exit_ratio=ratio, reason_code=reason,
    )

@dataclass(frozen=True)
class VenueBookPlan:
    venue: str
    target_dollar_allocations: dict[str, float]
    settled_cash_usd: float
    held_value_usd: float
    current_shares: dict[str, int]
    plan: _b.MergedWholeSharePlan
    unsettled_sell_proceeds_usd: float = 0.0
    projected_total_cash_usd: float = 0.0
    projected_total_cash_ratio: float = 0.0

@dataclass(frozen=True)
class MultiBrokerBookPlan:
    investable_nav_usd: float
    capital_tier: str
    bucket_allocation: _b.BucketAllocationPlan
    bucket_routes: dict[str, str]
    physical_split_enabled: bool
    physical_split_allowed: bool
    reason_code: str
    venue_plans: dict[str, VenueBookPlan] = field(default_factory=dict)
    live_switches_off: bool = True
    routed_bucket_weights: dict[str, float] | None = None
    routed_bucket_d_active: bool | None = None
    @property
    def tier(self) -> str:
        return self.capital_tier
    @property
    def bucket_weights(self) -> dict[str, float]:
        if self.routed_bucket_weights is not None:
            return dict(self.routed_bucket_weights)
        return dict(self.bucket_allocation.bucket_weights)
    @property
    def bucket_d_active(self) -> bool:
        if self.routed_bucket_d_active is not None:
            return self.routed_bucket_d_active
        return self.bucket_allocation.bucket_d_active
    @property
    def venue_orders(self) -> dict[str, VenueBookPlan]:
        return self.venue_plans
    @property
    def orders_by_venue(self) -> dict[str, VenueBookPlan]:
        return self.venue_plans
    @property
    def cross_venue_symbol_overlap(self) -> tuple[str, ...]:
        seen: dict[str, str] = {}
        dupes: set[str] = set()
        for venue, book in self.venue_plans.items():
            for symbol in book.plan.target_shares:
                if seen.setdefault(symbol, venue) != venue:
                    dupes.add(symbol)
        return tuple(sorted(dupes))

def _routes(plan: _b.BucketAllocationPlan, tier: str, enabled: bool, forced: str | None, active_slots: set[str] | None = None):
    configured: dict[str, str] = {}
    for slot in ("A", "B", "D"):
        v = str(plan.broker_routes.get(slot, "")).strip().lower()
        if not v:
            raise ValueError(f"broker_routes[{slot!r}] must not be empty")
        configured[slot] = v
    if forced:
        single = forced.strip().lower()
        if not single:
            raise ValueError("single_broker_venue must not be empty")
        return {slot: single for slot in configured}, False, SPLIT_REASON_DISABLED
    if enabled and tier in (TIER_2, TIER_3):
        relevant = active_slots if active_slots else ({"A", "B", "D"} if plan.bucket_d_active else {"A", "B"})
        allowed = len({configured[s] for s in relevant}) > 1
        return configured, allowed, SPLIT_REASON_ALLOWED if allowed else SPLIT_REASON_SINGLE_VENUE
    single = configured["A"]
    return {slot: single for slot in configured}, False, (
        SPLIT_REASON_TIER_TOO_LOW if enabled else SPLIT_REASON_DISABLED
    )

def _inputs(prices_usd: Mapping[str, float], venue_current_shares: Mapping[str, Mapping[str, int]] | None):
    prices: dict[str, float] = {}
    for raw, value in prices_usd.items():
        symbol = str(raw).strip().upper()
        if not symbol:
            raise ValueError("prices_usd must not contain an empty symbol")
        if symbol in prices:
            raise ValueError(f"duplicate normalized symbol {symbol!r} in prices_usd")
        prices[symbol] = _number(value, f"prices_usd[{symbol}]", allow_zero=False)
    holdings: dict[str, dict[str, int]] = {}
    for raw_venue, books in (venue_current_shares or {}).items():
        venue = str(raw_venue).strip().lower()
        if not venue:
            raise ValueError("venue_current_shares must not contain an empty venue")
        if venue in holdings:
            raise ValueError(f"duplicate normalized venue {venue!r} in venue_current_shares")
        normalized: dict[str, int] = {}
        for raw_symbol, qty in books.items():
            if isinstance(qty, bool) or not isinstance(qty, int) or qty < 0:
                raise ValueError(f"venue_current_shares[{venue}] must be non-negative integers")
            symbol = str(raw_symbol).strip().upper()
            if not symbol:
                raise ValueError("venue_current_shares must not contain an empty symbol")
            if symbol in normalized:
                raise ValueError(f"duplicate normalized symbol {symbol!r} in venue_current_shares[{venue}]")
            normalized[symbol] = qty
        holdings[venue] = normalized
    for book in holdings.values():
        for symbol, qty in book.items():
            if qty > 0 and symbol not in prices:
                raise ValueError(f"missing price for symbol {symbol!r}")
    return prices, holdings

def _merged_venue_plan(explicit: Mapping[str, Decimal], current: Mapping[str, int], prices: Mapping[str, float],
                       settled: float, slippage_bps: float) -> tuple[_b.MergedWholeSharePlan, float, float, float]:
    """Size sells and settled-cash-bounded buys; separate settled idle cash from unsettled proceeds."""
    slip = Decimal(str(_number(slippage_bps, "slippage_bps"))) / Decimal("10000")
    if slip >= Decimal("0.5"):
        raise ValueError("slippage_bps must be < 5000")
    symbols = sorted(set(explicit) | set(current))
    px = {s: Decimal(str(prices[s])) for s in symbols if s in prices}
    desired = {s: current.get(s, 0) for s in symbols}
    for s in symbols:
        if s not in explicit:
            continue
        tgt = explicit[s]
        if s not in px and tgt == 0 and current.get(s, 0) == 0:
            desired[s] = 0
            continue
        held_q = current.get(s, 0)
        held_val = Decimal(held_q) * px[s]
        if tgt <= 0:
            desired[s] = 0
        elif tgt <= held_val:
            desired[s] = int(tgt // px[s])
        else:
            desired[s] = held_q + int((tgt - held_val) // (px[s] * (Decimal("1") + slip)))
    target = {s: current.get(s, 0) for s in symbols}
    fees = Decimal("0")
    buy_cash = Decimal(str(settled))
    unsettled_proceeds = Decimal("0")
    for s in symbols:
        if desired[s] < target[s]:
            sell_q = target[s] - desired[s]
            gross = Decimal(sell_q) * px[s] * (Decimal("1") - slip)
            sell_fee = Decimal(str(_b.modeled_ibkr_tiered_fee(sell_q, float(gross))))
            unsettled_proceeds += gross - sell_fee
            fees += sell_fee
            target[s] = desired[s]
    for s, need_q in sorted([(s, desired[s] - target[s]) for s in symbols if desired[s] > target[s]],
                            key=lambda item: Decimal(item[1]) * px[item[0]], reverse=True):
        buy_px = px[s] * (Decimal("1") + slip)
        qty = min(need_q, int(buy_cash // buy_px) if buy_cash > 0 else 0)
        while qty > 0:
            notional = Decimal(qty) * buy_px
            fee = Decimal(str(_b.modeled_ibkr_tiered_fee(qty, float(notional))))
            if notional + fee <= buy_cash:
                buy_cash -= notional + fee
                fees += fee
                target[s] += qty
                break
            qty -= 1
    delta = {s: target[s] - current.get(s, 0) for s in symbols if target[s] != current.get(s, 0)}
    idle = min(max(float(buy_cash), 0.0), settled)
    held_after = sum((Decimal(target[s]) * px[s] for s in symbols if s in px), Decimal("0"))
    settled_equity = buy_cash + held_after
    ratio = float(buy_cash / settled_equity) if settled_equity > 0 else 0.0
    total_cash = max(Decimal("0"), buy_cash + unsettled_proceeds)
    total_equity = total_cash + held_after
    total_cash_ratio = float(total_cash / total_equity) if total_equity > 0 else 0.0
    return (
        _b.MergedWholeSharePlan(
            target_shares=target, delta_shares=delta, estimated_fees_usd=float(fees), idle_cash_usd=idle,
            idle_cash_ratio=ratio, zero_share_target_symbols=tuple(
                sorted(s for s, amount in explicit.items() if amount > 0 and target.get(s, 0) == 0)),
            halted_retained_symbols=(), passive_breach_blocked_adds=(),
        ),
        float(unsettled_proceeds),
        float(total_cash),
        total_cash_ratio,
    )

def _normalize_bucket_weights(bucket_symbol_weights: Mapping[str, Mapping[str, float]] | None) -> dict[str, dict[str, Decimal]]:
    buckets: dict[str, dict[str, Decimal]] = {}
    for bucket, weights in (bucket_symbol_weights or {}).items():
        slot = str(bucket).strip().upper()
        if slot not in ("A", "B", "D"):
            raise ValueError(f"unsupported bucket {bucket!r}; only A, B and D are routable")
        if slot in buckets:
            raise ValueError(f"duplicate normalized bucket {slot!r} in bucket_symbol_weights")
        normalized: dict[str, Decimal] = {}
        raw_total = 0.0
        for raw_symbol, raw_weight in weights.items():
            symbol = str(raw_symbol).strip().upper()
            if not symbol:
                raise ValueError("bucket_symbol_weights must not contain an empty symbol")
            if symbol in normalized:
                raise ValueError(f"duplicate normalized symbol {symbol!r} in bucket_symbol_weights[{slot}]")
            num = _number(raw_weight, f"bucket_symbol_weights[{slot}][{raw_symbol}]")
            normalized[symbol] = Decimal(str(num))
            raw_total += num
        if raw_total > 1.0 + 1e-9:
            raise ValueError(f"bucket_symbol_weights[{slot}] weights sum to more than 1.0")
        buckets[slot] = normalized
    return buckets

def _apply_cross_venue_holdings(
    grouped: dict[str, dict[str, Decimal]],
    holdings: Mapping[str, Mapping[str, int]],
    prices: Mapping[str, float],
    symbol: str,
    venue: str,
    target: Decimal,
    skip_unheld_venue: bool,
) -> Decimal | None:
    """Apply cross-venue excess trims or zero-target liquidations; return remaining target for primary venue."""
    if target <= 0:
        for hold_v, h in sorted(holdings.items()):
            if hold_v != venue and h.get(symbol, 0) > 0:
                grouped.setdefault(hold_v, {}).setdefault(symbol, Decimal("0"))
        return None if skip_unheld_venue else Decimal("0")
    other_held_by_venue = [
        (v, Decimal(qty) * Decimal(str(prices[symbol])))
        for v, h in sorted(holdings.items())
        if v != venue and (qty := h.get(symbol, 0)) > 0
    ]
    other_held = sum((val for _, val in other_held_by_venue), Decimal("0"))
    if other_held <= target:
        return target - other_held
    remaining_trim = other_held - target
    for hold_v, hold_val in other_held_by_venue:
        if remaining_trim <= 0:
            break
        trim_amt = min(hold_val, remaining_trim)
        grouped.setdefault(hold_v, {})[symbol] = hold_val - trim_amt
        remaining_trim -= trim_amt
    return None if holdings.get(venue, {}).get(symbol, 0) == 0 else Decimal("0")


def _group_allocations(
    buckets: Mapping[str, Mapping[str, Decimal]], nav: float, tier: str,
    allocation: _b.BucketAllocationPlan, routes: Mapping[str, str],
    holdings: Mapping[str, Mapping[str, int]], prices: Mapping[str, float],
    bucket_d_approved: bool, forward_ok: bool, dd_budget: float, d_enabled: bool,
) -> tuple[dict[str, dict[str, Decimal]], set[str], Decimal]:
    nav_dec = Decimal(str(nav))
    grouped: dict[str, dict[str, Decimal]] = {}
    symbol_venue: dict[str, str] = {}
    active_slots: set[str] = set()
    routed_d_weight = Decimal("0")
    for slot, normalized in buckets.items():
        budget = nav_dec * Decimal(str(allocation.bucket_weights[slot]))
        venue = routes[slot]
        for symbol, weight_dec in normalized.items():
            if symbol_venue.setdefault(symbol, venue) != venue:
                raise ValueError(f"symbol {symbol!r} routed to multiple venues; cross-venue leakage refused")
            target = budget * weight_dec
            if slot == "D":
                req_d_w = Decimal(str(allocation.bucket_weights["D"])) * weight_dec
                gate = evaluate_bucket_d_cta_gate(
                    tier=tier, investable_nav_usd=nav, symbol=symbol,
                    requested_weight=float(req_d_w),
                    owner_approved=bucket_d_approved, forward_observation_passed=forward_ok,
                    bucket_a_weight=allocation.bucket_weights["A"], bucket_b_weight=allocation.bucket_weights["B"],
                    effective_dd_budget=dd_budget, enabled=d_enabled)
                if not gate.active:
                    target = Decimal("0")
                else:
                    active_slots.add("D")
                    routed_d_weight += req_d_w
            elif target > 0:
                active_slots.add(slot)
            if target > 0 and symbol not in prices:
                raise ValueError(f"missing price for symbol {symbol!r}")
            adjusted = _apply_cross_venue_holdings(
                grouped, holdings, prices, symbol, venue, target,
                skip_unheld_venue=(slot == "D" and venue != routes["A"] and venue not in holdings),
            )
            if adjusted is None:
                continue
            venue_alloc = grouped.setdefault(venue, {})
            venue_alloc[symbol] = venue_alloc.get(symbol, Decimal("0")) + adjusted
    return grouped, active_slots, routed_d_weight

def _cash_map(venue_settled_cash_usd: Mapping[str, float] | None) -> dict[str, float]:
    out: dict[str, float] = {}
    for raw_v, val in (venue_settled_cash_usd or {}).items():
        v = str(raw_v).strip().lower()
        if not v:
            raise ValueError("venue_settled_cash_usd must not contain an empty venue")
        if v in out:
            raise ValueError(f"duplicate normalized venue {v!r} in venue_settled_cash_usd")
        out[v] = _number(val, f"venue_settled_cash_usd[{v}]")
    return out

def _reconcile_allocation_tier(
    allocation: _b.BucketAllocationPlan,
    resolved_tier: str,
    bucket_d_approved: bool,
    cfg: _b.BucketLadderConfig,
) -> _b.BucketAllocationPlan:
    if allocation.capital_tier == resolved_tier:
        return allocation
    d_eligible = resolved_tier == TIER_3 and allocation.investable_nav_usd >= _b.BUCKET_D_HARD_MIN_NAV_USD
    wb_dec = Decimal(str(cfg.bucket_b_weight))
    req_wd_dec = Decimal(str(cfg.bucket_d_weight))
    if not d_eligible:
        wd_dec, d_active, d_reason = Decimal("0"), False, "BELOW_TIER3_THRESHOLD"
    elif not bucket_d_approved:
        wd_dec, d_active, d_reason = Decimal("0"), False, "AWAITING_OWNER_APPROVAL_AND_12M_OOS"
    elif req_wd_dec <= 0:
        wd_dec, d_active, d_reason = Decimal("0"), False, "CONFIGURED_EMPTY_DEFAULT_ZERO"
    else:
        wd_dec, d_active, d_reason = req_wd_dec, True, "ACTIVE_APPROVED"
    wa_dec = Decimal("1") - wb_dec - wd_dec
    nav_dec = Decimal(str(allocation.investable_nav_usd))
    weights = {"A": float(wa_dec), "B": float(wb_dec), "C": 0.0, "D": float(wd_dec)}
    budgets = {slot: float(nav_dec * w) for slot, w in (("A", wa_dec), ("B", wb_dec), ("D", wd_dec))}
    budgets["C"] = 0.0
    prompts = tuple(
        p for p in allocation.owner_decision_prompts
        if d_eligible or p != "TIER3_ELIGIBLE_BUCKET_D_FORWARD_EVALUATION_REVIEW"
    )
    return replace(
        allocation,
        capital_tier=resolved_tier,
        bucket_weights=weights,
        bucket_budgets_usd=budgets,
        bucket_d_eligible=d_eligible,
        bucket_d_active=d_active,
        bucket_d_reason=d_reason,
        owner_decision_prompts=prompts,
    )


def _resolve_routed_tier(
    *,
    nav: float,
    tier: str | None,
    prior_tier: str | None,
    hysteresis_decision: TierHysteresisDecision | None,
    hysteresis_exit_ratio: float,
    bucket_d_approved: bool,
    cfg: _b.BucketLadderConfig,
) -> tuple[_b.BucketAllocationPlan, str]:
    effective_prior = prior_tier
    if hysteresis_decision is not None:
        if not math.isclose(hysteresis_decision.investable_nav_usd, nav, rel_tol=0.0, abs_tol=1e-6):
            raise ValueError("hysteresis_decision investable_nav_usd does not match")
        if hysteresis_decision.prior_tier is not None and hysteresis_decision.prior_tier not in VALID_TIERS:
            raise ValueError(f"invalid hysteresis_decision prior_tier: {hysteresis_decision.prior_tier!r}")
        if (
            prior_tier is not None
            and hysteresis_decision.prior_tier is not None
            and prior_tier != hysteresis_decision.prior_tier
        ):
            raise ValueError("prior_tier conflicts with hysteresis_decision.prior_tier")
        effective_prior = prior_tier if prior_tier is not None else hysteresis_decision.prior_tier
        policy_ratio = _number(hysteresis_exit_ratio, "hysteresis_exit_ratio", allow_zero=False)
        if policy_ratio < MIN_EXIT_RATIO or policy_ratio > 1.0:
            raise ValueError(f"hysteresis_exit_ratio must be in [{MIN_EXIT_RATIO}, 1.0]")
        if not math.isclose(hysteresis_decision.exit_ratio, policy_ratio, rel_tol=0.0, abs_tol=1e-9):
            raise ValueError("hysteresis_decision exit_ratio conflicts with policy")
        expected = resolve_tier_with_hysteresis(
            nav, effective_prior, hysteresis_decision.is_quarterly_review, cfg, policy_ratio
        )
        if any(
            getattr(hysteresis_decision, attr) != getattr(expected, attr)
            for attr in ("raw_tier", "resolved_tier", "changed", "tier2_eligible", "tier3_eligible", "reason_code")
        ):
            raise ValueError("hysteresis_decision conflicts with capital tier hysteresis policy")
        if tier is not None and tier != hysteresis_decision.resolved_tier:
            raise ValueError("tier conflicts with hysteresis_decision")
        allocation = _b.evaluate_bucket_allocation(
            investable_nav_usd=nav,
            bucket_d_approved=bucket_d_approved,
            prior_tier=effective_prior,
            config=cfg,
        )
        resolved = hysteresis_decision.resolved_tier
        return _reconcile_allocation_tier(allocation, resolved, bucket_d_approved, cfg), resolved

    allocation = _b.evaluate_bucket_allocation(
        investable_nav_usd=nav,
        bucket_d_approved=bucket_d_approved,
        prior_tier=effective_prior,
        config=cfg,
    )
    resolved_tier = allocation.capital_tier if tier is None else tier
    if resolved_tier not in VALID_TIERS:
        raise ValueError(f"invalid capital tier: {resolved_tier!r}")
    if _RANK[resolved_tier] > _RANK[allocation.capital_tier]:
        raise ValueError(
            f"tier {resolved_tier!r} exceeds classified tier {allocation.capital_tier!r} without hysteresis_decision"
        )
    return _reconcile_allocation_tier(allocation, resolved_tier, bucket_d_approved, cfg), resolved_tier


def route_multi_broker_book(
    investable_nav_usd: float,
    bucket_symbol_weights: Mapping[str, Mapping[str, float]] | None = None,
    prices_usd: Mapping[str, float] | None = None,
    venue_settled_cash_usd: Mapping[str, float] | None = None,
    venue_current_shares: Mapping[str, Mapping[str, int]] | None = None,
    physical_split_enabled: bool = False,
    tier: str | None = None,
    config: _b.BucketLadderConfig | None = None,
    bucket_d_approved: bool = False,
    prior_tier: str | None = None,
    single_broker_venue: str | None = None,
    slippage_bps: float = 10.0,
    bucket_d_forward_observation_passed: bool = False,
    bucket_d_effective_dd_budget: float = 0.0,
    bucket_d_enabled: bool = True,
    hysteresis_decision: TierHysteresisDecision | None = None,
    hysteresis_exit_ratio: float = DEFAULT_EXIT_RATIO,
) -> MultiBrokerBookPlan:
    nav = _number(investable_nav_usd, "investable_nav_usd")
    if not isinstance(physical_split_enabled, bool):
        raise ValueError("physical_split_enabled must be a boolean")
    cfg = config or _b.BucketLadderConfig()
    allocation, resolved_tier = _resolve_routed_tier(
        nav=nav,
        tier=tier,
        prior_tier=prior_tier,
        hysteresis_decision=hysteresis_decision,
        hysteresis_exit_ratio=hysteresis_exit_ratio,
        bucket_d_approved=bucket_d_approved,
        cfg=cfg,
    )
    pre_routes, _, _ = _routes(allocation, resolved_tier, physical_split_enabled, single_broker_venue)
    prices, holdings = _inputs(prices_usd or {}, venue_current_shares)
    grouped, active_slots, routed_d_weight = _group_allocations(
        _normalize_bucket_weights(bucket_symbol_weights), nav, resolved_tier, allocation, pre_routes, holdings, prices,
        bucket_d_approved, bucket_d_forward_observation_passed, bucket_d_effective_dd_budget, bucket_d_enabled)
    routed_d_active = "D" in active_slots
    routed_weights = dict(allocation.bucket_weights)
    routed_weights["D"] = float(routed_d_weight) if routed_d_active else 0.0
    routes, split_allowed, reason = _routes(allocation, resolved_tier, physical_split_enabled, single_broker_venue, active_slots or None)
    cash_map = _cash_map(venue_settled_cash_usd)
    venue_plans: dict[str, VenueBookPlan] = {}
    for venue in dict.fromkeys([*grouped, *{v for v, h in holdings.items() if h}]):
        current = dict(holdings.get(venue, {}))
        explicit = dict(grouped.get(venue, {}))
        if venue in cash_map:
            settled = cash_map[venue]
        elif venue_settled_cash_usd is not None:
            raise ValueError(f"missing venue_settled_cash_usd for venue {venue!r}")
        else:
            settled = 0.0
        held_dec = sum((Decimal(qty) * Decimal(str(prices[s])) for s, qty in current.items() if s in prices), Decimal("0"))
        alloc = {symbol: float(target) for symbol, target in explicit.items()}
        for symbol, qty in current.items():
            if symbol not in explicit and symbol in prices:
                alloc[symbol] = float(Decimal(qty) * Decimal(str(prices[symbol])))
        merged, unsettled_proceeds, projected_cash, projected_ratio = _merged_venue_plan(
            explicit, current, prices, settled, slippage_bps
        )
        venue_plans[venue] = VenueBookPlan(
            venue,
            alloc,
            settled,
            float(held_dec),
            current,
            merged,
            unsettled_sell_proceeds_usd=unsettled_proceeds,
            projected_total_cash_usd=projected_cash,
            projected_total_cash_ratio=projected_ratio,
        )
    return MultiBrokerBookPlan(
        nav, resolved_tier, allocation, routes, physical_split_enabled, split_allowed, reason, venue_plans,
        routed_bucket_weights=routed_weights,
        routed_bucket_d_active=routed_d_active,
    )

@dataclass(frozen=True)
class BucketDCtaGateDecision:
    symbol: str
    tier: str
    investable_nav_usd: float
    requested_weight: float
    weight: float
    budget_usd: float
    active: bool
    reason_code: str
    bucket_a_weight: float
    bucket_b_weight: float
    combined_weight: float
    effective_dd_budget: float
    allowed = property(lambda self: self.active)

def evaluate_bucket_d_cta_gate(
    tier: str,
    investable_nav_usd: float,
    symbol: str,
    requested_weight: float,
    owner_approved: bool = False,
    forward_observation_passed: bool = False,
    bucket_a_weight: float | None = None,
    bucket_b_weight: float | None = None,
    effective_dd_budget: float = 0.0,
    enabled: bool = True,
) -> BucketDCtaGateDecision:
    nav = _number(investable_nav_usd, "investable_nav_usd")
    sym = str(symbol).strip().upper()
    weight = _number(requested_weight, "requested_weight")
    a_w = _number(bucket_a_weight, "bucket_a_weight") if bucket_a_weight is not None else 0.70 * max(0.0, 1.0 - weight)
    b_w = _number(bucket_b_weight, "bucket_b_weight") if bucket_b_weight is not None else 0.30 * max(0.0, 1.0 - weight)
    dd = _number(effective_dd_budget, "effective_dd_budget", allow_negative=True)
    combined = a_w + b_w + weight
    base = dict(symbol=sym, tier=tier, investable_nav_usd=nav, requested_weight=weight, bucket_a_weight=a_w,
                bucket_b_weight=b_w, combined_weight=combined, effective_dd_budget=dd)
    def inactive(reason: str) -> BucketDCtaGateDecision:
        return BucketDCtaGateDecision(**base, weight=0.0, budget_usd=0.0, active=False, reason_code=reason)
    if enabled is not True:
        return inactive(BUCKET_D_REASON_DISABLED)
    if sym not in ALLOWED_BUCKET_D_CTA_SYMBOLS:
        return inactive(BUCKET_D_REASON_SYMBOL)
    if tier != TIER_3:
        return inactive(BUCKET_D_REASON_TIER)
    if nav < _b.BUCKET_D_HARD_MIN_NAV_USD:
        return inactive(BUCKET_D_REASON_NAV)
    if owner_approved is not True:
        return inactive(BUCKET_D_REASON_OWNER)
    if forward_observation_passed is not True:
        return inactive(BUCKET_D_REASON_FORWARD)
    if not 0.0 < weight <= BUCKET_D_MAX_WEIGHT:
        return inactive(BUCKET_D_REASON_WEIGHT)
    if combined > 1.0 + 1e-9:
        return inactive(BUCKET_D_REASON_COMBINED)
    if dd <= 0.0:
        return inactive(BUCKET_D_REASON_DD)
    return BucketDCtaGateDecision(**base, weight=weight, budget_usd=nav * weight, active=True,
                                  reason_code=BUCKET_D_REASON_ACTIVE)

@dataclass(frozen=True)
class BookUpgradeScenario:
    name: str
    passed: bool
    details: dict[str, object]

@dataclass(frozen=True)
class BookUpgradeDrillResult:
    scenarios: tuple[BookUpgradeScenario, ...]
    @property
    def all_passed(self) -> bool:
        return all(s.passed for s in self.scenarios)
    @property
    def by_name(self) -> dict[str, BookUpgradeScenario]:
        return {s.name: s for s in self.scenarios}
    def __getitem__(self, name: str) -> BookUpgradeScenario:
        return self.by_name[name]

def _drill_tier1() -> BookUpgradeScenario:
    cfg = _b.BucketLadderConfig(broker_routes={"A": "ibkr", "B": "schwab", "D": "ibkr"})
    tier = resolve_tier_with_hysteresis(3_000.0, TIER_BELOW, True, cfg).tier
    split = route_multi_broker_book(3_000.0, {"A": {"QLD": 0.5, "QQQ": 0.5}, "B": {"SCHD": 1.0}}, {"QLD": 100.0, "QQQ": 100.0, "SCHD": 50.0}, {"ibkr": 3_000.0, "schwab": 3_000.0}, physical_split_enabled=True, tier=tier, config=cfg)
    gate = evaluate_bucket_d_cta_gate(tier, 3_000.0, "DBMF", 0.10, True, True, effective_dd_budget=0.30)
    return BookUpgradeScenario("tier1_small_capital_growth", tier == TIER_1 and not split.physical_split_allowed and list(split.venue_plans) == ["ibkr"] and not gate.active, {"tier": tier, "physical_split_allowed": split.physical_split_allowed, "venues": sorted(split.venue_plans), "bucket_d_active": gate.active, "bucket_d_weight": gate.weight})

def _drill_tier2() -> BookUpgradeScenario:
    cfg = _b.BucketLadderConfig(broker_routes={"A": "ibkr", "B": "schwab", "D": "ibkr"})
    entry, hold, exit_ = resolve_tier_with_hysteresis(15_500.0, TIER_1, True, cfg), resolve_tier_with_hysteresis(14_000.0, TIER_2, True, cfg), resolve_tier_with_hysteresis(13_000.0, TIER_2, True, cfg)
    split = route_multi_broker_book(15_500.0, {"A": {"QLD": 1.0}, "B": {"SCHD": 1.0}}, {"QLD": 100.0, "SCHD": 50.0}, {"ibkr": 11_000.0, "schwab": 4_650.0}, {"ibkr": {"QLD": 10}, "schwab": {"SCHD": 20}}, physical_split_enabled=True, tier=entry.tier, config=cfg)
    ibkr, schwab = split.venue_plans["ibkr"], split.venue_plans["schwab"]
    passed = entry.tier == TIER_2 and hold.tier == TIER_2 and exit_.tier == TIER_1 and split.physical_split_allowed and set(ibkr.plan.target_shares) == {"QLD"} and set(schwab.plan.target_shares) == {"SCHD"} and all(0.0 <= b.plan.idle_cash_usd <= b.settled_cash_usd + 1e-6 for b in (ibkr, schwab))
    return BookUpgradeScenario("tier2_hysteresis_physical_split", passed, {"entry_tier": entry.tier, "hold_tier": hold.tier, "exit_tier": exit_.tier, "venues": sorted(split.venue_plans), "cross_venue_symbol_overlap": list(split.cross_venue_symbol_overlap), "venue_target_shares": {v: b.plan.target_shares for v, b in split.venue_plans.items()}, "venue_cash_after_usd": {v: round(b.plan.idle_cash_usd, 6) for v, b in split.venue_plans.items()}})

def _drill_tier3_refusals() -> BookUpgradeScenario:
    denied, rsst, nvda = (evaluate_bucket_d_cta_gate(TIER_3, nav, sym, 0.10, ok, True, 0.63, 0.27, 0.30) for nav, sym, ok in ((55_000.0, "DBMF", False), (60_000.0, "RSST", True), (60_000.0, "NVDA", True)))
    exit_ = resolve_tier_with_hysteresis(44_000.0, TIER_3, True)
    return BookUpgradeScenario("tier3_bucket_d_refusals", not denied.active and not rsst.active and not nvda.active and exit_.tier == TIER_2, {"unapproved_reason": denied.reason_code, "rsst_reason": rsst.reason_code, "nvda_reason": nvda.reason_code, "exit_tier": exit_.tier, "exit_reason": exit_.reason_code})

def _drill_tier3_approved() -> BookUpgradeScenario:
    tier = resolve_tier_with_hysteresis(60_000.0, TIER_3, True).tier
    dbmf, kmlm = (evaluate_bucket_d_cta_gate(tier, 60_000.0, sym, 0.05, True, True, 0.63, 0.27, 0.30) for sym in ("DBMF", "KMLM"))
    combined = 0.63 + 0.27 + dbmf.weight + kmlm.weight
    return BookUpgradeScenario("tier3_bucket_d_approved", tier == TIER_3 and dbmf.active and kmlm.active and combined <= 1.0 + 1e-9, {"tier": tier, "dbmf_weight": dbmf.weight, "kmlm_weight": kmlm.weight, "combined_weight": combined, "dbmf_budget_usd": dbmf.budget_usd, "kmlm_budget_usd": kmlm.budget_usd, "reasons": [dbmf.reason_code, kmlm.reason_code]})

def run_book_upgrade_drill() -> BookUpgradeDrillResult:
    return BookUpgradeDrillResult((_drill_tier1(), _drill_tier2(), _drill_tier3_refusals(), _drill_tier3_approved()))
