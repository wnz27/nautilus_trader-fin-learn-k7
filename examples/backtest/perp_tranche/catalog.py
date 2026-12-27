"""Build and verify an immutable, per-contract Parquet snapshot."""

import json
from collections.abc import Iterator
from decimal import Decimal
from functools import lru_cache
from itertools import batched
from pathlib import Path
from urllib.parse import urlparse

from nautilus_trader.model import Bar
from nautilus_trader.model import BarType
from nautilus_trader.model import CryptoPerpetual
from nautilus_trader.model import Currency
from nautilus_trader.model import FundingRateUpdate
from nautilus_trader.model import InstrumentId
from nautilus_trader.model import Money
from nautilus_trader.model import Price
from nautilus_trader.model import Quantity
from nautilus_trader.model import Symbol
from nautilus_trader.persistence import ParquetDataCatalog

from .archive import STREAMS
from .archive import digest
from .archive import rows
from .archive import save
from .market import DAY
from .market import HOUR
from .market import MINUTE
from .market import Candle
from .market import aggregate
from .market import check_funding_gaps
from .market import minutes
from .risk import LEVERAGE
from .risk import MAINTENANCE
from .risk import Rules


USDT = Currency.from_str("USDT")
PERIODS = {DAY: "1-DAY", 4 * HOUR: "4-HOUR", HOUR: "1-HOUR", MINUTE: "1-MINUTE"}


def contract(symbol: str, rules: Rules) -> CryptoPerpetual:
    """Build the linear USDT instrument from the frozen exchange filters."""
    tick, step = (
        Price.from_decimal(rules.tick.normalize()),
        Quantity.from_decimal(rules.step.normalize()),
    )
    return CryptoPerpetual(
        InstrumentId.from_str(f"{symbol}-PERP.BINANCE"),
        Symbol(symbol),
        Currency.from_str(symbol[:-4]),
        USDT,
        USDT,
        False,
        tick.precision,
        step.precision,
        tick,
        step,
        0,
        0,
        min_quantity=Quantity.from_decimal(rules.minimum),
        max_quantity=Quantity.from_decimal(rules.maximum) if rules.maximum else None,
        min_price=Price.from_decimal(rules.min_price) if rules.min_price else None,
        max_price=Price.from_decimal(rules.max_price) if rules.max_price else None,
        min_notional=Money.from_decimal_exact(rules.notional, USDT),
        margin_init=Decimal(1) / LEVERAGE,
        margin_maint=MAINTENANCE,
    )


@lru_cache
def bar_type(instrument_id: InstrumentId, period: int, mark: bool = False) -> BarType:
    """Return the external trade or mark series identity."""
    price_type = "MARK" if mark else "LAST"
    return BarType.from_str(f"{instrument_id}-{PERIODS[period]}-{price_type}-EXTERNAL")


def native_bar(item: CryptoPerpetual, b: Candle, period: int, mark: bool = False) -> Bar:
    """Set the opening timestamp and delay visibility until the full period closes."""
    precision = 8 if mark else item.price_precision
    return Bar(
        bar_type(item.id, period, mark),
        Price.from_decimal_dp(b.open, precision),
        Price.from_decimal_dp(b.high, precision),
        Price.from_decimal_dp(b.low, precision),
        Price.from_decimal_dp(b.close, precision),
        Quantity.from_decimal_dp(b.volume, item.size_precision),
        b.ts - period,
        b.ts,
    )


def candle(b: Bar) -> Candle:
    """Restore the exact visible candle from the native catalog representation."""
    return Candle(
        b.ts_init,
        b.open.as_decimal(),
        b.high.as_decimal(),
        b.low.as_decimal(),
        b.close.as_decimal(),
        b.volume.as_decimal(),
    )


def checksums(path: Path) -> dict[str, str]:
    """Index every Parquet object by its portable relative path."""
    return {p.relative_to(path).as_posix(): digest(p) for p in sorted(path.rglob("*.parquet"))}


def _source_rows(cache: Path, meta: dict, kind: str) -> Iterator[list[str]]:
    files = []
    for record in meta["sources"]:
        name = Path(urlparse(record["url"]).path)
        if kind in name.parts:
            path = cache / kind / name.name
            if digest(path) != record["sha256"]:
                raise ValueError(f"changed input {path}")
            files.append(path)
    return (row for path in files for row in rows(path))


