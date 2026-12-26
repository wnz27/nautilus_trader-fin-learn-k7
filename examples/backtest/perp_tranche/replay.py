"""Replay timestamp-complete batches with isolated engine state."""

from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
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
from nautilus_trader.model import MarketOrder
from nautilus_trader.model import MarkPriceUpdate
from nautilus_trader.model import Money
from nautilus_trader.model import OmsType
from nautilus_trader.model import OrderBook
from nautilus_trader.model import OrderSide
from nautilus_trader.model import Price
from nautilus_trader.model import Quantity
from nautilus_trader.model import StandardMarginModel
from nautilus_trader.model import StopMarketOrder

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
from .risk import LATENCY_NS
from .risk import LEVERAGE
from .risk import MAKER
from .risk import Rules
from .risk import align
from .signals import Settings
from .signals import Signals
from .signals import calibrate


@dataclass
class Tape:
    """Chronologically ordered native market streams shared by independent trials."""

    item: CryptoPerpetual
    rules: Rules
    bars: dict[int, list[Bar]]
    marks: list[MarkPriceUpdate]
    rates: list[FundingRateUpdate]
    quotes: dict

    def extend(self, path: Path, start: int, end: int) -> None:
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
        self.rates.extend(catalog.query_funding_rate_updates(start=start + 1, end=end))


def load_development(path: Path, meta: dict) -> Tape:
    """Read only the warmup and development candles for calibration."""
    rules = Rules.from_manifest(meta["rules"])
    (item,) = ParquetDataCatalog(str(path / "catalog")).instruments()
    if str(item.id) != meta["symbol"] + "-PERP.BINANCE":
        raise ValueError(f"wrong instrument {item.id}")
    tape = Tape(
        item,
        rules,
        {p: [] for p in PERIODS},
        [],
        [],
        {int(ts): q for ts, q in meta["quotes"].items()},
    )
    tape.extend(path, meta["start"], meta["start"] + 335 * DAY)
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
                state.rate = rates[ts]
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

    def get_orderbook_for_fill_simulation(
        self, _instrument: Any, _order: Any, _best_bid: Price | None, _best_ask: Price | None
    ) -> OrderBook | None:
        """Preserve opening gaps and charge impact against the unadjusted fill price."""
        if not isinstance(_order, (MarketOrder, StopMarketOrder)):
            return None
        buy = _order.side == OrderSide.BUY
        touch = _best_ask if buy else _best_bid
        if touch is None:
            return None
        now = self.strategy.clock.timestamp_ns()
        if not self.rate and self.reordered != now:
            return None
        base = touch.as_decimal()
        quantity = _order.leaves_qty
        if isinstance(_order, StopMarketOrder):
            bars = self.strategy.trial.tape.bars[MINUTE]
            bar = bars[bisect_right(bars, now, key=attrgetter("ts_init")) - 1]
            if now == bar.ts_init:
                trigger = _order.trigger_price.as_decimal()
                opening = bar.open.as_decimal()
                # Only an opening gap trades at the book instead of the trigger.
                if (buy and opening < trigger) or (not buy and opening > trigger):
                    base = trigger
                for tick in bar.to_trade_ticks(_instrument.size_increment):
                    if tick.price == touch:
                        quantity = min(quantity, tick.size)
                        break
        px = align(
            base * (1 + self.rate if buy else 1 - self.rate),
            _instrument.price_increment.as_decimal(),
            buy,
        )
        book = OrderBook(_instrument.id, BookType.L2_MBP)
        side = OrderSide.SELL if buy else OrderSide.BUY
        level = BookOrder(side, Price.from_decimal_dp(px, _instrument.price_precision), quantity, 1)
        book.add(level, flags=0, sequence=0, ts_event=_order.ts_init)
        return book


class Trial(NamedTuple):
    """Fixed inputs for a single strategy and treasury."""

    tape: Tape
    settings: Settings
    vault: Vault
    warmup: int
    stop: int
    diagnostic: bool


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
        self.engine.run(streaming=True)
        self.engine.clear_data()
        self.cursor = last

    def section(self, last: int) -> None:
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
            low, high = sorted(strategy.limits)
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
) -> Result:
    """Build a fresh venue, verify the prefix and sample before engine shutdown."""
    engine = BacktestEngine(BacktestEngineConfig(bypass_logging=True, run_analysis=False))
    vault = Vault(capital, settings.parts)
    strategy = Short(Trial(tape, settings, vault, warmup, stop, diagnostic))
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
        fill_model=impact if settings.impact or stop_first else None,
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
