"""Whole-share deviation including the residual cash holding."""

from decimal import Decimal, InvalidOperation, localcontext

from .pilot_live_cap import exact_decimal


def deviation_pp(equity, weights, prices, *, legacy=False) -> Decimal | float:
    if legacy:
        return _paper_score(equity, weights, prices)
    with localcontext() as ctx:
        ctx.prec = 60
        nav = exact_decimal(equity, "equity")
        if nav <= 0 or not weights:
            raise ValueError("invalid equity or weights")
        shortfall = Decimal(0)
        for symbol, weight in weights.items():
            price = exact_decimal(prices[symbol], "price")
            target = nav * exact_decimal(weight, "weight")
            if target < 0 or price <= 0:
                raise ValueError("invalid target or price")
            shortfall += target - (target // price) * price
        # Every floor is a shortfall. Their sum is exactly the excess cash.
        return 200 * shortfall / nav


def _paper_score(equity_usd, target_weights, prices_usd):
    shares = {}
    for symbol, weight in target_weights.items():
        price = prices_usd[symbol]
        try:
            shares[symbol] = int(
                (Decimal(str(equity_usd)) * Decimal(str(weight)))
                // Decimal(str(price))
            )
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"INVALID_WHOLE_SHARE_INPUT_{symbol}") from exc

    invested = sum(shares[symbol] * float(prices_usd[symbol]) for symbol in target_weights)
    idle_cash_weight = max(0.0, float(equity_usd) - invested) / float(equity_usd)
    deviation = sum(
        abs((shares[symbol] * float(prices_usd[symbol])) / float(equity_usd) - float(weight))
        for symbol, weight in target_weights.items()
    )
    return (deviation + idle_cash_weight) * 100.0
