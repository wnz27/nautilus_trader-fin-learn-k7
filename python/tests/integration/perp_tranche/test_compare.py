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
"""Verify development-only comparisons from stored summaries."""

import json
from pathlib import Path

import pytest

from examples.backtest.perp_tranche.archive import digest
from examples.backtest.perp_tranche.archive import save
from examples.backtest.perp_tranche.compare import compare
from examples.backtest.perp_tranche.market import DAY


def _run(root: Path, stage: int, result: str) -> Path:
    folder = root / f"run-{stage}"
    identifier = "BTCUSDT-1000-adaptive"
    trial = folder / identifier
    trial.mkdir(parents=True)
    plan = {"symbol": "BTCUSDT", "capital": 1000, "path": "adaptive"}
    window = {"start": 0, "warmup": 90 * DAY, "split": 335 * DAY, "end": 335 * DAY}
    assumptions = {}
    if stage:
        assumptions["funding_visibility"] = "raw"
    if stage == 2:
        assumptions["friction"] = {"queue": "conservative"}

    save(
        folder / "freeze.json",
        dict(
            **window, plans=[plan], assumptions=assumptions, symbols={"BTCUSDT": {"digest": "data"}}
        ),
    )
    metrics = {
        "start": window["warmup"],
        "end": window["end"],
        "initial": "1000",
        "return": result,
        "difference": "0E-16",
        "drawdown": "0.015",
        "counts": {"signal": 2},
        "closed": 1,
        "maker": "0.01000001",
        "taker": "0.02000002",
        "funding": "-0.01000001",
        "legs": {"1": {"submitted": 2, "filled": 1}},
        "miss_rate": None,
    }
    save(trial / "metrics.json", {"development": metrics})
    save(
        folder / "run.json",
        dict(
            **window,
            run_id=folder.name,
            status="diagnostic",
            diagnostic=True,
            oos_started=False,
            engine="v2",
            freeze=digest(folder / "freeze.json"),
            artifacts={f"{identifier}/metrics.json": digest(trial / "metrics.json")},
            paths=[dict(plan, id=identifier)],
        ),
    )
    return folder


@pytest.fixture
def runs(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Build a three-stage experiment with opposite changes to returns."""
    return _run(tmp_path, 0, ".1"), _run(tmp_path, 1, ".11"), _run(tmp_path, 2, ".085")


def test_separates_timing_and_friction_effects(runs: tuple[Path, Path, Path]) -> None:
    """Compute successive percentage-point changes and preserve signed costs."""
    report = compare(*runs)
    assert "10.0000% | 11.0000% | 8.5000% | +1.0000 | -2.5000 | -1.5000" in report
    assert "1.5000%" in report
    assert "50.00%" in report
    assert "无样本" in report
    assert "0.03000003" in report
    assert "-0.01000001" in report
    with pytest.raises(ValueError, match="stage"):
        compare(runs[0], runs[2], runs[1])


@pytest.mark.parametrize(
    "change", ["oos", "status", "paths", "digest", "split", "difference", "missing", "changed"]
)
def test_refuses_incompatible_runs(runs: tuple[Path, Path, Path], change: str) -> None:
    """Block invalid data before producing a comparison."""
    folder = runs[2]
    run = json.loads((folder / "run.json").read_bytes())
    if change == "oos":
        run["oos_started"] = True
    elif change == "status":
        run["status"] = "failed"
    elif change == "paths":
        run["paths"] = []
    elif change in {"digest", "split"}:
        path = folder / "freeze.json"
        frozen = json.loads(path.read_bytes())
        if change == "digest":
            frozen["symbols"]["BTCUSDT"]["digest"] = "different"
        else:
            frozen["split"] = run["split"] = 334 * DAY
        save(path, frozen)
        run["freeze"] = digest(path)
    else:
        name = next(iter(run["artifacts"]))
        path = folder / name
        section = json.loads(path.read_bytes())["development"]
        section["difference"] = "0.00000001"
        save(path, {} if change == "missing" else {"development": section})
        if change != "changed":
            run["artifacts"][name] = digest(path)
    save(folder / "run.json", run)
    with pytest.raises(
        ValueError, match=r"diagnostic|paths|snapshot|window|metrics|reconciliation"
    ):
        compare(*runs)


@pytest.mark.parametrize("change", ["take", "latency", "unsigned"])
def test_cannot_attribute_other_changes_to_friction(
    runs: tuple[Path, Path, Path], change: str
) -> None:
    """Require verified summaries, unchanged path settings and common execution assumptions."""
    folder = runs[0] if change == "unsigned" else runs[2]
    run = json.loads((folder / "run.json").read_bytes())
    if change == "unsigned":
        del run["artifacts"]
    else:
        path = folder / "freeze.json"
        frozen = json.loads(path.read_bytes())
        if change == "take":
            frozen["plans"][0]["settings"] = {"take": ".05"}
        else:
            frozen["assumptions"]["latency_ns"] = 1
        save(path, frozen)
        run["freeze"] = digest(path)
    save(folder / "run.json", run)
    with pytest.raises(ValueError, match=r"settings|assumptions|unverified"):
        compare(*runs)
