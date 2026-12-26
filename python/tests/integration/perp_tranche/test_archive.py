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
import tempfile
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest

from examples.backtest.perp_tranche.archive import archive
from examples.backtest.perp_tranche.archive import periods
from examples.backtest.perp_tranche.archive import rows
from examples.backtest.perp_tranche.catalog import ParquetDataCatalog
from examples.backtest.perp_tranche.catalog import candle
from examples.backtest.perp_tranche.catalog import contract
from examples.backtest.perp_tranche.catalog import native_bar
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


def test_window_covers_whole_month_and_edge_days() -> None:
    """Select daily archives only for partial months."""
    assert list(periods(date(2025, 1, 31), date(2025, 3, 2))) == [
        ("daily", "2025-01-31"),
        ("monthly", "2025-02"),
        ("daily", "2025-03-01"),
    ]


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
