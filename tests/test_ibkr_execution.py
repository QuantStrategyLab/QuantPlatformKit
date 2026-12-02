from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
import unittest
from zoneinfo import ZoneInfo

from quant_platform_kit.common.models import OrderIntent
from quant_platform_kit.common.session_guarded_execution_port import (
    FUSE_SESSION_BLOCKED,
    SessionGuardedExecutionPort,
    SessionGuardRejected,
)
from quant_platform_kit.ibkr.execution import submit_order_intent

ET = ZoneInfo("America/New_York")


@dataclass
class FakeContract:
    symbol: str
    exchange: str
    currency: str


@dataclass
class FakeOptionContract:
    symbol: str
    lastTradeDateOrContractMonth: str
    strike: float
    right: str
    exchange: str
    currency: str


class FakeMarketOrder:
    def __init__(self, side, quantity):
        self.side = side
        self.quantity = quantity
        self.tif = None


class FakeLimitOrder:
    def __init__(self, side, quantity, limit_price):
        self.side = side
        self.quantity = quantity
        self.limit_price = limit_price
        self.tif = None


class FakeComboLeg:
    def __init__(self, conId, ratio, action, exchange):
        self.conId = conId
        self.ratio = ratio
        self.action = action
        self.exchange = exchange


class FakeTrade:
    def __init__(self, status="Submitted", filled=0, avg_fill_price=0, order_id=123):
        self.orderStatus = type(
            "OrderStatus",
            (),
            {"status": status, "filled": filled, "avgFillPrice": avg_fill_price},
        )()
        self.order = type("Order", (), {"orderId": order_id})()


class FakeIB:
    def __init__(self):
        self.orders = []

    def qualifyContracts(self, contract):
        self.qualified_contract = contract

    def placeOrder(self, contract, order):
        self.orders.append((contract, order))
        return FakeTrade(status="Submitted", filled=0, avg_fill_price=0, order_id=321)


