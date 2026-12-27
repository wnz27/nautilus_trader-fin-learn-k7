"""Replay timestamp-complete batches with isolated engine state."""

from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from decimal import Decimal
from operator import attrgetter
from pathlib import Path
from typing import Any
from typing import NamedTuple

from nautilus_trader.backtest import BacktestEngine
from nautilus_trader.backtest import BacktestEngineConfig
from nautilus_trader.execution import FillModel
from nautilus_trader.execution import MakerTakerFeeModel
from nautilus_trader.execution import StaticLatencyModel
from nautilus_trader.model import AccountType
from nautilus_trader.model import Bar
from nautilus_trader.model import BookOrder
from nautilus_trader.model import BookType
from nautilus_trader.model import CryptoPerpetual
from nautilus_trader.model import FundingRateUpdate
from nautilus_trader.model import LimitOrder
from nautilus_trader.model import LiquiditySide
from nautilus_trader.model import MarketOrder
from nautilus_trader.model import MarkPriceUpdate
from nautilus_trader.model import Money
from nautilus_trader.model import OmsType
from nautilus_trader.model import OrderBook
from nautilus_trader.model import OrderSide
from nautilus_trader.model import Price
from nautilus_trader.model import Quantity
from nautilus_trader.model import QuoteTick
from nautilus_trader.model import StandardMarginModel
from nautilus_trader.model import StopMarketOrder
from nautilus_trader.model import TimeInForce

from .catalog import PERIODS
from .catalog import USDT
from .catalog import ParquetDataCatalog
from .catalog import bar_type
from .catalog import candle
from .execution import Point
from .execution import Short
from .execution import Vault
from .market import DAY
from .market import HOUR
from .market import MINUTE
from .market import MS
from .risk import DEFAULT_THRESHOLDS
from .risk import LATENCY_NS
from .risk import LEVERAGE
from .risk import MAKER
from .risk import AdaptiveRisk
from .risk import Allocation
from .risk import Rules
from .risk import Thresholds
from .risk import align
from .signals import Settings
from .signals import Signals
from .signals import calibrate


PARTICIPATION = Decimal(".05")
IMPACT_SCALE = Decimal(".25")


class Costs(NamedTuple):
    """Frozen diagnostic execution assumptions, shared across both symbols."""

    participation: Decimal = PARTICIPATION
    queue: Decimal = Decimal(1)
    impact: Decimal = IMPACT_SCALE


