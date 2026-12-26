"""Replay deterministic, hand-priced paths through the native engine."""

import unittest
from decimal import Decimal
from types import SimpleNamespace

from nautilus_trader.model import FundingRateUpdate
from nautilus_trader.model import MarkPriceUpdate
from nautilus_trader.model import Price

from .audit import summary
from .catalog import PERIODS
from .catalog import contract
from .catalog import native_bar
from .execution import Vault
from .market import DAY
from .market import HOUR
from .market import INTERVAL
from .market import MINUTE
from .market import Candle
from .market import aggregate
from .replay import Tape
from .replay import compare_prefix
from .replay import replay
from .risk import Rules
from .signals import Settings
from .test_short import bar


class VaultTests(unittest.TestCase):
    def test_adjustments_require_acknowledgement_and_do_not_move_wealth(self) -> None:
        for cash, change in [(1499, 8501), (30000, -20000)]:
            vault = Vault(Decimal(50000), 5)
            self.assertEqual(vault.propose(1, Decimal(cash), True), [])
            (adjustment,) = vault.propose(2, Decimal(cash), False)
            self.assertEqual(adjustment.as_decimal(), change)
            self.assertEqual(vault.reserve, 40000)
            vault.acknowledge([SimpleNamespace(applied=True)])
            self.assertEqual(vault.reserve + vault.withdrawn + 10000, cash + 40000)
            self.assertEqual(vault.propose(2, Decimal(cash), False), [])
            self.assertEqual(len(vault.events), 1)

    def test_failed_transfer_stops_the_path(self) -> None:
        vault = Vault(Decimal(50000), 5)
        vault.propose(1, Decimal(1000), False)
        vault.acknowledge([SimpleNamespace(applied=False, error="rejected")])
        self.assertEqual(vault.reserve, 40000)
        self.assertTrue(vault.halted)


BASE = 100 * DAY
DECISION = BASE + 23 * HOUR
SPEC = Rules(Decimal(".1"), Decimal(".001"), Decimal(".001"), Decimal(1))


def scenario(side: int, tail: list[Candle], quote_delay: int = 500_000_000) -> dict:

    item = contract("BTCUSDT", SPEC)
    daily = [bar(BASE - (20 - i) * DAY, 100, 102, 98, 100) for i in range(20)]
    daily.append(bar(BASE, 100, 110, 90, 100 + side * 8))
    hours = [bar(BASE + i * HOUR, 100, 101, 99, 100) for i in range(1, 21)]
    t = DECISION
    hours.extend(
        [
            bar(t - 2 * HOUR, 100, 111, 99, 110, 2),
            bar(t - HOUR, 110, 111, 109, 110),
            bar(t, 110, 113, 109, 112),
        ]
        if side > 0
        else [
            bar(t - 2 * HOUR, 100, 101, 89, 90, 2),
            bar(t - HOUR, 90, 91, 89, 90),
            bar(t, 90, 91, 87, 88),
        ]
    )
    close = 112 if side > 0 else 88
    minute = [bar(BASE - 21 * DAY, 100, 100, 100, 100), bar(t, 100, 120, 80, close, 10000), *tail]
    bars = {
        p: [native_bar(item, b, p) for b in series]
        for p, series in [(DAY, daily), (4 * HOUR, []), (HOUR, hours), (MINUTE, minute)]
    }
    marks = [MarkPriceUpdate(item.id, Price.from_decimal(b.close), b.ts, b.ts) for b in minute]
    rates = [FundingRateUpdate(item.id, Decimal(".0001"), t + HOUR, t + HOUR, interval=480)]
    quotes = {t: (t + quote_delay, str(close - 1), str(close + 1), "fixture")}
    tape = Tape(item, SPEC, bars, marks, rates, quotes)
    return {
        "tape": tape,
        "settings": Settings(),
        "capital": Decimal(1000),
        "warmup": BASE,
        "stop": tail[-1].ts,
    }


