# -------------------------------------------------------------------------------------------------
#  Copyright (C) 2015-2026 Nautech Systems Pty Ltd. All rights reserved.
#  https://nautechsystems.io
#
#  Licensed under the GNU Lesser General Public License Version 3.0 (the "License");
#  You may not use this file except in compliance with the License.
#  You may obtain a copy of the License at https://www.gnu.org/licenses/lgpl-3.0.en.html
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
# -------------------------------------------------------------------------------------------------
"""Replay deterministic, hand-priced paths through the native engine."""

import json
from collections.abc import Callable
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from unittest.mock import patch

import pytest

from examples.backtest.perp_tranche.allocation import equivalent
from examples.backtest.perp_tranche.audit import summary
from examples.backtest.perp_tranche.catalog import PERIODS
from examples.backtest.perp_tranche.catalog import contract
from examples.backtest.perp_tranche.catalog import native_bar
from examples.backtest.perp_tranche.execution import Short
from examples.backtest.perp_tranche.execution import Vault
from examples.backtest.perp_tranche.market import DAY
from examples.backtest.perp_tranche.market import HOUR
from examples.backtest.perp_tranche.market import INTERVAL
from examples.backtest.perp_tranche.market import MINUTE
from examples.backtest.perp_tranche.market import MS
from examples.backtest.perp_tranche.market import Candle
from examples.backtest.perp_tranche.market import aggregate
from examples.backtest.perp_tranche.replay import Costs
from examples.backtest.perp_tranche.replay import Result
from examples.backtest.perp_tranche.replay import Tape
from examples.backtest.perp_tranche.replay import Trial
from examples.backtest.perp_tranche.replay import calibration
from examples.backtest.perp_tranche.replay import compare_prefix
from examples.backtest.perp_tranche.replay import replay
from examples.backtest.perp_tranche.risk import AdaptiveRisk
from examples.backtest.perp_tranche.risk import Allocation
from examples.backtest.perp_tranche.risk import Rules
from examples.backtest.perp_tranche.risk import Thresholds
from examples.backtest.perp_tranche.risk import budget
from examples.backtest.perp_tranche.risk import transfer
from examples.backtest.perp_tranche.robustness import winners
from examples.backtest.perp_tranche.sensitivity import attach
from examples.backtest.perp_tranche.signals import Settings
from examples.backtest.perp_tranche.trend import rejected
from nautilus_trader.model import FundingRateUpdate
from nautilus_trader.model import MarkPriceUpdate
from nautilus_trader.model import Price

from .test_short import bar


@pytest.fixture
def run_path(record_property) -> Callable[..., Result]:
    """Attach every observed execution trace to the validation evidence."""

    def run(**options: Any) -> Result:
        result = replay(**options)
        record_property("events", json.dumps(result.events, default=str))
        return result

    return run


def test_adjustments_require_acknowledgement_and_do_not_move_wealth() -> None:
    """Check settled transfers conserve capital and ignore duplicate notifications."""
    for cash, change in [(1499, 8501), (30000, -20000)]:
        vault = Vault(Decimal(50000), 5)
        data = scenario(1, [bar(DECISION + MINUTE, 111, 112, 110, 111)])
        strategy = Short(Trial(data["tape"], Settings(), vault, BASE, data["stop"], False))
        strategy.active = True
        with patch.object(strategy, "cash", return_value=Decimal(cash)) as cash_balance:
            assert vault.process(1, Mock(positions=[object()])) is None
            adjustments = vault.process(2, Mock(positions=[]))
            assert adjustments is not None
            (adjustment,) = adjustments
            cash_balance.return_value = Decimal(10000)
            assert adjustment.as_decimal() == change
            assert vault.reserve == 40000
            vault.acknowledge([SimpleNamespace(applied=True)])
            assert vault.reserve + vault.withdrawn + 10000 == cash + 40000
            assert vault.process(2, Mock(positions=[])) is None
            assert len([e for e in vault.events if e["kind"] in {"withdraw", "topup"}]) == 1


def test_failed_transfer_stops_the_path() -> None:
    """Preserve reserves when the exchange refuses a top-up."""
    vault = Vault(Decimal(50000), 5)
    data = scenario(1, [bar(DECISION + MINUTE, 111, 112, 110, 111)])
    strategy = Short(Trial(data["tape"], Settings(), vault, BASE, data["stop"], False))
    strategy.active = True
    with patch.object(strategy, "cash", return_value=Decimal(1000)):
        vault.process(1, Mock(positions=[]))
    vault.acknowledge([SimpleNamespace(applied=False, error="rejected")])
    assert vault.reserve == 40000
    assert vault.halted


BASE = 100 * DAY
DECISION = BASE + 23 * HOUR
SPEC = Rules(Decimal(".1"), Decimal(".001"), Decimal(".001"), Decimal(1))


def scenario(side: int, tail: list[Candle], quote_delay: int = 500_000_000) -> dict:
    """Prepare one confirmed pulse and a configurable post-decision minute path."""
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