@dataclass
class Tape:
    """Chronologically ordered native market streams shared by independent trials."""

    item: CryptoPerpetual
    rules: Rules
    bars: dict[int, list[Bar]]
    marks: list[MarkPriceUpdate]
    rates: list[FundingRateUpdate]
    quotes: dict
    raw_funding_ms: dict[int, int | None] | None = None
    arrivals: dict[int, QuoteTick] | None = None
    costs: Costs = field(default_factory=Costs)
    flow: dict[int, tuple[int, int, dict[str, list[int]]]] = field(default_factory=dict)
    spreads: dict[int, tuple[int, int]] = field(default_factory=dict)

    def set_arrivals(self, rows: dict, warmup: int, stop: int) -> None:
        """Bind development-only as-of quotes to the corresponding order latency window."""
        arrivals = {}
        for hour, row in rows.items():
            ts = int(hour)
            received, *levels = row
            bid, ask, bids, asks = map(Decimal, levels)
            quote = self.quotes.get(ts)
            if (
                not warmup < ts < stop
                or not quote
                or not quote[0] <= received < quote[0] + LATENCY_NS < ts + MINUTE
                or not all(v.is_finite() for v in (bid, ask, bids, asks))
                or not 0 < bid < ask
                or min(bids, asks) <= 0
                or bid % self.rules.tick
                or ask % self.rules.tick
                or bids % self.rules.step
                or asks % self.rules.step
            ):
                raise ValueError(f"invalid arrival book at {ts}")
            arrivals[ts] = QuoteTick(
                self.item.id,
                Price.from_decimal_dp(bid, self.item.price_precision),
                Price.from_decimal_dp(ask, self.item.price_precision),
                Quantity.from_decimal_dp(bids, self.item.size_precision),
                Quantity.from_decimal_dp(asks, self.item.size_precision),
                received,
                quote[0] + LATENCY_NS - 1,
            )
        self.arrivals = arrivals

    def rate_visibility(self, ts: int, settings: Settings) -> int | None:
        """Respect the full exchange timestamp bucket, independent of venue settlement."""
        if settings.fixed_rate is not None or self.raw_funding_ms is None:
            # Fixed controls are known in advance and direct streams carry ts_init
            return ts
        raw = self.raw_funding_ms[ts]
        if raw is None:
            return None  # A substituted fee never becomes a market observation
        if not ts <= raw * MS < ts + 1000 * MS:
            raise ValueError(f"invalid funding timestamp {raw} at {ts}")
        return (raw + 1) * MS

    def extend(self, path: Path, start: int, end: int, meta: dict) -> None:
        """Append a complete interval without duplicating the left boundary."""
        catalog = ParquetDataCatalog(str(path / "catalog"))
        for period in PERIODS:
            values = catalog.query_bars(
                [str(bar_type(self.item.id, period))], start=start + 1, end=end
            )
            if len(values) != (end - start) // period:
                raise ValueError(f"wrong bar count for {period} at {end}")
            self.bars[period].extend(values)
        marks = catalog.query_bars(
            [str(bar_type(self.item.id, MINUTE, True))], start=start + 1, end=end
        )
        if len(marks) != (end - start) // MINUTE:
            raise ValueError(f"wrong mark count at {end}")
        self.marks.extend(
            MarkPriceUpdate(self.item.id, b.close, b.ts_init, b.ts_init) for b in marks
        )
        rates = catalog.query_funding_rate_updates(start=start + 1, end=end)
        self.rates.extend(rates)
        if self.raw_funding_ms is not None:
            self.raw_funding_ms.update(
                (r.ts_init, meta["funding"][str(r.ts_init)][0]) for r in rates
            )
        self.quotes.update(
            (int(ts), q) for ts, q in meta["quotes"].items() if start < int(ts) <= end
        )


def load_development(path: Path, meta: dict) -> Tape:
    """Read only the warmup and development candles for calibration."""
    rules = Rules.from_manifest(meta["rules"])
    (item,) = ParquetDataCatalog(str(path / "catalog")).instruments()
    if str(item.id) != meta["symbol"] + "-PERP.BINANCE":
        raise ValueError(f"wrong instrument {item.id}")
    tape = Tape(item, rules, {p: [] for p in PERIODS}, [], [], {}, {})
    tape.extend(path, meta["start"], meta["start"] + 335 * DAY, meta)
    return tape


def calibration(tape: Tape, start: int) -> tuple[Settings, int, int]:
    """Count deduplicated confirmations without using trades or account balances."""

    def count(params: Settings) -> int:
        state = Signals(tape.rules.tick, params)
        first = start + 90 * DAY
        end = start + 335 * DAY
        rates = {f.ts_init: f.rate for f in tape.rates if f.ts_init <= end}
        days = {b.ts_init: b for b in tape.bars[DAY] if b.ts_init <= end}
        four = {b.ts_init: b for b in tape.bars[4 * HOUR] if b.ts_init <= end}
        total = 0
        for bar in tape.bars[HOUR]:
            ts = bar.ts_init
            if ts > end:
                break
            if ts in rates:
                state.observe_rate(rates[ts], tape.rate_visibility(ts, params))
            if ts in days:
                state.daily(candle(days[ts]))
            if ts in four:
                state.four_hour(candle(four[ts]))
            total += sum(e["kind"] == "signal" for e in state.hour(candle(bar), ts > first))
        return total

    before = count(Settings())
    params = calibrate(before)
    return params, before, count(params) if before < 30 else before


