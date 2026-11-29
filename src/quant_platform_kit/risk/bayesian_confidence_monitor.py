"""Pure-offline Layer 2 quarterly source-separated Bayesian confidence monitor.

Tracks per-bucket quarterly forward excess return and drawdown/slippage breach
rates using conjugate Normal-Normal and Beta-Binomial posteriors. Observations
are strictly partitioned by source (``SHADOW``, ``PAPER``, ``LIVE``) and never
pooled across channels. Inactive channels contribute zero samples.

Governance invariants:
- Never mutates strategy signal parameters online (``parameter_mutation_allowed=False``).
- Never auto-executes weight changes or suspensions (``auto_execution_allowed=False``).
- Zero broker, cloud, or network I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
import math
import re
from types import MappingProxyType

OBSERVATION_SOURCES: frozenset[str] = frozenset({"SHADOW", "PAPER", "LIVE"})
SOURCE_FIDELITY_ORDER: tuple[str, ...] = ("LIVE", "PAPER", "SHADOW")

STATUS_GREEN = "GREEN"
STATUS_YELLOW = "YELLOW"
STATUS_RED = "RED"
VALID_STATUSES: frozenset[str] = frozenset({STATUS_GREEN, STATUS_YELLOW, STATUS_RED})
_STATUS_RANK: dict[str, int] = {STATUS_GREEN: 0, STATUS_YELLOW: 1, STATUS_RED: 2}

ACTION_HOLD_CONFIG = "HOLD_CONFIG"
ACTION_REVIEW_REDUCE_WEIGHT = "REVIEW_REDUCE_WEIGHT"
ACTION_PAUSE_CONTRIBUTIONS = "PAUSE_CONTRIBUTIONS"
ACTION_SUSPEND_BUCKET = "SUSPEND_BUCKET"
VALID_ACTIONS: frozenset[str] = frozenset(
    {
        ACTION_HOLD_CONFIG,
        ACTION_REVIEW_REDUCE_WEIGHT,
        ACTION_PAUSE_CONTRIBUTIONS,
        ACTION_SUSPEND_BUCKET,
    }
)
_ACTION_RANK: dict[str, int] = {
    ACTION_HOLD_CONFIG: 0,
    ACTION_REVIEW_REDUCE_WEIGHT: 1,
    ACTION_PAUSE_CONTRIBUTIONS: 2,
    ACTION_SUSPEND_BUCKET: 3,
}

_BUCKET_ID_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,31}$")
_MIN_PARAM_SCALE = 1e-6
_MAX_PARAM_SCALE = 1e6


def _finite_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _strict_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def _strict_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


def _strict_date(value: object, name: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f"{name} must be a datetime.date (not datetime)")
    return value


def _normalize_bucket_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("bucket_id must be a non-empty string")
    norm = value.strip().upper()
    if not _BUCKET_ID_RE.match(norm):
        raise ValueError("bucket_id must match ^[A-Z0-9][A-Z0-9_-]{0,31}$")
    return norm


def _normalize_source(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("source must be a string in {'SHADOW', 'PAPER', 'LIVE'}")
    norm = value.strip().upper()
    if norm not in OBSERVATION_SOURCES:
        raise ValueError(f"unsupported observation source: {value!r}")
    return norm


def _calendar_quarter(day: date) -> tuple[int, int]:
    return (day.year, (day.month - 1) // 3 + 1)


def _normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _resolve_config(config: BayesianMonitorConfig | None) -> BayesianMonitorConfig:
    if config is None:
        return BayesianMonitorConfig()
    if not isinstance(config, BayesianMonitorConfig):
        raise ValueError("config must be a BayesianMonitorConfig or None")
    return config


def _materialize_observations(observations: Iterable[QuarterlyBucketObservation]) -> tuple[QuarterlyBucketObservation, ...]:
    if isinstance(observations, (str, bytes)):
        raise ValueError("observations must be an iterable of QuarterlyBucketObservation, not a string")
    return tuple(observations)


@dataclass(frozen=True)
class QuarterlyBucketObservation:
    """Single quarterly forward observation for one bucket and one source."""

    bucket_id: str
    source: str
    period_end: date
    excess_return: float
    drawdown_breached: bool
    slippage_breached: bool = False
    is_active_channel: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "bucket_id", _normalize_bucket_id(self.bucket_id))
        object.__setattr__(self, "source", _normalize_source(self.source))
        _strict_date(self.period_end, "period_end")
        excess = _finite_float(self.excess_return, "excess_return")
        object.__setattr__(self, "excess_return", excess)
        _strict_bool(self.drawdown_breached, "drawdown_breached")
        _strict_bool(self.slippage_breached, "slippage_breached")
        _strict_bool(self.is_active_channel, "is_active_channel")


@dataclass(frozen=True)
class BayesianMonitorConfig:
    """Conjugate priors and governance alert thresholds for Layer 2 decay monitoring."""

    prior_mean_quarterly: float = 0.0
    prior_std_quarterly: float = 0.04
    observation_std_quarterly: float = 0.06
    prior_breach_alpha: float = 0.5
    prior_breach_beta: float = 4.5
    min_quarters_for_action: int = 4
    yellow_prob_negative_threshold: float = 0.70
    red_prob_negative_threshold: float = 0.85
    yellow_breach_prob_threshold: float = 0.25
    red_breach_prob_threshold: float = 0.40

    def __post_init__(self) -> None:
        _finite_float(self.prior_mean_quarterly, "prior_mean_quarterly")
        p_std = _finite_float(self.prior_std_quarterly, "prior_std_quarterly")
        o_std = _finite_float(self.observation_std_quarterly, "observation_std_quarterly")
        alpha = _finite_float(self.prior_breach_alpha, "prior_breach_alpha")
        beta = _finite_float(self.prior_breach_beta, "prior_breach_beta")
        min_q = _strict_int(self.min_quarters_for_action, "min_quarters_for_action")
        y_neg = _finite_float(self.yellow_prob_negative_threshold, "yellow_prob_negative_threshold")
        r_neg = _finite_float(self.red_prob_negative_threshold, "red_prob_negative_threshold")
        y_br = _finite_float(self.yellow_breach_prob_threshold, "yellow_breach_prob_threshold")
        r_br = _finite_float(self.red_breach_prob_threshold, "red_breach_prob_threshold")

        for name, val in (
            ("prior_std_quarterly", p_std),
            ("observation_std_quarterly", o_std),
            ("prior_breach_alpha", alpha),
            ("prior_breach_beta", beta),
        ):
            if not (_MIN_PARAM_SCALE <= val <= _MAX_PARAM_SCALE):
                raise ValueError(f"{name} must be within [{_MIN_PARAM_SCALE}, {_MAX_PARAM_SCALE}]")
        if min_q < 1:
            raise ValueError("min_quarters_for_action must be >= 1")
        if not (0.0 < y_neg < r_neg < 1.0):
            raise ValueError("require 0 < yellow_prob_negative_threshold < red_prob_negative_threshold < 1")
        if not (0.0 < y_br < r_br < 1.0):
            raise ValueError("require 0 < yellow_breach_prob_threshold < red_breach_prob_threshold < 1")


@dataclass(frozen=True)
class SourcePosteriorReport:
    """Posterior confidence and governance recommendation for one source."""

    bucket_id: str
    source: str
    sample_count: int
    ignored_inactive_count: int
    sufficient_samples: bool
    latest_period_end: date | None
    posterior_mean_quarterly: float
    posterior_std_quarterly: float
    prob_negative_excess: float
    drawdown_breach_count: int
    posterior_drawdown_breach_prob: float
    slippage_breach_count: int
    posterior_slippage_breach_prob: float
    status: str
    recommended_action: str
    reason_codes: tuple[str, ...]
    parameter_mutation_allowed: bool = field(default=False, init=False)
    auto_execution_allowed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "bucket_id", _normalize_bucket_id(self.bucket_id))
        object.__setattr__(self, "source", _normalize_source(self.source))
        if self.latest_period_end is not None:
            _strict_date(self.latest_period_end, "latest_period_end")
        if self.status not in VALID_STATUSES:
            raise ValueError(f"unsupported status: {self.status!r}")
        if self.recommended_action not in VALID_ACTIONS:
            raise ValueError(f"unsupported recommended_action: {self.recommended_action!r}")


@dataclass(frozen=True)
class BayesianConfidenceReport:
    """Source-separated Bayesian confidence report for a single bucket."""

    bucket_id: str
    by_source: Mapping[str, SourcePosteriorReport]
    primary_source: str | None
    latest_period_end: date | None
    overall_status: str
    recommended_action: str
    reason_codes: tuple[str, ...]
    parameter_mutation_allowed: bool = field(default=False, init=False)
    auto_execution_allowed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "bucket_id", _normalize_bucket_id(self.bucket_id))
        if self.primary_source is not None:
            object.__setattr__(self, "primary_source", _normalize_source(self.primary_source))
        if self.latest_period_end is not None:
            _strict_date(self.latest_period_end, "latest_period_end")
        if self.overall_status not in VALID_STATUSES:
            raise ValueError(f"unsupported overall_status: {self.overall_status!r}")
        if self.recommended_action not in VALID_ACTIONS:
            raise ValueError(f"unsupported recommended_action: {self.recommended_action!r}")
        object.__setattr__(self, "by_source", MappingProxyType(dict(self.by_source)))


def _filter_and_validate_source_observations(
    bucket_id: str,
    source: str,
    observations: tuple[QuarterlyBucketObservation, ...],
) -> tuple[list[QuarterlyBucketObservation], int]:
    active: list[QuarterlyBucketObservation] = []
    ignored_inactive = 0
    last_period: date | None = None
    seen_quarters: set[tuple[int, int]] = set()

    for obs in observations:
        if not isinstance(obs, QuarterlyBucketObservation):
            raise ValueError("observations must contain QuarterlyBucketObservation instances")
        if obs.bucket_id != bucket_id:
            raise ValueError(f"observation bucket_id {obs.bucket_id!r} != expected {bucket_id!r}")
        if obs.source != source:
            raise ValueError(f"observation source {obs.source!r} != expected {source!r}")
        if not obs.is_active_channel:
            ignored_inactive += 1
            continue
        if last_period is not None and obs.period_end <= last_period:
            raise ValueError("active observations within a source must have strictly increasing period_end")
        qtr = _calendar_quarter(obs.period_end)
        if qtr in seen_quarters:
            raise ValueError(f"duplicate calendar quarter {qtr[0]}-Q{qtr[1]} in source {source}")
        seen_quarters.add(qtr)
        last_period = obs.period_end
        active.append(obs)

    return active, ignored_inactive


def _classify_posterior_governance(
    *,
    sample_count: int,
    dd_count: int,
    slip_count: int,
    prob_negative_excess: float,
    posterior_dd_prob: float,
    posterior_slip_prob: float,
    cfg: BayesianMonitorConfig,
) -> tuple[str, str, tuple[str, ...]]:
    if sample_count == 0:
        return STATUS_GREEN, ACTION_HOLD_CONFIG, ("INSUFFICIENT_SAMPLES",)

    reasons: list[str] = []
    neg_red = prob_negative_excess >= cfg.red_prob_negative_threshold
    neg_yellow = prob_negative_excess >= cfg.yellow_prob_negative_threshold
    dd_red = posterior_dd_prob >= cfg.red_breach_prob_threshold
    dd_yellow = posterior_dd_prob >= cfg.yellow_breach_prob_threshold
    slip_red = posterior_slip_prob >= cfg.red_breach_prob_threshold
    slip_yellow = posterior_slip_prob >= cfg.yellow_breach_prob_threshold

    if sample_count >= cfg.min_quarters_for_action:
        if neg_red:
            reasons.append("EXCESS_RETURN_DECAY_RED")
        if dd_red:
            reasons.append("DRAWDOWN_BREACH_RATE_RED")
        if slip_red:
            reasons.append("SLIPPAGE_BREACH_RATE_RED")
        if neg_red and dd_red:
            return STATUS_RED, ACTION_SUSPEND_BUCKET, tuple(reasons)
        if neg_red or dd_red or slip_red:
            return STATUS_RED, ACTION_PAUSE_CONTRIBUTIONS, tuple(reasons)

        if neg_yellow:
            reasons.append("EXCESS_RETURN_DECAY_YELLOW")
        if dd_yellow:
            reasons.append("DRAWDOWN_BREACH_RATE_YELLOW")
        if slip_yellow:
            reasons.append("SLIPPAGE_BREACH_RATE_YELLOW")
        if reasons:
            return STATUS_YELLOW, ACTION_REVIEW_REDUCE_WEIGHT, tuple(reasons)
        return STATUS_GREEN, ACTION_HOLD_CONFIG, ("CONFIDENCE_HEALTHY",)

    # Below min_quarters_for_action: require >=2 actual breaches of the flagged type
    if dd_count >= 2 and dd_red:
        reasons.append("EARLY_DRAWDOWN_BREACH_WARNING")
    if slip_count >= 2 and slip_red:
        reasons.append("EARLY_SLIPPAGE_BREACH_WARNING")
    if reasons:
        return STATUS_YELLOW, ACTION_REVIEW_REDUCE_WEIGHT, tuple(reasons)

    return STATUS_GREEN, ACTION_HOLD_CONFIG, ("INSUFFICIENT_SAMPLES",)


def evaluate_source_posterior(
    bucket_id: str,
    source: str,
    observations: Iterable[QuarterlyBucketObservation],
    *,
    config: BayesianMonitorConfig | None = None,
) -> SourcePosteriorReport:
    """Compute conjugate Normal-Normal + Beta-Binomial posteriors for one source."""
    norm_bucket = _normalize_bucket_id(bucket_id)
    norm_source = _normalize_source(source)
    cfg = _resolve_config(config)
    obs_tuple = _materialize_observations(observations)

    active, ignored_inactive = _filter_and_validate_source_observations(norm_bucket, norm_source, obs_tuple)
    n = len(active)

    prior_prec = 1.0 / (cfg.prior_std_quarterly**2)
    obs_prec = 1.0 / (cfg.observation_std_quarterly**2)
    post_prec = prior_prec + n * obs_prec
    excess_sum = sum(obs.excess_return for obs in active)
    post_mean = (prior_prec * cfg.prior_mean_quarterly + obs_prec * excess_sum) / post_prec
    post_std = math.sqrt(1.0 / post_prec)
    prob_neg = _normal_cdf(-post_mean / post_std)

    dd_count = sum(1 for obs in active if obs.drawdown_breached)
    slip_count = sum(1 for obs in active if obs.slippage_breached)
    denom = cfg.prior_breach_alpha + cfg.prior_breach_beta + n
    post_dd_prob = (cfg.prior_breach_alpha + dd_count) / denom
    post_slip_prob = (cfg.prior_breach_alpha + slip_count) / denom

    for name, val in (
        ("posterior_mean_quarterly", post_mean),
        ("posterior_std_quarterly", post_std),
        ("prob_negative_excess", prob_neg),
        ("posterior_drawdown_breach_prob", post_dd_prob),
        ("posterior_slippage_breach_prob", post_slip_prob),
    ):
        _finite_float(val, name)

    status, action, reasons = _classify_posterior_governance(
        sample_count=n,
        dd_count=dd_count,
        slip_count=slip_count,
        prob_negative_excess=prob_neg,
        posterior_dd_prob=post_dd_prob,
        posterior_slip_prob=post_slip_prob,
        cfg=cfg,
    )

    return SourcePosteriorReport(
        bucket_id=norm_bucket,
        source=norm_source,
        sample_count=n,
        ignored_inactive_count=ignored_inactive,
        sufficient_samples=n >= cfg.min_quarters_for_action,
        latest_period_end=active[-1].period_end if active else None,
        posterior_mean_quarterly=post_mean,
        posterior_std_quarterly=post_std,
        prob_negative_excess=prob_neg,
        drawdown_breach_count=dd_count,
        posterior_drawdown_breach_prob=post_dd_prob,
        slippage_breach_count=slip_count,
        posterior_slippage_breach_prob=post_slip_prob,
        status=status,
        recommended_action=action,
        reason_codes=reasons,
    )


def evaluate_bucket_bayesian_confidence(
    bucket_id: str,
    observations: Iterable[QuarterlyBucketObservation],
    *,
    config: BayesianMonitorConfig | None = None,
) -> BayesianConfidenceReport:
    """Evaluate a bucket's quarterly Bayesian confidence with strict source separation."""
    norm_bucket = _normalize_bucket_id(bucket_id)
    cfg = _resolve_config(config)
    obs_tuple = _materialize_observations(observations)

    grouped: dict[str, list[QuarterlyBucketObservation]] = {src: [] for src in SOURCE_FIDELITY_ORDER}
    for obs in obs_tuple:
        if not isinstance(obs, QuarterlyBucketObservation):
            raise ValueError("observations must contain QuarterlyBucketObservation instances")
        if obs.bucket_id != norm_bucket:
            raise ValueError(f"observation bucket_id {obs.bucket_id!r} != expected {norm_bucket!r}")
        grouped[obs.source].append(obs)

    by_source: dict[str, SourcePosteriorReport] = {}
    for src in SOURCE_FIDELITY_ORDER:
        if grouped[src]:
            by_source[src] = evaluate_source_posterior(norm_bucket, src, grouped[src], config=cfg)

    active_reports = [by_source[src] for src in SOURCE_FIDELITY_ORDER if src in by_source and by_source[src].sample_count > 0]
    if not active_reports:
        return BayesianConfidenceReport(
            bucket_id=norm_bucket,
            by_source=by_source,
            primary_source=None,
            latest_period_end=None,
            overall_status=STATUS_GREEN,
            recommended_action=ACTION_HOLD_CONFIG,
            reason_codes=("NO_ACTIVE_SAMPLES",),
        )

    primary_report = active_reports[0]
    latest_end = max(rep.latest_period_end for rep in active_reports if rep.latest_period_end is not None)

    # Preserve highest-fidelity primary_source, but never let an insufficient-sample
    # higher-fidelity channel mask an active YELLOW/RED alert from another channel.
    governing = primary_report
    if not primary_report.sufficient_samples:
        worst = max(
            active_reports,
            key=lambda r: (_STATUS_RANK[r.status], _ACTION_RANK[r.recommended_action]),
        )
        if _STATUS_RANK[worst.status] > _STATUS_RANK[primary_report.status]:
            governing = worst

    return BayesianConfidenceReport(
        bucket_id=norm_bucket,
        by_source=by_source,
        primary_source=primary_report.source,
        latest_period_end=latest_end,
        overall_status=governing.status,
        recommended_action=governing.recommended_action,
        reason_codes=governing.reason_codes,
    )
