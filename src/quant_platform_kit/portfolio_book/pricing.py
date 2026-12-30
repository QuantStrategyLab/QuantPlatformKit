"""Quote validation and limit prices for pilot orders. Both sides size at the buy limit."""

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from quant_platform_kit.risk.pilot_execution_limits import PilotLimitError, PilotQuote, _age

DELAYED = "delayed"


class _StartBlocked(PilotLimitError):
    """Refuse a new run without publishing a risk snapshot."""


def _quote_error(q, limits, now, *, opening=False):
    if opening and q and not all(isinstance(p, Decimal) and p.is_finite() for p in (q.bid, q.ask)):
        return "quote_invalid"
    if not q or q.halted or q.source not in limits.allowed_quote_sources or not 0 < q.bid <= q.ask:
        return "quote_invalid"
    try:
        _age(now, q.at, limits.max_quote_age_seconds, "quote_age")
    except PilotLimitError as exc:
        return exc.code
    if (q.ask - q.bid) * 10000 > (q.ask + q.bid) * limits.max_half_spread_bps:
        return "spread"


def limit_price(quote: PilotQuote, side: str = "buy") -> Decimal:
    if quote.ask is None:
        raise PilotLimitError("PILOT_QUOTE_INVALID")
    if quote.source != DELAYED:
        return quote.ask if side == "buy" else quote.bid
    if side == "buy":
        return (quote.ask * Decimal("1.01")).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    return (quote.bid * Decimal("0.99")).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