class EngineTests(unittest.TestCase):
    def test_no_lookahead_then_expire(self) -> None:

        t = DECISION
        data = scenario(
            1,
            [
                bar(t + MINUTE, 112, 112, 90, 112),
                bar(t + 2 * HOUR + 3 * MINUTE, 112, 112, 112, 112),
            ],
            2 * MINUTE,
        )
        events = replay(**data).events
        submissions = [e for e in events if e["kind"] == "submit"]
        self.assertEqual(len(submissions), 3, events)
        self.assertEqual(submissions[0]["ts"], t + 2 * MINUTE)
        self.assertFalse(any(e["kind"] == "fill" for e in events))
        self.assertEqual(
            [e["ts"] for e in events if e["kind"] == "expire"], [t + 2 * HOUR + 2 * MINUTE]
        )

    def test_funding_and_timeout_from_first_fill(self) -> None:

        for side in (1, -1):
            t = DECISION
            p = 111 if side == 1 else 89
            events = replay(
                **scenario(
                    side,
                    [
                        bar(k, p, p + 1, p - 1, p, 10000)
                        for k in (t + MINUTE, t + HOUR, t + DAY + MINUTE, t + DAY + 2 * MINUTE)
                    ],
                )
            ).events
            fills = [e for e in events if e["kind"] == "fill"]
            self.assertTrue(fills, events)
            self.assertGreater(fills[0]["ts"], t)
            self.assertEqual(
                [e["ts"] for e in events if e["kind"] == "timeout"], [fills[0]["ts"] + DAY]
            )
            self.assertEqual(fills[-1]["net"], 0)
            self.assertEqual(fills[-1]["role"], "cleanup")
            (funding,) = [e for e in events if e["kind"] == "funding"]
            self.assertLess(side * funding["amount"], 0)

    def test_active_dual_touch_and_gap(self) -> None:

        t = DECISION
        for side, p, high, low in [(1, 111, 116, 106), (-1, 89, 94, 84)]:
            for gap in (False, True):
                opening = high - 1 if side > 0 else low + 2
                if gap:
                    opening = high if side > 0 else low
                data = scenario(
                    side,
                    [
                        bar(t + MINUTE, p, p + 1, p - 1, p, 10000),
                        bar(t + 2 * MINUTE, opening, high, low, p, 10000),
                    ],
                )
                for stop_first in (False, True):
                    result = replay(**data, stop_first=stop_first)
                    fills = [e for e in result.events if e["kind"] == "fill"]
                    self.assertEqual(
                        fills[-1]["role"], "stop" if stop_first and not gap else "take"
                    )
                    self.assertEqual(result.terminal["net"], 0)

    def test_prefix_150_days_matches_455(self) -> None:

        start = BASE - 90 * DAY
        t = DECISION
        data = scenario(
            1,
            [
                bar(k, 111, 112, 110, 111, 10000)
                for k in (
                    t + MINUTE,
                    t + HOUR,
                    t + DAY + MINUTE,
                    t + DAY + 2 * MINUTE,
                    start + 150 * DAY,
                    start + 455 * DAY,
                )
            ],
        )
        prefix = replay(**data, until=start + 150 * DAY)
        full = replay(**data, prefix=prefix)
        self.assertTrue(any(e["kind"] == "fill" for e in prefix.events))
        self.assertEqual(full.events, prefix.events)
        prefix.events[0]["ts"] += 1
        with self.assertRaisesRegex(ValueError, "prefix event"):
            compare_prefix(prefix, full)

    def test_liquidation_mark_and_terminal_cash(self) -> None:

        t = DECISION
        data = scenario(
            1,
            [
                bar(t + MINUTE, 111, 112, 110, 111, 10000),
                bar(t + 2 * MINUTE, 111, 112, 110, 111, 10000),
            ],
        )
        tape = data["tape"]
        tape.marks[-1] = MarkPriceUpdate(
            tape.item.id, Price.from_str("100"), t + 2 * MINUTE, t + 2 * MINUTE
        )
        result = replay(**data)
        self.assertEqual(result.events[-1]["role"], "liquidation")
        self.assertEqual(result.terminal["net"], 0)
        self.assertEqual(result.points[-1].account, result.terminal["cash"])

    def test_partial_entries_and_partial_take_reconcile_exactly(self) -> None:

        t = DECISION
        data = scenario(
            1,
            [
                bar(t + MINUTE, 111, 112, 110, 111, 1),
                bar(t + 2 * MINUTE, 111, 112, 110, 111, 10000),
                bar(t + 3 * MINUTE, 111, 116, 110, 114, 8),
                bar(t + 4 * MINUTE, 114, 115, 113, 114, 10000),
            ],
        )
        result = replay(**data)
        groups = [e for e in result.events if e["kind"] == "protect"]
        self.assertEqual(
            [e["qty"] for e in groups], [Decimal(".5"), Decimal("26.572"), Decimal("24.572")]
        )
        self.assertEqual(result.terminal["net"], Decimal("24.572"))
        self.assertEqual(
            summary(result.events, result.points, BASE, data["stop"], Decimal(1000), Decimal(0))[
                "difference"
            ],
            0,
        )

    def test_exact_fees_and_signed_funding_once(self) -> None:

        t = DECISION
        for side in (1, -1):
            for sign in (1, -1):
                data = scenario(
                    side,
                    [
                        bar(k, 100, 100, 100, 100, 10000)
                        for k in (t + MINUTE, t + HOUR, t + DAY + MINUTE, t + DAY + 2 * MINUTE)
                    ],
                )
                data["capital"] = Decimal("33840.95")
                tape = data["tape"]
                tape.rules = Rules(Decimal(".1"), Decimal(".001"), Decimal(1000), Decimal(1))
                tape.item = contract("BTCUSDT", tape.rules)
                tape.quotes[t] = (
                    t + 500000000,
                    "100" if side > 0 else "99",
                    "101" if side > 0 else "100",
                    "fixture",
                )
                tape.rates = [
                    FundingRateUpdate(
                        tape.item.id, sign * Decimal(".0001"), t + HOUR, t + HOUR, interval=480
                    )
                ] * 2
                result = replay(**data)
                fills = [e for e in result.events if e["kind"] == "fill"]
                self.assertEqual([e["qty"] for e in fills], [1000, 1000])
                self.assertEqual([e["fee"] for e in fills], [14, 40])
                self.assertEqual(
                    [e["amount"] for e in result.events if e["kind"] == "funding"],
                    [-side * sign * 10],
                )
                self.assertEqual(
                    result.terminal["cash"], Decimal("6768.19") - 54 - side * sign * 10
                )

    def test_post_only_rejection_never_chases(self) -> None:
        t = DECISION
        data = scenario(1, [bar(t + MINUTE, 112, 112, 112, 112, 10000)])
        data["tape"].quotes[t] = (t + 1, "112", "113", "fixture")
        self.events = replay(**data).events
        first = [e["kind"] for e in self.events if e.get("role") == "entry1"]
        self.assertEqual(first.count("OrderRejected"), 1)
        self.assertEqual(first.count("submit"), 1)
        self.assertNotIn("fill", first)

    def test_stop_at_deadline_wins_without_second_exit(self) -> None:
        t = DECISION
        result = replay(
            **scenario(
                1,
                [
                    bar(t + MINUTE, 111, 112, 110, 111, 10000),
                    bar(t + MINUTE + DAY, 105, 105, 105, 105, 10000),
                    bar(t + 2 * MINUTE + DAY, 105, 105, 105, 105, 10000),
                ],
            )
        )
        self.events = result.events
        self.assertEqual(
            [e["role"] for e in self.events if e["kind"] == "fill" and not e["net"]], ["stop"]
        )
        self.assertFalse(any(e["kind"] == "timeout" for e in self.events))

    def test_flat_duplicate_settlement_and_timing(self) -> None:
        t = DECISION
        data = scenario(
            1,
            [bar(t + MINUTE, 111, 112, 110, 111, 10000), bar(t + HOUR, 111, 116, 110, 114, 10000)],
        )
        data["tape"].rates *= 2
        result = replay(**data)
        self.events = result.events
        self.assertEqual([e["amount"] for e in self.events if e["kind"] == "funding"], [0])
        self.assertEqual(result.terminal["net"], 0)
        self.assertTrue(all(e["ts"] > t for e in self.events if e["kind"] == "fill"))