class Impact(FillModel):
    """Preserve bar stop pricing on reordered ticks and apply adverse taker impact."""

    def __init__(self, strategy: Short) -> None:
        """Bind stop pricing to the replay clock and the frozen impact assumption."""
        self.strategy = strategy
        self.rate = strategy.params.impact
        self.reordered = -1
        self._close_volume: dict[OrderSide, tuple[int, Quantity]] = {}
        self.arrivals = strategy.trial.tape.arrivals
        self.costs = strategy.trial.tape.costs
        self.minute = -1
        self.available = Decimal(0)
        self.ahead: dict[tuple[int, bool, int], Decimal] = {}
        self.used = Decimal(0)

    def _capacity(self, order: LimitOrder, now: int, touched: bool) -> tuple[Decimal, bool]:
        s = self.strategy
        row = s.trial.tape.flow.get(now)
        if not row or not s.roles[order.client_order_id].startswith("entry"):
            return self.available, touched
        group, sent, levels = row
        if group != s.group or sent != s.submissions[order.client_order_id]:
            return self.available, touched
        ticks = int(order.price.as_decimal() / s.rules.tick)
        at, through = levels[str(ticks if order.side == OrderSide.BUY else -ticks)]
        # The same aggressive prints can qualify for several entry legs
        remaining = max(Decimal(0), (at + through) * s.rules.step - self.used)
        capacity = min(self.available, remaining)
        s.record(
            now,
            "trade_flow",
            order=str(order.client_order_id),
            at=at,
            through=through,
            capacity=capacity,
        )
        # With zero queue ahead a verified same-price print suffices even off the BBO
        return capacity, not (through or (at and self.costs.queue == 0))

    def _passive(self, order: LimitOrder, touch: Price, bar: Bar, now: int) -> OrderBook:
        """Share a single participation budget across all four prints and all orders."""
        s = self.strategy
        book = OrderBook(s.item.id, BookType.L2_MBP)
        if now != bar.ts_init:
            return book  # A timer can re-match the last print but adds no new volume
        if self.minute != now:
            self.minute = now
            self.available = align(
                self.costs.participation * bar.volume.as_decimal(), s.rules.step, False
            )
            self.used = Decimal(0)
        if not self.available:
            return book
        buy = order.side == OrderSide.BUY
        key = (s.group, buy, order.price.raw)
        capacity, touched = self._capacity(order, now, touch == order.price)
        if touched:
            # A touch is insufficient without a measured queue at this price
            arrival = (self.arrivals or {}).get(s.group)
            if (
                not arrival
                or arrival.ts_init >= now
                or not s.roles[order.client_order_id].startswith("entry")
                or order.price != (arrival.bid_price if buy else arrival.ask_price)
            ):
                return book
            depth = (arrival.bid_size if buy else arrival.ask_size).as_decimal()
            ahead = self.ahead.get(key, align(depth * self.costs.queue, s.rules.step, True))
            used = min(capacity, ahead)
            capacity -= used
            self.used += used
            self.available -= used
            self.ahead[key] = ahead - used
            if used:
                s.record(now, "queue", order=str(order.client_order_id), ahead=ahead, consumed=used)
        else:
            self.ahead[key] = Decimal(0)  # Traded through or no queue assumed
        size = min(capacity, order.leaves_qty.as_decimal())
        if size:
            self.used += size
            self.available -= size
            qty = Quantity.from_decimal_dp(size, s.item.size_precision)
            side = OrderSide.SELL if buy else OrderSide.BUY
            book.add(BookOrder(side, order.price, qty, 1), flags=0, sequence=0, ts_event=now)
        return book

    def _closing_size(
        self, bar: Bar, order: MarketOrder | StopMarketOrder, increment: Quantity
    ) -> Quantity:
        # A synthetic book bypasses the venue's L1 consumption journal
        previous = self._close_volume.get(order.side)
        if previous and previous[0] == bar.ts_init:
            available = previous[1]
        else:
            ticks = bar.to_trade_ticks(increment)
            available = ticks[-1].size if ticks else Quantity.from_int(0)

        taken = min(order.leaves_qty, available, key=attrgetter("raw"))
        self._close_volume[order.side] = (bar.ts_init, available.saturating_sub(taken))
        return taken

    def _stop_depth(
        self, bar: Bar, order: StopMarketOrder, touch: Price, increment: Quantity
    ) -> tuple[Decimal, Quantity]:
        trigger = order.trigger_price.as_decimal()
        opening = bar.open.as_decimal()
        gap = opening >= trigger if order.side == OrderSide.BUY else opening <= trigger
        base = touch.as_decimal() if gap else trigger
        ticks = bar.to_trade_ticks(increment)
        size = next((tick.size for tick in ticks if tick.price == touch), order.leaves_qty)
        return base, min(order.leaves_qty, size, key=attrgetter("raw"))

    def get_orderbook_for_fill_simulation(
        self, _instrument: Any, _order: Any, _best_bid: Price | None, _best_ask: Price | None
    ) -> OrderBook | None:
        """Preserve opening gaps and charge impact against the unadjusted fill price."""
        try:
            return self._book(_instrument, _order, _best_bid, _best_ask)
        except Exception as exc:
            self.strategy.error = f"fill simulation failed: {exc}"
            raise

    def _friction(
        self,
        order: MarketOrder | StopMarketOrder,
        now: int,
        base: Decimal,
        bars: list[Bar],
        index: int,
        step: Decimal,
    ) -> Decimal:
        # Intrabar triggers cannot use their own minute's final volume or range
        prior = index - int(bars[index].ts_init == now)
        if prior < 0:
            raise ValueError("no prior minute available for impact")
        previous = bars[prior]
        volume = max(previous.volume.as_decimal(), self.strategy.rules.step)
        width = max(previous.high.as_decimal() - previous.low.as_decimal(), step)
        fraction = order.leaves_qty.as_decimal() / volume
        impact = self.costs.impact * width * fraction.sqrt()
        spread = step
        quote = self.strategy.trial.tape.quotes.get(self.strategy.group)
        if quote and quote[0] < now:
            spread = Decimal(quote[2]) - Decimal(quote[1])
        cutoff = now - MINUTE if bars[index].ts_init == now else now
        sample = self.strategy.trial.tape.spreads.get(cutoff)
        received = None
        if sample and 0 < cutoff - sample[0] <= 1000 * MS:
            received, ticks = sample
            spread = ticks * step
        self.strategy.record(
            now,
            "friction",
            order=str(order.client_order_id),
            base=base,
            prior=previous.ts_init,
            spread=spread,
            spread_received_ns=received,
            impact=impact,
            fraction=fraction,
        )
        return spread / 2 + impact

    def _book(
        self, _instrument: Any, _order: Any, _best_bid: Price | None, _best_ask: Price | None
    ) -> OrderBook | None:
        passive = (
            self.arrivals is not None
            and isinstance(_order, LimitOrder)
            and _order.liquidity_side == LiquiditySide.MAKER
        )
        if not passive and not isinstance(_order, (MarketOrder, StopMarketOrder)):
            return None
        buy = _order.side == OrderSide.BUY
        touch = _best_ask if buy else _best_bid
        if touch is None:
            return None
        now = self.strategy.clock.timestamp_ns()
        if self.arrivals is None and not self.rate and self.reordered != now:
            return None
        bars = self.strategy.trial.tape.bars[MINUTE]
        index = bisect_right(bars, now, key=attrgetter("ts_init")) - 1
        if index < 0:
            raise ValueError("no closed minute available for fill")
        bar = bars[index]
        if passive:
            return self._passive(_order, touch, bar, now)
        if isinstance(_order, StopMarketOrder) and now == bar.ts_init:
            base, quantity = self._stop_depth(bar, _order, touch, _instrument.size_increment)
        else:
            base = touch.as_decimal()
            quantity = self._closing_size(bar, _order, _instrument.size_increment)
        book = OrderBook(_instrument.id, BookType.L2_MBP)
        if not quantity.is_positive():
            return book
        step = _instrument.price_increment.as_decimal()
        cost = base * self.rate
        if self.arrivals is not None:
            cost += self._friction(_order, now, base, bars, index, step)
        px = align(base + cost if buy else base - cost, step, buy)
        side = OrderSide.SELL if buy else OrderSide.BUY
        level = BookOrder(side, Price.from_decimal_dp(px, _instrument.price_precision), quantity, 1)
        book.add(level, flags=0, sequence=0, ts_event=_order.ts_init)

        # Synthetic books bypass the native L1 sweep one tick beyond the first fill
        remainder = _order.leaves_qty.saturating_sub(quantity)
        if remainder.is_positive() and _order.time_in_force != TimeInForce.IOC:
            worse = Price.from_decimal_dp(
                px + step if buy else px - step, _instrument.price_precision
            )
            book.add(
                BookOrder(side, worse, remainder, 2), flags=0, sequence=0, ts_event=_order.ts_init
            )
        return book