def build(cache: Path, target: Path, meta: dict) -> None:
    """Require each instrument, settlement and candle to survive a catalog round trip."""
    item = contract(meta["symbol"], Rules.from_manifest(meta["rules"]))
    folder = target / "catalog"
    folder.mkdir()
    catalog = ParquetDataCatalog(str(folder))
    catalog.write_instruments([item])
    (restored,) = catalog.instruments()
    if restored.id != item.id or restored.min_notional != item.min_notional:
        raise ValueError(f"instrument round trip failed for {item.id}")
    rates = [
        FundingRateUpdate(item.id, Decimal(rate), int(ts), int(ts), interval=480)
        for ts, (_, rate) in meta["funding"].items()
    ]
    catalog.write_funding_rate_updates(rates)
    if catalog.query_funding_rate_updates() != rates:
        raise ValueError("funding round trip failed")
    counts: dict[str, int] = {}
    for kind in STREAMS:
        data = _source_rows(cache, meta, kind)
        for chunk in batched(minutes(data, meta["start"], meta["end"]), 30 * 1440, strict=False):
            for period in [MINUTE] if kind == "markPriceKlines" else PERIODS:
                source = chunk if period == MINUTE else tuple(aggregate(chunk, period))
                bars = [native_bar(item, b, period, kind == "markPriceKlines") for b in source]
                key = str(bars[0].bar_type)
                catalog.write_bars(bars)
                result = catalog.query_bars([key], start=bars[0].ts_init, end=bars[-1].ts_init)
                for original, stored in zip(source, result, strict=True):
                    if original != candle(stored) or stored.ts_event != original.ts - period:
                        raise ValueError(f"{key} round trip changed candle at {original.ts}")
                counts[key] = counts.get(key, 0) + len(result)
    formal = not meta["gaps"] and meta["rules_source"] == "exchangeInfo"
    meta.update(
        counts=counts, files=checksums(folder), status="verified" if formal else "diagnostic"
    )
    save(target / "manifest.json", meta)
    (target / "manifest.sha256").write_text(digest(target / "manifest.json"), encoding="ascii")


def _check_quotes(meta: dict) -> None:
    quotes = meta["quotes"]
    hours = range(meta["start"] + HOUR, meta["end"], HOUR)
    if meta["gaps"] != [ts for ts in hours if str(ts) not in quotes]:
        raise ValueError(f"{meta['symbol']} inconsistent BBO gaps")
    for hour, (visible, bid, ask, source) in quotes.items():
        ts = int(hour)
        if (
            ts not in hours
            or not ts < visible < ts + HOUR
            or not Decimal(ask) > Decimal(bid) > 0
            or not source
        ):
            raise ValueError(f"{meta['symbol']} invalid BBO at {hour}")


def snapshot(target: Path, symbol: str, diagnostic: bool) -> dict:
    """Check the declared window, publication status and on-disk content."""
    path = target / "manifest.json"
    if digest(path) != (target / "manifest.sha256").read_text(encoding="ascii"):
        raise ValueError(f"{symbol} manifest checksum mismatch")
    meta = json.loads(path.read_bytes())
    if meta["symbol"] != symbol or meta["start"] % DAY or meta["end"] - meta["start"] != 455 * DAY:
        raise ValueError(f"{symbol} snapshot window or symbol mismatch")
    missing = {int(t) for t, (raw, _) in meta["funding"].items() if raw is None}
    check_funding_gaps(missing)
    if sorted(missing) != meta["substitutions"]:
        raise ValueError(f"{symbol} inconsistent funding substitutions")
    _check_quotes(meta)
    if meta["status"] not in {"verified", "diagnostic"} or (
        not diagnostic
        and (
            meta["status"] != "verified"
            or meta["gaps"]
            or meta["rules_source"] != "exchangeInfo"
            or len(meta["quotes"]) != 10919
        )
    ):
        raise ValueError(f"{symbol} snapshot not eligible for formal evaluation")
    if (
        not meta["files"]
        or checksums(target / "catalog") != meta["files"]
        or sorted(meta["counts"].values()) != [455, 2730, 10920, 655200, 655200]
        or len(meta["funding"]) != 1365
    ):
        raise ValueError(f"{symbol} incomplete or changed catalog")
    return meta
