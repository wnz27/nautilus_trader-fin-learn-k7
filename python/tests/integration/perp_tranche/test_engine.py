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
from examples.backtest.perp_tranche.market import Candle
from examples.backtest.perp_tranche.market import aggregate
from examples.backtest.perp_tranche.replay import Result
from examples.backtest.perp_tranche.replay import Tape
from examples.backtest.perp_tranche.replay import Trial
from examples.backtest.perp_tranche.replay import compare_prefix
from examples.backtest.perp_tranche.replay import replay
from examples.backtest.perp_tranche.risk import Rules
from examples.backtest.perp_tranche.signals import Settings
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
