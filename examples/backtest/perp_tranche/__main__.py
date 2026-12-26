"""Run independent acquisition, validation and offline replay commands."""

import argparse
import json
import sys
import unittest
from pathlib import Path
from uuid import uuid4

from .archive import digest
from .download import SYMBOLS
from .download import acquire
from .download import save


def version() -> dict:
    import subprocess
    import tomllib

    from nautilus_trader.core import NAUTILUS_VERSION

    root = Path(__file__).resolve().parents[3]
    project = tomllib.loads((root / "python/pyproject.toml").read_text(encoding="utf-8"))
    if project["project"]["version"] != NAUTILUS_VERSION:
        raise ValueError(f"engine {NAUTILUS_VERSION} differs from checkout")
    return {
        "engine": NAUTILUS_VERSION,
        "git": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
        "sources": {p.name: digest(p) for p in sorted(Path(__file__).parent.glob("*.py"))},
        "lock": {p: digest(root / p) for p in ("python/uv.lock", "Cargo.lock")},
    }


def verify(target: Path) -> None:
    from . import test_engine
    from . import test_short

    target.mkdir(parents=True)
    info = version()
    cases = []
    for module in (test_short, test_engine):
        for group in unittest.defaultTestLoader.loadTestsFromModule(module):
            if not isinstance(group, unittest.TestSuite):
                raise TypeError(str(group))
            for case in group:
                if not isinstance(case, unittest.TestCase):
                    raise TypeError(str(case))
                result = unittest.TestResult()
                case.run(result)
                errors = result.errors + result.failures
                cases.append(
                    {
                        "scenario": case.id(),
                        "passed": result.wasSuccessful(),
                        "difference": errors[0][1] if errors else None,
                        "events": getattr(case, "events", []),
                    }
                )
    passed = bool(cases) and all(c["passed"] for c in cases)
    save(
        target / "validation.json",
        dict(status="passed" if passed else "failed", cases=cases, **info),
    )
    if not passed:
        raise ValueError(next(c for c in cases if not c["passed"]))
    print(f"{len(cases)} scenarios passed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="stage", required=True)
    a = commands.add_parser("download")
    a.add_argument("--data", type=Path, required=True)
    a.add_argument("--end", help="UTC month end, YYYY-MM-DD")
    a.add_argument("--symbols", choices=SYMBOLS, default=SYMBOLS, nargs="+")
    a.add_argument("--diagnostic", action="store_true")
    b = commands.add_parser("verify")
    b.add_argument("--runs", type=Path, required=True)
    c = commands.add_parser("run")
    c.add_argument("--snapshot", type=Path, required=True)
    c.add_argument("--runs", type=Path, required=True)
    c.add_argument("--diagnostic", action="store_true")
    c.add_argument("--validation", type=Path)
    c.add_argument("--config", type=Path, required=True)
    rebuild = commands.add_parser("report")
    rebuild.add_argument("result", type=Path)
    args = parser.parse_args()
    try:
        if args.stage == "download":
            print(acquire(args.data.resolve(), args.end, args.symbols, args.diagnostic))
        elif args.stage == "report":
            from .report import report

            print(report(args.result))
        else:
            target = args.runs.resolve() / (args.stage + "-" + uuid4().hex)
            print(target, flush=True)
            if args.stage == "verify":
                verify(target)
            else:
                from .experiment import run

                run(
                    args.snapshot.resolve(),
                    target,
                    args.diagnostic,
                    args.validation,
                    json.loads(args.config.read_bytes()),
                    version(),
                )
    except Exception as e:
        sys.exit(f"{args.stage} failed: {e}")


if __name__ == "__main__":
    main()
