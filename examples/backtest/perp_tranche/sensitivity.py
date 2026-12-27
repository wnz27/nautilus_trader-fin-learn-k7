"""Run a fixed, development-only execution sensitivity grid on verified order windows."""

import argparse
import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from .archive import digest
from .archive import save
from .audit import persist
from .catalog import snapshot
from .market import DAY
from .market import MINUTE
from .market import MS
from .replay import Costs
from .replay import Tape
from .replay import calibration
from .replay import load_development
from .replay import replay
from .risk import DEFAULT_THRESHOLDS
from .risk import LATENCY_NS
from .risk import Thresholds
from .signals import Settings


CASES = {
    "enriched": Costs(),
    "participation_1": Costs(participation=Decimal(".01")),
    "participation_10": Costs(participation=Decimal(".10")),
    "queue_0": Costs(queue=Decimal(0)),
    "queue_2": Costs(queue=Decimal(2)),
    "impact_0": Costs(impact=Decimal(0)),
    "impact_050": Costs(impact=Decimal(".50")),
    "combined_low": Costs(Decimal(".10"), Decimal(0), Decimal(0)),
    "combined_high": Costs(Decimal(".01"), Decimal(2), Decimal(".50")),
}

TRANSFERS = {
    "base": DEFAULT_THRESHOLDS,
    "topup_16": Thresholds(topup=Decimal(".16")),
    "topup_14": Thresholds(topup=Decimal(".14")),
    "withdraw_29": Thresholds(withdraw=Decimal("2.9")),
    "withdraw_31": Thresholds(withdraw=Decimal("3.1")),
    "no_topup": Thresholds(topup=None),
    "no_withdraw": Thresholds(withdraw=None),
    "neither": Thresholds(None, None),
    **{
        f"grid_{low}_{high}": Thresholds(Decimal(low) / 100, Decimal(high))
        for low in (10, 15, 20)
        for high in (2, 3, 4)
        if (low, high) != (15, 3)
    },
}


def attach(tape: Tape, data: dict, start: int, end: int) -> None:
    """Reject unaligned windows, negative liquidity and future or stale quotes."""
    for stamp, (group, sent, levels) in data["flow"].items():
        ts = int(stamp)
        if (
            not start < group <= sent < sent + LATENCY_NS < ts <= end
            or ts % MINUTE
            or not levels
            or any(type(v) is not int or v < 0 for pair in levels.values() for v in pair)
            or any(len(pair) != 2 for pair in levels.values())
        ):
            raise ValueError(f"invalid trade window at {ts}")
        tape.flow[ts] = group, sent, levels
    for stamp, (received, width) in data["spread"].items():
        ts = int(stamp)
        if not start <= received < ts <= end or ts - received > 1000 * MS or width < 1:
            raise ValueError(f"invalid spread at {ts}")
        tape.spreads[ts] = received, width


def load_trial(target: Path, symbol: str) -> tuple[Tape, Settings]:
    """Verify the frozen development inputs before constructing independent paths."""
    run = json.loads((target / "freeze.json").read_bytes())
    path = Path(run["snapshot"]) / symbol
    meta = snapshot(path, symbol, diagnostic=True)
    if digest(path / "manifest.json") != run["symbols"][symbol]["digest"]:
        raise ValueError("changed market snapshot")
    tape = load_development(path, meta)
    settings, _, _ = calibration(tape, run["start"])
    if (
        json.loads(json.dumps(asdict(settings), default=str))
        != run["symbols"][symbol]["parameters"]
    ):
        raise ValueError("changed strategy calibration")
    first, end = run["warmup"], run["end"]
    tape.set_arrivals(run["books"][symbol], first, end)
    evidence = target / "evidence.json"
    if digest(evidence) != run["evidence"]:
        raise ValueError("changed execution evidence")
    attach(tape, json.loads(evidence.read_bytes())["symbols"][symbol], first, end)
    return tape, settings