def test_no_lookahead_then_expire(run_path: Callable[..., Result]) -> None:
    """Ignore pre-quote lows and cancel two hours after submission."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 112, 112, 90, 112),
            bar(t + 2 * HOUR + 3 * MINUTE, 112, 112, 112, 112),
        ],
        2 * MINUTE,
    )
    events = run_path(**data).events
    submissions = [e for e in events if e["kind"] == "submit"]
    assert len(submissions) == 3, events
    assert submissions[0]["ts"] == t + 2 * MINUTE
    assert not any(e["kind"] == "fill" for e in events)
    assert [e["ts"] for e in events if e["kind"] == "expire"] == [t + 2 * HOUR + 2 * MINUTE]


def test_funding_and_timeout_from_first_fill(run_path: Callable[..., Result]) -> None:
    """Check opposite funding signs and one 24-hour exit per position."""
    for side in (1, -1):
        t = DECISION
        p = 111 if side == 1 else 89
        events = run_path(
            **scenario(
                side,
                [
                    bar(k, p, p + 1, p - 1, p, 10000)
                    for k in (t + MINUTE, t + HOUR, t + DAY + MINUTE, t + DAY + 2 * MINUTE)
                ],
            )
        ).events
        fills = [e for e in events if e["kind"] == "fill"]
        assert fills, events
        assert fills[0]["ts"] > t
        assert [e["ts"] for e in events if e["kind"] == "timeout"] == [fills[0]["ts"] + DAY]
        assert fills[-1]["net"] == 0
        assert fills[-1]["role"] == "cleanup"
        (funding,) = [e for e in events if e["kind"] == "funding"]
        assert side * funding["amount"] < 0


def test_active_dual_touch_and_gap(run_path: Callable[..., Result]) -> None:
    """Reorder only ambiguous exits and honor known opening gaps."""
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
                result = run_path(**data, stop_first=stop_first)
                fills = [e for e in result.events if e["kind"] == "fill"]
                assert fills[-1]["role"] == ("stop" if stop_first and not gap else "take")
                assert result.terminal["net"] == 0


def test_prefix_150_days_matches_455(run_path: Callable[..., Result]) -> None:
    """Detect the first changed timestamp in a repeated prefix."""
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
    prefix = run_path(**data, until=start + 150 * DAY)
    full = run_path(**data, prefix=prefix)
    assert any(e["kind"] == "fill" for e in prefix.events)
    assert full.events == prefix.events
    prefix.events[0]["ts"] += 1
    with pytest.raises(ValueError, match="prefix event"):
        compare_prefix(prefix, full)


def test_liquidation_mark_and_terminal_cash(run_path: Callable[..., Result]) -> None:
    """Force liquidation from the mark while trade prices stay flat."""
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
    result = run_path(**data)
    assert result.events[-1]["role"] == "liquidation"
    assert result.terminal["net"] == 0
    assert result.points[-1].account == result.terminal["cash"]


@pytest.mark.parametrize("stress", [False, True])
def test_liquidation_ioc_only_takes_available_close_volume(
    stress: bool, run_path: Callable[..., Result]
) -> None:
    """Cancel an IOC remainder and liquidate again on the next mark."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 111, 112, 103, 103, 60),
            bar(t + 2 * MINUTE, 104, 105, 103, 104, 10000),
            bar(t + 3 * MINUTE, 111, 112, 110, 111, 10000),
        ],
    )

    if stress:
        data["settings"] = Settings(impact=Decimal(".0002"), taker=Decimal(".0005"))
    result = run_path(**data)
    exits = [
        (e["ts"] - t, e["qty"], e["price"])
        for e in result.events
        if e["kind"] == "fill" and e["role"] == "liquidation"
    ]
    assert exits == [
        (MINUTE, Decimal(15), Decimal("102.9" if stress else "103")),
        (2 * MINUTE, Decimal("11.572"), Decimal("103.9" if stress else "104")),
    ]
    assert result.terminal["net"] == 0


def test_partial_entries_and_partial_take_reconcile_exactly(
    run_path: Callable[..., Result],
) -> None:
    """Resize protection twice and reconcile the residual position."""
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
    result = run_path(**data)
    groups = [e for e in result.events if e["kind"] == "protect"]
    assert [e["qty"] for e in groups] == [Decimal(".5"), Decimal("26.572"), Decimal("24.572")]
    assert result.terminal["net"] == Decimal("24.572")
    assert (
        summary(result.events, result.points, BASE, data["stop"], Decimal(1000), Decimal(0))[
            "difference"
        ]
        == 0
    )


def test_partial_take_late_entries_and_split_cleanup_reconcile(
    run_path: Callable[..., Result],
) -> None:
    """Carry fractional cost through a partial exit, late entries and three cleanup fills."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 111, 112, 110, 111, 32),
            bar(t + 2 * MINUTE, 115, 116, 110, 111, 1),
            bar(t + 3 * MINUTE, 111, 112, 110, 111, 10000),
            bar(t + 4 * MINUTE, 111, 112, 110, 111, 10000),
        ],
    )
    result = run_path(**data)
    assert result.terminal["net"] == 0
    metrics = summary(result.events, result.points, BASE, data["stop"], Decimal(1000), Decimal(0))
    assert metrics["gross"] == Decimal("-5.6836")
    assert metrics["difference"] == 0


def test_marketable_take_profit_is_an_unexpected_taker(run_path: Callable[..., Result]) -> None:
    """Flag a resting-intent take that crosses the book on arrival."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 110, 120, 110, 117, 10000),
            bar(t + 2 * MINUTE, 111, 112, 110, 111, 10000),
        ],
    )
    result = run_path(**data)
    fills = [e for e in result.events if e["kind"] == "fill"]
    flagged = [(e["role"], e["liquidity"]) for e in fills if e["unexpected_taker"]]
    assert flagged == [("take", "TAKER")]
    metrics = summary(result.events, result.points, BASE, data["stop"], Decimal(1000), Decimal(0))
    assert metrics["unexpected_taker"] == 1


