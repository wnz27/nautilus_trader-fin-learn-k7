"""Check acquisition against local archive and endpoint fixtures."""

import hashlib
import io
import tempfile
import unittest
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from .archive import archive
from .archive import periods
from .archive import rows
from .catalog import ParquetDataCatalog
from .catalog import candle
from .catalog import contract
from .catalog import native_bar
from .download import extract_quotes
from .download import funding_pages
from .download import rules
from .market import DAY
from .market import HOUR
from .market import INTERVAL
from .market import MINUTE
from .market import MS
from .market import Candle
from .market import aggregate
from .market import funding
from .market import minutes
from .risk import Rules


class ArchiveTests(unittest.TestCase):
    def test_verified_cache_recovers_damage_and_rejects_bad_digest(self) -> None:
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
                self.assertEqual(list(rows(path)), [["1", "100"]])
                source.clear()
                self.assertEqual(archive(root, url), path)
                path.write_bytes(b"bad")
                source[url] = body
                self.assertEqual(archive(root, url).read_bytes(), body)
                path.write_bytes(b"bad")
                source[url] = b"bad"
                with self.assertRaisesRegex(ValueError, "checksum"):
                    archive(root, url)

    def test_window_covers_whole_month_and_edge_days(self) -> None:

        self.assertEqual(
            list(periods(date(2025, 1, 31), date(2025, 3, 2))),
            [
                ("daily", "2025-01-31"),
                ("monthly", "2025-02"),
                ("daily", "2025-03-01"),
            ],
        )

    def test_utc_close_grid_aggregation_and_gaps(self) -> None:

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
        self.assertEqual(bars[-1].ts, DAY)
        (candle,) = aggregate(bars, HOUR)
        self.assertEqual(
            (candle.ts, candle.open, candle.high, candle.low, candle.close, candle.volume),
            (DAY, 90, 120, 70, 109, 120),
        )
        for bad in (
            data[1:],
            data[:-1],
            data[:1] + data,
            [[*data[0][:1], "99", "20", *data[0][3:]], *data[1:]],
        ):
            with self.assertRaises(ValueError):
                list(minutes(bad, start, DAY))

    def test_funding_alignment_duplicate_retrieval_and_isolated_gap(self) -> None:

        step = INTERVAL // MS
        data = [(step + 5, "0.0002"), (step + 5, "0.0002"), (step * 3, "-0.0002")]
        rates, duplicates = funding(data, 0, INTERVAL * 3, lambda: data)
        self.assertEqual(duplicates, 1)
        self.assertEqual(rates[INTERVAL], (step + 5, "0.0002"))
        self.assertEqual(rates[INTERVAL * 2], (None, "0.0001"))
        for bad in ([], [*data, (step, "0.001")], [(step + 3000, "0")], [(step, "0")]):
            with self.assertRaises(ValueError):
                funding(bad, 0, INTERVAL * 3, lambda: bad)

    def test_first_bbo_after_close_and_wrong_contract(self) -> None:

        ts = HOUR // MS
        data = [["1", "98", "1", "102", "2", str(t), str(t)] for t in [ts - 1, ts + 3, ts + 7]]
        self.assertEqual(extract_quotes(data, HOUR, HOUR * 2), {HOUR: ((ts + 3) * MS, "98", "102")})
        with self.assertRaisesRegex(ValueError, "BTCUSDT"):
            rules("BTCUSDT", {"symbols": [{"symbol": "ETHUSDT"}]})

    def test_funding_pages_check_symbol_and_continue_to_end(self) -> None:

        step = INTERVAL // MS

        def page(url: str) -> list[dict]:

            start = int(parse_qs(urlsplit(url).query)["startTime"][0])
            self.assertGreaterEqual(start, step)
            return [
                {"symbol": "BTCUSDT", "fundingTime": t, "fundingRate": "0"}
                for t in [step, 2 * step]
                if t >= start
            ][:1]

        self.assertEqual(
            list(funding_pages("BTCUSDT", 0, 2 * INTERVAL, page)), [(step, "0"), (2 * step, "0")]
        )
        with self.assertRaises(ValueError):
            list(funding_pages("ETHUSDT", 0, 2 * INTERVAL, page))

    def test_catalog_preserves_minute_and_contract(self) -> None:

        spec = Rules(Decimal(".1"), Decimal(".001"), Decimal(".001"), Decimal(100))
        item = contract("BTCUSDT", spec)
        with tempfile.TemporaryDirectory() as tmp:
            catalog = ParquetDataCatalog(tmp)
            catalog.write_instruments([item])
            self.assertEqual(catalog.instruments()[0].min_notional.as_decimal(), 100)
            sample = Candle(
                MINUTE,
                Decimal(100),
                Decimal("110.1"),
                Decimal(90),
                Decimal("100.1"),
                Decimal("0.012"),
            )
            catalog.write_bars([native_bar(item, sample, MINUTE)])
            self.assertEqual(candle(catalog.query_bars()[0]), sample)
