"""Pure-offline multi-tier simultaneous read-only shadow ledger.

Simulates multiple capital tiers (default ``$1.5k``, ``$15k``, ``$50k`` plus
modeled ``$300/month`` contributions) over the exact same sequence of signals,
timestamps, and quotes using ``bucket_capital_ladder`` whole-share order
merging and ``benchmark_dca_and_regime`` matched-cashflow DCA benchmarking.

Zero broker, cloud, or network I/O. Strictly read-only shadow accounting.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
import math
from types import MappingProxyType

from quant_platform_kit.risk.benchmark_dca_and_regime import (
    DcaCashFlowPoint,
    MatchedCashflowDcaReport,
    evaluate_matched_cashflow_dca_benchmark,
)
from quant_platform_kit.risk.bucket_capital_ladder import (
    BucketAllocationPlan,
    BucketLadderConfig,
    classify_capital_tier,
    compute_merged_whole_share_orders,
    evaluate_bucket_allocation,
)


def _finite_number(value: object, name: str, *, allow_zero: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if allow_zero and result < 0.0:
        raise ValueError(f"{name} must be >= 0")
    if not allow_zero and result <= 0.0:
        raise ValueError(f"{name} must be > 0")
    return result


def _strict_date(value: object, name: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f"{name} must be a datetime.date (not datetime)")
    return value


def _normalize_weights(weights: Mapping[str, float], name: str) -> dict[str, float]:
    out: dict[str, float] = {}
    total = Decimal("0")
    for raw_sym, raw_w in weights.items():
        if not isinstance(raw_sym, str) or not raw_sym.strip():
            raise ValueError(f"{name} contains an empty symbol")
        sym = raw_sym.strip().upper()
        if sym in out:
            raise ValueError(f"{name} contains duplicate normalized symbol {sym!r}")
        w = _finite_number(raw_w, f"{name}[{sym}]", allow_zero=True)
        if w > 1.0:
            raise ValueError(f"{name}[{sym}] must be <= 1.0")
        out[sym] = w
        total += Decimal(str(w))
    if total > Decimal("1.000001"):
        raise ValueError(f"{name} sum must be <= 1.0 (got {total})")
    return out


def _normalize_prices(prices: Mapping[str, float]) -> dict[str, float]:
    out: dict[str, float] = {}
    for raw_sym, raw_px in prices.items():
        if not isinstance(raw_sym, str) or not raw_sym.strip():
            raise ValueError("prices_usd contains an empty symbol")
        sym = raw_sym.strip().upper()
        if sym in out:
            raise ValueError(f"prices_usd contains duplicate normalized symbol {sym!r}")
        out[sym] = _finite_number(raw_px, f"prices_usd[{sym}]", allow_zero=False)
    return out


def _normalize_halted(halted: Sequence[str]) -> tuple[str, ...]:
    if isinstance(halted, (str, bytes)):
        raise ValueError("halted_symbols must be a sequence of symbols, not a bare string")
    out: set[str] = set()
    for raw in halted:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("halted_symbols contains an empty symbol")
        out.add(raw.strip().upper())
    return tuple(sorted(out))


@dataclass(frozen=True)
class ShadowTierSpec:
    """Initial capital and modeled recurring contribution for one shadow tier."""

    tier_name: str
    initial_capital_usd: float
    monthly_contribution_usd: float = 300.0

    def __post_init__(self) -> None:
        if not isinstance(self.tier_name, str) or not self.tier_name.strip():
            raise ValueError("tier_name must be a non-empty string")
        object.__setattr__(self, "tier_name", self.tier_name.strip())
        _finite_number(self.initial_capital_usd, "initial_capital_usd", allow_zero=False)
        _finite_number(self.monthly_contribution_usd, "monthly_contribution_usd", allow_zero=True)


DEFAULT_SHADOW_TIERS: tuple[ShadowTierSpec, ...] = (
    ShadowTierSpec("TIER1_1500", 1_500.0, 300.0),
    ShadowTierSpec("TIER2_15000", 15_000.0, 300.0),
    ShadowTierSpec("TIER3_50000", 50_000.0, 300.0),
)


@dataclass(frozen=True)
class ShadowRebalanceStep:
    """One shared market/signal snapshot consumed identically by all shadow tiers."""

    session_date: date
    prices_usd: Mapping[str, float]
    bucket_a_weights: Mapping[str, float]
    bucket_b_weights: Mapping[str, float]
    bucket_d_weights: Mapping[str, float] = field(default_factory=dict)
    apply_monthly_contribution: bool = False
    halted_symbols: tuple[str, ...] = ()
    bucket_d_forward_oos_passed: bool = False
    bucket_d_owner_approved: bool = False
    fuse_halted: bool = False
    expansion_paused: bool = False

    def __post_init__(self) -> None:
        _strict_date(self.session_date, "session_date")
        object.__setattr__(self, "prices_usd", MappingProxyType(_normalize_prices(self.prices_usd)))
        object.__setattr__(self, "bucket_a_weights", MappingProxyType(_normalize_weights(self.bucket_a_weights, "bucket_a_weights")))
        object.__setattr__(self, "bucket_b_weights", MappingProxyType(_normalize_weights(self.bucket_b_weights, "bucket_b_weights")))
        object.__setattr__(self, "bucket_d_weights", MappingProxyType(_normalize_weights(self.bucket_d_weights, "bucket_d_weights")))
        object.__setattr__(self, "halted_symbols", _normalize_halted(self.halted_symbols))
        for flag in (
            "apply_monthly_contribution",
            "bucket_d_forward_oos_passed",
            "bucket_d_owner_approved",
            "fuse_halted",
            "expansion_paused",
        ):
            if not isinstance(getattr(self, flag), bool):
                raise ValueError(f"{flag} must be a bool")


@dataclass(frozen=True)
class ShadowTierSummary:
    """End-of-run read-only shadow ledger summary for one capital tier."""

    tier_name: str
    initial_capital_usd: float
    total_contributions_usd: float
    ending_nav_usd: float
    ending_cash_usd: float
    ending_holdings: Mapping[str, int]
    total_fees_usd: float
    mean_idle_cash_ratio: float
    zero_share_event_count: int
    rebalance_count: int
    final_capital_tier: str
    net_return_on_invested: float
    benchmark_comparison: MatchedCashflowDcaReport | None = None


@dataclass(frozen=True)
class MultiTierShadowReport:
    """Simultaneous multi-tier shadow ledger evaluation across shared market steps."""

    tiers: Mapping[str, ShadowTierSummary]
    step_count: int
    start_date: date | None
    end_date: date | None
    read_only_shadow: bool = field(default=True, init=False)


def _validate_steps_and_tiers(
    steps: tuple[ShadowRebalanceStep, ...],
    tiers: tuple[ShadowTierSpec, ...],
    benchmark_symbols: tuple[str, ...],
) -> None:
    if not tiers:
        raise ValueError("tiers must not be empty")
    seen_tiers: set[str] = set()
    for tier in tiers:
        if not isinstance(tier, ShadowTierSpec):
            raise ValueError("tiers must contain ShadowTierSpec instances")
        if tier.tier_name in seen_tiers:
            raise ValueError(f"duplicate tier_name: {tier.tier_name!r}")
        seen_tiers.add(tier.tier_name)

    prev_date: date | None = None
    contribution_months: dict[tuple[int, int], date] = {}
    for step in steps:
        if not isinstance(step, ShadowRebalanceStep):
            raise ValueError("steps must contain ShadowRebalanceStep instances")
        if prev_date is not None and step.session_date <= prev_date:
            raise ValueError("steps must have strictly increasing session_date")
        prev_date = step.session_date

        if step.apply_monthly_contribution:
            ym = (step.session_date.year, step.session_date.month)
            if ym in contribution_months:
                raise ValueError(
                    f"duplicate monthly contribution in {ym[0]}-{ym[1]:02d}: "
                    f"{contribution_months[ym]} and {step.session_date}"
                )
            contribution_months[ym] = step.session_date

        missing_bench = [sym for sym in benchmark_symbols if sym not in step.prices_usd]
        if missing_bench:
            raise ValueError(
                f"missing benchmark price(s) on {step.session_date.isoformat()}: {', '.join(missing_bench)}"
            )


def _build_sleeve_targets_and_caps(
    step: ShadowRebalanceStep,
    alloc: BucketAllocationPlan,
    holdings: Mapping[str, int],
    *,
    expansion_paused: bool,
) -> tuple[list[tuple[str, float]], dict[str, float]]:
    merged_targets: dict[str, float] = {}
    budget_a = alloc.bucket_budgets_usd.get("A", 0.0)
    budget_b = alloc.bucket_budgets_usd.get("B", 0.0)
    budget_d = alloc.bucket_budgets_usd.get("D", 0.0)

    positive_ab_syms: set[str] = set()
    for sym, w in step.bucket_a_weights.items():
        if budget_a > 0.0 and w > 0.0:
            merged_targets[sym] = merged_targets.get(sym, 0.0) + budget_a * w
            positive_ab_syms.add(sym)
    for sym, w in step.bucket_b_weights.items():
        if budget_b > 0.0 and w > 0.0:
            merged_targets[sym] = merged_targets.get(sym, 0.0) + budget_b * w
            positive_ab_syms.add(sym)

    caps: dict[str, float] = {}
    if alloc.bucket_d_active and budget_d > 0.0:
        d_cap = alloc.bucket_d_single_stock_max_usd
        for sym, w in step.bucket_d_weights.items():
            if w > 0.0:
                raw_d_usd = budget_d * w
                capped_d_usd = min(raw_d_usd, d_cap) if d_cap > 0.0 else raw_d_usd
                merged_targets[sym] = merged_targets.get(sym, 0.0) + capped_d_usd
                if sym not in positive_ab_syms and d_cap > 0.0:
                    caps[sym] = d_cap

    if expansion_paused:
        # Block all new buys across every sleeve while keeping existing holdings
        # and still permitting explicit trims/exits.
        for sym in set(merged_targets) | set(holdings):
            held_val = holdings.get(sym, 0) * step.prices_usd[sym]
            if sym in merged_targets:
                merged_targets[sym] = min(merged_targets[sym], held_val)
            elif holdings.get(sym, 0) > 0:
                merged_targets[sym] = held_val

    target_pairs = [(sym, usd) for sym, usd in merged_targets.items() if usd > 0.0]
    return target_pairs, caps


def _simulate_single_tier(
    tier: ShadowTierSpec,
    steps: tuple[ShadowRebalanceStep, ...],
    *,
    ladder_config: BucketLadderConfig,
    slippage_bps: float,
    benchmark_symbols: tuple[str, ...],
) -> ShadowTierSummary:
    cash = float(tier.initial_capital_usd)
    total_contributions = float(tier.initial_capital_usd)
    holdings: dict[str, int] = {}
    total_fees = 0.0
    idle_ratios: list[float] = []
    zero_share_events = 0
    rebalance_count = 0
    dca_points: list[DcaCashFlowPoint] = []

    prev_tier: str | None = None
    for idx, step in enumerate(steps):
        flow_usd = float(tier.initial_capital_usd) if idx == 0 else 0.0
        if step.apply_monthly_contribution and tier.monthly_contribution_usd > 0.0:
            cash += tier.monthly_contribution_usd
            total_contributions += tier.monthly_contribution_usd
            flow_usd += tier.monthly_contribution_usd

        if benchmark_symbols:
            bench_px = {sym: step.prices_usd[sym] for sym in benchmark_symbols}
            dca_points.append(
                DcaCashFlowPoint(
                    session_date=step.session_date.isoformat(),
                    net_cash_flow_usd=flow_usd,
                    benchmark_prices_usd=bench_px,
                )
            )

        missing_held = [s for s, q in holdings.items() if q > 0 and s not in step.prices_usd]
        if missing_held:
            raise ValueError(f"missing price for held symbols on {step.session_date}: {sorted(missing_held)}")
        held_val = sum(q * step.prices_usd[s] for s, q in holdings.items() if q > 0)
        nav_usd = cash + held_val

        if step.fuse_halted:
            idle_ratios.append((cash / nav_usd) if nav_usd > 0 else 1.0)
            continue

        d_approved = step.bucket_d_forward_oos_passed and step.bucket_d_owner_approved
        alloc = evaluate_bucket_allocation(
            investable_nav_usd=nav_usd,
            bucket_d_approved=d_approved,
            prior_tier=prev_tier,
            config=ladder_config,
        )
        prev_tier = alloc.capital_tier
        paused = step.expansion_paused or alloc.expansion_paused

        target_pairs, caps = _build_sleeve_targets_and_caps(
            step,
            alloc,
            holdings,
            expansion_paused=paused,
        )

        order_plan = compute_merged_whole_share_orders(
            target_dollar_allocations=target_pairs,
            total_available_nav_usd=nav_usd,
            prices_usd=step.prices_usd,
            current_shares=holdings,
            halted_symbols=step.halted_symbols,
            single_symbol_max_usd=caps or None,
            slippage_bps=slippage_bps,
        )

        holdings = {s: q for s, q in order_plan.target_shares.items() if q > 0}
        cash = order_plan.idle_cash_usd
        total_fees += order_plan.estimated_fees_usd
        idle_ratios.append(order_plan.idle_cash_ratio)
        rebalance_count += 1
        if order_plan.zero_share_target_symbols:
            zero_share_events += 1

    last_prices = steps[-1].prices_usd if steps else {}
    ending_nav = cash + sum(q * last_prices[s] for s, q in holdings.items())
    mean_idle = sum(idle_ratios) / len(idle_ratios) if idle_ratios else 1.0
    net_ret = (ending_nav - total_contributions) / total_contributions if total_contributions > 0 else 0.0

    bench_report: MatchedCashflowDcaReport | None = None
    if benchmark_symbols and dca_points:
        bench_report = evaluate_matched_cashflow_dca_benchmark(
            actual_ending_equity_usd=ending_nav,
            observations=dca_points,
            benchmark_symbols=benchmark_symbols,
            cost_bps_oneway=slippage_bps,
            valuation_session_date=steps[-1].session_date.isoformat(),
        )

    return ShadowTierSummary(
        tier_name=tier.tier_name,
        initial_capital_usd=tier.initial_capital_usd,
        total_contributions_usd=total_contributions,
        ending_nav_usd=ending_nav,
        ending_cash_usd=cash,
        ending_holdings=MappingProxyType(dict(sorted(holdings.items()))),
        total_fees_usd=total_fees,
        mean_idle_cash_ratio=mean_idle,
        zero_share_event_count=zero_share_events,
        rebalance_count=rebalance_count,
        final_capital_tier=classify_capital_tier(ending_nav, ladder_config),
        net_return_on_invested=net_ret,
        benchmark_comparison=bench_report,
    )


def run_multi_tier_shadow_ledger(
    steps: Iterable[ShadowRebalanceStep],
    *,
    tiers: Iterable[ShadowTierSpec] = DEFAULT_SHADOW_TIERS,
    ladder_config: BucketLadderConfig | None = None,
    slippage_bps: float = 10.0,
    benchmark_symbols: Sequence[str] = (),
) -> MultiTierShadowReport:
    """Run all configured shadow capital tiers over identical market/signal steps."""
    if isinstance(steps, (str, bytes)):
        raise ValueError("steps must be an iterable of ShadowRebalanceStep, not a string")
    if isinstance(tiers, (str, bytes)):
        raise ValueError("tiers must be an iterable of ShadowTierSpec, not a string")
    if ladder_config is None:
        cfg = BucketLadderConfig()
    elif isinstance(ladder_config, BucketLadderConfig):
        cfg = ladder_config
    else:
        raise ValueError("ladder_config must be a BucketLadderConfig or None")

    slip = _finite_number(slippage_bps, "slippage_bps", allow_zero=True)
    if slip >= 5_000.0:
        raise ValueError("slippage_bps must be < 5000")
    if isinstance(benchmark_symbols, (str, bytes)):
        raise ValueError("benchmark_symbols must be a sequence of symbols, not a bare string")
    norm_bench = tuple(dict.fromkeys(s.strip().upper() for s in benchmark_symbols if isinstance(s, str) and s.strip()))
    if len(norm_bench) != len(benchmark_symbols):
        raise ValueError("benchmark_symbols must contain unique non-empty strings")

    steps_tuple = tuple(steps)
    tiers_tuple = tuple(tiers)
    _validate_steps_and_tiers(steps_tuple, tiers_tuple, norm_bench)

    results = {
        tier.tier_name: _simulate_single_tier(
            tier,
            steps_tuple,
            ladder_config=cfg,
            slippage_bps=slip,
            benchmark_symbols=norm_bench,
        )
        for tier in tiers_tuple
    }

    return MultiTierShadowReport(
        tiers=MappingProxyType(results),
        step_count=len(steps_tuple),
        start_date=steps_tuple[0].session_date if steps_tuple else None,
        end_date=steps_tuple[-1].session_date if steps_tuple else None,
    )
