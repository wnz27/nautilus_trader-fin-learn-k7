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
"""Hand-calculated Strategy-Short scenarios, independent of public data."""

from decimal import Decimal

from examples.backtest.perp_tranche.market import DAY
from examples.backtest.perp_tranche.market import HOUR
from examples.backtest.perp_tranche.market import Candle
from examples.backtest.perp_tranche.risk import Rules
from examples.backtest.perp_tranche.risk import protection
from examples.backtest.perp_tranche.risk import transfer
from examples.backtest.perp_tranche.signals import Settings
from examples.backtest.perp_tranche.signals import Signals
from examples.backtest.perp_tranche.signals import calibrate


def bar(ts: int, o: int, h: int, low: int, c: int, v: int = 1) -> Candle:
    """Create an exact hand-priced candle visible at the supplied timestamp."""
    return Candle(ts, Decimal(o), Decimal(h), Decimal(low), Decimal(c), Decimal(v))


def ready(side: int) -> Signals:
    """Seed both rolling baselines with a known daily direction."""
    signals = Signals(Decimal("0.1"), Settings())
    for day in range(1, 21):
        signals.daily(bar(day * DAY, 100, 101, 99, 100))
    signals.daily(bar(21 * DAY, 100, 110, 90, 100 + side * 8))
    for hour in range(1, 21):
        signals.hour(bar(21 * DAY + hour * HOUR, 100, 101, 99, 100))
    return signals


T = 21 * DAY + 21 * HOUR


def test_long_second_bar_and_short_fifth_bar() -> None:
    """Exercise both ends of the confirmation window."""
    for side in (1, -1):
        signals = ready(side)
        anchor = bar(T, 100, 111, 99, 110, 2) if side == 1 else bar(T, 100, 101, 89, 90, 2)
        assert signals.hour(anchor)[0]["kind"] == "pulse"
        n = 2 if side == 1 else 5
        for i in range(1, n):
            p = anchor.close
            assert signals.hour(Candle(T + i * HOUR, p, p + 1, p - 1, p, Decimal(1))) == []
        final = (
            bar(T + n * HOUR, 110, 113, 109, 112)
            if side == 1
            else bar(T + n * HOUR, 90, 91, 87, 88)
        )
        (event,) = signals.hour(final)
        assert (event["kind"], event["side"], event["ts"], event["anchor"]) == (
            "signal",
            side,
            T + n * HOUR,
            T,
        )


def test_hard_break_expiry_and_filters() -> None:
    """Distinguish early invalidation from expiry and vetoes."""
    for reason in ("broken", "expired", "funding_filter", "wick"):
        signals = ready(1)
        signals.hour(bar(T, 100, 111, 99, 110, 2))
        if reason == "broken":
            assert signals.hour(bar(T + HOUR, 110, 110, 106, 108))[0]["kind"] == reason
            continue
        if reason == "expired":
            for i in range(1, 6):
                events = signals.hour(bar(T + i * HOUR, 110, 111, 109, 110))
            assert events[0]["kind"] == reason
            continue
        if reason == "wick":
            signals.four_hour(bar(T - HOUR, 101, 103, 99, 100))
        else:
            signals.rate = Decimal(".0003")
        signals.hour(bar(T + HOUR, 110, 111, 109, 110))
        assert signals.hour(bar(T + 2 * HOUR, 110, 113, 109, 112))[0]["kind"] == reason


def test_calibration_threshold_and_warmup() -> None:
    """Keep the original settings at thirty and discard warmup pulses."""
    assert calibrate(29) == Settings(volume=Decimal("1.6"), body=Decimal(".50"))
    assert calibrate(30) == Settings()
    assert ready(1).hour(bar(T, 100, 111, 99, 110, 2), active=False) == []


def test_sizing_and_rounding() -> None:
    """Fall back from three legs to none as the budget shrinks."""
    rules = Rules(Decimal(".1"), Decimal(".001"), Decimal(".001"), Decimal(100))
    for free, count in [(400, 3), (200, 2), (30, 1), (5, 0)]:
        plan = rules.split(
            Decimal(free), Decimal(free), 1, Decimal(100000), Decimal(100001), Decimal(1001)
        )
        assert len(plan) == count
        if count == 2:
            assert plan == [
                (Decimal(100000), Decimal(".014")),
                (Decimal("99850.8"), Decimal(".014")),
            ]
    assert (
        rules.split(Decimal(200), Decimal(10), 1, Decimal(100000), Decimal(100001), Decimal(1001))
        == []
    )


def test_protection_directions() -> None:
    """Check exact targets and conservative rounding on both sides."""
    for side, expected in [(1, ("97.5", "103.5")), (-1, ("102.5", "96.5"))]:
        assert protection(side, Decimal(100), Decimal(".1"), Decimal(".035")) == tuple(
            map(Decimal, expected)
        )
    assert protection(1, Decimal("100.01"), Decimal(".1"), Decimal(".035")) == (
        Decimal("97.6"),
        Decimal("103.6"),
    )


def test_transfer_thresholds() -> None:
    """Exercise both thresholds and the last available reserve."""
    for cash, reserve, expected in [
        (1500, 10000, 0),
        (1499, 8501, 8501),
        (1499, 8500, None),
        (29999, 0, 0),
        (30000, 0, -20000),
    ]:
        assert transfer(Decimal(cash), Decimal(10000), Decimal(reserve)) == expected


def test_overlapping_anchors_only_confirm_once_across_midnight() -> None:
    """Keep the earlier anchor when two pulses confirm together."""
    state = ready(1)
    state.hour(bar(T, 100, 114, 98, 110, 2))
    state.hour(bar(T + HOUR, 108, 112, 108, 112, 3))
    state.hour(bar(T + 2 * HOUR, 112, 112, 111, 111))
    state.daily(bar(T + 3 * HOUR, 108, 114, 100, 113))
    events = state.hour(bar(T + 3 * HOUR, 111, 113, 111, 113))
    assert [(e["kind"], e["anchor"]) for e in events] == [("signal", T), ("duplicate", T + HOUR)]


def test_short_wick_or_negative_funding_veto() -> None:
    """Reject short setups at the exact filter thresholds."""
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
        assert [e["kind"] for e in first + second] == [reason]
