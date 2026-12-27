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

import gc
import gzip
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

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


def test_carry_in_fills_do_not_rewrite_the_frozen_development_rate() -> None:
    """Count previously submitted orders separately, deduplicating partial fills."""
    events: list[dict] = [
        {"ts": MINUTE, "kind": "submit", "role": "entry1", "order": key}
        for key in ("early", "late")
    ]

    for ts, key in [(2, "early"), (3, "early"), (3, "late"), (4, "late")]:
        events.append(
            {
                "ts": ts * MINUTE,
                "kind": "fill",
                "role": "entry1",
                "order": key,
                "group": 1,
                "net": 1,
                "fee": Decimal(0),
                "gross": Decimal(0),
                "liquidity": "MAKER",
            }
        )

    def leg(start: int, end: int) -> dict:
        metrics = summary(events, [], start * MINUTE, end * MINUTE, Decimal(1000), Decimal(0))
        return metrics["legs"][1]

    assert leg(0, 2)["rate"] == Decimal(".5")
    carried = leg(2, 4)
    assert carried["submitted"] == 0
    assert carried["rate"] is None
    assert carried["carried_filled"] == 2
    assert carried["carried_first_filled"] == 1
    assert leg(0, 4)["filled"] == 2


def test_formal_registration_is_exclusive_per_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject repeat execution even with changed settings."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        monkeypatch.setenv("NAUTILUS_PATH", tmp)
        register(folder, 123, "first")
        with pytest.raises(FileExistsError):
            register(folder, 123, "new-parameters")
        register(folder, 456, "next-window")


def test_output_roots_share_one_holdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reserve each holdout once even when concurrent jobs use different output roots."""
    monkeypatch.setenv("NAUTILUS_PATH", str(tmp_path / "research"))
    outputs = [tmp_path / "first", tmp_path / "second"]
    for output in outputs:
        output.mkdir()

    def reserve(output: Path) -> bool:
        try:
            register(output, 123, output.name)
        except FileExistsError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(reserve, outputs)) == 1
    assert not any(map(reserve, outputs))


def test_missing_snapshot_fails_closed() -> None:
    """Prevent a missing catalog from being silently created."""
    with pytest.raises(FileNotFoundError):
        snapshot(Path("no-such-snapshot"), "BTCUSDT", True)


@pytest.fixture
def reconciled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep a settled holdout with two minutes of audit data and no market catalog."""
    monkeypatch.setenv("NAUTILUS_PATH", str(tmp_path / "research"))
    folder = tmp_path / "runs" / "example"
    trial = folder / "demo"
    trial.mkdir(parents=True)
    register(folder.parent, 0, folder.name)
    save(folder / "freeze.json", {"symbols": {"BTCUSDT": {}}})
    entry = {"id": "demo", "symbol": "BTCUSDT", "capital": 1000, "path": "adaptive"}
    save(
        folder / "run.json",
        {
            "freeze": digest(folder / "freeze.json"),
            "paths": [entry],
            "diagnostic": False,
            "oos_started": True,
            "status": "reconciled",
            "start": 0,
            "split": MINUTE,
            "end": 2 * MINUTE,
        },
    )
    save(folder / "BTCUSDT.json", [[MINUTE, 100, 105, 99, 101, 50]])
    (trial / "events.jsonl").write_text("", encoding="utf-8")
    save(trial / "terminal.json", {"net": 0, "pending": {}, "halted": False, "cash": 200})
    save(
        trial / "metrics.json",
        {
            "development": summary([], [], 0, MINUTE, Decimal(1000), Decimal(0)),
            "oos": summary([], [], MINUTE, 2 * MINUTE, Decimal(1000), Decimal(0)),
        },
    )
    with gzip.open(trial / "wealth.csv.gz", "wt", encoding="utf-8") as f:
        f.write("ts,account,reserve,withdrawn,floating,wealth\n")
        f.write(f"{MINUTE},200,800,0,0,1000\n{2 * MINUTE},200,800,0,0,1000\n")
    return folder


@pytest.mark.parametrize(
    ("account", "wealth"),
    [(200, 666), (100, 900)],
)
def test_legacy_rebuild_rejects_inconsistent_wealth(
    reconciled: Path, account: int, wealth: int
) -> None:
    """Reject broken ledger sums and internally balanced rows that contradict the metrics."""
    pytest.importorskip("plotly")
    from examples.backtest.perp_tranche.report import report

    manifest = json.loads((reconciled / "run.json").read_bytes())
    save(reconciled / "run.json", dict(manifest, status="passed"))
    output = report(reconciled)
    original = digest(output)
    with gzip.open(reconciled / "demo" / "wealth.csv.gz", "wt", encoding="utf-8") as f:
        f.write("ts,account,reserve,withdrawn,floating,wealth\n")
        f.write(f"{MINUTE},200,800,0,0,1000\n{2 * MINUTE},{account},800,0,0,{wealth}\n")
    with pytest.raises(ValueError, match="wealth"):
        report(reconciled)
    assert digest(output) == original


def test_report_preserves_mixed_entry_quotes(reconciled: Path) -> None:
    """Distinguish historical quotes and simulated fallbacks at their visibility times."""
    pytest.importorskip("plotly")
    from examples.backtest.perp_tranche.report import report

    path = reconciled / "demo" / "events.jsonl"
    with path.open("w", encoding="utf-8") as file:
        for ts, source in [(12345, "https://example.org/bookTicker"), (MINUTE, "模拟盘口")]:
            row = {
                "kind": "quote",
                "ts": ts,
                "quote_time": ts,
                "bid": "100.1",
                "ask": "100.2",
                "source": source,
            }
            print(json.dumps(row), file=file)

    html = report(reconciled).read_text(encoding="utf-8")
    data, _ = json.JSONDecoder().raw_decode(html.split("const {run,frozen,bars}=")[-1])
    quotes = data["run"]["paths"][0]["events"]
    assert [(q["quote_time"], q["bid"], q["ask"], q["source"]) for q in quotes] == [
        ("12345", "100.1", "100.2", "https://example.org/bookTicker"),
        (str(MINUTE), "100.1", "100.2", "模拟盘口"),
    ]