def test_protection_history_uses_acknowledged_prices(run_path: Callable[..., Result]) -> None:
    """Track changes to the working stop, including its cancellation after a take."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 111, 112, 110, 111, 1),
            bar(t + 2 * MINUTE, 111, 112, 110, 111, 10000),
            bar(t + 3 * MINUTE, 111, 116, 110, 114, 10000),
        ],
    )
    result = run_path(**data)
    levels = [
        (e["ts"] - t, e["level"]) for e in result.events if e.get("role") == "stop" and "level" in e
    ]
    assert levels[0] == (MINUTE + 200_000_000, Decimal("108.8"))
    assert levels[-2] == (2 * MINUTE + 200_000_000, Decimal("108.5"))
    assert levels[-1] == (3 * MINUTE, None)


def test_exact_fees_and_signed_funding_once(run_path: Callable[..., Result]) -> None:
    """Check both funding signs on 100,000 USDT of exposure."""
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
            result = run_path(**data)
            fills = [e for e in result.events if e["kind"] == "fill"]
            assert [e["qty"] for e in fills] == [1000, 1000]
            assert [e["fee"] for e in fills] == [14, 40]
            assert [e["amount"] for e in result.events if e["kind"] == "funding"] == [
                -side * sign * 10
            ]
            assert result.terminal["cash"] == Decimal("6768.19") - 54 - side * sign * 10


def test_post_only_rejection_never_chases(run_path: Callable[..., Result]) -> None:
    """Reject the crossing first leg without repricing it."""
    t = DECISION
    data = scenario(1, [bar(t + MINUTE, 112, 112, 112, 112, 10000)])
    data["tape"].quotes[t] = (t + 1, "112", "113", "fixture")
    events = run_path(**data).events
    first = [e["kind"] for e in events if e.get("role") == "entry1"]
    assert first.count("OrderRejected") == 1
    assert first.count("submit") == 1
    assert "fill" not in first


def test_stop_at_deadline_wins_without_second_exit(run_path: Callable[..., Result]) -> None:
    """Let a stop fill at the deadline suppress a duplicate market exit."""
    t = DECISION
    result = run_path(
        **scenario(
            1,
            [
                bar(t + MINUTE, 111, 112, 110, 111, 10000),
                bar(t + MINUTE + DAY, 105, 105, 105, 105, 10000),
                bar(t + 2 * MINUTE + DAY, 105, 105, 105, 105, 10000),
            ],
        )
    )
    events = result.events
    assert [e["role"] for e in events if e["kind"] == "fill" and not e["net"]] == ["stop"]
    assert not any(e["kind"] == "timeout" for e in events)


def test_flat_duplicate_settlement_and_timing(run_path: Callable[..., Result]) -> None:
    """Settle once on the flat position after a simultaneous exit."""
    t = DECISION
    data = scenario(
        1,
        [bar(t + MINUTE, 111, 112, 110, 111, 10000), bar(t + HOUR, 111, 116, 110, 114, 10000)],
    )
    data["tape"].rates *= 2
    result = run_path(**data)
    events = result.events
    assert [e["amount"] for e in events if e["kind"] == "funding"] == [0]
    assert result.terminal["net"] == 0
    assert all(e["ts"] > t for e in events if e["kind"] == "fill")


def test_minute_prefix_preserves_funding_withdrawal_and_topup(
    run_path: Callable[..., Result],
) -> None:
    """Compare a dense 150-day prefix against a full synthetic window."""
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
    prefix = run_path(**options, until=start + 150 * DAY)

    kinds = [e["kind"] for e in prefix.events]
    assert "fill" in kinds
    assert any(e.get("amount") for e in prefix.events if e["kind"] == "funding")
    assert kinds.count("withdraw") == 1
    assert kinds.count("topup") == 1
    full = run_path(**options, prefix=prefix)
    assert len(full.points) == 365 * 1440


def synthetic_window() -> Tape:
    """Build 455 UTC days with three winning gaps and a losing gap."""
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


def test_intrabar_stop_preserves_trigger_and_gap_base(run_path: Callable[..., Result]) -> None:
    """Price continuous stops at the trigger and gaps at the opening print."""
    t = DECISION
    for side, opening, high, low, close, expected in [
        (1, 112, 116, 106, 111, "108.5"),
        (-1, 88, 94, 84, 89, "91.0"),
        (1, 105, 116, 100, 111, "105"),
        (-1, 95, 98, 84, 89, "95"),
    ]:
        data = scenario(
            side,
            [
                bar(t + MINUTE, close, close + 1, close - 1, close, 10000),
                bar(t + 2 * MINUTE, opening, high, low, close, 10000),
            ],
        )
        result = run_path(**data, stop_first=True)
        fills = [e for e in result.events if e["kind"] == "fill"]
        assert fills[-1]["price"] == Decimal(expected), fills[-1]
        assert fills[-1]["role"] == "stop"
        assert (
            summary(result.events, result.points, BASE, data["stop"], Decimal(1000), Decimal(0))[
                "difference"
            ]
            == 0
        )


def test_stress_applies_impact_to_normal_exit_price(run_path: Callable[..., Result]) -> None:
    """Charge two basis points on the fill, preserving opening gap pricing."""
    t = DECISION
    for opening, expected in [(111, "108.4"), (105, "104.9")]:
        data = scenario(
            1,
            [
                bar(t + MINUTE, 111, 112, 110, 111, 10000),
                bar(t + 2 * MINUTE, opening, 112, 104, 111, 10000),
            ],
        )
        data["settings"] = Settings(impact=Decimal(".0002"), taker=Decimal(".0005"))
        result = run_path(**data)
        fills = [e for e in result.events if e["kind"] == "fill"]
        assert fills[-1]["price"] == Decimal(expected)


def test_skipped_plan_does_not_count_as_miss(run_path: Callable[..., Result]) -> None:
    """Exclude plans with no submitted orders from the miss denominator."""
    data = scenario(1, [bar(DECISION + MINUTE, 111, 112, 110, 111, 10000)])
    data["capital"] = Decimal(".1")
    result = run_path(**data)
    metrics = summary(result.events, result.points, BASE, data["stop"], data["capital"], Decimal(0))
    assert metrics["counts"]["skip"] == 1
    assert metrics["miss_rate"] is None


def test_simultaneous_filters_use_only_closed_prices(run_path: Callable[..., Result]) -> None:
    """Apply same-time rates and higher bars before the hourly decision."""
    t = DECISION
    data = scenario(1, [bar(t + MINUTE, 112, 112, 112, 112, 10000)])
    tape = data["tape"]
    tape.rates = [FundingRateUpdate(tape.item.id, Decimal(".0003"), t, t, interval=480)]
    tape.bars[4 * HOUR].append(native_bar(tape.item, bar(t, 100, 111, 98, 110), 4 * HOUR))
    events = run_path(**data).events
    assert [e["kind"] for e in events if e["ts"] == t] == ["rate", "funding_filter", "funding"]
    tape.bars[4 * HOUR] = [native_bar(tape.item, bar(t, 110, 130, 90, 100), 4 * HOUR)]
    assert [e["kind"] for e in run_path(**data).events if e["ts"] == t] == [
        "rate",
        "wick",
        "funding",
    ]
    tape.bars[DAY].append(native_bar(tape.item, bar(t, 110, 110, 80, 81), DAY))
    assert [e["kind"] for e in run_path(**data).events if e["ts"] == t] == [
        "rate",
        "daily",
        "funding",
    ]


def test_later_extremes_cannot_change_orders_or_fill_on_higher_bars(
    run_path: Callable[..., Result],
) -> None:
    """Change the future and keep the earlier business prefix intact."""
    t = DECISION
    histories = []
    for low in (85, 112):
        data = scenario(
            1,
            [
                bar(t + HOUR, 112, 112, 112, 112, 10000),
                bar(t + HOUR + MINUTE, 112, 112, low, 112, 10000),
            ],
        )
        tape = data["tape"]
        tape.bars[HOUR].append(native_bar(tape.item, bar(t + HOUR, 112, 120, 90, 112), HOUR))
        events = run_path(**data).events
        prior = [e for e in events if e["ts"] <= t + HOUR]
        assert not any(e["kind"] == "fill" for e in prior)
        assert any(e["kind"] == "submit" for e in prior)
        assert any(e["kind"] == "fill" for e in events) == (low == 85)
        histories.append(prior)
    assert histories[0] == histories[1]


@pytest.mark.parametrize("volume", [8, 10000])
def test_fills_during_cancellation_clear_the_residual_position(
    volume: int,
    run_path: Callable[..., Result],
) -> None:
    """Drain late entries even when the first market exit consumes all visible liquidity."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 111, 112, 110, 111, 1),
            bar(t + 2 * MINUTE, 115, 116, 110, 111, volume),
            bar(t + 3 * MINUTE, 111, 112, 110, 111, 10000),
            bar(t + 4 * MINUTE, 111, 112, 110, 111, 10000),
        ],
    )
    result = run_path(**data)
    fills = [e for e in result.events if e["kind"] == "fill"]
    assert fills[2]["role"] == "take"
    assert fills[2]["net"] == 0
    assert fills[3]["role"].startswith("entry")
    assert fills[-1]["role"] == "cleanup"
    assert all(e["net"] >= 0 for e in fills)
    assert result.terminal["net"] == 0
    assert not result.terminal["pending"]
    metrics = summary(result.events, result.points, BASE, data["stop"], Decimal(1000), Decimal(0))
    assert metrics["difference"] == 0
    assert metrics["closed"] == 2
    assert metrics["counts"]["group_end"] == 1


