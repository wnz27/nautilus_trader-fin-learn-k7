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
"""Offline reporting and audit invariants."""

import gzip
import tempfile
from decimal import Decimal
from pathlib import Path

import pytest

from examples.backtest.perp_tranche.archive import digest
from examples.backtest.perp_tranche.archive import save
from examples.backtest.perp_tranche.audit import summary
from examples.backtest.perp_tranche.catalog import snapshot
from examples.backtest.perp_tranche.experiment import register
from examples.backtest.perp_tranche.market import MINUTE


def test_peak_includes_initial_wealth_and_zero_denominators() -> None:
    """Include the opening balance in drawdown and expose undefined ratios."""
    points = [
        (MINUTE, Decimal(190), Decimal(800), Decimal(0), Decimal(-10), Decimal(990)),
        (2 * MINUTE, Decimal(205), Decimal(800), Decimal(0), Decimal(5), Decimal(1005)),
    ]
    metrics = summary([], points, 0, 2 * MINUTE, Decimal(1000), Decimal(0))
    assert metrics["return"] == Decimal(".005")
    assert metrics["drawdown"] == Decimal(".01")
    assert metrics["win_rate"] is None
    assert metrics["difference"] == 0
    assert metrics["monthly"]["1970-01"] == Decimal(".005")
    assert metrics["miss_rate"] is None


def test_reconciles_fees_and_funding_and_cross_boundary_trades() -> None:
    """Count a spanning trade at exit while attributing cash by event."""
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
    assert metrics["difference"] == 0
    assert metrics["win_rate"] == 0
    assert metrics["cross_boundary"] == 1
    assert metrics["funding"] == -2
    assert metrics["taker"] == 2


def test_formal_registration_is_exclusive_per_window() -> None:
    """Reject repeat execution even with changed settings."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        register(folder, 123, "first")
        with pytest.raises(FileExistsError):
            register(folder, 123, "new-parameters")
        register(folder, 456, "next-window")


def test_missing_snapshot_fails_closed() -> None:
    """Prevent a missing catalog from being silently created."""
    with pytest.raises(FileNotFoundError):
        snapshot(Path("no-such-snapshot"), "BTCUSDT", True)


def test_report_can_rebuild_without_engine() -> None:
    """Rebuild a zero-fill report and reject modified frozen parameters."""
    pytest.importorskip("plotly")
    from examples.backtest.perp_tranche.report import report

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        save(folder / "freeze.json", {"symbols": {"BTCUSDT": {}}, "assumptions": {}})
        entry = {"id": "demo", "symbol": "BTCUSDT", "capital": 1000, "path": "adaptive"}
        save(
            folder / "run.json",
            {
                "freeze": digest(folder / "freeze.json"),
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
            f.write("ts,account,reserve,withdrawn,floating,wealth\n60000000000,200,800,0,0,1000\n")
        html = report(folder).read_text(encoding="utf-8")
        assert "模拟盘口" in html
        assert "无样本" in html
        assert "<script src=" not in html
        assert report(folder).read_text(encoding="utf-8") == html
        save(folder / "freeze.json", {})
        with pytest.raises(ValueError, match="freeze"):
            report(folder)


def test_failed_prefix_holds_all_paths_before_oos(tmp_path: Path) -> None:
    """Never register a holdout if one path fails before reaching its checkpoint."""
    from examples.backtest.perp_tranche.experiment import Plan
    from examples.backtest.perp_tranche.experiment import formal_paths
    from examples.backtest.perp_tranche.signals import Settings

    from .test_engine import BASE
    from .test_engine import DAY
    from .test_engine import DECISION
    from .test_engine import bar
    from .test_engine import scenario

    tail = [
        bar(DECISION + MINUTE, 111, 112, 110, 111, 10000),
        bar(BASE + 60 * DAY, 111, 112, 110, 111),
        bar(BASE + 245 * DAY, 111, 112, 110, 111),
    ]
    tapes = {name: scenario(1, tail)["tape"] for name in ("valid", "missing")}
    tapes["missing"].quotes.clear()
    plans = [Plan(name, 1000, "adaptive", Settings()) for name in tapes]
    with pytest.raises(RuntimeError, match="missing BBO"):
        formal_paths(
            tmp_path, plans, BASE - 90 * DAY, tapes, lambda: register(tmp_path, 1, "invalid")
        )
    assert not list(tmp_path.glob("*.lock"))


def test_snapshot_and_strategy_must_match_before_replay(tmp_path: Path) -> None:
    """Reject a foreign symbol or stale validation before reading prices."""
    from examples.backtest.perp_tranche.experiment import preflight
    from examples.backtest.perp_tranche.market import DAY

    save(tmp_path / "manifest.json", {"symbol": "ETHUSDT", "start": 0, "end": 455 * DAY})
    (tmp_path / "manifest.sha256").write_text(digest(tmp_path / "manifest.json"), encoding="ascii")
    with pytest.raises(ValueError, match="symbol mismatch"):
        snapshot(tmp_path, "BTCUSDT", True)
    validation = tmp_path / "validation.json"
    save(validation, {"status": "passed", "cases": [{"passed": True}], "engine": "old"})
    config = {"symbols": ["BTCUSDT", "ETHUSDT"], "capitals": [50000, 2000, 1000], "controls": True}
    with pytest.raises(ValueError, match="outdated"):
        preflight(tmp_path, validation, {"config": config, "diagnostic": False, "engine": "new"})
