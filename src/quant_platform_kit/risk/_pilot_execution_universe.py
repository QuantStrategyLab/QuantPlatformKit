"""Validate the protected mapping from frozen V2 signals to execution products."""

from collections.abc import Mapping
import hashlib
import json
from types import MappingProxyType

from quant_platform_kit.risk.v2_policy import V2PolicySpec, _require_symbol


def substitution_digest(table: Mapping[str, str]) -> str:
    """Return the SHA-256 hex digest of the complete canonical substitution table."""
    payload = json.dumps(dict(table), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_substitution_table(
    table: object, digest: object, spec: V2PolicySpec, *, trend: bool = False,
) -> Mapping[str, str]:
    policy = spec.policy
    signals = {symbol for symbol, _ in policy.core_equity}
    signals.update((*policy.momentum_pool, policy.gold_symbol, policy.cash_proxy, spec.bucket_b_symbol))
    if trend:
        signals.add("DBMF")
    if not isinstance(table, dict) or table.keys() != signals:
        raise ValueError("Invalid signal universe")
    if trend:
        if table["DBMF"] != "DBMF" or table["SHY"] != "SHY":
            raise ValueError("Invalid trend substitution")
    elif "DBMF" in table.values():
        raise ValueError("Unapproved trend substitution")
    for symbol in table.values():
        _require_symbol(symbol, "execution symbol")
    if len(set(table.values())) != len(table) or substitution_digest(table) != digest:
        raise ValueError("Invalid substitution table or digest")
    return MappingProxyType(table)


def parse_execution_universe(
    universe: object, symbols: frozenset[str], table: Mapping[str, str],
) -> Mapping[str, Mapping[str, str | int]]:
    if not isinstance(universe, dict) or universe.keys() != symbols:
        raise ValueError("Invalid execution universe")
    entries = {}
    for symbol, entry in universe.items():
        if not isinstance(entry, dict) or entry.keys() != {"signal_symbol", "con_id", "primary_exchange"}:
            raise ValueError("Invalid execution product fields")
        if table[entry["signal_symbol"]] != symbol:
            raise ValueError("Inconsistent signal substitution")
        if type(entry["con_id"]) is not int or entry["con_id"] <= 0:
            raise ValueError("Invalid contract ID")
        exchange = entry["primary_exchange"]
        if not isinstance(exchange, str) or not exchange.strip():
            raise ValueError("Invalid primary exchange")
        entries[symbol] = MappingProxyType(entry)
    return MappingProxyType(entries)