@pytest.mark.parametrize(
    ("side", "middle", "stress", "first", "second", "remainder"),
    [
        (1, (111, 112, 106, 111), True, "108.4", "108.3", "24.572"),
        (-1, (89, 94, 88, 89), True, "91.1", "91.2", "31.275"),
        (1, (105, 112, 104, 111), True, "104.9", "104.8", "24.572"),
        (-1, (95, 96, 88, 89), True, "95.1", "95.2", "31.275"),
        (1, (114, 116, 106, 114), False, "108.5", "108.4", "24.572"),
        (-1, (87, 94, 84, 89), False, "91.0", "91.1", "31.275"),
    ],
)
def test_thin_stop_sweeps_remainder_at_the_same_timestamp(
    side: int,
    middle: tuple[int, int, int, int],
    stress: bool,
    first: str,
    second: str,
    remainder: str,
    run_path: Callable[..., Result],
) -> None:
    """Keep the L1 sweep when adjusting impact or resolving a dual touch."""
    t = DECISION
    price = 111 if side > 0 else 89
    data = scenario(
        side,
        [
            bar(t + MINUTE, price, price + 1, price - 1, price, 10000),
            bar(t + 2 * MINUTE, *middle, 8),
            bar(t + 3 * MINUTE, price, price + 1, price - 1, price, 10000),
        ],
    )

    if stress:
        data["settings"] = Settings(impact=Decimal(".0002"), taker=Decimal(".0005"))
    result = run_path(**data, stop_first=not stress)
    exits = [
        (e["ts"], e["role"], e["qty"], e["price"])
        for e in result.events
        if e["kind"] == "fill" and not e["role"].startswith("entry")
    ]
    assert exits == [
        (t + 2 * MINUTE, "stop", Decimal(2), Decimal(first)),
        (t + 2 * MINUTE, "stop", Decimal(remainder), Decimal(second)),
    ]


@pytest.mark.parametrize("stress", [False, True])
def test_cleanup_preserves_consumed_close_volume_under_stress(
    stress: bool, run_path: Callable[..., Result]
) -> None:
    """Keep the final print's odd lot and wait for new volume before a second cleanup."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 111, 112, 110, 111, 32),
            bar(t + 2 * MINUTE, 115, 116, 110, 111, 1)._replace(volume=Decimal("1.003")),
            bar(t + 3 * MINUTE, 111, 112, 110, 111, 10000),
            bar(t + 4 * MINUTE, 111, 112, 110, 111, 10000),
        ],
    )

    if stress:
        data["settings"] = Settings(impact=Decimal(".0002"), taker=Decimal(".0005"))
    result = run_path(**data)
    exits = [
        (e["ts"] - t, e["qty"], e["price"])
        for e in result.events
        if e["kind"] == "fill" and e["role"] == "cleanup"
    ]
    close = Decimal("110.9" if stress else "111.0")
    assert exits == [
        (2 * MINUTE + 200_000_000, Decimal(".253"), close),
        (2 * MINUTE + 200_000_000, Decimal("15.747"), close - Decimal(".1")),
        (3 * MINUTE + 200_000_000, Decimal(".253"), close),
    ]


@pytest.mark.parametrize("stress", [False, True])
def test_stop_on_delayed_update_sweeps_the_last_print(
    stress: bool, run_path: Callable[..., Result]
) -> None:
    """Use closing liquidity when a stop fires after the minute at command arrival."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 111, 112, 110, 111, 20)._replace(volume=Decimal("20.003")),
            bar(t + 2 * MINUTE, 111, 112, 106, 107, 20)._replace(volume=Decimal("20.003")),
            bar(t + 3 * MINUTE, 111, 112, 110, 111, 10000),
        ],
    )

    if stress:
        data["settings"] = Settings(impact=Decimal(".0002"), taker=Decimal(".0005"))
    result = run_path(**data)
    exits = [
        (e["ts"] - t, e["qty"], e["price"])
        for e in result.events
        if e["kind"] == "fill" and e["role"] == "stop"
    ]
    close = Decimal("106.9" if stress else "107.0")
    assert exits == [
        (2 * MINUTE + 200_000_000, Decimal("5.003"), close),
        (2 * MINUTE + 200_000_000, Decimal("21.569"), close - Decimal(".1")),
    ]


@pytest.mark.parametrize("stop_first", [False, True])
@pytest.mark.parametrize("minutes", [2, 121])
@pytest.mark.parametrize("rejected", [False, True])
def test_dual_touch_requires_live_protection_after_earlier_callbacks(
    rejected: bool,
    minutes: int,
    stop_first: bool,
    run_path: Callable[..., Result],
) -> None:
    """Settle protection before classifying a dual touch, even across sparse bars."""
    t = DECISION
    opening = (112, 112, 105, 107) if rejected else (111, 112, 110, 111)
    touch = t + minutes * MINUTE
    data = scenario(
        1,
        [bar(t + MINUTE, *opening, 10000), bar(touch, 114, 116, 104, 112, 10000)],
    )

    events = run_path(**data, stop_first=stop_first).events
    duals = [e["ts"] for e in events if e["kind"] == "dual"]
    assert duals == ([] if rejected else [touch])
    exits = [e["role"] for e in events if e["kind"] == "fill" and not e["net"]]
    assert exits == ["cleanup" if rejected else "stop" if stop_first else "take"]
    times = [e["ts"] for e in events]
    assert times == sorted(times)


