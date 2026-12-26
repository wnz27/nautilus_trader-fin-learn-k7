"""Offline reporting and audit invariants."""

import gzip
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from .audit import summary
from .catalog import snapshot
from .download import save
from .experiment import register
from .market import MINUTE
from .report import report


class AuditTests(unittest.TestCase):
    def test_peak_includes_initial_wealth_and_zero_denominators(self) -> None:
        points = [
            (MINUTE, Decimal(190), Decimal(800), Decimal(0), Decimal(-10), Decimal(990)),
            (2 * MINUTE, Decimal(205), Decimal(800), Decimal(0), Decimal(5), Decimal(1005)),
        ]
        metrics = summary([], points, 0, 2 * MINUTE, Decimal(1000), Decimal(0))
        self.assertEqual(metrics["return"], Decimal(".005"))
        self.assertEqual(metrics["drawdown"], Decimal(".01"))
        self.assertIsNone(metrics["win_rate"])
        self.assertEqual(metrics["difference"], 0)
        self.assertEqual(metrics["monthly"]["1970-01"], Decimal(".005"))
        self.assertIsNone(metrics["miss_rate"])

    def test_reconciles_fees_and_funding_and_cross_boundary_trades(self) -> None:
        events = [
            {
                "kind": "fill",
                "ts": MINUTE,
                "group": 12,
                "order": "a",
                "first": MINUTE,
                "net": 1,
                "fee": Decimal(1),
                "gross": Decimal(0),
                "role": "entry1",
                "liquidity": "MAKER",
            },
            {"kind": "funding", "ts": 2 * MINUTE, "group": 12, "amount": Decimal(-2)},
            {
                "kind": "fill",
                "ts": 3 * MINUTE,
                "group": 12,
                "order": "b",
                "first": MINUTE,
                "net": 0,
                "fee": Decimal(2),
                "gross": Decimal(4),
                "role": "cleanup",
                "liquidity": "TAKER",
            },
        ]
        points = [
            (2 * MINUTE, Decimal(197), Decimal(800), Decimal(0), Decimal(0), Decimal(997)),
            (3 * MINUTE, Decimal(199), Decimal(800), Decimal(0), Decimal(0), Decimal(999)),
        ]
        metrics = summary(events, points, MINUTE, 3 * MINUTE, Decimal(999), Decimal(0))
        self.assertEqual(metrics["difference"], 0)
        self.assertEqual(metrics["win_rate"], 0)
        self.assertEqual(metrics["cross_boundary"], 1)
        self.assertEqual(metrics["funding"], -2)
        self.assertEqual(metrics["taker"], 2)


class ExperimentTests(unittest.TestCase):
    def test_formal_registration_is_exclusive_per_window(self) -> None:

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            register(folder, 123, "first")
            with self.assertRaises(FileExistsError):
                register(folder, 123, "new-parameters")
            register(folder, 456, "next-window")

    def test_missing_snapshot_fails_closed(self) -> None:

        with self.assertRaises(FileNotFoundError):
            snapshot(Path("no-such-snapshot"), "BTCUSDT", True)

    def test_report_can_rebuild_without_engine(self) -> None:

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            entry = {"id": "demo", "symbol": "BTCUSDT", "capital": 1000, "path": "adaptive"}
            save(
                folder / "run.json",
                {
                    "run_id": "demo",
                    "paths": [entry],
                    "diagnostic": True,
                    "status": "diagnostic",
                    "start": 0,
                    "warmup": 0,
                    "split": MINUTE,
                    "end": MINUTE,
                    "engine": "2.0.0rc12",
                },
            )
            save(folder / "freeze.json", {"symbols": {"BTCUSDT": {}}, "assumptions": {}})
            save(folder / "BTCUSDT.json", [[MINUTE, 100, 105, 99, 101, 50]])
            path = folder / "demo"
            path.mkdir()
            (path / "events.jsonl").write_text("", encoding="utf-8")
            save(path / "terminal.json", {"net": 0, "pending": {}, "halted": False})
            save(
                path / "metrics.json",
                {"development": summary([], [], 0, MINUTE, Decimal(1000), Decimal(0))},
            )
            with gzip.open(path / "wealth.csv.gz", "wt", encoding="utf-8") as f:
                f.write(
                    "ts,account,reserve,withdrawn,floating,wealth\n60000000000,200,800,0,0,1000\n"
                )
            html = report(folder).read_text(encoding="utf-8")
            self.assertIn("模拟盘口", html)
            self.assertIn("无样本", html)
            self.assertNotIn("<script src=", html)
            self.assertEqual(report(folder).read_text(encoding="utf-8"), html)
