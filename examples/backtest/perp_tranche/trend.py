"""Replay trailing-return filters against the frozen, development-only robustness study."""

import argparse
import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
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
from .market import HOUR
from .replay import replay
from .risk import Allocation
from .robustness import winners
from .sensitivity import load_trial


FILTERS = {"move5": (5, False), "aligned5": (5, True), "move3": (3, False), "move10": (10, False)}
POLICIES = (Allocation.GRADED_3.value, "adaptive")


def rejected(
    signals: dict[int, int], closes: dict[int, Decimal], threshold: int, directional: bool
) -> frozenset[int]:
    """Compare the confirmation close with the close exactly 30 days earlier."""
    blocked = set()
    for ts, side in signals.items():
        reference = closes[ts - 30 * DAY]
        move = closes[ts] - reference
        strength = side * move if directional else abs(move)
        if 100 * strength < threshold * reference:
            blocked.add(ts)
    return frozenset(blocked)


def _batch(target: Path, symbol: str, capital: int) -> None:
    run = json.loads((target / "freeze.json").read_bytes())
    tape, settings = load_trial(target, symbol)
    first, end = run["warmup"], run["end"]
    closes = {b.ts_init: b.close.as_decimal() for b in tape.bars[HOUR]}
    amount = Decimal(capital)
    base = target.parent / run["study"] / f"{symbol}-{capital}-{POLICIES[0]}-base"
    events = map(json.loads, (base / "events.jsonl").read_text().splitlines())
    # Include every raw confirmation, even if a position blocked it in the baseline.
    signals = [(e["ts"], e["side"]) for e in events if e["kind"] == "signal"]
    if len(dict(signals)) != len(signals):
        raise ValueError("expected unique confirmation times")
    for name, (threshold, directional) in FILTERS.items():
        blocked = rejected(dict(signals), closes, threshold, directional)
        for policy in POLICIES:
            adaptive = ADAPTIVE.get(policy)
            key = f"{symbol}-{capital}-{policy}-{name}"
            excluded = blocked
            for suffix in ("", "-drop3") if threshold == 5 else ("",):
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
                raw = [(e["ts"], e["side"]) for e in result.events if e["kind"] == "signal"]
                skipped = {e["ts"] for e in result.events if e.get("reason") == "excluded"}
                if (
                    raw != signals
                    or skipped != excluded
                    or any(
                        e["kind"] in ("plan", "fill") and e["group"] in excluded
                        for e in result.events
                    )
                ):
                    raise ValueError(f"unreconciled filter in {key}{suffix}")
                data = persist(target / (key + suffix), result, amount, first, end)
                print(key + suffix, flush=True)
                if threshold == 5 and not suffix:
                    best = winners(data["development"]["trades"])[:3]
                    if len(best) != 3:
                        raise ValueError(f"fewer than three winners in {key}")
                    excluded = blocked.union(best)
                del result


def main() -> None:
    """Freeze paired inputs and replay each account from the start of development."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    args = parser.parse_args()
    prior = args.reference
    old = _verified(prior)
    study = prior.parent / old["study"]
    _verified(study)
    evidence = prior / "evidence.json"
    if (
        old["warmup"] != old["start"] + 90 * DAY
        or old["end"] != old["warmup"] + 245 * DAY
        or digest(study / "freeze.json") != old["parent_sha256"]
        or digest(evidence) != old["evidence"]
        or any(digest(Path(__file__).with_name(k)) != v for k, v in old["sources"].items())
    ):
        raise ValueError("expected matched development inputs and strategy")
    target = prior.parent / ("trend-" + uuid4().hex)
    target.mkdir()
    print(target, flush=True)
    (target / "evidence.json").write_bytes(evidence.read_bytes())
    save(
        target / "freeze.json",
        dict(
            old,
            reference=prior.name,
            reference_sha256=digest(prior / "freeze.json"),
            filters=FILTERS,
            policies=POLICIES,
            sources={**old["sources"], "trend.py": digest(Path(__file__))},
        ),
    )
    with ProcessPoolExecutor(
        max_workers=6, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        tasks = [pool.submit(_batch, target, s, c) for s in old["symbols"] for c in CAPITALS]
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
