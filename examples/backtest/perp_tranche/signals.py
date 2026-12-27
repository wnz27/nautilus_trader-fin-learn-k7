"""Strategy-Short decisions using only completed bars."""

from collections import deque
from dataclasses import dataclass
from decimal import Decimal

from .market import Candle


@dataclass(frozen=True)
class Settings:
    """Signal, sizing and cost parameters fixed for one path."""

    volume: Decimal = Decimal(2)
    body: Decimal = Decimal(".60")
    wick_filter: bool = True
    funding_filter: bool = True
    parts: int = 5
    take: Decimal = Decimal(".035")
    fixed_rate: Decimal | None = None
    taker: Decimal = Decimal(".0004")
    impact: Decimal = Decimal(0)


def shape(anchor: Candle, window: list[Candle], side: int) -> str:
    """Check hard invalidation before testing the first eligible confirmation."""
    bar = window[-1]
    body = abs(anchor.close - anchor.open)
    if (side == 1 and bar.low < anchor.close - body * Decimal(".382")) or (
        side == -1
        and (
            bar.high > anchor.close + body * Decimal(".382")
            or bar.close > anchor.close + body * Decimal(".20")
        )
    ):
        return "broken"
    n = len(window)
    if (
        n >= 2
        and sum(b.high - b.low for b in window) <= Decimal(".65") * (anchor.high - anchor.low) * n
        and (side == -1 or sum(b.close > b.open for b in window) * 2 >= n)
        and side * (bar.close - anchor.close) >= 0
        and all(side * (bar.close - b.close) > 0 for b in window[:-1])
    ):
        return "confirmed"
    return "expired" if n == 5 else "waiting"


class Signals:
    """Maintain closed-bar indicators and unconfirmed pulse anchors."""

    def __init__(self, tick: Decimal, settings: Settings) -> None:
        """Initialize bounded indicator histories for a single contract."""
        self.tick = tick
        self.settings = settings
        self.days: deque[Candle] = deque(maxlen=20)
        self.ema: Decimal | None = None
        self.allowed = {1: False, -1: False}
        self.rate = Decimal(0)
        self.rate_visible_ns: int | None = None
        self.next_rate: tuple[int, Decimal] | None = None
        self.volumes: deque[Decimal] = deque(maxlen=20)
        self.veto: deque[dict[int, bool]] = deque(maxlen=2)
        self.hours: deque[Candle] = deque(maxlen=20)
        self.ranges: list[Decimal] = []
        self.atr = Decimal(0)
        self.pending: list[tuple[Candle, list[Candle], int]] = []

    def observe_rate(self, rate: Decimal, visible_ns: int | None) -> None:
        """Queue a published rate for the first eligible hourly close."""
        if visible_ns is not None:
            self.next_rate = (visible_ns, rate)

    def _apply_rate(self, ts: int) -> None:
        if self.next_rate and self.next_rate[0] <= ts:
            self.rate_visible_ns, self.rate = self.next_rate
            self.next_rate = None

    def four_hour(self, b: Candle) -> None:
        """Evaluate the wick veto before adding this candle to its volume baseline."""
        body = max(abs(b.close - b.open), self.tick)
        self.veto.append(
            {
                1: b.open > b.close and b.high - b.open >= body * 2,
                -1: min(b.open, b.close) - b.low >= body * Decimal("2.5")
                and len(self.volumes) == 20
                and b.volume * 20 >= 2 * sum(self.volumes),
            }
        )
        self.volumes.append(b.volume)

    def daily(self, b: Candle) -> None:
        """Update the directional filter using the previous EMA and three prior lows."""
        if self.ema is not None:
            last = self.ema
            self.ema = last + (b.close - last) * 2 / 21
            self.allowed[1] = b.close > self.ema > last and 2 * (b.close - b.low) >= max(
                self.tick, b.high - b.low
            )
            self.allowed[-1] = b.close < self.ema < last or (
                self.days[-1].close > last
                and b.close < b.open
                and b.close < min(d.low for d in list(self.days)[-3:])
            )
        self.days.append(b)
        if len(self.days) == 20 and self.ema is None:
            self.ema = sum((day.close for day in self.days), Decimal(0)) / 20

    def hour(self, b: Candle, active: bool = True) -> list[dict]:
        """Resolve earlier anchors before adding a pulse from the current candle."""
        self._apply_rate(b.ts)
        previous = self.hours[-1].close if self.hours else b.open
        tr = max(b.high, previous) - min(b.low, previous)
        baseline = self.atr
        if len(self.ranges) < 14:
            self.ranges.append(tr)
            self.atr = sum(self.ranges, Decimal(0)) / 14
        else:
            self.atr = (13 * self.atr + tr) / 14
        direction = 1 if b.close > b.open else -1
        pulse = (
            active
            and len(self.hours) == 20
            and b.high > b.low
            and b.volume * 20 >= self.settings.volume * sum(x.volume for x in self.hours)
            and abs(b.close - b.open)
            >= max(
                self.settings.body * (b.high - b.low),
                baseline * (Decimal(1) if direction == 1 else Decimal("1.2")),
            )
        )
        self.hours.append(b)
        events = []
        seen = set()
        for a, window, side in self.pending.copy():
            window.append(b)
            result = shape(a, window, side)
            if result == "waiting":
                continue
            self.pending.remove((a, window, side))
            if result == "confirmed":
                if side in seen:
                    result = "duplicate"
                elif not self.allowed[side]:
                    result = "daily"
                elif self.settings.wick_filter and any(v[side] for v in self.veto):
                    result = "wick"
                elif self.settings.funding_filter and side * self.rate >= Decimal(".0003"):
                    result = "funding_filter"
                else:
                    result = "signal"
                seen.add(side)
            events.append(
                {
                    "ts": b.ts,
                    "kind": result,
                    "anchor": a.ts,
                    "side": side,
                    "price": b.close,
                    "atr": self.atr,
                    "filter_rate": self.rate,
                    "filter_visible_ns": self.rate_visible_ns,
                }
            )
        if pulse:
            self.pending.append((b, [], direction))
            events.append(
                {"ts": b.ts, "kind": "pulse", "side": direction, "price": b.close, "anchor": b.ts}
            )
        return events


def calibrate(count: int) -> Settings:
    """Relax the two pulse thresholds at most once below thirty signals."""
    return Settings(volume=Decimal("1.6"), body=Decimal(".50")) if count < 30 else Settings()
