"""Closed trend approvals, persisted limits and exposure of the ninth product."""

from dataclasses import replace
from decimal import Decimal as D
import json

import pytest

from quant_platform_kit.common._pilot_approval import _execution_limits, _limits_within
from quant_platform_kit.common.pilot_reservations import PilotCapRejected, _parse
from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError, parse_pilot_execution_limits
from pilot_reservation_support import guard
from test_pilot_execution_limits import (
    BINDING, BUY, CAP, CAP_RAW, NOW, SIGNALS, SPEC, batch, check, document, parse, quote, substitution_digest,
)

TREND = dict(symbol="DBMF", base_bps=1000, max_bps=1000, shy_floor_bps=1500)


def approved(symbols=(*SIGNALS, "DBMF")):
    return document(symbols, substitutions={"DBMF": "DBMF"}) | {"trend": TREND.copy()}


@pytest.mark.parametrize("terms", [
    None, {}, [], {"symbol": "DBMF"}, TREND | {"symbol": "OTHER"}, TREND | {"lane": "live"},
    TREND | {"base_bps": 1000.0}, TREND | {"max_bps": "1500"},
    TREND | {"max_bps": 1501}, TREND | {"shy_floor_bps": 1499}, TREND | {"base_bps": 1001},
])
def test_closed_terms(terms):
    with pytest.raises(PilotLimitError):
        parse(approved() | {"trend": terms})


@pytest.mark.parametrize("tier,reference", [
    ("CAPITAL_PRESERVATION", .35), ("BALANCED_COMPOUNDING", .65), ("GROWTH_COMPOUNDING", 1.),
])
def test_named_tier_requires_original_floor(tier, reference):
    with pytest.raises(PilotLimitError):
        parse(dict(approved(), risk_tier=tier, lambda_ref=reference, trend=dict(TREND, shy_floor_bps=1000)))


@pytest.mark.parametrize("floor", [1000., 1500., "1000", True, 999, 1001])
def test_label_requires_exact_floor(floor):
    with pytest.raises(PilotLimitError):
        parse(dict(approved(), risk_tier="LOSS_LIMIT_30", trend=dict(TREND, shy_floor_bps=floor)))


def test_duplicate_nested_term():
    raw = json.dumps(approved()).replace('"base_bps": 1000', '"base_bps": 1000, "base_bps": 1000')
    with pytest.raises(PilotLimitError):
        parse_pilot_execution_limits(raw, binding=BINDING, cap_record=CAP, spec=SPEC, now=NOW)


@pytest.mark.parametrize("fault", [
    "missing_shy", "missing_dbmf", "no_terms", "alias", "legacy_alias", "extra", "digest",
    "factor", "zero", "position", "nominal", "pin", "contract", "duplicate_contract", "exchange",
])
def test_universe_is_bound_to_approval(fault):
    data = approved()
    pin = data["execution_universe"]["DBMF"]
    if fault == "missing_shy":
        data = approved(("DBMF",))
    elif fault == "missing_dbmf":
        data = approved(SIGNALS)
    elif fault == "no_terms":
        del data["trend"]
    elif fault == "alias":
        data["substitution_table"].update(DBMF="SHY", SHY="DBMF")
        pin["signal_symbol"] = "SHY"
        data["execution_universe"]["SHY"]["signal_symbol"] = "DBMF"
    elif fault == "legacy_alias":
        data = document(("DBMF",), substitutions={"QQQ": "DBMF"})
    elif fault == "extra":
        data["substitution_table"]["OTHER"] = "OTHER"
    elif fault == "factor":
        del data["product_leverage_factors"]["DBMF"]
    elif fault == "zero":
        data["product_leverage_factors"]["DBMF"] = 0
    elif fault == "position":
        del data["max_position_usd_by_symbol"]["DBMF"]
    elif fault == "nominal":
        del data["nominal_caps"]["DBMF"]
    elif fault == "pin":
        pin["signal_symbol"] = "SHY"
    elif fault == "contract":
        pin["con_id"] = 0
    elif fault == "duplicate_contract":
        pin["con_id"] = data["execution_universe"]["SHY"]["con_id"]
    else:
        pin["primary_exchange"] = ""
    data["substitution_digest"] = substitution_digest(document()["substitution_table"] if fault == "digest"
                                                       else data["substitution_table"])
    with pytest.raises(PilotLimitError):
        parse(data)


def test_dbmf_bound_and_full_exposure():
    data = approved()
    data["product_leverage_factors"]["DBMF"] = 2
    limits = parse(data)
    assert limits.trend == TREND
    with pytest.raises(TypeError):
        limits.trend["base_bps"] = 0
    target = {"DBMF": D(".10")}
    assert batch(targets=target, frozen_targets=target, limits=limits).allowed
    excess = {"DBMF": D(".10000000000000001")}
    assert not batch(targets=excess, frozen_targets=excess, limits=limits).allowed
    assert not batch(targets=target, frozen_targets={"DBMF": D(".09")}, limits=limits).allowed
    order = replace(BUY, symbol="DBMF")
    facts = dict(quotes={"DBMF": quote("DBMF")}, holdings={})
    assert check(order, approval=limits, **facts).allowed
    for override in (dict(trend=None), dict(total_nominal_exposure_cap=D(".099")),
                     dict(total_effective_exposure_cap=D(".199"))):
        assert not check(order, approval=replace(limits, **override), **facts).allowed


@pytest.mark.parametrize("tier,floor", [("BALANCED_COMPOUNDING", 1500), ("LOSS_LIMIT_30", 1000)])
def test_persisted_terms_cannot_be_removed_or_added(tmp_path, tier, floor):
    trend = dict(TREND, shy_floor_bps=floor)
    limits = parse(dict(approved(), risk_tier=tier, trend=trend))
    terms = _execution_limits(limits)
    legacy = _execution_limits(replace(limits, trend=None))
    assert terms == legacy | {"trend": trend} and "trend" not in legacy
    assert _limits_within(terms, terms) and _limits_within(legacy, legacy)
    assert not _limits_within(terms, legacy) and not _limits_within(legacy, terms)
    assert not _limits_within(terms, terms | {"trend": trend | {"base_bps": 500}})
    risk = guard(tmp_path, config=(CAP_RAW, limits), initialize=True)
    state = risk.read_state()
    assert state.execution_limits == terms and risk._approved(_parse(state._dump()))
    for bad in ({"trend": None}, {"trend": trend | {"base_bps": 1000.0}}, {"extra": 1}):
        with pytest.raises(PilotCapRejected):
            _parse(replace(state, execution_limits=terms | bad)._dump())
