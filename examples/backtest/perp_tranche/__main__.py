"""Run independent acquisition, validation and offline replay commands."""

import argparse
import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any
from uuid import uuid4

from nautilus_trader.core import NAUTILUS_VERSION

from .archive import digest
from .archive import save
from .download import SYMBOLS
from .download import acquire


ROOT = Path(__file__).resolve().parents[3]
TESTS = ROOT / "python/tests/integration/perp_tranche"


def version() -> dict:
    """Capture the engine, strategy, validation suite and dependency locks."""
    root = ROOT
    git = shutil.which("git")
    if not git:
        raise RuntimeError("git not found")
    project = tomllib.loads((root / "python/pyproject.toml").read_text(encoding="utf-8"))
    if project["project"]["version"] != NAUTILUS_VERSION:
        raise ValueError(f"engine {NAUTILUS_VERSION} differs from checkout")
    return {
        "engine": NAUTILUS_VERSION,
        "git": subprocess.check_output(  # noqa: S603 - fixed local git command
            [git, "rev-parse", "HEAD"], cwd=root, encoding="utf-8"
        ).strip(),
        "sources": {
            p.relative_to(root).as_posix(): digest(p)
            for folder in (Path(__file__).parent, TESTS)
            for p in sorted(folder.glob("*.py"))
        },
        "lock": {p: digest(root / p) for p in ("python/uv.lock", "Cargo.lock")},
    }


class Validation:
    """Collect pytest results and exact traces for each synthetic scenario."""

    def __init__(self) -> None:
        """Start an empty validation record."""
        self.cases: list[dict] = []

    def pytest_deselected(self, items: list) -> None:
        """Reject external pytest options that would omit required scenarios."""
        self.cases.extend(
            {"scenario": item.nodeid, "passed": False, "difference": "deselected", "events": []}
            for item in items
        )

    def pytest_runtest_logreport(self, report: Any) -> None:
        """Preserve the first assertion difference or fixture failure."""
        if report.when == "call" or not report.passed:
            self.cases.append(
                {
                    "scenario": report.nodeid,
                    "passed": report.passed,
                    "difference": None if report.passed else report.longreprtext,
                    "events": [json.loads(v) for k, v in report.user_properties if k == "events"],
                }
            )


def verify(target: Path) -> None:
    """Run only the fixed strategy scenarios, without importing Plotly."""
    import pytest  # noqa: PLC0415 - only required for validation

    target.mkdir(parents=True)
    info = version()
    evidence = Validation()
    args = [str(TESTS / name) for name in ("test_short.py", "test_engine.py")]
    code = pytest.main(
        ["-q", "-o", "addopts=", "--disable-plugin-autoload", *args], plugins=[evidence]
    )
    cases = evidence.cases
    passed = code == 0 and bool(cases) and all(c["passed"] for c in cases)
    save(
        target / "validation.json",
        dict(status="passed" if passed else "failed", cases=cases, **info),
    )
    if not passed:
        raise ValueError(f"strategy scenarios failed, see {target / 'validation.json'}")
    print(f"{len(cases)} scenarios passed")


def main() -> None:
    """Dispatch one stage and report any failure with its stage name."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="stage", required=True)
    download = commands.add_parser("download")
    download.add_argument("--data", type=Path, required=True)
    download.add_argument("--end", help="UTC month end, YYYY-MM-DD")
    download.add_argument("--symbols", choices=SYMBOLS, default=SYMBOLS, nargs="+")
    download.add_argument("--diagnostic", action="store_true")
    validation = commands.add_parser("verify")
    validation.add_argument("--runs", type=Path, required=True)
    experiment = commands.add_parser("run")
    experiment.add_argument("--snapshot", type=Path, required=True)
    experiment.add_argument("--runs", type=Path, required=True)
    experiment.add_argument("--diagnostic", action="store_true")
    experiment.add_argument("--friction", type=Path, help="as-of arrival books (diagnostics only)")
    experiment.add_argument("--validation", type=Path)
    experiment.add_argument("--config", type=Path, required=True)
    rebuild = commands.add_parser("report")
    rebuild.add_argument("result", type=Path)
    args = parser.parse_args()
    try:
        if args.stage == "download":
            print(acquire(args.data.resolve(), args.end, args.symbols, args.diagnostic))
        elif args.stage == "report":
            from .report import report  # noqa: PLC0415 - C only

            print(report(args.result))
        else:
            target = args.runs.resolve() / (args.stage + "-" + uuid4().hex)
            print(target, flush=True)
            if args.stage == "verify":
                verify(target)
            else:
                from .experiment import run  # noqa: PLC0415 - C only

                run(
                    args.snapshot.resolve(),
                    target,
                    args.diagnostic,
                    args.validation,
                    json.loads(args.config.read_bytes()),
                    version(),
                    args.friction,
                )
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        ImportError,
        subprocess.CalledProcessError,
    ) as e:
        sys.exit(f"{args.stage} failed: {e}")


if __name__ == "__main__":
    main()