@pytest.mark.parametrize("offset_ms", [0, 1, 16])
def test_settlement_is_not_an_early_filter(offset_ms: int, run_path: Callable[..., Result]) -> None:
    """Use the previous observation on a boundary, even when raw milliseconds tie."""
    t = DECISION
    data = scenario(1, [bar(t + MINUTE, 112, 112, 112, 112, 10000)])
    tape = data["tape"]
    # Calibration consumes daily closes alongside the coincident hourly bars
    tape.bars[HOUR][:0] = [
        native_bar(tape.item, bar(b.ts_init, 100, 101, 99, 100), HOUR) for b in tape.bars[DAY]
    ]
    previous = t - INTERVAL
    tape.rates = [
        FundingRateUpdate(tape.item.id, Decimal(".0001"), previous, previous, interval=480),
        FundingRateUpdate(tape.item.id, Decimal(".0003"), t, t, interval=480),
    ]
    tape.raw_funding_ms = {previous: previous // MS, t: t // MS + offset_ms}
    assert calibration(tape, BASE - 90 * DAY)[1:] == (1, 1)
    result = run_path(**data)
    (signal,) = [e for e in result.events if e["kind"] == "signal"]
    assert signal["filter_rate"] == Decimal(".0001")
    assert signal["filter_visible_ns"] == previous + MS
    (settled,) = [e for e in result.events if e["kind"] == "funding" and e["ts"] == t]
    assert settled["rate"] == Decimal(".0003")
    assert settled["amount"] == 0

    # A late observation becomes effective for a subsequent decision
    tape.rates[0] = FundingRateUpdate(
        tape.item.id, Decimal(".0003"), previous, previous, interval=480
    )
    tape.raw_funding_ms = {previous: previous // MS, t: None}
    assert calibration(tape, BASE - 90 * DAY)[1:] == (0, 0)
    denied = [e for e in run_path(**data).events if e["kind"] == "funding_filter"]
    assert len(denied) == 1
    assert denied[0]["filter_visible_ns"] == previous + MS


@pytest.mark.parametrize("cross", [False, True])
def test_arrival_checks_post_only_without_filling(
    cross: bool, run_path: Callable[..., Result]
) -> None:
    """Only the as-of arrival book can change acceptance, never the earlier limit."""
    t = DECISION
    data = scenario(1, [bar(t + MINUTE, 113, 114, 113, 114, 1000)])
    tape = data["tape"]
    tape.quotes[t] = (t + MS, "112", "112.1", "fixture")
    bid, ask = ("111.9", "112") if cross else ("112", "112.1")
    tape.set_arrivals({str(t): [t + 20 * MS, bid, ask, "5", "2"]}, BASE, data["stop"])
    events = run_path(**data, diagnostic=True).events
    first = [e for e in events if e.get("role") == "entry1"]
    assert [e["price"] for e in first if e["kind"] == "submit"] == [112]
    assert [e["kind"] for e in first if e["kind"] in ("OrderRejected", "OrderAccepted")] == [
        "OrderRejected" if cross else "OrderAccepted"
    ]
    assert not any(e["kind"] == "fill" for e in events)


def test_arrival_requires_visible_depth() -> None:
    """Reject times before the quote, at or after order arrival, and invalid books."""
    t = DECISION
    data = scenario(1, [bar(t + MINUTE, 112, 112, 112, 112, 1000)])
    for delay, ask, qty in [
        (499, "113", "1"),
        (700, "113", "1"),
        (600, "111", "1"),
        (600, "113", "0"),
    ]:
        with pytest.raises(ValueError, match="arrival"):
            data["tape"].set_arrivals(
                {str(t): [t + delay * MS, "111", ask, qty, "1"]}, BASE, data["stop"]
            )


def test_passive_orders_share_minute_volume(run_path: Callable[..., Result]) -> None:
    """Allocate five percent once, even across legs and subsequent timer callbacks."""
    t = DECISION
    data = scenario(
        1, [bar(t + MINUTE, 112, 112, 110, 110, 10), bar(t + 2 * MINUTE, 112, 112, 110, 110, 20)]
    )
    data["tape"].arrivals = {}
    events = run_path(**data, diagnostic=True).events
    fills = [e for e in events if e["kind"] == "fill"]
    assert [(e["ts"], e["qty"]) for e in fills] == [
        (t + MINUTE, Decimal(".5")),
        (t + 2 * MINUTE, Decimal(1)),
    ]


def test_touch_requires_visible_queue_depletion(run_path: Callable[..., Result]) -> None:
    """Five percent of ten consumes half a unit per minute against 0.75 ahead."""
    t = DECISION
    data = scenario(1, [bar(t + i * MINUTE, 113, 113, 112, 113, 10) for i in (1, 2)])
    tape = data["tape"]
    tape.quotes[t] = (t + 500 * MS, "112", "113", "fixture")
    tape.set_arrivals({str(t): [t + 600 * MS, "112.1", "113", ".75", "1"]}, BASE, data["stop"])
    assert not [e for e in run_path(**data, diagnostic=True).events if e["kind"] == "fill"]
    tape.set_arrivals({str(t): [t + 600 * MS, "112", "113", ".75", "1"]}, BASE, data["stop"])
    fills = [e for e in run_path(**data, diagnostic=True).events if e["kind"] == "fill"]
    assert [(e["ts"], e["qty"]) for e in fills] == [(t + 2 * MINUTE, Decimal(".25"))]


@pytest.mark.parametrize(("side", "opening", "expected"), [(1, 105, "103.9"), (-1, 95, "96.1")])
def test_impact_uses_prior_liquidity_on_gap(
    side: int, opening: int, expected: str, run_path: Callable[..., Result]
) -> None:
    """Keep gap prices and charge half the two-unit spread plus prior-minute impact."""
    t = DECISION
    close = 111 if side > 0 else 89
    costs = []
    for capital in (100, 1000):
        data = scenario(
            side,
            [
                bar(t + MINUTE, close, close + 1, close - 1, close, 1000),
                bar(t + 2 * MINUTE, opening, opening + 1, opening - 1, opening, 10000),
            ],
        )
        data["capital"] = Decimal(capital)
        data["tape"].arrivals = {}
        result = run_path(**data, diagnostic=True)
        (cost,) = [e for e in result.events if e["kind"] == "friction"]
        (stop,) = [e for e in result.events if e["kind"] == "fill" and e["role"] == "stop"]
        assert cost["prior"] == t + MINUTE
        assert cost["base"] == opening
        assert cost["spread"] == 2
        assert cost["impact"] == Decimal(".5") * (stop["qty"] / 1000).sqrt()
        assert stop["price"] == Decimal(expected)
        costs.append(cost["impact"])
        assert (
            summary(result.events, result.points, BASE, data["stop"], Decimal(capital), Decimal(0))[
                "difference"
            ]
            == 0
        )
    assert costs[0] < costs[1]


def test_transfer_cutoffs_and_disabled_legs() -> None:
    """Apply strict top-up and inclusive withdrawal to one unit, never total capital."""
    unit = Decimal(400)
    reserve = Decimal(1600)
    limits = Thresholds(Decimal(".16"), Decimal("2.9"))
    assert transfer(Decimal("63.99"), unit, reserve, limits) == Decimal("336.01")
    assert transfer(Decimal("63.99"), unit, Decimal(336), limits) is None
    assert transfer(Decimal(64), unit, reserve, limits) == 0
    assert transfer(Decimal("1159.99"), unit, reserve, limits) == 0
    assert transfer(Decimal(1160), unit, reserve, limits) == -760
    assert transfer(Decimal(59), unit, reserve, Thresholds(topup=None)) == 0
    assert transfer(Decimal(1200), unit, reserve, Thresholds(withdraw=None)) == 0


def test_alternative_transfers_are_diagnostic_only() -> None:
    """Changing a transfer rule cannot start a formal run."""
    data = scenario(1, [bar(DECISION + MINUTE, 112, 112, 112, 112, 1000)])
    with pytest.raises(ValueError, match="diagnostic"):
        replay(**data, thresholds=Thresholds(topup=None))
    with pytest.raises(ValueError, match="diagnostic"):
        replay(**data, diagnostic=True, until=BASE + 246 * DAY, thresholds=Thresholds(topup=None))
    with pytest.raises(ValueError, match="diagnostic"):
        replay(**data, allocation=Allocation.FIXED)


def test_equivalence_requires_every_settlement_including_no_ops() -> None:
    """A newly active threshold or different transfer size must start a fresh path."""
    unit = Decimal(100)
    history: list[tuple[Decimal, Decimal, Decimal | None]] = [
        (Decimal(16), unit, Decimal(0)),
        (Decimal(12), unit, Decimal(22)),
        (Decimal(4), Decimal(78), None),
    ]
    assert equivalent(history, unit, Thresholds(), Allocation.TOPUP)
    assert not equivalent(history, unit, Thresholds(Decimal(".17")), Allocation.TOPUP)
    assert not equivalent(history, unit, Thresholds(), Allocation.ORIGINAL)
    assert not equivalent(history, unit, Thresholds(topup=None), Allocation.TOPUP)


def test_risk_budgets_never_borrow_from_the_reserve() -> None:
    """A fixed cap cannot overcome insufficient free margin or grow with profits."""
    capital, unit = Decimal(1000), Decimal(200)
    for policy, expected in [(Allocation.FIXED, 400), (Allocation.MATCHED, 2955)]:
        ceiling = policy.ceiling(capital, unit)
        assert budget(unit * 2, ceiling) == expected
        assert budget(Decimal(10), ceiling) == Decimal("147.75")


@pytest.mark.parametrize("percent", [2, 3, 4, 5])
def test_combined_risk_and_settlement_rules(percent: int, run_path: Callable[..., Result]) -> None:
    """Apply the cap to all entries together, grade deficits and sweep all excess."""
    policy = Allocation(f"graded_cap_{percent}")
    unit = Decimal(200)
    assert transfer(Decimal(24), unit, unit, allocation=policy) == 44
    assert transfer(Decimal(15), unit, unit, allocation=policy) == Decimal("92.5")
    assert transfer(Decimal(14), unit, unit, allocation=policy) == 186
    assert transfer(Decimal(600), unit, unit, allocation=policy) == -400
    assert budget(Decimal(10), policy.ceiling(unit * 5, unit)) == Decimal("147.75")
    data = scenario(1, [bar(DECISION + MINUTE, 112, 112, 112, 112, 1000)])
    with pytest.raises(ValueError, match="diagnostic"):
        replay(**data, diagnostic=True, until=BASE + 246 * DAY, allocation=policy)
    result = run_path(**data, diagnostic=True, allocation=policy)
    (plan,) = [e for e in result.events if e["kind"] == "plan"]
    submitted = sum(e["price"] * e["qty"] for e in result.events if e["kind"] == "submit")
    assert plan["budget"] == 400 * percent
    assert 0 < submitted == plan["budget"] - plan["loss"] <= plan["budget"]


@pytest.mark.parametrize(
    ("price", "side", "skip_move", "skip_aligned"),
    [
        ("105", 1, False, False),
        ("105", -1, False, True),
        ("95", -1, False, False),
        ("95", 1, False, True),
        ("104.9999999999999999", 1, True, True),
        ("95.0000000000000001", -1, True, True),
    ],
)
def test_trend_gate_uses_only_confirmation_and_exact_lag(
    price: str, side: int, skip_move: bool, skip_aligned: bool
) -> None:
    """Allow equality on either side and ignore changes after confirmation."""
    ts = 31 * DAY + HOUR
    closes = {DAY + HOUR: Decimal(100), ts: Decimal(price)}
    for directional, skip in [(False, skip_move), (True, skip_aligned)]:
        expected = {ts} if skip else set()
        assert rejected({ts: side}, closes, 5, directional) == expected
        future = {**closes, ts + HOUR: Decimal(190)}
        assert rejected({ts: side}, future, 5, directional) == expected


def test_winner_ranking_uses_exact_net_pnl_then_signal_time() -> None:
    """Exclude only profitable groups, retaining distinctions smaller than float precision."""
    trades = [
        {"group": t, "net": pnl}
        for t, pnl in enumerate(("0", "-1", "2", "2.0", "2.0000000000000001", "10", "1", ".5"))
    ]
    assert winners(list(reversed(trades))) == [5, 4, 2, 3, 6]
    assert winners(trades[:3]) == [2]


def test_exclusion_precedes_sizing_and_cannot_cross_the_split(
    run_path: Callable[..., Result],
) -> None:
    """Keep the signal observable but suppress every order associated with it."""
    data = scenario(1, [bar(DECISION + MINUTE, 111, 112, 110, 111, 10000)])
    excluded = frozenset({DECISION})
    with pytest.raises(ValueError, match="diagnostic"):
        replay(**data, excluded=excluded)
    with pytest.raises(ValueError, match="diagnostic"):
        replay(**data, diagnostic=True, until=BASE + 246 * DAY, excluded=excluded)
    result = run_path(
        **data,
        diagnostic=True,
        excluded=excluded,
        allocation=Allocation.TOPUP,
        adaptive=AdaptiveRisk(),
    )
    assert any(e["kind"] == "signal" and e["ts"] == DECISION for e in result.events)
    assert [e["ts"] for e in result.events if e.get("reason") == "excluded"] == [DECISION]
    assert not any(e["kind"] in ("risk", "plan", "submit", "fill") for e in result.events)
    assert result.points[-1].wealth == 1000
    unmodified = run_path(**data, diagnostic=True)
    other = run_path(**data, diagnostic=True, excluded=frozenset({DECISION - HOUR}))
    assert unmodified.points == other.points
    assert any(e["kind"] == "fill" for e in other.events)


def test_adaptive_budget_uses_the_tighter_limit() -> None:
    """Bound the whole group, including independent volatility and drawdown controls."""
    rule = AdaptiveRisk()
    ref = Decimal(".01")
    assert rule.rate(ref, ref, Decimal(0)) == Decimal(".03")
    assert rule.rate(ref / 2, ref, Decimal(0)) == Decimal(".04")
    assert rule.rate(ref / 2, ref, Decimal(".075")) == Decimal(".025")
    assert rule.rate(ref / 2, ref, Decimal(".2")) == Decimal(".02")
    assert rule.rate(ref * 2, ref, Decimal(0)) == Decimal(".02")
    assert AdaptiveRisk(days=0).rate(ref * 2, None, Decimal(0)) == Decimal(".04")
    assert AdaptiveRisk(floor_at=None).rate(ref, ref, Decimal(".2")) == Decimal(".03")


def test_adaptive_risk_freezes_at_signal(run_path: Callable[..., Result]) -> None:
    """Exclude the current hour from the reference and ignore later quote-window bars."""
    t = DECISION
    data = scenario(1, [bar(t + 2 * HOUR + MINUTE, 112, 112, 112, 112, 1000)], 2 * HOUR)
    tape = data["tape"]
    tape.bars[HOUR][:0] = [
        native_bar(tape.item, bar(BASE - i * HOUR, 100, 101, 99, 100), HOUR)
        for i in range(48, -1, -1)
    ]
    tape.bars[HOUR].append(native_bar(tape.item, bar(t + HOUR, 112, 200, 50, 112), HOUR))
    with pytest.raises(ValueError, match="diagnostic"):
        replay(**data, allocation=Allocation.TOPUP, adaptive=AdaptiveRisk(days=1))
    with pytest.raises(ValueError, match="graded"):
        replay(**data, diagnostic=True, adaptive=AdaptiveRisk(days=1))
    result = run_path(
        **data, diagnostic=True, allocation=Allocation.TOPUP, adaptive=AdaptiveRisk(days=1)
    )
    (risk,) = [e for e in result.events if e["kind"] == "risk"]
    (plan,) = [e for e in result.events if e["kind"] == "plan"]
    assert risk["ts"] == t < plan["ts"]
    assert risk["reference"] == Decimal(".02")
    assert risk["peak"] == risk["wealth"] == 1000
    assert plan["budget"] == 1000 * risk["rate"] / Decimal(".025")


def test_graded_transfers_round_down_and_check_only_the_requested_amount() -> None:
    """At each boundary move only the configured share of the gap."""
    unit = Decimal(100)
    limits = Thresholds(Decimal(".2"), Decimal(3))
    for cash, amount in [(20, 0), (15, "21.25"), (10, 45), (9, 91)]:
        assert transfer(Decimal(cash), unit, unit, limits, Allocation.TOPUP) == Decimal(amount)
    for cash, amount in [(299, 0), (300, -50), (350, -125), (400, -300)]:
        assert transfer(Decimal(cash), unit, unit, limits, Allocation.WITHDRAW) == amount
    cash = Decimal("15.00000001")
    assert transfer(cash, unit, Decimal("21.25"), limits, Allocation.TOPUP) == Decimal(
        "21.24999999"
    )
    assert transfer(cash, unit, Decimal(21), limits, Allocation.TOPUP) is None


@pytest.mark.parametrize(("price", "policy"), [(105, Allocation.TOPUP), (118, Allocation.WITHDRAW)])
def test_partial_transfers_reconcile_the_actual_balance(
    price: int, policy: Allocation, run_path: Callable[..., Result]
) -> None:
    """A partial adjustment must preserve wealth without resetting the account to one unit."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 111, 112, 110, 111, 10000),
            bar(t + 2 * MINUTE, price, price + 1, price - 1, price, 10000),
            bar(t + 3 * MINUTE, price, price + 1, price - 1, price, 10000),
        ],
    )
    limits = Thresholds(Decimal(".2"), Decimal("1.5"))
    r = run_path(**data, diagnostic=True, thresholds=limits, allocation=policy)
    (e,) = [e for e in r.events if e["kind"] in ("topup", "withdraw")]
    assert r.points[-1].account == e["after"] == e["before"] + e["amount"]
    assert e["after"] != 200
    assert r.points[-1].wealth == 800 + e["before"]


def test_fixed_risk_caps_actual_submissions(run_path: Callable[..., Result]) -> None:
    """A 1% stop budget on 1,000 USDT allows 400 USDT before lot rounding."""
    data = scenario(1, [bar(DECISION + MINUTE, 112, 112, 112, 112, 1000)])
    result = run_path(**data, diagnostic=True, allocation=Allocation.FIXED)
    (plan,) = [e for e in result.events if e["kind"] == "plan"]
    orders = [e for e in result.events if e["kind"] == "submit"]
    assert plan["budget"] == Decimal(400)
    assert sum(o["price"] * o["qty"] for o in orders) == plan["budget"] - plan["loss"]


@pytest.mark.parametrize(("price", "kind"), [(105, "topup"), (118, "withdraw")])
def test_thresholds_reallocate_after_settlement_without_changing_wealth(
    price: int, kind: str, run_path: Callable[..., Result]
) -> None:
    """An earlier transfer resets cash to one unit without creating or losing wealth."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 111, 112, 110, 111, 10000),
            bar(t + 2 * MINUTE, price, price + 1, price - 1, price, 10000),
            bar(t + 3 * MINUTE, price, price + 1, price - 1, price, 10000),
        ],
    )
    base = run_path(**data, diagnostic=True)
    limits = Thresholds(Decimal(".2"), Decimal("1.5"))
    changed = run_path(**data, diagnostic=True, thresholds=limits)
    (settlement,) = [e for e in changed.events if e["kind"] == "group_end"]
    (event,) = [e for e in changed.events if e["kind"] == kind]
    assert settlement["ts"] == event["ts"]
    assert settlement["cash"] == event["before"] == base.points[-1].account
    assert changed.points[-1].account == event["after"] == 200
    assert changed.points[-1].wealth == base.points[-1].wealth