def _batch(target: Path, symbol: str, jobs: list[tuple[int, str]]) -> None:
    run = json.loads((target / "freeze.json").read_bytes())
    first, end = run["warmup"], run["end"]
    tape, settings = load_trial(target, symbol)
    for capital, name in jobs:
        key = f"{symbol}-{capital}-{name}"
        limits = TRANSFERS.get(name, DEFAULT_THRESHOLDS)
        tape.costs = CASES["enriched" if name in TRANSFERS else name]
        result = replay(
            tape, settings, Decimal(capital), first, end, diagnostic=True, thresholds=limits
        )
        persist(target / key, result, Decimal(capital), first, end)
        print(key, flush=True)


def plan(baseline: Path, evidence: dict) -> dict:
    """Bind to the previous diagnostic and use its market snapshot and entry quotes."""
    prior = json.loads((baseline / "run.json").read_bytes())
    frozen = baseline / "freeze.json"
    if (
        prior["status"] != "diagnostic"
        or prior["diagnostic"] is not True
        or prior["oos_started"] is not False
        or prior["warmup"] != prior["start"] + 90 * DAY
        or prior["end"] != prior["split"]
        or prior["end"] != prior["start"] + 335 * DAY
        or prior["run_id"] != evidence["baseline"]
        or evidence["start"] != prior["warmup"]
        or evidence["end"] != prior["end"]
        or digest(frozen) != prior["freeze"]
    ):
        raise ValueError("expected matched development windows")
    previous = json.loads(frozen.read_bytes())
    if previous["symbols"].keys() != evidence["symbols"].keys():
        raise ValueError("different symbols")
    return {
        **{k: prior[k] for k in ("snapshot", "start", "warmup", "end", "freeze")},
        "baseline": prior["run_id"],
        "symbols": previous["symbols"],
        "books": previous["assumptions"]["friction"]["arrival_books"],
        "cases": {k: v._asdict() for k, v in CASES.items()},
        "sources": {p.name: digest(p) for p in Path(__file__).parent.glob("*.py")},
    }


def main() -> None:
    """Keep every path independent and publish only a completely reconciled matrix."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("runs", type=Path)
    parser.add_argument(
        "--thresholds", action="store_true", help="vary settled transfers at enriched costs"
    )
    args = parser.parse_args()
    data = args.evidence.read_bytes()
    frozen = plan(args.baseline, json.loads(data))
    if args.thresholds:
        frozen["cases"] = {"enriched": CASES["enriched"]._asdict()}
        frozen["thresholds"] = {k: asdict(v) for k, v in TRANSFERS.items()}
        jobs = [(c, k) for k in TRANSFERS for c in (50000, 2000, 1000)]
        batches = 4
    else:
        jobs = [(50000, k) for k in CASES]
        jobs.extend((c, k) for c in (2000, 1000) for k in ("enriched", "combined_high"))
        batches = 2
    prefix = "thresholds-" if args.thresholds else "sensitivity-"
    target = args.runs / (prefix + uuid4().hex)
    target.mkdir(parents=True)
    print(target, flush=True)
    (target / "evidence.json").write_bytes(data)
    frozen.update(jobs=jobs, evidence=digest(target / "evidence.json"))
    save(target / "freeze.json", frozen)
    with ProcessPoolExecutor(
        max_workers=batches * len(frozen["symbols"]),
        mp_context=multiprocessing.get_context("spawn"),
    ) as pool:
        futures = [
            pool.submit(_batch, target, symbol, jobs[i::batches])
            for symbol in frozen["symbols"]
            for i in range(batches)
        ]
        for future in futures:
            future.result()
    results = {
        p.parent.name: json.loads(p.read_bytes())["development"]
        for p in target.glob("*/metrics.json")
    }
    save(
        target / "results.json",
        {
            "status": "diagnostic",
            "oos_started": False,
            "paths": results,
            "freeze": digest(target / "freeze.json"),
        },
    )


if __name__ == "__main__":
    main()
