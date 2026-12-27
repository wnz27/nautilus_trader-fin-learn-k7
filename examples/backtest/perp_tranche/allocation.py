"""Compare allocation rules on the frozen development-only threshold study."""

import argparse
import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from .archive import digest
from .archive import save
from .audit import persist
from .replay import Costs
from .replay import replay
from .risk import GRADED_CAPS
from .risk import AdaptiveRisk
from .risk import Allocation
from .risk import Thresholds
from .risk import transfer
from .sensitivity import TRANSFERS
from .sensitivity import load_trial
from .sensitivity import plan


CAPITALS = (50000, 2000, 1000)
ADAPTIVE = {
    "adaptive": AdaptiveRisk(),
    "volatility": AdaptiveRisk(floor_at=None),
    "drawdown": AdaptiveRisk(days=0),
    "floor_08": AdaptiveRisk(floor_at=Decimal(".08")),
    "floor_12": AdaptiveRisk(floor_at=Decimal(".12")),
    "window_14": AdaptiveRisk(days=14),
    "window_60": AdaptiveRisk(days=60),
}
_trial = lru_cache(maxsize=1)(load_trial)


def equivalent(
    checks: list[tuple[Decimal, Decimal, Decimal | None]],
    unit: Decimal,
    limits: Thresholds,
    policy: Allocation,
) -> bool:
    """Identical adjustments at every decision imply identical next states by induction."""
    return all(
        transfer(cash, unit, reserve, limits, policy) == actual for cash, reserve, actual in checks
    )


def _settlements(
    events: list[dict], reserve: Decimal
) -> list[tuple[Decimal, Decimal, Decimal | None]]:
    # Record no-ops too. A newly triggered transfer invalidates the entire suffix.
    changes = {
        e["ts"]: e.get("amount") for e in events if e["kind"] in ("topup", "withdraw", "exhausted")
    }
    checks = []
    for e in events:
        if e["kind"] != "group_end":
            continue
        delta = changes.pop(e["ts"], Decimal(0))
        checks.append((e["cash"], reserve, delta))
        if delta is not None and delta > 0:
            reserve -= delta
    if changes:
        raise ValueError("transfer without settlement")
    return checks


def _batch(target: Path, symbol: str, capital: int, variant: str) -> dict[str, str]:
    run = json.loads((target / "freeze.json").read_bytes())
    adaptive = ADAPTIVE.get(variant)
    policy = Allocation.TOPUP if adaptive else Allocation(variant)
    tape, settings = _trial(target, symbol)
    first, end = run["warmup"], run["end"]
    amount = Decimal(capital)
    unit = amount / settings.parts
    todo = dict(TRANSFERS)
    if symbol == "BTCUSDT":
        for name, row in run["boundaries"].items():
            if row["capital"] == capital:
                todo[name.split("-", 2)[2]] = Thresholds(**{row["axis"]: Decimal(row["level"])})
    if policy == Allocation.ORIGINAL:
        todo = {"base": todo["base"]}
    prefix = f"{symbol}-{capital}-{variant}-"
    paths = {}
    while todo:
        case = next(iter(todo))
        key = prefix + case
        result = replay(
            tape,
            settings,
            amount,
            first,
            end,
            diagnostic=True,
            thresholds=todo[case],
            allocation=policy,
            adaptive=adaptive,
        )
        persist(target / key, result, amount, first, end)
        checks = _settlements(result.events, amount - unit)
        if not equivalent(checks, unit, todo[case], policy):
            raise ValueError(f"unreconciled transfers in {key}")
        for name, limits in list(todo.items()):
            if equivalent(checks, unit, limits, policy):
                paths[prefix + name] = key
                del todo[name]
        print(key, len(todo), flush=True)
    return paths


def _verified(path: Path) -> dict:
    results = json.loads((path / "results.json").read_bytes())
    if (
        results["status"] != "diagnostic"
        or results["oos_started"] is not False
        or results["freeze"] != digest(path / "freeze.json")
    ):
        raise ValueError("expected a reconciled development study")
    return json.loads((path / "freeze.json").read_bytes())


def main() -> None:
    """Freeze comparable capital, execution assumptions and cutoffs before replay."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("study", type=Path)
    parser.add_argument("runs", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--combined", action="store_true", help="grade top-ups and cap planned risk at 2-5%%"
    )
    mode.add_argument("--dynamic", action="store_true", help="compare adaptive and fixed budgets")
    args = parser.parse_args()
    previous = _verified(args.study)
    edges = _verified(args.study / "boundaries")
    evidence = args.study / "evidence.json"
    frozen = plan(args.baseline, json.loads(evidence.read_bytes()))
    frozen["cases"] = {"enriched": Costs()._asdict()}
    frozen["thresholds"] = {k: asdict(v) for k, v in TRANSFERS.items()}
    frozen["evidence"] = digest(evidence)
    comparable = json.loads(json.dumps(frozen, default=str))
    if edges["grid_sha256"] != digest(args.study / "freeze.json") or any(
        v != previous[k] for k, v in comparable.items() if k != "sources"
    ):
        raise ValueError("changed threshold study inputs")
    policies: list[str]
    if args.dynamic:
        fixed = {p: v for p, v in GRADED_CAPS.items() if p != Allocation.GRADED_5}
        policies = [*ADAPTIVE, *fixed, Allocation.ORIGINAL]
        frozen["risk_caps"] = fixed
        frozen["adaptive"] = {k: asdict(v) for k, v in ADAPTIVE.items()}
    elif args.combined:
        policies = [Allocation.ORIGINAL, *GRADED_CAPS]
        frozen["risk_caps"] = GRADED_CAPS
    else:
        policies = [policy for policy in Allocation if policy not in GRADED_CAPS]
    target = args.runs / ("allocation-" + uuid4().hex)
    target.mkdir(parents=True)
    print(target, flush=True)
    (target / "evidence.json").write_bytes(evidence.read_bytes())
    frozen.update(
        study=args.study.name,
        study_sha256=edges["grid_sha256"],
        boundaries=edges["jobs"],
        policies=policies,
        capitals=CAPITALS,
    )
    save(target / "freeze.json", frozen)
    paths = {}
    with ProcessPoolExecutor(
        max_workers=8, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        tasks = [
            pool.submit(_batch, target, symbol, capital, policy)
            for policy in policies
            for symbol in frozen["symbols"]
            for capital in CAPITALS
        ]
        for task in tasks:
            paths.update(task.result())
    prior = json.loads((args.study / "results.json").read_bytes())["paths"]
    for symbol in frozen["symbols"]:
        for capital in CAPITALS:
            prefix = f"{symbol}-{capital}-"
            path = target / (prefix + "original-base") / "metrics.json"
            if json.loads(path.read_bytes())["development"] != prior[prefix + "base"]:
                raise ValueError(f"changed baseline {prefix}")
    save(
        target / "results.json",
        {
            "status": "diagnostic",
            "oos_started": False,
            "paths": paths,
            "freeze": digest(target / "freeze.json"),
        },
    )


if __name__ == "__main__":
    main()
