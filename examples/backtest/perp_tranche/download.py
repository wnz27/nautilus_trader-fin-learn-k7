"""Collect public market data. Only this entry point needs network access."""

import json
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from uuid import uuid4
from xml.etree import ElementTree as ET

from .archive import STREAMS
from .archive import checksum
from .archive import digest
from .archive import download
from .archive import fetch
from .archive import next_month
from .archive import periods
from .archive import rows
from .archive import save
from .archive import source
from .catalog import build
from .catalog import snapshot
from .market import DAY
from .market import HOUR
from .market import INTERVAL
from .market import MS
from .market import funding


SYMBOLS = ("BTCUSDT", "ETHUSDT")
API = "https://fapi.binance.com/fapi/v1"
BUCKET = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"


def rules(symbol: str, info: dict) -> dict:
    """Extract one matching linear perpetual and reject invalid exchange filters."""
    matches = [
        s
        for s in info["symbols"]
        if s["symbol"] == symbol
        and s.get("contractType") == "PERPETUAL"
        and s.get("quoteAsset") == "USDT"
        and s.get("baseAsset") == symbol[:-4]
    ]
    if len(matches) != 1:
        raise ValueError(f"missing or conflicting perpetual rules for {symbol}")
    filters = {f["filterType"]: f for f in matches[0]["filters"]}
    p, q = filters["PRICE_FILTER"], filters["LOT_SIZE"]
    result = {
        "tick": p["tickSize"],
        "step": q["stepSize"],
        "minimum": q["minQty"],
        "maximum": q["maxQty"],
        "min_price": p["minPrice"],
        "max_price": p["maxPrice"],
        "notional": filters["MIN_NOTIONAL"]["notional"],
    }
    if any(not Decimal(v).is_finite() or Decimal(v) <= 0 for v in result.values()):
        raise ValueError(f"invalid filter for {symbol}")
    return result


def extract_quotes(
    data: Iterable[list[str]], start: int, end: int
) -> dict[int, tuple[int, str, str]]:
    """Retain the earliest visible bid and ask strictly after each hourly close."""
    quotes = {}
    for row in data:
        ts = int(row[6]) * MS
        hour = ts // HOUR * HOUR
        if start <= hour < end and ts > hour and (hour not in quotes or ts < quotes[hour][0]):
            if not 0 < Decimal(row[1]) < Decimal(row[3]) or int(row[5]) * MS > ts:
                raise ValueError(f"invalid BBO at {ts}")
            quotes[hour] = ts, row[1], row[3]
    return quotes


def midnight(day: date) -> int:
    """Convert a UTC calendar date to integer nanoseconds since the epoch."""
    return (day - date(1970, 1, 1)).days * DAY


def _fetch_period(
    symbol: str, kind: str, frequency: str, period: str, get: Callable[[str], object]
) -> None:
    try:
        get(source(symbol, kind, frequency, period))
    except HTTPError as e:
        if frequency != "monthly" or e.code != 404:
            raise

        # Daily files can precede publication of the complete monthly archive
        day = date.fromisoformat(f"{period}-01")
        stop = next_month(day)
        while day < stop:
            get(source(symbol, kind, "daily", day.isoformat()))
            day += timedelta(days=1)


def cutoff(root: Path, requested: str | None) -> date:
    """Find the common exclusive end before downloading either contract."""
    today = datetime.now(UTC).date()
    end = date.fromisoformat(requested) + timedelta(days=1) if requested else today
    if requested and (end > today or end.day != 1):
        raise ValueError("expected a completed UTC month end")
    while True:
        frequency, period = (
            ("monthly", (end - timedelta(days=1)).strftime("%Y-%m"))
            if requested
            else ("daily", (end - timedelta(days=1)).isoformat())
        )
        try:
            for symbol in SYMBOLS:
                for kind in STREAMS:
                    _fetch_period(symbol, kind, frequency, period, partial(checksum, root / kind))
        except HTTPError as e:
            if requested or e.code != 404:
                raise
            end -= timedelta(days=1)
        else:
            return end


