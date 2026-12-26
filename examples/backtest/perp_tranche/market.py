"""Closed UTC candles and settlement times, all timestamps in nanoseconds."""

from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from decimal import Decimal
from typing import NamedTuple


MS = 1_000_000
MINUTE = 60_000 * MS
HOUR = 60 * MINUTE
DAY = 24 * HOUR
INTERVAL = 8 * HOUR


class Candle(NamedTuple):
    """Completed OHLCV period keyed by its first visible time in nanoseconds."""

    ts: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


def minutes(data: Iterable[list[str]], start: int, end: int) -> Iterator[Candle]:
    """Reject gaps, timestamp errors and impossible OHLCV values before aggregation."""
    expected = start
    for row in data:
        ts = int(row[0]) * MS
        if ts != expected or ts >= end or int(row[6]) * MS != ts + MINUTE - MS:
            raise ValueError(f"minute grid expected {expected}, found {row[0]}..{row[6]} ms")
        o, h, low, c, v = map(Decimal, row[1:6])
        if not all(x.is_finite() for x in (o, h, low, c, v)) or not (
            0 < low <= min(o, c) <= max(o, c) <= h and v >= 0
        ):
            raise ValueError(f"invalid OHLCV at {ts}")
        expected += MINUTE
        yield Candle(expected, o, h, low, c, v)
    if expected != end:
        raise ValueError(f"missing minute at {expected}")


def aggregate(bars: Iterable[Candle], period: int) -> Iterator[Candle]:
    """Reduce complete minute windows aligned to UTC boundaries."""
    group = []
    for bar in bars:
        group.append(bar)
        if bar.ts % period == 0:
            if len(group) != period // MINUTE:
                raise ValueError(f"incomplete period ending {bar.ts}")
            yield Candle(
                bar.ts,
                group[0].open,
                max(b.high for b in group),
                min(b.low for b in group),
                bar.close,
                sum((b.volume for b in group), Decimal(0)),
            )
            group.clear()
    if group:
        raise ValueError(f"incomplete period after {group[-1].ts}")


def funding(
    data: Iterable[tuple[int, str]],
    start: int,
    end: int,
    retry: Callable[[], Iterable[tuple[int, str]]],
) -> tuple[dict[int, tuple[int | None, str]], int]:
    """Align raw timestamps and retry isolated missing settlements before substitution."""
    rates: dict[int, tuple[int | None, str]] = {}
    duplicates = 0
    for attempt in range(2):
        seen = set()
        for raw, value in data if not attempt else retry():
            ts, offset = divmod(raw * MS, INTERVAL)
            ts *= INTERVAL
            if offset >= 1000 * MS or not start < ts <= end or not Decimal(value).is_finite():
                raise ValueError(f"invalid funding boundary {raw} ms or rate {value}")
            if ts in rates and rates[ts] != (raw, value):
                raise ValueError(f"conflicting funding at {ts}")
            duplicates += not attempt and ts in seen
            seen.add(ts)
            rates[ts] = (raw, value)
        if not seen:
            raise ValueError("empty funding response")
        missing = set(range(start + INTERVAL, end + 1, INTERVAL)) - rates.keys()
        if not missing:
            break
    for ts in sorted(missing):
        if ts + INTERVAL in missing or ts + 2 * INTERVAL in missing:
            raise ValueError(f"unconfirmed funding cadence from {ts}")
        rates[ts] = (None, "0.0001")
    return dict(sorted(rates.items())), duplicates