def test_arrival_model_is_diagnostic_only() -> None:
    """Never apply a development-only book sample to formal replay."""
    data = scenario(1, [bar(DECISION + MINUTE, 112, 112, 112, 112, 1000)])
    data["tape"].arrivals = {}
    with pytest.raises(ValueError, match="diagnostic"):
        replay(**data)


def test_equal_price_orders_share_external_queue(run_path: Callable[..., Result]) -> None:
    """Two entry legs at 111.5 face the same external orders exactly once."""
    t = DECISION
    minute = bar(t + MINUTE, 112, 112, 111, 112, 200)._replace(low=Decimal("111.5"))
    data = scenario(1, [minute])
    tape = data["tape"]
    tape.quotes[t] = (t + 500 * MS, "111.5", "113", "fixture")
    tape.set_arrivals({str(t): [t + 600 * MS, "111.5", "113", ".75", "1"]}, BASE, data["stop"])
    events = run_path(**data, diagnostic=True).events
    assert sum(e["consumed"] for e in events if e["kind"] == "queue") == Decimal(".75")
    assert sum(e["qty"] for e in events if e["kind"] == "fill") == Decimal("9.25")


def test_trade_flow_caps_known_touch_and_queue(run_path: Callable[..., Result]) -> None:
    """Only 300 eligible lots reached the order, with 200 displayed ahead."""
    t = DECISION
    data = scenario(1, [bar(t + MINUTE, 113, 113, 112, 113, 100)])
    tape = data["tape"]
    sent = t + 500 * MS
    tape.quotes[t] = (sent, "112", "113", "fixture")
    tape.set_arrivals({str(t): [t + 600 * MS, "112", "113", ".2", "1"]}, BASE, data["stop"])
    tape.flow = {t + MINUTE: (t, sent, {"1120": [300, 0]})}
    for scale, expected in [(0, ".3"), (1, ".1"), (2, "0")]:
        tape.costs = Costs(queue=Decimal(scale))
        result = run_path(**data, diagnostic=True)
        assert sum(e["qty"] for e in result.events if e["kind"] == "fill") == Decimal(expected)


