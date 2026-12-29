"""Offline execution fixture. Both planners consume the same synthetic market history."""

from datetime import datetime, timedelta
from decimal import Decimal as D
from functools import lru_cache
from zoneinfo import ZoneInfo

from portfolio_book_simulator import Market, MemoryStore
from portfolio_book_support import _approval
import quant_platform_kit.common.session_guarded_execution_port as guard
from quant_platform_kit.markets.sessions import MarketSessionWindow
from quant_platform_kit.portfolio_book import runner, signal_inputs, signal_state
from quant_platform_kit.portfolio_book.journal import Journal, State
from quant_platform_kit.risk.central_halt import build_halt_marker

START = datetime(2026, 12, 8, 10, tzinfo=ZoneInfo("America/New_York"))


@lru_cache
def calendar():
    import pandas_market_calendars as mcal

    table = mcal.get_calendar("NYSE").schedule("2025-01-01", "2029-02-28")
    return {d.date(): MarketSessionWindow(row.market_open.to_pydatetime(), row.market_close.to_pydatetime())
            for d, row in table.iterrows()}


@lru_cache
def sessions(day):
    assert day in calendar()
    return tuple(d for d in calendar() if day - timedelta(days=550) <= d <= day)


def history(day, key):
    monthly = {s: (0.0,) * 12 for s in signal_inputs.SYMBOLS}
    return monthly, (100.0,) * 199 + ((110.0 if day.month % 2 == 0 else 80.0),)


def offline(monkeypatch):
    monkeypatch.setattr(signal_inputs, "sessions", sessions)
    monkeypatch.setattr(runner, "sessions", sessions)
    monkeypatch.setattr(signal_state, "signal_inputs", history)
    monkeypatch.setattr(signal_state, "registration_inputs", lambda d, cfg, key: (*history(d, key), False))
    monkeypatch.setattr(guard, "resolve_market_session",
                        lambda **kw: (calendar().get(kw["now"].date()), None))


def approval(start=START):
    return _approval(start - timedelta(hours=1), max_daily_turnover_usd="2000", no_trade_band_bps=25)[1]


class Job:
    def __init__(self, *, at=START, limits=None, cash=1000, holdings=None, prices=None, tested=False):
        self.limits = limits or approval(at)
        self.cfg = runner.Settings("paper")
        self.b = Market(at, cash, prices or dict.fromkeys(self.limits.allowed_symbols, D(4)), holdings)
        self.j = Journal(MemoryStore(), "example")
        stored = self.j.append(State(self.b.day, self.b.cash.copy(), self.b.positions.copy(), tested=tested))
        assert stored
        self.stop = runner.Stop(True, 1, 1)
        self.halted = False
        self.read_stop = lambda: self.stop
        self.read_halt = lambda: build_halt_marker(halted=self.halted, reason="test", updated_at=self.b.now)
        self.closes = lambda day: self.b.prices

    def run(self):
        return runner.run(self.j, self.b, self.limits, self.cfg, now=lambda: self.b.now,
                          closes=self.closes, history_key="synthetic", read_stop=self.read_stop, read_halt=self.read_halt)

    def finish(self):
        for _ in range(50):
            result = self.run()
            if result["reason"] == "no_order":
                return result
            assert result["reason"] == "order_accepted", result
            self.b.tick()
        raise AssertionError("did not finish")