class Trial(NamedTuple):
    """Fixed inputs for a single strategy and treasury."""

    tape: Tape
    settings: Settings
    vault: Vault
    warmup: int
    stop: int
    diagnostic: bool
    adaptive: AdaptiveRisk | None = None
    excluded: frozenset[int] = frozenset()


class Result(NamedTuple):
    """Ordered events and wealth history captured before engine disposal."""

    events: list[dict]
    points: list[Point]
    terminal: dict


def compare_prefix(expected: Result, actual: Result) -> None:
    """Compare all business fields, ignoring generated liquidation order identifiers."""
    for i, pair in enumerate(zip(expected.events, actual.events, strict=False)):
        a, b = pair
        if a.get("role") == "liquidation" and b.get("role") == "liquidation":
            a, b = ({k: v for k, v in row.items() if k != "order"} for row in (a, b))
        if a != b:
            raise ValueError(f"prefix event {i}: {a} != {b}")
    if (
        len(expected.events) != len(actual.events)
        or expected.terminal != actual.terminal
        or expected.points != actual.points
    ):
        raise ValueError("prefix length, account, order, or equity differs")


def result(strategy: Short) -> Result:
    """Snapshot open risk and cash before shutdown can cancel orders."""
    if strategy.error:
        raise RuntimeError(strategy.error)
    terminal = {
        "net": strategy.net,
        "mark": strategy.mark,
        "average": strategy.average,
        "pending": {str(k): r for k, r in strategy.live.items()},
        "cash": strategy.cash(),
        "halted": strategy.vault.halted,
        "retry_cleanup": strategy.retry_cleanup,
    }
    return Result(strategy.events.copy(), strategy.points.copy(), terminal)