class IbkrExecutionTests(unittest.TestCase):
    def test_submit_market_order_intent_returns_execution_report(self) -> None:
        ib = FakeIB()
        report = submit_order_intent(
            ib,
            OrderIntent(symbol="SPY", side="sell", quantity=5),
            wait_seconds=0,
            stock_factory=FakeContract,
            market_order_factory=FakeMarketOrder,
        )

        self.assertEqual(report.symbol, "SPY")
        self.assertEqual(report.status, "Submitted")
        self.assertEqual(report.broker_order_id, "321")
        self.assertEqual(ib.orders[0][1].side, "SELL")

    def test_submit_limit_order_sets_time_in_force(self) -> None:
        ib = FakeIB()
        report = submit_order_intent(
            ib,
            OrderIntent(
                symbol="SPY",
                side="buy",
                quantity=5,
                order_type="limit",
                limit_price=100.5,
                time_in_force="DAY",
            ),
            wait_seconds=0,
            stock_factory=FakeContract,
            limit_order_factory=FakeLimitOrder,
        )

        self.assertEqual(report.raw_payload["time_in_force"], "DAY")
        self.assertEqual(ib.orders[0][1].tif, "DAY")

    def test_submit_order_intent_sets_account_when_provided(self) -> None:
        ib = FakeIB()
        report = submit_order_intent(
            ib,
            OrderIntent(symbol="SPY", side="buy", quantity=5, account_id="U00000001"),
            wait_seconds=0,
            stock_factory=FakeContract,
            market_order_factory=FakeMarketOrder,
        )

        self.assertEqual(ib.orders[0][1].account, "U00000001")
        self.assertEqual(report.raw_payload["account_id"], "U00000001")

    def test_submit_order_intent_rejects_notional_equity_order(self) -> None:
        ib = FakeIB()
        report = submit_order_intent(
            ib,
            OrderIntent(
                symbol="SPY",
                side="buy",
                quantity=0,
                metadata={"notional_usd": 100.0},
            ),
            wait_seconds=0,
            stock_factory=FakeContract,
            market_order_factory=FakeMarketOrder,
        )

        self.assertEqual(report.status, "rejected")
        self.assertEqual(report.raw_payload["skip_reason"], "ibkr_fractional_equity_api_unsupported")
        self.assertEqual(ib.orders, [])

    def test_submit_order_intent_rejects_conflicting_account_id(self) -> None:
        ib = FakeIB()

        with self.assertRaises(ValueError):
            submit_order_intent(
                ib,
                OrderIntent(symbol="SPY", side="buy", quantity=5, account_id="U00000001"),
                account_id="U00000000",
                wait_seconds=0,
                stock_factory=FakeContract,
                market_order_factory=FakeMarketOrder,
            )

    def test_submit_order_intent_builds_single_leg_option_contract(self) -> None:
        ib = FakeIB()

        report = submit_order_intent(
            ib,
            OrderIntent(
                symbol="TQQQ",
                side="buy_to_open",
                quantity=2,
                order_type="limit",
                limit_price=32.5,
                time_in_force="DAY",
                metadata={
                    "asset_class": "option",
                    "intent_type": "single_leg_option",
                    "underlier": "TQQQ",
                    "right": "C",
                    "expiration": "2028-01-21",
                    "strike": 70.0,
                },
            ),
            wait_seconds=0,
            option_factory=FakeOptionContract,
            limit_order_factory=FakeLimitOrder,
        )

        contract, order = ib.orders[0]
        self.assertEqual(contract.symbol, "TQQQ")
        self.assertEqual(contract.lastTradeDateOrContractMonth, "20280121")
        self.assertEqual(contract.right, "C")
        self.assertEqual(contract.strike, 70.0)
        self.assertEqual(order.side, "BUY")
        self.assertEqual(report.raw_payload["asset_class"], "option")

    def test_submit_order_intent_builds_option_combo_contract(self) -> None:
        class ComboIB(FakeIB):
            def __init__(self):
                super().__init__()
                self.next_con_id = 100

            def qualifyContracts(self, contract):
                if hasattr(contract, "right"):
                    contract.conId = self.next_con_id
                    self.next_con_id += 1
                self.qualified_contract = contract
                return [contract]

        ib = ComboIB()
        report = submit_order_intent(
            ib,
            OrderIntent(
                symbol="SOXX",
                side="sell",
                quantity=1,
                order_type="limit",
                limit_price=1.25,
                time_in_force="DAY",
                metadata={
                    "asset_class": "option",
                    "intent_type": "multi_leg_option",
                    "underlier": "SOXX",
                    "expiration": "2026-07-17",
                    "legs": (
                        {
                            "action": "sell_to_open",
                            "right": "P",
                            "expiration": "2026-07-17",
                            "strike": 200.0,
                            "ratio": 1,
                        },
                        {
                            "action": "buy_to_open",
                            "right": "P",
                            "expiration": "2026-07-17",
                            "strike": 180.0,
                            "ratio": 1,
                        },
                    ),
                },
            ),
            wait_seconds=0,
            option_factory=FakeOptionContract,
            combo_contract_factory=SimpleNamespace,
            combo_leg_factory=FakeComboLeg,
            limit_order_factory=FakeLimitOrder,
        )

        contract, order = ib.orders[0]
        self.assertEqual(contract.secType, "BAG")
        self.assertEqual(contract.symbol, "SOXX")
        self.assertEqual([leg.action for leg in contract.comboLegs], ["SELL", "BUY"])
        self.assertEqual(order.side, "SELL")
        self.assertEqual(report.raw_payload["intent_type"], "multi_leg_option")


class _FakeSchedule:
    def __init__(self, row: dict[str, datetime] | None) -> None:
        self._row = row
        self.empty = row is None

    @property
    def iloc(self) -> list[dict[str, datetime]]:
        return [] if self._row is None else [self._row]


class _FakeCalendar:
    """NYSE calendar with the two 2026 half-day closes used by the guard tests."""

    _EARLY_CLOSE = frozenset({date(2026, 11, 27), date(2026, 12, 24)})
    _FULL_CLOSE = frozenset({date(2026, 11, 26), date(2026, 12, 25)})

    def schedule(self, *, start_date: date, end_date: date) -> _FakeSchedule:
        if start_date.weekday() >= 5 or start_date in self._FULL_CLOSE:
            return _FakeSchedule(None)
        close = time(13, 0) if start_date in self._EARLY_CLOSE else time(16, 0)
        return _FakeSchedule(
            {
                "market_open": datetime.combine(start_date, time(9, 30), tzinfo=ET),
                "market_close": datetime.combine(start_date, close, tzinfo=ET),
            }
        )


class _MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current


class _ClockAdvancingFakeIB(FakeIB):
    """Fake IB whose qualifying call advances the injected clock."""

    def __init__(self, clock: _MutableClock, step: timedelta) -> None:
        super().__init__()
        self.clock = clock
        self.step = step

    def qualifyContracts(self, contract):
        super().qualifyContracts(contract)
        self.clock.current += self.step


