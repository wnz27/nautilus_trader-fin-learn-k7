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
"""Check acquisition against local archive and endpoint fixtures."""

import hashlib
import io
import json
import tempfile
import zipfile
from datetime import date
from decimal import Decimal
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest

from examples.backtest.perp_tranche.archive import archive
from examples.backtest.perp_tranche.archive import digest as file_digest
from examples.backtest.perp_tranche.archive import periods
from examples.backtest.perp_tranche.archive import rows
from examples.backtest.perp_tranche.archive import save
from examples.backtest.perp_tranche.catalog import ParquetDataCatalog
from examples.backtest.perp_tranche.catalog import candle
from examples.backtest.perp_tranche.catalog import contract
from examples.backtest.perp_tranche.catalog import native_bar
from examples.backtest.perp_tranche.catalog import snapshot
from examples.backtest.perp_tranche.download import collect
from examples.backtest.perp_tranche.download import cutoff
from examples.backtest.perp_tranche.download import extract_quotes
from examples.backtest.perp_tranche.download import funding_pages
from examples.backtest.perp_tranche.download import rules
from examples.backtest.perp_tranche.market import DAY
from examples.backtest.perp_tranche.market import HOUR
from examples.backtest.perp_tranche.market import INTERVAL
from examples.backtest.perp_tranche.market import MINUTE
from examples.backtest.perp_tranche.market import MS
from examples.backtest.perp_tranche.market import Candle
from examples.backtest.perp_tranche.market import aggregate
from examples.backtest.perp_tranche.market import funding
from examples.backtest.perp_tranche.market import minutes
from examples.backtest.perp_tranche.risk import Rules


