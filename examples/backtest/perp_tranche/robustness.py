"""Freeze ex-post winner exclusions and replay from the start of development."""

import argparse
import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from .allocation import ADAPTIVE
from .allocation import CAPITALS
from .allocation import _verified
from .archive import digest
from .archive import save
from .audit import persist
from .market import DAY
from .replay import replay
from .risk import GRADED_CAPS
from .risk import Allocation
from .sensitivity import load_trial


POLICIES = (Allocation.GRADED_3.value, "drawdown", "adaptive")
COUNTS = (1, 3, 5)


def winners(trades: list[dict]) -> list[int]:
    """Rank closed groups once by net profit and break ties by earlier signal."""
    ranked = sorted(trades, key=lambda t: (-Decimal(t["net"]), t["group"]))
    return [t["group"] for t in ranked if Decimal(t["net"]) > 0][: max(COUNTS)]


def _batch(target: Path, symbol: str, capital: int) -> None:
    run = json.loads((target / "freeze.json").read_bytes())
    tape, settings = load_trial(target, symbol)
    first, end = run["warmup"], run["end"]
    amount = Decimal(capital)
    for count in COUNTS:
        for name in POLICIES:
            label = f"{symbol}-{capital}-{name}"
            excluded = frozenset(run["accounts"][label]["winners"][:count])
            key = f"{label}-drop{count}"
            adaptive = ADAPTIVE.get(name)
            result = replay(
                tape,
                settings,
                amount,
                first,
                end,
                diagnostic=True,
                allocation=Allocation.TOPUP if adaptive else Allocation.GRADED_3,
                adaptive=adaptive,
                excluded=excluded,
            )
            skipped = {e["ts"] for e in result.events if e.get("reason") == "excluded"}
            if skipped != excluded or any(
                e["kind"] in ("plan", "fill") and e["group"] in excluded for e in result.events
            ):
                raise ValueError(f"unreconciled exclusions in {key}")
            persist(target / key, result, amount, first, end)
            print(key, flush=True)


def main() -> None:
    """Use the preceding dynamic study's frozen inputs and reconciled base accounts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path)
    parser.add_argument("runs", type=Path)
    args = parser.parse_args()
    old = _verified(args.study)
    evidence = args.study / "evidence.json"
    if (
        old["warmup"] != old["start"] + 90 * DAY
        or old["end"] != old["warmup"] + 245 * DAY
        or digest(evidence) != old["evidence"]
        or Decimal(old["risk_caps"][POLICIES[0]]) != GRADED_CAPS[Allocation.GRADED_3]
        or any(
            old["adaptive"][k] != json.loads(json.dumps(asdict(ADAPTIVE[k]), default=str))
            for k in POLICIES[1:]
        )
    ):
        raise ValueError("expected matched dynamic development study")
    refs = json.loads((args.study / "results.json").read_bytes())["paths"]
    jobs = [(s, c) for s in old["symbols"] for c in CAPITALS]
    accounts = {}
    for symbol, capital in jobs:
        for name in POLICIES:
            label = f"{symbol}-{capital}-{name}"
            key = label + "-base"
            path = args.study / key / "metrics.json"
            data = json.loads(path.read_bytes())
            m = data["development"]
            groups = winners(m["trades"])
            if (
                refs[key] != key
                or list(data) != ["development"]
                or Decimal(m["difference"])
                or m["start"] != old["warmup"]
                or m["end"] != old["end"]
                or Decimal(m["initial"]) != capital
                or len(set(groups)) != max(COUNTS)
            ):
                raise ValueError(f"invalid reference account {label}")
            accounts[label] = {"winners": groups, "metrics": digest(path)}
    target = args.runs / ("robustness-" + uuid4().hex)
    target.mkdir(parents=True)
    print(target, flush=True)
    (target / "evidence.json").write_bytes(evidence.read_bytes())
    frozen = {
        k: old[k]
        for k in ("start", "warmup", "end", "snapshot", "symbols", "books", "cases", "evidence")
    }
    frozen.update(
        study=args.study.name,
        parent_sha256=digest(args.study / "freeze.json"),
        accounts=accounts,
        counts=COUNTS,
        sources={p.name: digest(p) for p in Path(__file__).parent.glob("*.py")},
    )
    save(target / "freeze.json", frozen)
    with ProcessPoolExecutor(
        max_workers=6, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        tasks = [pool.submit(_batch, target, s, c) for s, c in jobs]
        for task in tasks:
            task.result()
    save(
        target / "results.json",
        {
            "status": "diagnostic",
            "oos_started": False,
            "freeze": digest(target / "freeze.json"),
            "paths": {p.parent.name: digest(p) for p in target.glob("*/metrics.json")},
        },
    )


if __name__ == "__main__":
    main()