_timestamp = attrgetter("ts_init")


@dataclass
class _Playback:
    engine: BacktestEngine
    tape: Tape
    strategy: Short
    impact: Impact
    stop_first: bool
    cursor: int = -1

    def batch(self, last: int, ticks: list | None = None) -> None:
        """Feed all streams through one inclusive boundary in registration order."""
        tape, settings = self.tape, self.strategy.params
        item = tape.item
        if last <= self.cursor:
            return
        latest = self.cursor
        for stream in (tape.rates, *[tape.bars[p] for p in PERIODS], tape.marks):
            left = bisect_right(stream, self.cursor, key=_timestamp)
            right = bisect_right(stream, last, key=_timestamp)
            data: list[Any] = stream[left:right]
            if not data:
                continue
            if stream is tape.rates and settings.fixed_rate is not None:
                data = [
                    FundingRateUpdate(
                        item.id, settings.fixed_rate, f.ts_init, f.ts_init, interval=480
                    )
                    for f in data
                ]
            if stream is tape.bars[MINUTE] and ticks is not None:
                data = ticks
            self.engine.add_data(data)
            latest = max(latest, data[-1].ts_init)

        if latest > self.cursor:
            self.engine.run(streaming=True)
            self.engine.clear_data()

        # An empty streaming batch advances pending timers without a market update
        if latest < last:
            self.engine.run(start=last, end=last, streaming=True)
        self.cursor = last

    def section(self, last: int) -> None:
        """Refresh the venue while entry orders are still in transit, never to fill them."""
        for ts, book in sorted((self.tape.arrivals or {}).items()):
            if not self.cursor <= ts < book.ts_init <= last:
                continue
            self._minutes(ts)
            s = self.strategy
            if s.group != ts or not s.waiting:
                continue
            if s.net or s.live:
                raise ValueError(f"arrival book with live risk at {ts}")
            self.engine.add_data([book])
            self.engine.run(streaming=True)
            self.engine.clear_data()
            self.cursor = book.ts_init
            s.record(
                book.ts_init,
                "arrival",
                received=book.ts_event,
                bid=book.bid_price.as_decimal(),
                ask=book.ask_price.as_decimal(),
                bid_qty=book.bid_size.as_decimal(),
                ask_qty=book.ask_size.as_decimal(),
            )
        self._minutes(last)

    def _minutes(self, last: int) -> None:
        """Advance to a checkpoint, isolating only active, ambiguous dual touches."""
        strategy = self.strategy
        bars = self.tape.bars[MINUTE]
        left = bisect_right(bars, self.cursor, key=_timestamp)
        right = bisect_right(bars, last, key=_timestamp)
        for i in range(left, right):
            b = bars[i]
            if b.ts_init <= strategy.trial.warmup or (b.high.raw - b.low.raw) * 40 < b.low.raw:
                continue
            if i > left:
                self.batch(bars[i - 1].ts_init)

            if not strategy.net or not strategy.limits or strategy.effective > b.ts_init:
                continue

            self.batch(b.ts_init - 1)
            guards = {
                role: order
                for key, role in strategy.live.items()
                if role in ("stop", "take")
                and (order := self.engine.cache.order(key)) is not None
                and order.is_open
            }

            if not strategy.net or len(guards) != 2:
                continue
            stop = guards["stop"].trigger_price.as_decimal()
            take = guards["take"].price.as_decimal()
            low, high = sorted((stop, take))
            if not (b.low.as_decimal() <= low < b.open.as_decimal() < high <= b.high.as_decimal()):
                continue
            strategy.record(b.ts_init, "dual", low=low, high=high, open=b.open.as_decimal())
            high_first = b.high.raw - b.open.raw < b.open.raw - b.low.raw
            if self.stop_first and high_first == (strategy.net > 0):
                ticks = b.to_trade_ticks(self.tape.item.size_increment)
                if len(ticks) != 4:
                    raise ValueError(f"ambiguous bar has insufficient volume at {b.ts_init}")
                if strategy.net > 0:
                    ticks[1], ticks[2] = ticks[2], ticks[1]
                self.impact.reordered = b.ts_init
                self.batch(b.ts_init, ticks)
        self.batch(last)


