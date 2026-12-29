"""Risk tier budgets and pilot loss limit checks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal, localcontext
from types import MappingProxyType
from typing import TYPE_CHECKING

from quant_platform_kit.risk.capital_scaling import LAMBDA_STEPS

if TYPE_CHECKING:
    from quant_platform_kit.risk.v2_policy import V2PolicySpec

_V2_RISK_TIERS = ("CAPITAL_PRESERVATION", "BALANCED_COMPOUNDING", "GROWTH_COMPOUNDING")
LOSS_LIMIT_BUDGETS = MappingProxyType({f"LOSS_LIMIT_{p}": p / 100 for p in (15, 20, 25, 30, 35, 40)})
V2_PILOT_TIERS = (*_V2_RISK_TIERS, *LOSS_LIMIT_BUDGETS)
_EXPECTED_TIER_DD_BUDGETS: dict[str, Decimal] = {
    "CAPITAL_PRESERVATION": Decimal("0.15"),
    "BALANCED_COMPOUNDING": Decimal("0.30"),
    "GROWTH_COMPOUNDING": Decimal("0.50"),
}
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


def _lower(data, cap, binding, spec, now):
    from quant_platform_kit.risk.pilot_execution_limits import _names, _parse_limits, _require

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


def _lambda_ref(spec: V2PolicySpec, tier: str) -> Decimal:
    from quant_platform_kit.risk.pilot_execution_limits import _CONTEXT, _require

    budget = spec.capital_scaling_config(tier).dd_budget
    index = spec.lambda_curve.select(budget)
    _require(index is not None)
    with localcontext(_CONTEXT):
        return Decimal(index) / LAMBDA_STEPS


def _approval_terms(limits, cap, nav):
    steps = [step for step in (limits, limits.lower_limits) if step]
    terms = dict(binding=vars(cap.binding), step=cap.step, nav=nav,
                 steps=[[step.cap_record.max_loss, step.max_daily_loss_usd, sorted(step.books or ())]
                        for step in steps])
    if limits.risk_tier.startswith("LOSS_LIMIT_"):
        terms["risk_tiers"] = [step.risk_tier for step in steps]
    return terms