def funding_pages(
    symbol: str, start: int, end: int, request: Callable[[str], list]
) -> Iterator[tuple[int, str]]:
    """Advance using raw exchange timestamps and check each page for mixed symbols."""
    cursor = (start + INTERVAL) // MS
    while cursor <= end // MS + 999:
        query = urlencode(
            {"symbol": symbol, "startTime": cursor, "endTime": end // MS + 999, "limit": 1000}
        )
        page = request(f"{API}/fundingRate?{query}")
        if not page:
            return
        for item in page:
            if item["symbol"] != symbol:
                raise ValueError(f"{symbol} funding mixed with {item['symbol']}")
            yield item["fundingTime"], item["fundingRate"]
        last = page[-1]["fundingTime"]
        if last < cursor:
            raise ValueError(f"{symbol} funding page stalled at {cursor}")
        if last >= end // MS:
            return
        cursor = last + 1


def _book_tickers(
    symbol: str, start: date, end: date, request: Callable[[str], Path], get: Callable[[str], Path]
) -> dict:
    t0, stop = midnight(start), midnight(end)
    quotes = {}
    for freq in ("monthly", "daily"):
        prefix = f"data/futures/um/{freq}/bookTicker/{symbol}/"
        query = urlencode(
            {
                "list-type": 2,
                "prefix": prefix,
                "start-after": prefix + symbol + "-bookTicker-" + start.strftime("%Y-%m"),
            }
        )
        listing = ET.parse(request(f"{BUCKET}?{query}"))  # noqa: S314 - fixed Binance HTTPS bucket
        for key in listing.findall(".//{*}Key"):
            name = Path(str(key.text)).name
            if not name.endswith(".zip"):
                continue
            period = name.removeprefix(symbol + "-bookTicker-").removesuffix(".zip")
            day = date.fromisoformat(period + "-01" if freq == "monthly" else period)
            if day >= end or (freq == "daily" and day < start):
                continue
            url = source(symbol, "bookTicker", freq, period)
            for hour, quote in extract_quotes(rows(get(url)), t0 + HOUR, stop).items():
                if hour not in quotes or quote[0] < quotes[hour][0]:
                    quotes[hour] = (*quote, url)
    return quotes


def _history(
    symbol: str, start: date, end: date, request: Callable[[str], Path], get: Callable[[str], Path]
) -> list:
    t0, stop = midnight(start), midnight(end)
    try:
        return list(
            funding_pages(symbol, t0, stop, lambda url: json.loads(request(url).read_bytes()))
        )
    except HTTPError as e:
        if e.code != 451:
            raise
    data = []
    month = start.replace(day=1)
    while month <= end:
        url = source(symbol, "fundingRate", "monthly", month.strftime("%Y-%m"))
        path = get(url)
        for raw, hours, value in rows(path):
            if t0 + INTERVAL <= int(raw) * MS < stop + INTERVAL:
                if int(hours) != 8:
                    raise ValueError(f"funding interval at {raw} is {hours} hours")
                data.append((int(raw), value))
        month = next_month(month)
    return data


def _record_filters(
    symbol: str, request: Callable[[str], Path], meta: dict, diagnostic: bool
) -> None:
    try:
        info = json.loads(request(f"{API}/exchangeInfo").read_bytes())
        meta.update(
            rules=rules(symbol, info),
            rules_source="exchangeInfo",
            server_time=info.get("serverTime"),
        )
    except HTTPError as e:
        if e.code != 451 or not diagnostic:
            raise
        meta.update(
            rules={
                "tick": "0.1" if symbol == "BTCUSDT" else "0.01",
                "step": "0.001",
                "minimum": "0.001",
                "notional": "100" if symbol == "BTCUSDT" else "20",
            },
            rules_source="V1 diagnostic assumption, exchangeInfo HTTP 451",
        )


def collect(root: Path, target: Path, symbol: str, end: date, diagnostic: bool) -> dict:
    """Record the source evidence for one contract, including unsuccessful attempts."""
    start = end - timedelta(days=455)
    t0, stop = midnight(start), midnight(end)
    target.mkdir(parents=True)
    meta: dict = {
        "symbol": symbol,
        "start": t0,
        "end": stop,
        "sources": [],
        "status": "incomplete",
        "gaps": [],
    }

    def record(path: Path, url: str) -> Path:
        meta["sources"].append(
            {"url": url, "sha256": digest(path), "retrieved_ns": path.stat().st_mtime_ns}
        )
        return path

    def request(url: str) -> Path:
        path = target / f"response-{len(meta['sources'])}"
        fetch(url, path)
        return record(path, url)

    def get(url: str) -> Path:
        return record(download(root, url), url)

    def history(retry: bool = False) -> list:
        return _history(
            symbol,
            start,
            end,
            request,
            lambda url: record(download(target / "recheck", url), url) if retry else get(url),
        )

    try:
        for kind in STREAMS:
            for frequency, period in periods(start, end):
                _fetch_period(symbol, kind, frequency, period, get)
        rates, duplicates = funding(history(), t0, stop, lambda: history(True))
        meta.update(
            funding=rates,
            duplicates=duplicates,
            substitutions=[t for t, r in rates.items() if r[0] is None],
            alignment="UTC 8h, raw time within first second",
        )
        quotes = _book_tickers(symbol, start, end, request, get)
        meta.update(
            quotes=quotes, gaps=[ts for ts in range(t0 + HOUR, stop, HOUR) if ts not in quotes]
        )
        _record_filters(symbol, request, meta, diagnostic)
        meta.update(
            rules_scope="fixed for entire window", funding_count=len(rates), quote_count=len(quotes)
        )
    except Exception as e:
        meta.update(error=str(e))
        raise
    else:
        return meta
    finally:
        save(target / "collection.json", meta)


def acquire(data: Path, requested: str | None, symbols: list[str], diagnostic: bool) -> Path:
    """Publish validated contracts independently under a shared cutoff."""
    cache = data / "cache"
    end = cutoff(cache, requested)
    folder = data / (end - timedelta(days=1)).isoformat()
    for symbol in symbols:
        target = folder / symbol
        if target.exists():
            meta = snapshot(target, symbol, True)
            for record in meta["sources"]:
                if (
                    record["url"].endswith(".zip")
                    and digest(download(cache, record["url"])) != record["sha256"]
                ):
                    raise ValueError(f"{symbol} changed archive {record['url']}")
            continue
        attempt = folder / f"{symbol}-{uuid4().hex}"
        try:
            meta = collect(cache, attempt, symbol, end, diagnostic)
            build(cache, attempt, meta)
            snapshot(attempt, symbol, True)
            attempt.rename(target)
        except Exception as e:
            if attempt.exists():
                save(
                    attempt / "failure.json",
                    {"symbol": symbol, "stage": "download", "reason": str(e)},
                )
            raise ValueError(f"{symbol} download to {attempt} failed: {e}") from e
    for symbol in symbols:
        meta = snapshot(folder / symbol, symbol, diagnostic)
        print(symbol, meta["status"], meta["counts"], "missing BBO", len(meta["gaps"]), flush=True)
    return folder