def test_zero_queue_requires_prints_when_depth_unknown(run_path: Callable[..., Result]) -> None:
    """Only the optimistic scenario can take a verified touch without displayed depth."""
    t = DECISION
    data = scenario(1, [bar(t + MINUTE, 113, 113, 112, 113, 100)])
    tape = data["tape"]
    tape.quotes[t] = (t + 500 * MS, "112", "113", "fixture")
    tape.set_arrivals({str(t): [t + 600 * MS, "112.1", "113", ".2", "1"]}, BASE, data["stop"])
    for scale, lots, expected in [(1, 300, "0"), (0, 300, ".3"), (0, 0, "0")]:
        tape.costs = Costs(queue=Decimal(scale))
        tape.flow = {t + MINUTE: (t, t + 500 * MS, {"1120": [lots, 0]})}
        result = run_path(**data, diagnostic=True)
        assert sum(e["qty"] for e in result.events if e["kind"] == "fill") == Decimal(expected)


def test_fresh_spread_precedes_stop_minute(run_path: Callable[..., Result]) -> None:
    """A gap cannot use its own closing spread or a stale quote."""
    t = DECISION
    data = scenario(
        1,
        [
            bar(t + MINUTE, 111, 112, 110, 111, 10000),
            bar(t + 2 * MINUTE, 105, 106, 104, 105, 10000),
        ],
    )
    tape = data["tape"]
    tape.arrivals = {}
    for age, expected in [(1, ".2"), (0, "2"), (1001, "2")]:
        tape.spreads = {
            t + MINUTE: (t + MINUTE - age * MS, 2),
            t + 2 * MINUTE: (t + 2 * MINUTE - MS, 5),
        }
        (cost,) = [e for e in run_path(**data, diagnostic=True).events if e["kind"] == "friction"]
        assert cost["spread"] == Decimal(expected)


