"""Owner-approved signal substitutions and execution contract pins."""

from dataclasses import replace
import hashlib
import json
from types import MappingProxyType

import pytest

from quant_platform_kit.risk.pilot_execution_limits import (
    PilotLimitError,
    parse_pilot_execution_limits,
    substitution_digest,
)
from test_pilot_execution_limits import BINDING, BUY, CAP, NOW, SPEC, check, document, parse, quote


def test_canonical_digest_matches_compact_sorted_json():
    table = {"SPY": "SPYM", "GLD": "GLDM"}
    expected = hashlib.sha256(b'{"GLD":"GLDM","SPY":"SPYM"}').hexdigest()
    assert substitution_digest(table) == expected
    assert substitution_digest(dict(reversed(table.items()))) == expected


def test_only_active_execution_products_can_be_ordered():
    substitutions = {"QLD": "QNDX", "QQQ": "QQQM", "GLD": "GLDM", "SPY": "SPYM"}
    data = document(tuple(substitutions.values()), substitutions=substitutions)
    data["product_leverage_factors"]["QNDX"] = 2
    approved = parse(data)
    assert approved.allowed_symbols == frozenset(substitutions.values())
    assert approved.execution_universe == data["execution_universe"]
    assert substitution_digest(approved.substitution_table) == approved.substitution_digest
    for signal, product in substitutions.items():
        assert approved.execution_universe[product]["signal_symbol"] == signal
        assert check(replace(BUY, symbol=product), approval=approved,
                     holdings={}, quotes={product: quote(product)}).allowed
    for symbol in (*substitutions, "SHY"):
        assert check(replace(BUY, symbol=symbol), approval=approved).reasons == ("PILOT_SYMBOL_NOT_ALLOWED",)


def test_table_and_both_universe_levels_are_frozen():
    approved = parse(document())
    for mapping in (approved.substitution_table, approved.execution_universe, approved.execution_universe["QLD"]):
        assert isinstance(mapping, MappingProxyType)
        with pytest.raises(TypeError):
            mapping["QLD"] = "OTHER"


@pytest.mark.parametrize("change", [
    {"GLD": "SPY"}, {"QUAL": "OTHER"}, {"GLD": ""}, {"GLD": " GLDM"}, {"GLD": 1}, {"GLD": None},
])
def test_even_inactive_substitutions_must_be_valid_with_matching_digest(change):
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse(document(substitutions=change))


def test_missing_inactive_signal_with_matching_digest():
    data = document()
    del data["substitution_table"]["SCHD"]
    data["substitution_digest"] = substitution_digest(data["substitution_table"])
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse(data)


def test_valid_substitution_with_stale_digest_is_refused():
    data = document()
    data["substitution_table"]["GLD"] = "GLDM"
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse(data)


@pytest.mark.parametrize("change", [
    {"signal_symbol": "QQQ"}, {"signal_symbol": "QUAL"}, {"signal_symbol": None},
    {"con_id": 0}, {"con_id": -1}, {"con_id": True}, {"con_id": 1.0}, {"con_id": "1"},
    {"primary_exchange": ""}, {"primary_exchange": "  "}, {"primary_exchange": 1}, {"extra": True},
])
def test_contract_must_match_product_and_exact_schema(change):
    data = document()
    data["execution_universe"]["QLD"].update(change)
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse(data)


@pytest.mark.parametrize("key", ["signal_symbol", "con_id", "primary_exchange"])
def test_contract_fields_required(key):
    data = document()
    del data["execution_universe"]["QLD"][key]
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse(data)


@pytest.mark.parametrize("symbols", [("QLD",), ("QLD", "QQQ", "GLD")])
def test_execution_universe_must_cover_exactly_allowed_symbols(symbols):
    data = document()
    data["execution_universe"] = document(symbols)["execution_universe"]
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse(data)


@pytest.mark.parametrize("key", ["max_position_usd_by_symbol", "nominal_caps", "product_leverage_factors"])
def test_per_symbol_limits_cannot_use_replaced_signal(key):
    data = document(("QQQM",), substitutions={"QQQ": "QQQM"})
    data[key]["QQQ"] = data[key].pop("QQQM")
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse(data)


def test_duplicate_nested_contract_pin_refused():
    raw = json.dumps(document()).replace('"con_id": 1', '"con_id": 99, "con_id": 1')
    with pytest.raises(PilotLimitError, match="PILOT_APPROVAL_INVALID"):
        parse_pilot_execution_limits(raw, binding=BINDING, cap_record=CAP, spec=SPEC, now=NOW)
