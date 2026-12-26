"""Hand-calculated Strategy-Short scenarios, independent of public data."""

import unittest
from decimal import Decimal

from .market import DAY
from .market import HOUR
from .market import Candle
from .risk import Rules
from .risk import protection
from .risk import transfer
from .signals import Settings
from .signals import Signals
from .signals import calibrate


def bar(ts: int, o: int, h: int, low: int, c: int, v: int = 1) -> Candle:
    return Candle(ts, Decimal(o), Decimal(h), Decimal(low), Decimal(c), Decimal(v))


def ready(side: int) -> Signals:
    signals = Signals(Decimal("0.1"), Settings())
    for day in range(1, 21):
        signals.daily(bar(day * DAY, 100, 101, 99, 100))
    signals.daily(bar(21 * DAY, 100, 110, 90, 100 + side * 8))
    for hour in range(1, 21):
        signals.hour(bar(21 * DAY + hour * HOUR, 100, 101, 99, 100))
    return signals


T = 21 * DAY + 21 * HOUR


class SignalTests(unittest.TestCase):
    def test_long_second_bar_and_short_fifth_bar(self) -> None:
        for side in (1, -1):
            signals = ready(side)
            anchor = bar(T, 100, 111, 99, 110, 2) if side == 1 else bar(T, 100, 101, 89, 90, 2)
            self.assertEqual(signals.hour(anchor)[0]["kind"], "pulse")
            n = 2 if side == 1 else 5
            for i in range(1, n):
                p = anchor.close
                self.assertEqual(
                    signals.hour(Candle(T + i * HOUR, p, p + 1, p - 1, p, Decimal(1))), []
                )
            final = (
                bar(T + n * HOUR, 110, 113, 109, 112)
                if side == 1
                else bar(T + n * HOUR, 90, 91, 87, 88)
            )
            (event,) = signals.hour(final)
            self.assertEqual(
                (event["kind"], event["side"], event["ts"], event["anchor"]),
                ("signal", side, T + n * HOUR, T),
            )

    def test_hard_break_expiry_and_filters(self) -> None:
        for reason in ("broken", "expired", "funding_filter", "wick"):
            signals = ready(1)
            signals.hour(bar(T, 100, 111, 99, 110, 2))
            if reason == "broken":
                self.assertEqual(signals.hour(bar(T + HOUR, 110, 110, 106, 108))[0]["kind"], reason)
                continue
            if reason == "expired":
                for i in range(1, 6):
                    events = signals.hour(bar(T + i * HOUR, 110, 111, 109, 110))
                self.assertEqual(events[0]["kind"], reason)
                continue
            if reason == "wick":
                signals.four_hour(bar(T - HOUR, 101, 103, 99, 100))
            else:
                signals.rate = Decimal(".0003")
            signals.hour(bar(T + HOUR, 110, 111, 109, 110))
            self.assertEqual(signals.hour(bar(T + 2 * HOUR, 110, 113, 109, 112))[0]["kind"], reason)

    def test_calibration_threshold_and_warmup(self) -> None:

        self.assertEqual(calibrate(29), Settings(volume=Decimal("1.6"), body=Decimal(".50")))
        self.assertEqual(calibrate(30), Settings())
        self.assertEqual(ready(1).hour(bar(T, 100, 111, 99, 110, 2), active=False), [])


class RiskTests(unittest.TestCase):
    def test_sizing_and_rounding(self) -> None:

        rules = Rules(Decimal(".1"), Decimal(".001"), Decimal(".001"), Decimal(100))
        for free, count in [(400, 3), (200, 2), (30, 1), (5, 0)]:
            plan = rules.split(
                Decimal(free), Decimal(free), 1, Decimal(100000), Decimal(100001), Decimal(1001)
            )
            self.assertEqual(len(plan), count)
            if count == 2:
                self.assertEqual(
                    plan,
                    [(Decimal(100000), Decimal(".014")), (Decimal("99850.8"), Decimal(".014"))],
                )
        self.assertEqual(
            rules.split(
                Decimal(200), Decimal(10), 1, Decimal(100000), Decimal(100001), Decimal(1001)
            ),
            [],
        )

    def test_protection_directions(self) -> None:

        for side, expected in [(1, ("97.5", "103.5")), (-1, ("102.5", "96.5"))]:
            self.assertEqual(
                protection(side, Decimal(100), Decimal(".1"), Decimal(".035")),
                tuple(map(Decimal, expected)),
            )
        self.assertEqual(
            protection(1, Decimal("100.01"), Decimal(".1"), Decimal(".035")),
            (Decimal("97.6"), Decimal("103.6")),
        )

    def test_transfer_thresholds(self) -> None:

        for cash, reserve, expected in [
            (1500, 10000, 0),
            (1499, 8501, 8501),
            (1499, 8500, None),
            (29999, 0, 0),
            (30000, 0, -20000),
        ]:
            self.assertEqual(transfer(Decimal(cash), Decimal(10000), Decimal(reserve)), expected)


class ConfirmationTests(unittest.TestCase):
    def test_overlapping_anchors_only_confirm_once_across_midnight(self) -> None:
        state = ready(1)
        state.hour(bar(T, 100, 114, 98, 110, 2))
        state.hour(bar(T + HOUR, 108, 112, 108, 112, 3))
        state.hour(bar(T + 2 * HOUR, 112, 112, 111, 111))
        state.daily(bar(T + 3 * HOUR, 108, 114, 100, 113))
        events = state.hour(bar(T + 3 * HOUR, 111, 113, 111, 113))
        self.assertEqual(
            [(e["kind"], e["anchor"]) for e in events], [("signal", T), ("duplicate", T + HOUR)]
        )

    def test_short_wick_or_negative_funding_veto(self) -> None:
        for reason in ("wick", "funding_filter", "broken"):
            state = ready(-1)
            for i in range(21):
                state.four_hour(bar(T - (21 - i) * 4 * HOUR, 100, 101, 99, 100, 1))
            if reason == "wick":
                state.four_hour(bar(T - HOUR, 100, 101, 97, 100, 2))
            if reason == "funding_filter":
                state.rate = Decimal("-.0003")
            state.hour(bar(T, 100, 101, 89, 90, 2))
            first = state.hour(bar(T + HOUR, 90, 93, 90, 93 if reason == "broken" else 90))
            second = state.hour(bar(T + 2 * HOUR, 90, 91, 87, 88))
            self.assertEqual([e["kind"] for e in first + second], [reason])