class FullWindowTests(unittest.TestCase):
    def test_minute_prefix_preserves_funding_withdrawal_and_topup(self) -> None:

        tape = synthetic_window()
        start = 10 * DAY
        options: dict = {
            "tape": tape,
            "settings": Settings(),
            "capital": Decimal(1000),
            "warmup": start + 90 * DAY,
            "stop": start + 455 * DAY,
            "diagnostic": True,
        }
        prefix = replay(**options, until=start + 150 * DAY)
        self.events = prefix.events
        kinds = [e["kind"] for e in prefix.events]
        self.assertIn("fill", kinds)
        self.assertTrue(any(e.get("amount") for e in prefix.events if e["kind"] == "funding"))
        self.assertEqual(kinds.count("withdraw"), 1)
        self.assertEqual(kinds.count("topup"), 1)
        full = replay(**options, prefix=prefix)
        self.assertEqual(len(full.points), 365 * 1440)


def synthetic_window() -> Tape:

    start = 10 * DAY
    item = contract("BTCUSDT", SPEC)
    tape = Tape(item, SPEC, {p: [] for p in PERIODS}, [], [], {})
    for day in range(455):
        ts = start + day * DAY
        prices = [90 if day < 89 else 100 if day == 89 else 153] * 1440
        if 90 <= day <= 93:
            base = 100 + 18 * (day - 90)
            # Three winning gaps trigger withdrawal, the final losing gap needs a top-up
            prices[:480] = [base + 10] * 120 + [base + 12] * 60 + [base + 11] * 300
            prices[480:] = [base + 18 if day < 93 else 153] * 960
        data = [bar(ts + (i + 1) * MINUTE, p, p, p, p, 10000) for i, p in enumerate(prices)]
        if day == 89:
            data[0] = bar(ts + MINUTE, 90, 100, 90, 100, 10000)
        if 90 <= day <= 93:
            for i in range(60):
                data[i] = bar(
                    data[i].ts,
                    base if i == 0 else base + 10,
                    base + 10,
                    base if i == 0 else base + 10,
                    base + 10,
                    30000,
                )
            data[120] = bar(data[120].ts, base + 10, base + 12, base + 10, base + 12, 10000)
        for period in PERIODS:
            tape.bars[period].extend(
                native_bar(item, b, period)
                for b in (data if period == MINUTE else aggregate(data, period))
            )
        tape.marks.extend(
            MarkPriceUpdate(item.id, b.close, b.ts_init, b.ts_init)
            for b in tape.bars[MINUTE][-1440:]
        )
        tape.rates.extend(
            FundingRateUpdate(item.id, Decimal(".0001"), t, t, interval=480)
            for t in range(ts + INTERVAL, ts + DAY + 1, INTERVAL)
        )
    return tape