@pytest.mark.parametrize("side", [1, -1])
def test_signed_flow_never_fills_from_wrong_aggressor(
    side: int, run_path: Callable[..., Result]
) -> None:
    """The minute trades through, but only another side traded after arrival."""
    t = DECISION
    data = scenario(
        side,
        [
            bar(t + MINUTE, 112, 112, 110, 110, 1000)
            if side == 1
            else bar(t + MINUTE, 88, 90, 88, 90, 1000)
        ],
    )
    tape = data["tape"]
    tape.arrivals = {}
    levels = {}
    for price in range(870, 1130):
        levels[str(side * price)] = [0, 0]
        levels[str(-side * price)] = [0, 5000]
    attach(
        tape,
        {"flow": {str(t + MINUTE): [t, t + 500 * MS, levels]}, "spread": {}},
        BASE,
        data["stop"],
    )
    result = run_path(**data, diagnostic=True)
    assert any(e["kind"] == "trade_flow" for e in result.events)
    assert not any(e["kind"] == "fill" for e in result.events)


def test_evidence_rejects_future_or_invalid_inputs() -> None:
    """Hour cutoffs and non-negative lot counts are mandatory for the grid."""
    t = DECISION
    data = scenario(1, [bar(t + MINUTE, 112, 112, 110, 110, 1000)])
    for sent, n in [(t + MINUTE, 1), (t, -1)]:
        with pytest.raises(ValueError, match="trade window"):
            attach(
                data["tape"],
                {"flow": {str(t + MINUTE): [t, sent, {"1120": [1, n]}]}, "spread": {}},
                BASE,
                data["stop"],
            )
    with pytest.raises(ValueError, match="spread"):
        attach(data["tape"], {"flow": {}, "spread": {str(t): [t, 1]}}, BASE, data["stop"])
