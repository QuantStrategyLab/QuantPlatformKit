"""Pure-offline Layer 3 AI Sentinel & Web-Console Decision-Card payload builder.

Aggregates pure-offline governance reports (capital tier allocation, Layer 2
Bayesian decay status, execution cost drift, Bucket D 12-month OOS readiness,
and FUSE/isolation health) into redacted, JSON-serializable ``OwnerDecisionCard``
items for web-console approval.

Governance invariants:
- Strictly read-only sentinel (``read_only_sentinel=True``).
- Never auto-executes orders, tier switches, or bucket toggles (``auto_execute=False``).
- Never includes raw account IDs, credentials, hostnames, or cloud resource IDs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
import math
from types import MappingProxyType

from quant_platform_kit.risk.bayesian_confidence_monitor import (
    STATUS_GREEN,
    STATUS_RED,
    VALID_ACTIONS,
    VALID_STATUSES,
    BayesianConfidenceReport,
)
from quant_platform_kit.risk.bucket_capital_ladder import (
    TIER_1,
    TIER_2,
    TIER_3,
    TIER_BELOW,
    BucketAllocationPlan,
)
from quant_platform_kit.risk.execution_cost_drift import ExecutionCostDriftReport

CARD_SEVERITY_INFO = "INFO"
CARD_SEVERITY_WARNING = "WARNING"
CARD_SEVERITY_CRITICAL = "CRITICAL"

_SEVERITY_RANK: dict[str, int] = {
    CARD_SEVERITY_CRITICAL: 0,
    CARD_SEVERITY_WARNING: 1,
    CARD_SEVERITY_INFO: 2,
}

CARD_TYPE_FUSE_OR_ISOLATION = "FUSE_OR_ISOLATION_STATUS"
CARD_TYPE_COST_DRIFT = "EXECUTION_COST_DRIFT"
CARD_TYPE_BAYESIAN_DECAY = "BAYESIAN_CONFIDENCE_ALERT"
CARD_TYPE_TIER_CROSSING = "TIER_CROSSING"
CARD_TYPE_BUCKET_D_REVIEW = "BUCKET_D_12M_REVIEW"

_TIER_RANK: dict[str, int] = {
    TIER_BELOW: 0,
    TIER_1: 1,
    TIER_2: 2,
    TIER_3: 3,
}

_PUBLIC_ISOLATION_CODES: frozenset[str] = frozenset(
    {
        "ISOLATION_UNHEALTHY",
        "PAPER_LIVE_HOST_MISMATCH",
        "GATEWAY_READBACK_UNHEALTHY",
        "CONFIG_DRIFT_DETECTED",
    }
)
_PUBLIC_BAYESIAN_REASONS: frozenset[str] = frozenset(
    {
        "INSUFFICIENT_SAMPLES",
        "NO_ACTIVE_SAMPLES",
        "CONFIDENCE_HEALTHY",
        "EXCESS_RETURN_DECAY_YELLOW",
        "EXCESS_RETURN_DECAY_RED",
        "DRAWDOWN_BREACH_RATE_YELLOW",
        "DRAWDOWN_BREACH_RATE_RED",
        "SLIPPAGE_BREACH_RATE_YELLOW",
        "SLIPPAGE_BREACH_RATE_RED",
        "EARLY_DRAWDOWN_BREACH_WARNING",
        "EARLY_SLIPPAGE_BREACH_WARNING",
    }
)


def _strict_date(value: object, name: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f"{name} must be a datetime.date (not datetime)")
    return value


def _strict_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


def _strict_non_neg_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _validate_evidence(evidence: Mapping[str, str | int | float | bool]) -> Mapping[str, str | int | float | bool]:
    if not isinstance(evidence, Mapping):
        raise ValueError("evidence must be a mapping")
    clean: dict[str, str | int | float | bool] = {}
    for key, val in evidence.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("evidence keys must be non-empty strings")
        if isinstance(val, (str, bool, int)):
            clean[key] = val
        elif isinstance(val, float):
            if not math.isfinite(val):
                raise ValueError(f"evidence[{key!r}] must be a finite float")
            clean[key] = val
        else:
            raise ValueError(f"evidence[{key!r}] must be a JSON-safe scalar (str, bool, int, finite float)")
    return MappingProxyType(clean)


def _sanitize_isolation_code(raw_reason: str) -> str:
    norm = raw_reason.strip().upper()
    if norm in _PUBLIC_ISOLATION_CODES:
        return norm
    return "ISOLATION_UNHEALTHY"


def _sanitize_bayesian_reasons(reasons: Sequence[str]) -> str:
    safe = [r if r in _PUBLIC_BAYESIAN_REASONS else "GOVERNANCE_ALERT" for r in reasons]
    return ",".join(safe)


@dataclass(frozen=True)
class OwnerDecisionCard:
    """Single redacted decision card for the web console approval queue."""

    card_id: str
    card_type: str
    severity: str
    title: str
    summary: str
    recommended_action: str
    evidence: Mapping[str, str | int | float | bool]
    requires_owner_signoff: bool = field(default=True, init=False)
    auto_execute: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.card_id, str) or not self.card_id.strip():
            raise ValueError("card_id must be a non-empty string")
        if self.severity not in _SEVERITY_RANK:
            raise ValueError(f"unsupported severity: {self.severity!r}")
        object.__setattr__(self, "evidence", _validate_evidence(self.evidence))

    def to_dict(self) -> dict[str, object]:
        return {
            "card_id": self.card_id,
            "card_type": self.card_type,
            "severity": self.severity,
            "title": self.title,
            "summary": self.summary,
            "recommended_action": self.recommended_action,
            "evidence": dict(self.evidence),
            "requires_owner_signoff": self.requires_owner_signoff,
            "auto_execute": self.auto_execute,
        }


@dataclass(frozen=True)
class SentinelDecisionBundle:
    """Deterministic collection of pending owner decision cards."""

    as_of_date: date
    cards: tuple[OwnerDecisionCard, ...]
    highest_severity: str = field(init=False)
    pending_signoff_count: int = field(init=False)
    read_only_sentinel: bool = field(default=True, init=False)
    auto_execute_allowed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        _strict_date(self.as_of_date, "as_of_date")
        cards_tuple = tuple(self.cards)
        seen_ids: set[str] = set()
        for card in cards_tuple:
            if not isinstance(card, OwnerDecisionCard):
                raise ValueError("cards must contain OwnerDecisionCard instances")
            if card.card_id in seen_ids:
                raise ValueError(f"duplicate card_id in bundle: {card.card_id!r}")
            seen_ids.add(card.card_id)
        sorted_cards = tuple(sorted(cards_tuple, key=lambda c: (_SEVERITY_RANK[c.severity], c.card_type, c.card_id)))
        object.__setattr__(self, "cards", sorted_cards)
        object.__setattr__(self, "highest_severity", sorted_cards[0].severity if sorted_cards else CARD_SEVERITY_INFO)
        object.__setattr__(self, "pending_signoff_count", len(sorted_cards))

    def to_dict(self) -> dict[str, object]:
        return {
            "as_of_date": self.as_of_date.isoformat(),
            "cards": [card.to_dict() for card in self.cards],
            "highest_severity": self.highest_severity,
            "pending_signoff_count": self.pending_signoff_count,
            "read_only_sentinel": self.read_only_sentinel,
            "auto_execute_allowed": self.auto_execute_allowed,
        }


def _append_safety_cards(
    cards: list[OwnerDecisionCard],
    *,
    as_of_iso: str,
    fuse_halted: bool,
    isolation_healthy: bool,
    isolation_reason: str,
    cost_drift_report: ExecutionCostDriftReport | None,
) -> None:
    if fuse_halted or not isolation_healthy:
        reasons = []
        if fuse_halted:
            reasons.append("FUSE_HALTED")
        if not isolation_healthy:
            reasons.append(_sanitize_isolation_code(isolation_reason))
        cards.append(
            OwnerDecisionCard(
                card_id=f"fuse-isolation-{as_of_iso}",
                card_type=CARD_TYPE_FUSE_OR_ISOLATION,
                severity=CARD_SEVERITY_CRITICAL,
                title="Safety halt active — new buys paused",
                summary="FUSE or environment isolation tripped. Existing holdings stay put until you inspect and clear it.",
                recommended_action="HOLD_HALT_AND_INSPECT",
                evidence={
                    "fuse_halted": fuse_halted,
                    "isolation_healthy": isolation_healthy,
                    "reasons": ",".join(reasons),
                },
            )
        )

    if cost_drift_report is not None and cost_drift_report.pause_promotion:
        cards.append(
            OwnerDecisionCard(
                card_id=f"cost-drift-{as_of_iso}",
                card_type=CARD_TYPE_COST_DRIFT,
                severity=CARD_SEVERITY_WARNING,
                title="Trading costs ran above model — promotion paused",
                summary="Realized slippage or commissions crossed the safety cap. Capital upgrades are on hold until costs settle.",
                recommended_action="PAUSE_CAPITAL_PROMOTION",
                evidence={
                    "sample_count": cost_drift_report.sample_count,
                    "median_slippage_bps": round(cost_drift_report.median_slippage_bps, 2),
                    "p95_slippage_bps": round(cost_drift_report.p95_slippage_bps, 2),
                    "breach_reasons": ",".join(cost_drift_report.breach_reasons),
                },
            )
        )


def _append_bayesian_cards(
    cards: list[OwnerDecisionCard],
    *,
    as_of_date: date,
    as_of_iso: str,
    bayesian_reports: Sequence[BayesianConfidenceReport],
) -> None:
    seen_buckets: set[str] = set()
    for rep in bayesian_reports:
        if not isinstance(rep, BayesianConfidenceReport):
            raise ValueError("bayesian_reports must contain BayesianConfidenceReport instances")
        if rep.bucket_id in seen_buckets:
            raise ValueError(f"duplicate bayesian report for bucket {rep.bucket_id!r}")
        seen_buckets.add(rep.bucket_id)
        if rep.overall_status not in VALID_STATUSES:
            raise ValueError(f"unsupported bayesian status: {rep.overall_status!r}")
        if rep.recommended_action not in VALID_ACTIONS:
            raise ValueError(f"unsupported bayesian action: {rep.recommended_action!r}")
        if rep.latest_period_end is not None and rep.latest_period_end > as_of_date:
            raise ValueError(
                f"bayesian report for {rep.bucket_id} has period_end {rep.latest_period_end} after as_of_date {as_of_date}"
            )
        if rep.overall_status == STATUS_GREEN:
            continue

        sev = CARD_SEVERITY_CRITICAL if rep.overall_status == STATUS_RED else CARD_SEVERITY_WARNING
        primary = rep.primary_source or "NONE"
        action_hint = (
            "Consider pausing new deposits or suspending this bucket."
            if rep.overall_status == STATUS_RED
            else "Review whether to trim this bucket's target weight."
        )
        cards.append(
            OwnerDecisionCard(
                card_id=f"bayesian-{rep.bucket_id.lower()}-{primary.lower()}-{as_of_iso}",
                card_type=CARD_TYPE_BAYESIAN_DECAY,
                severity=sev,
                title=f"{rep.bucket_id} performance check: {rep.overall_status}",
                summary=f"Recent {primary} quarters weakened. {action_hint} Strategy rules stay unchanged.",
                recommended_action=rep.recommended_action,
                evidence={
                    "bucket_id": rep.bucket_id,
                    "primary_source": primary,
                    "status": rep.overall_status,
                    "reason_codes": _sanitize_bayesian_reasons(rep.reason_codes),
                    "parameter_mutation_allowed": False,
                },
            )
        )


def _append_tier_and_bucket_d_cards(
    cards: list[OwnerDecisionCard],
    *,
    as_of_iso: str,
    current_allocation: BucketAllocationPlan,
    previous_tier: str | None,
    bucket_d_forward_oos_months: int,
    bucket_d_forward_oos_passed: bool,
    expansion_allowed: bool,
) -> None:
    if previous_tier is not None and current_allocation.capital_tier != previous_tier:
        is_upgrade = _TIER_RANK[current_allocation.capital_tier] > _TIER_RANK[previous_tier]
        if is_upgrade and expansion_allowed:
            cards.append(
                OwnerDecisionCard(
                    card_id=f"tier-crossing-{current_allocation.capital_tier.lower()}-{as_of_iso}",
                    card_type=CARD_TYPE_TIER_CROSSING,
                    severity=CARD_SEVERITY_INFO,
                    title=f"Capital crossed into {current_allocation.capital_tier}",
                    summary=f"Account moved from {previous_tier} to {current_allocation.capital_tier}. Review the updated bucket split and broker routing before turning it on.",
                    recommended_action="REVIEW_AND_APPROVE_TIER_CONFIG",
                    evidence={
                        "previous_tier": previous_tier,
                        "new_tier": current_allocation.capital_tier,
                        "broker_route_count": len(current_allocation.broker_routes),
                        "bucket_d_eligible": current_allocation.bucket_d_eligible,
                    },
                )
            )
        elif not is_upgrade:
            cards.append(
                OwnerDecisionCard(
                    card_id=f"tier-regression-{current_allocation.capital_tier.lower()}-{as_of_iso}",
                    card_type=CARD_TYPE_TIER_CROSSING,
                    severity=CARD_SEVERITY_WARNING,
                    title=f"Capital stepped down to {current_allocation.capital_tier}",
                    summary=f"Account moved from {previous_tier} to {current_allocation.capital_tier}. New expansion is paused while existing positions stay intact.",
                    recommended_action="HOLD_EXISTING_AND_PAUSE_EXPANSION",
                    evidence={
                        "previous_tier": previous_tier,
                        "new_tier": current_allocation.capital_tier,
                        "expansion_paused": True,
                    },
                )
            )

    if (
        expansion_allowed
        and current_allocation.capital_tier == TIER_3
        and current_allocation.bucket_d_eligible
        and bucket_d_forward_oos_months >= 12
        and bucket_d_forward_oos_passed
        and not current_allocation.bucket_d_active
    ):
        cards.append(
            OwnerDecisionCard(
                card_id=f"bucket-d-12m-review-{as_of_iso}",
                card_type=CARD_TYPE_BUCKET_D_REVIEW,
                severity=CARD_SEVERITY_INFO,
                title="Bucket D passed 12-month forward check",
                summary="Capital is above the $50k floor and 12 months of forward tracking passed. Decide whether to enable Bucket D.",
                recommended_action="REVIEW_BUCKET_D_ACTIVATION",
                evidence={
                    "tier": current_allocation.capital_tier,
                    "forward_oos_months": bucket_d_forward_oos_months,
                    "forward_oos_passed": bucket_d_forward_oos_passed,
                },
            )
        )


def build_sentinel_decision_cards(
    *,
    as_of_date: date,
    current_allocation: BucketAllocationPlan,
    previous_tier: str | None = None,
    bayesian_reports: Sequence[BayesianConfidenceReport] = (),
    cost_drift_report: ExecutionCostDriftReport | None = None,
    bucket_d_forward_oos_months: int = 0,
    bucket_d_forward_oos_passed: bool = False,
    fuse_halted: bool = False,
    isolation_healthy: bool = True,
    isolation_reason: str = "",
) -> SentinelDecisionBundle:
    """Build deterministic, redacted web-console decision cards from offline reports."""
    _strict_date(as_of_date, "as_of_date")
    if not isinstance(current_allocation, BucketAllocationPlan):
        raise ValueError("current_allocation must be a BucketAllocationPlan")
    if previous_tier is not None and previous_tier not in _TIER_RANK:
        raise ValueError(f"unsupported previous_tier: {previous_tier!r}")
    if cost_drift_report is not None and not isinstance(cost_drift_report, ExecutionCostDriftReport):
        raise ValueError("cost_drift_report must be an ExecutionCostDriftReport or None")
    _strict_non_neg_int(bucket_d_forward_oos_months, "bucket_d_forward_oos_months")
    _strict_bool(bucket_d_forward_oos_passed, "bucket_d_forward_oos_passed")
    _strict_bool(fuse_halted, "fuse_halted")
    _strict_bool(isolation_healthy, "isolation_healthy")
    if not isinstance(isolation_reason, str):
        raise ValueError("isolation_reason must be a string")

    as_of_iso = as_of_date.isoformat()
    cards: list[OwnerDecisionCard] = []

    _append_safety_cards(
        cards,
        as_of_iso=as_of_iso,
        fuse_halted=fuse_halted,
        isolation_healthy=isolation_healthy,
        isolation_reason=isolation_reason,
        cost_drift_report=cost_drift_report,
    )
    _append_bayesian_cards(
        cards,
        as_of_date=as_of_date,
        as_of_iso=as_of_iso,
        bayesian_reports=bayesian_reports,
    )

    cost_paused = cost_drift_report is not None and cost_drift_report.pause_promotion
    expansion_allowed = (
        not fuse_halted
        and isolation_healthy
        and not current_allocation.expansion_paused
        and not cost_paused
    )
    _append_tier_and_bucket_d_cards(
        cards,
        as_of_iso=as_of_iso,
        current_allocation=current_allocation,
        previous_tier=previous_tier,
        bucket_d_forward_oos_months=bucket_d_forward_oos_months,
        bucket_d_forward_oos_passed=bucket_d_forward_oos_passed,
        expansion_allowed=expansion_allowed,
    )

    return SentinelDecisionBundle(as_of_date=as_of_date, cards=tuple(cards))