def test_verified_cache_recovers_damage_and_rejects_bad_digest() -> None:
    """Reuse a valid archive and verify the replacement of corrupt bytes."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        fixture = root / "sample.zip"
        with zipfile.ZipFile(fixture, "w") as z:
            z.writestr("BTCUSDT-1m-2025-01.csv", "open_time,open\n1,100\n")
        body = fixture.read_bytes()
        name = "BTCUSDT-1m-2025-01.zip"
        digest = hashlib.sha256(body).hexdigest()
        url = "https://data.binance.vision/" + name
        source = {url: body, url + ".CHECKSUM": f"{digest}  {name}".encode()}
        with patch(
            "urllib.request.urlopen",
            side_effect=lambda u, **_kwargs: io.BytesIO(source[u]),
        ):
            path = archive(root, url)
            assert list(rows(path)) == [["1", "100"]]
            source.clear()
            assert archive(root, url) == path
            path.write_bytes(b"bad")
            source[url] = body
            assert archive(root, url).read_bytes() == body
            path.write_bytes(b"bad")
            source[url] = b"bad"
            with pytest.raises(ValueError, match="checksum"):
                archive(root, url)


def test_incomplete_checksum_response_can_be_retried(tmp_path: Path) -> None:
    """Keep truncated responses out of the published cache and reuse valid ZIP bytes."""
    name = "BTCUSDT-1m-2025-01.zip"
    url = f"https://example.invalid/{name}"
    path = tmp_path / name
    path.write_bytes(b"intact")
    expected = f"{file_digest(path)}  {name}".encode()
    source = {url + ".CHECKSUM": b""}
    with patch("urllib.request.urlopen", side_effect=lambda u, **_kw: io.BytesIO(source[u])):
        with pytest.raises(ValueError, match="checksum"):
            archive(tmp_path, url)
        assert not (tmp_path / f"{name}.CHECKSUM").exists()
        source[url + ".CHECKSUM"] = expected
        assert archive(tmp_path, url) == path


@pytest.mark.parametrize(
    "invalid",
    [b"", b"abc  sample.zip", b"z" * 64 + b"  sample.zip", b"a" * 64 + b"  other.zip"],
    ids=["empty", "truncated", "non-hex", "wrong-archive"],
)
def test_corrupt_checksum_cache_recovers_without_downloading_zip(
    tmp_path: Path, invalid: bytes
) -> None:
    """Replace a damaged cached checksum with a validated response."""
    url = "https://example.invalid/sample.zip"
    path = tmp_path / "sample.zip"
    path.write_bytes(b"intact")
    cached = tmp_path / "sample.zip.CHECKSUM"
    cached.write_bytes(invalid)
    valid = f"{file_digest(path)} *sample.zip\n".encode()
    source = {url + ".CHECKSUM": valid}
    with patch("urllib.request.urlopen", side_effect=lambda u, **_kw: io.BytesIO(source[u])):
        assert archive(tmp_path, url) == path
    assert cached.read_bytes() == valid


def test_window_covers_whole_month_and_edge_days() -> None:
    """Select daily archives only for partial months."""
    assert list(periods(date(2025, 1, 31), date(2025, 3, 2))) == [
        ("daily", "2025-01-31"),
        ("monthly", "2025-02"),
        ("daily", "2025-03-01"),
    ]


@pytest.mark.parametrize("requested", [None, "2026-03-31"])
def test_pending_month_uses_verified_days_in_the_same_window(
    tmp_path: Path,
    requested: str | None,
) -> None:
    """Collect March day by day while its monthly archives are unpublished."""
    end = date(2026, 4, 1)
    cache = tmp_path / "cache"
    body = b"fixture"
    checksum = hashlib.sha256(body).hexdigest()

    def serve(url: str, **_kwargs: object) -> io.BytesIO:
        if url.endswith("2026-03.zip.CHECKSUM"):
            raise HTTPError(url, 404, "pending", Message(), None)

        if url.endswith(".CHECKSUM"):
            name = Path(urlsplit(url).path).name.removesuffix(".CHECKSUM")
            return io.BytesIO(f"{checksum}  {name}".encode())

        if url.endswith(".zip"):
            return io.BytesIO(body)

        if "/fundingRate?" in url:
            query = parse_qs(urlsplit(url).query)
            start = int(query["startTime"][0])
            stop = int(query["endTime"][0])
            data = [
                {"symbol": "BTCUSDT", "fundingTime": t, "fundingRate": "0"}
                for t in range(start, stop, INTERVAL // MS)
            ]
            return io.BytesIO(json.dumps(data).encode())

        if url.endswith("/exchangeInfo"):
            raise HTTPError(url, 451, "diagnostic", Message(), None)
        return io.BytesIO(b"<ListBucketResult/>")

    with (
        patch("examples.backtest.perp_tranche.download.datetime") as clock,
        patch("urllib.request.urlopen", side_effect=serve),
    ):
        clock.now.return_value.date.return_value = end
        selected = cutoff(cache, requested)
        meta = collect(cache, tmp_path / "attempt", "BTCUSDT", selected, True)

    assert selected == end
    assert meta["end"] - meta["start"] == 455 * DAY

    for kind in ("klines", "markPriceKlines"):
        march = [
            Path(urlsplit(s["url"]).path).name
            for s in meta["sources"]
            if f"/{kind}/" in s["url"] and "2026-03" in s["url"]
        ]
        assert march == [f"BTCUSDT-1m-2026-03-{day:02}.zip" for day in range(1, 32)]


@pytest.mark.parametrize("monthly_status", [404, 451])
def test_monthly_fallback_rejects_missing_days_and_other_http_errors(
    tmp_path: Path, monthly_status: int
) -> None:
    """Keep the requested window fixed and only fall back on a monthly 404."""

    def serve(url: str, **_kwargs: object) -> io.BytesIO:
        if "/monthly/" in url:
            raise HTTPError(url, monthly_status, "monthly", Message(), None)
        raise HTTPError(url, 404, "daily", Message(), None)

    with patch("urllib.request.urlopen", side_effect=serve), pytest.raises(HTTPError) as error:
        cutoff(tmp_path, "2026-03-31")
    assert error.value.code == monthly_status
    assert error.value.reason == ("daily" if monthly_status == 404 else "monthly")


def test_utc_close_grid_aggregation_and_gaps() -> None:
    """Check the midnight close and reject duplicate or missing minutes."""
    start = DAY - HOUR
    data = [
        [
            str(t // 1_000_000),
            "90",
            "120",
            "70",
            str(90 + i % 20),
            "2",
            str((t + MINUTE) // 1_000_000 - 1),
        ]
        for i, t in enumerate(range(start, DAY, MINUTE))
    ]
    bars = list(minutes(data, start, DAY))
    assert bars[-1].ts == DAY
    (candle,) = aggregate(bars, HOUR)
    assert (candle.ts, candle.open, candle.high, candle.low, candle.close, candle.volume) == (
        DAY,
        90,
        120,
        70,
        109,
        120,
    )
    for bad in (
        data[1:],
        data[:-1],
        data[:1] + data,
        [[*data[0][:1], "99", "20", *data[0][3:]], *data[1:]],
    ):
        with pytest.raises(ValueError, match=r"minute|OHLCV"):
            list(minutes(bad, start, DAY))


def test_funding_alignment_duplicate_retrieval_and_isolated_gap() -> None:
    """Merge identical overlap and label only confirmed isolated gaps."""
    step = INTERVAL // MS
    data = [(step + 5, "0.0002"), (step + 5, "0.0002"), (step * 3, "-0.0002")]
    rates, duplicates = funding(data, 0, INTERVAL * 3, lambda: data)
    assert duplicates == 1
    assert rates[INTERVAL] == (step + 5, "0.0002")
    assert rates[INTERVAL * 2] == (None, "0.0001")
    for bad in ([], [*data, (step, "0.001")], [(step + 3000, "0")], [(step, "0")]):
        with pytest.raises(ValueError, match="funding"):
            funding(bad, 0, INTERVAL * 3, lambda bad=bad: bad)


def test_first_bbo_after_close_and_wrong_contract() -> None:
    """Use the first visible book and reject mismatched filters."""
    ts = HOUR // MS
    data = [["1", "98", "1", "102", "2", str(t), str(t)] for t in [ts - 1, ts + 3, ts + 7]]
    assert extract_quotes(data, HOUR, HOUR * 2) == {HOUR: ((ts + 3) * MS, "98", "102")}
    with pytest.raises(ValueError, match="BTCUSDT"):
        rules("BTCUSDT", {"symbols": [{"symbol": "ETHUSDT"}]})


def test_funding_pages_check_symbol_and_continue_to_end() -> None:
    """Fetch all pages and fail on a foreign symbol."""
    step = INTERVAL // MS

    def page(url: str) -> list[dict]:

        start = int(parse_qs(urlsplit(url).query)["startTime"][0])
        assert start >= step
        return [
            {"symbol": "BTCUSDT", "fundingTime": t, "fundingRate": "0"}
            for t in [step, 2 * step]
            if t >= start
        ][:1]

    assert list(funding_pages("BTCUSDT", 0, 2 * INTERVAL, page)) == [(step, "0"), (2 * step, "0")]
    with pytest.raises(ValueError, match="funding mixed"):
        list(funding_pages("ETHUSDT", 0, 2 * INTERVAL, page))


def test_catalog_preserves_minute_and_contract() -> None:
    """Round-trip exact minimum notional, volume and OHLC prices."""
    spec = Rules(Decimal(".1"), Decimal(".001"), Decimal(".001"), Decimal(100))
    item = contract("BTCUSDT", spec)
    with tempfile.TemporaryDirectory() as tmp:
        catalog = ParquetDataCatalog(tmp)
        catalog.write_instruments([item])
        assert catalog.instruments()[0].min_notional.as_decimal() == 100
        sample = Candle(
            MINUTE,
            Decimal(100),
            Decimal("110.1"),
            Decimal(90),
            Decimal("100.1"),
            Decimal("0.012"),
        )
        catalog.write_bars([native_bar(item, sample, MINUTE)])
        assert candle(catalog.query_bars()[0]) == sample


def test_changed_funding_cadence_is_not_a_series_of_isolated_gaps() -> None:
    """Reject a persistent sixteen-hour funding cycle."""
    data = [(i * INTERVAL // MS, "0") for i in range(2, 1366, 2)]
    with pytest.raises(ValueError, match="funding"):
        funding(data, 0, 1365 * INTERVAL, lambda: data)


@pytest.mark.parametrize(
    "missing",
    [range(3, 1366, 3), (3, 6, 9), (5, 180, 711, 1364)],
    ids=["every-midnight", "three-midnights", "four-isolated"],
)
def test_funding_rejects_systematic_or_excessive_gaps(missing: range | tuple[int, ...]) -> None:
    """Reject persistent outages even when other hours are present on both retrievals."""
    data = [(i * INTERVAL // MS, "0.0003") for i in range(1, 1366) if i not in missing]
    with pytest.raises(ValueError, match="funding"):
        funding(data, 0, 455 * DAY, lambda: data)


def test_funding_allows_three_isolated_gaps_after_retrieval() -> None:
    """Apply the limit after a second retrieval recovers one of four missing rates."""
    data = [(i * INTERVAL // MS, "0.0003") for i in range(1, 1366) if i not in (5, 180, 711, 1364)]
    recovered = (1364 * INTERVAL // MS, "-0.0002")
    rates, _ = funding(data, 0, 455 * DAY, lambda: [recovered])
    assert len(rates) == 1365
    assert rates[1364 * INTERVAL] == recovered
    assert [t for t, r in rates.items() if r == (None, "0.0001")] == [
        5 * INTERVAL,
        180 * INTERVAL,
        711 * INTERVAL,
    ]


def test_snapshot_rechecks_legacy_funding_substitutions(tmp_path: Path) -> None:
    """Reject a previously verified snapshot with an entire settlement hour missing."""
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    file = catalog / "bars.parquet"
    file.write_bytes(b"unchanged")
    manifest = tmp_path / "manifest.json"
    save(
        manifest,
        {
            "symbol": "BTCUSDT",
            "start": 0,
            "end": 455 * DAY,
            "status": "verified",
            "files": {file.name: file_digest(file)},
            "counts": {"day": 455, "four": 2730, "hour": 10920, "minute": 655200, "mark": 655200},
            "rules_source": "exchangeInfo",
            "quotes": {
                t: (t + MS, "98", "102", "bookTicker") for t in range(HOUR, 455 * DAY, HOUR)
            },
            "gaps": [],
            "funding": {
                t: (None, "0.0001") if t % DAY == 0 else (t // MS, "0.0003")
                for t in range(INTERVAL, 455 * DAY + 1, INTERVAL)
            },
            "substitutions": list(range(DAY, 455 * DAY + 1, DAY)),
        },
    )
    (tmp_path / "manifest.sha256").write_text(file_digest(manifest), encoding="ascii")
    with pytest.raises(ValueError, match="funding"):
        snapshot(tmp_path, "BTCUSDT", False)