def replay(
    tape: Tape,
    settings: Settings,
    capital: Decimal,
    warmup: int,
    stop: int,
    diagnostic: bool = False,
    stop_first: bool = False,
    until: int | None = None,
    prefix: Result | None = None,
    before_oos: Callable[[], None] | None = None,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
    allocation: Allocation = Allocation.ORIGINAL,
    adaptive: AdaptiveRisk | None = None,
    excluded: frozenset[int] = frozenset(),
) -> Result:
    """Build a fresh venue, verify the prefix and sample before engine shutdown."""
    if adaptive is not None and allocation != Allocation.TOPUP:
        raise ValueError("adaptive risk requires graded top-ups")
    if (excluded or thresholds != DEFAULT_THRESHOLDS or allocation != Allocation.ORIGINAL) and (
        not diagnostic or max(stop, until or stop) > warmup + 245 * DAY
    ):
        raise ValueError("alternative transfers and exclusions require a development diagnostic")
    if not diagnostic and (
        tape.arrivals is not None or tape.flow or tape.spreads or tape.costs != Costs()
    ):
        raise ValueError("arrival books require a development diagnostic")
    engine = BacktestEngine(BacktestEngineConfig(bypass_logging=True, run_analysis=False))
    vault = Vault(capital, settings.parts, thresholds, allocation)
    strategy = Short(Trial(tape, settings, vault, warmup, stop, diagnostic, adaptive, excluded))
    item = tape.item
    impact = Impact(strategy)
    engine.add_venue(
        venue=item.venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        starting_balances=[Money.from_decimal_exact(vault.unit, USDT)],
        base_currency=USDT,
        default_leverage=Decimal(LEVERAGE),
        margin_model=StandardMarginModel(),
        liquidation_enabled=True,
        latency_model=StaticLatencyModel(base_latency_nanos=LATENCY_NS),
        fee_model=MakerTakerFeeModel(MAKER, settings.taker),
        fill_model=impact if settings.impact or stop_first or tape.arrivals is not None else None,
        modules=[vault],
        bar_adaptive_high_low_ordering=True,
        liquidity_consumption=True,
    )
    engine.add_instrument(item)
    engine.add_strategy(strategy)
    end = until or stop
    checkpoint = warmup + 60 * DAY
    split = warmup + 245 * DAY
    playback = _Playback(engine, tape, strategy, impact, stop_first)
    try:
        if prefix is not None:
            playback.section(checkpoint)
            compare_prefix(prefix, result(strategy))
        if before_oos is not None:
            playback.section(split)
            before_oos()
        playback.section(end)
        account = engine.cache.account_for_venue(item.venue)
        if (
            account is None
            or account.calculate_initial_margin(
                instrument=item, quantity=Quantity.from_int(1), price=Price.from_str("15000")
            ).as_decimal()
            != 1000
        ):
            raise ValueError("initial margin is not 1/15")
        return result(strategy)
    finally:
        engine.dispose()