@pytest.mark.parametrize("control", [False, True])
def test_report_clips_protection_to_its_working_interval(reconciled: Path, control: bool) -> None:
    """Keep unfilled protection visible until replacement, cancellation or replay end."""
    pytest.importorskip("plotly")
    from examples.backtest.perp_tranche.report import publish

    path = reconciled / "demo" / "events.jsonl"
    with path.open("w", encoding="utf-8") as file:
        for ts, kind, role, level in [
            (1, "OrderAccepted", "take", "115.5"),
            (1, "OrderAccepted", "stop", "108.8"),
            (2, "OrderUpdated", "stop", "108.5"),
            (3, "OrderCanceled", "stop", None),
        ]:
            row = {"ts": ts, "kind": kind, "role": role, "order": role, "level": level}
            print(json.dumps(row), file=file)

    manifest = json.loads((reconciled / "run.json").read_bytes())
    if control:
        manifest["paths"][0]["path"] = "stress"
        metrics = path.with_name("metrics.json")
        save(metrics, {"development": json.loads(metrics.read_bytes())["development"]})
        with gzip.open(path.with_name("wealth.csv.gz"), "wt", encoding="utf-8") as file:
            file.write(f"ts,account,reserve,withdrawn,floating,wealth\n{MINUTE},200,800,0,0,1000\n")

    output = publish(reconciled, manifest)
    payload = output.read_text(encoding="utf-8").split("const {run,frozen,bars}=")[-1]
    data, _ = json.JSONDecoder().raw_decode(payload)
    levels = data["run"]["paths"][0]["levels"]
    assert [(e["price"], int(e["start"]), int(e["end"])) for e in levels] == [
        ("115.5", 1, MINUTE if control else 2 * MINUTE),
        ("108.8", 1, 2),
        ("108.5", 2, 3),
    ]


@pytest.mark.parametrize(
    "name",
    [
        "BTCUSDT.json",
        "demo/events.jsonl",
        "demo/metrics.json",
        "demo/terminal.json",
        "demo/wealth.csv.gz",
    ],
)
def test_report_refuses_changed_artifacts(reconciled: Path, name: str) -> None:
    """Retain the published report when a valid-looking input has changed."""
    pytest.importorskip("plotly")
    from examples.backtest.perp_tranche.report import publish
    from examples.backtest.perp_tranche.report import report

    manifest = json.loads((reconciled / "run.json").read_bytes())
    output = publish(reconciled, manifest)
    original = digest(output)
    artifact = reconciled / name
    if name.endswith(".gz"):
        ledger = gzip.decompress(artifact.read_bytes())
        artifact.write_bytes(gzip.compress(ledger.replace(b"1000", b"1000.00")))
    elif name.endswith(".jsonl"):
        artifact.write_bytes(b'{"kind":"pulse","ts":1}\n')
    else:
        artifact.write_bytes(artifact.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="changed"):
        report(reconciled)
    assert digest(output) == original


def test_interrupted_checkpoint_preserves_manifest(reconciled: Path) -> None:
    """Keep the previous manifest readable even when a write fails mid-file."""
    pytest.importorskip("plotly")
    from examples.backtest.perp_tranche.report import publish

    path = reconciled / "run.json"
    manifest = json.loads(path.read_bytes())
    manifest["status"] = "running"
    save(path, manifest)

    def interrupted(destination: Path, data: str, encoding: str) -> None:
        destination.write_bytes(data[:10].encode(encoding))
        raise OSError("interrupted")

    with patch.object(Path, "write_text", interrupted), pytest.raises(OSError, match="interrupted"):
        publish(reconciled, manifest)

    assert json.loads(path.read_bytes()) == manifest


def test_report_can_retry_after_publication_failure(reconciled: Path) -> None:
    """Publish only after a successful write and keep the original reservation and ledger."""
    pytest.importorskip("plotly")
    from examples.backtest.perp_tranche.report import publish
    from examples.backtest.perp_tranche.report import report

    manifest = json.loads((reconciled / "run.json").read_bytes())
    manifest["status"] = "running"
    save(reconciled / "run.json", manifest)
    output = reconciled / "report.html"
    output.mkdir()
    ledger = reconciled / "demo" / "wealth.csv.gz"
    original = digest(ledger)
    with pytest.raises(OSError, match=r"report\.html"):
        publish(reconciled, manifest)
    assert json.loads((reconciled / "run.json").read_bytes())["status"] == "reconciled"
    output.rmdir()
    assert report(reconciled).is_file()
    run = json.loads((reconciled / "run.json").read_bytes())
    assert run["status"] == "passed"
    assert run["oos_started"]
    assert digest(ledger) == original
    with pytest.raises(FileExistsError):
        register(reconciled.parent, 0, "retry")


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
    errors = []
    gc.collect()
    with (
        patch.dict("os.environ", NAUTILUS_PATH=str(tmp_path)),
        patch.object(sys, "unraisablehook", lambda e: errors.append(str(e.exc_value))),
    ):
        with pytest.raises(RuntimeError, match="missing BBO"):
            formal_paths(
                tmp_path, plans, BASE - 90 * DAY, tapes, lambda: register(tmp_path, 1, "invalid")
            )
        gc.collect()
    assert not list(tmp_path.rglob("*.lock"))
    assert not errors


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