_DEFAULT_CHECK = object()


class IbkrLastMomentSessionGuardTests(unittest.TestCase):
    def _submit(
        self,
        ib: FakeIB,
        clock: _MutableClock,
        order: OrderIntent | None = None,
        *,
        pre_place_check=_DEFAULT_CHECK,
    ):
        guard = SessionGuardedExecutionPort(
            object(),
            now=clock,
            calendar_factory=lambda _name: _FakeCalendar(),
        )
        check = guard.require_open_now if pre_place_check is _DEFAULT_CHECK else pre_place_check
        return submit_order_intent(
            ib,
            order or OrderIntent(symbol="SPY", side="buy", quantity=5),
            wait_seconds=0,
            stock_factory=FakeContract,
            option_factory=FakeOptionContract,
            market_order_factory=FakeMarketOrder,
            limit_order_factory=FakeLimitOrder,
            pre_place_check=check,
        )

    def _option_order(self) -> OrderIntent:
        return OrderIntent(
            symbol="TQQQ",
            side="buy_to_open",
            quantity=2,
            order_type="limit",
            limit_price=32.5,
            metadata={
                "asset_class": "option",
                "intent_type": "single_leg_option",
                "underlier": "TQQQ",
                "right": "C",
                "expiration": "2028-01-21",
                "strike": 70.0,
            },
        )

    def test_qualification_crossing_regular_close_refuses_before_place_order(self) -> None:
        clock = _MutableClock(datetime(2026, 11, 20, 15, 59, 59, tzinfo=ET))
        ib = _ClockAdvancingFakeIB(clock, timedelta(seconds=2))

        with self.assertRaises(SessionGuardRejected) as caught:
            self._submit(ib, clock)

        self.assertEqual(caught.exception.reason, FUSE_SESSION_BLOCKED)
        self.assertIsNotNone(ib.qualified_contract)
        self.assertGreaterEqual(clock.current, datetime(2026, 11, 20, 16, 0, tzinfo=ET))
        self.assertEqual(ib.orders, [])

    def test_qualification_crossing_half_day_close_refuses_before_place_order(self) -> None:
        clock = _MutableClock(datetime(2026, 11, 27, 12, 59, 59, tzinfo=ET))
        ib = _ClockAdvancingFakeIB(clock, timedelta(seconds=2))

        with self.assertRaises(SessionGuardRejected) as caught:
            self._submit(ib, clock)

        self.assertEqual(caught.exception.reason, FUSE_SESSION_BLOCKED)
        self.assertIsNotNone(ib.qualified_contract)
        self.assertGreaterEqual(clock.current, datetime(2026, 11, 27, 13, 0, tzinfo=ET))
        self.assertEqual(ib.orders, [])

    def test_qualification_inside_session_places_once(self) -> None:
        clock = _MutableClock(datetime(2026, 11, 20, 10, 0, 0, tzinfo=ET))
        ib = _ClockAdvancingFakeIB(clock, timedelta(seconds=2))

        report = self._submit(ib, clock)

        self.assertEqual(report.status, "Submitted")
        self.assertEqual(len(ib.orders), 1)

    def test_option_path_qualification_crossing_close_refuses_before_place_order(self) -> None:
        clock = _MutableClock(datetime(2026, 11, 27, 12, 59, 59, tzinfo=ET))
        ib = _ClockAdvancingFakeIB(clock, timedelta(seconds=2))

        with self.assertRaises(SessionGuardRejected) as caught:
            self._submit(ib, clock, self._option_order())

        self.assertEqual(caught.exception.reason, FUSE_SESSION_BLOCKED)
        self.assertIsNotNone(ib.qualified_contract)
        self.assertEqual(ib.orders, [])

    def test_omitted_check_keeps_current_behaviour(self) -> None:
        clock = _MutableClock(datetime(2026, 11, 20, 15, 59, 59, tzinfo=ET))
        ib = _ClockAdvancingFakeIB(clock, timedelta(seconds=2))

        # Call without the keyword at all: the default must keep today's behaviour.
        report = submit_order_intent(
            ib,
            OrderIntent(symbol="SPY", side="buy", quantity=5),
            wait_seconds=0,
            stock_factory=FakeContract,
            option_factory=FakeOptionContract,
            market_order_factory=FakeMarketOrder,
            limit_order_factory=FakeLimitOrder,
        )

        self.assertEqual(report.status, "Submitted")
        self.assertEqual(len(ib.orders), 1)


if __name__ == "__main__":
    unittest.main()
