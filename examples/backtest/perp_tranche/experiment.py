"""Freeze development choices before accessing out-of-sample market data."""

import json
import multiprocessing
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from .archive import digest
from .audit import persist
from .catalog import candle
from .catalog import snapshot
from .download import SYMBOLS
from .download import save
from .market import DAY
from .market import HOUR
from .replay import Tape
from .replay import calibration
from .replay import load_development
from .replay import replay
from .signals import Settings


def register(folder: Path, start: int, identifier: str) -> None:
    with (folder / f"oos-{start}.lock").open("x", encoding="utf-8") as file:
        file.write(identifier)


def controls(base: Settings) -> dict[str, Settings]:
    return {
        "parts10": replace(base, parts=10),
        "take025": replace(base, take=Decimal(".025")),
        "take050": replace(base, take=Decimal(".05")),
        "no_wick": replace(base, wick_filter=False),
        "no_funding_filter": replace(base, funding_filter=False),
        "fixed_rate": replace(base, fixed_rate=Decimal(".00001")),
        "stress": replace(base, taker=Decimal(".0005"), impact=Decimal(".0002")),
    }


def execute(
    target: Path,
    plan: tuple[str, int, str, Settings],
    start: int,
    tape: Tape,
    diagnostic: bool,
    unlock: Callable[[], None] | None = None,
) -> dict:
    symbol, capital, name, settings = plan
    phase = f"{symbol}-{capital}-{name}"
    print(phase, flush=True)
    warmup = start + 90 * DAY
    stop = start + (455 if unlock else 335) * DAY
    options: dict = {
        "tape": tape,
        "capital": Decimal(capital),
        "settings": settings,
        "warmup": warmup,
        "stop": stop,
        "diagnostic": diagnostic,
        "stop_first": name == "stop_first",
    }
    prefix = None
    if name in ("adaptive", "stop_first"):
        prefix = replay(**options, until=start + 150 * DAY)
    data = replay(**options, prefix=prefix, before_oos=unlock)
    persist(target / phase, data, Decimal(capital), warmup, stop)
    return {
        "id": phase,
        "symbol": symbol,
        "capital": capital,
        "path": name,
        "prefix_events": len(prefix.events) if prefix else None,
    }


def development_path(
    folder: Path, target: Path, plan: tuple[str, int, str, Settings], diagnostic: bool
) -> dict:
    path = folder / plan[0]
    meta = snapshot(path, plan[0], diagnostic)
    return execute(target, plan, meta["start"], load_development(path, meta), diagnostic)


def run(
    folder: Path,
    target: Path,
    diagnostic: bool,
    validation: Path | None,
    config: dict,
    version: dict,
) -> None:
    import plotly

    from .report import report

    target.mkdir(parents=True)
    manifest: dict = dict(
        **version,
        plotly=plotly.__version__,
        run_id=target.name,
        status="preparing",
        snapshot=str(folder),
        diagnostic=diagnostic,
        config=config,
        paths=[],
        oos_started=False,
    )
    phase = "preflight"
    try:
        required: dict = {
            "symbols": list(SYMBOLS),
            "capitals": [50000, 2000, 1000],
            "controls": True,
        }
        if (
            (not diagnostic and config != required)
            or set(config) != set(required)
            or not isinstance(config["controls"], bool)
        ):
            raise ValueError("invalid experiment configuration")
        for key in ("symbols", "capitals"):
            if (
                not config[key]
                or not set(config[key]).issubset(required[key])
                or len(config[key]) != len(set(config[key]))
            ):
                raise ValueError(f"invalid {key}")
        if not diagnostic:
            if validation is None:
                raise ValueError("formal replay requires validation.json")
            evidence = json.loads(validation.read_bytes())
            if (
                evidence["status"] != "passed"
                or not evidence["cases"]
                or not all(c["passed"] for c in evidence["cases"])
                or any(evidence[k] != version[k] for k in ("engine", "sources", "lock"))
            ):
                raise ValueError("strategy validation missing or outdated")
            manifest["validation"] = digest(validation)
        inputs = {s: snapshot(folder / s, s, diagnostic) for s in config["symbols"]}
        starts = {m["start"] for m in inputs.values()}
        if len(starts) != 1:
            raise ValueError("mismatched snapshot windows")
        start = starts.pop()
        warmup, checkpoint, split, end = (start + d * DAY for d in (90, 150, 335, 455))
        manifest.update(
            start=start,
            warmup=warmup,
            checkpoint=checkpoint,
            split=split,
            end=split if diagnostic else end,
        )
        tape_by_symbol = {}
        plans = []
        frozen: dict = {
            "symbols": {},
            "assumptions": {
                "maker": "0.00014",
                "buffer": "0.985",
                "leverage": 15,
                "cap": 35,
                "maintenance": "0.005",
                "stop": "0.025",
                "latency_ns": 200000000,
                "cancel_hours": 2,
                "exit_hours": 24,
                "topup": "0.15",
                "withdraw": 3,
                "indicators": "EMA20 SMA seed, ATR14 Wilder, prior 20 volumes, wick floor one tick",
                "matching": "adaptive; stop-first reorders ambiguous active dual touches only, gaps preserved",
                "funding": "UTC 00/08/16, same-timestamp mark, exchange settlement",
                "quotes": "模拟盘口 if missing (one tick passive)"
                if diagnostic
                else "Binance Vision bookTicker",
            },
        }
        for symbol, meta in inputs.items():
            phase = f"{symbol} calibration"
            tape = load_development(folder / symbol, meta)
            tape_by_symbol[symbol] = tape
            settings, before, after = calibration(tape, start)
            frozen["symbols"][symbol] = {
                "before": before,
                "after": after,
                "parameters": asdict(settings),
                "digest": digest(folder / symbol / "manifest.json"),
                "rules": meta["rules"],
                "rules_source": meta["rules_source"],
                "counts": meta["counts"],
                "missing_bbo": len(meta["gaps"]),
                "substitutions": meta["substitutions"],
            }
            if config["controls"]:
                plans.extend((symbol, 50000, name, p) for name, p in controls(settings).items())
            plans.extend(
                (symbol, c, path, settings)
                for c in config["capitals"]
                for path in ("adaptive", "stop_first")
            )
        frozen["plans"] = [
            {"symbol": s, "capital": c, "path": p, "settings": asdict(settings)}
            for s, c, p, settings in plans
        ]
        frozen.update(
            {
                k: manifest[k]
                for k in (
                    "start",
                    "warmup",
                    "checkpoint",
                    "split",
                    "end",
                    "sources",
                    "lock",
                    "engine",
                )
            }
        )
        save(target / "freeze.json", frozen)
        manifest.update(status="running", freeze=digest(target / "freeze.json"))
        save(target / "run.json", manifest)

        def unlock() -> None:
            if not manifest["oos_started"]:
                register(target.parent, start, target.name)
                manifest.update(oos_started=True)
                save(target / "run.json", manifest)
            if tape.marks[-1].ts_init == split:
                tape.extend(folder / symbol, split, end)

        formal = []
        phase = "development"
        # Spawn independent interpreters so native trader state never crosses paths
        with ProcessPoolExecutor(
            max_workers=4, mp_context=multiprocessing.get_context("spawn")
        ) as pool:
            jobs = []
            for plan in plans:
                if not diagnostic and plan[2] in ("adaptive", "stop_first"):
                    formal.append(plan)
                else:
                    jobs.append(pool.submit(development_path, folder, target, plan, diagnostic))
            for job in jobs:
                manifest["paths"].append(job.result())
                save(target / "run.json", manifest)
        for plan in formal:
            symbol = plan[0]
            tape = tape_by_symbol[symbol]
            phase = f"{symbol}-{plan[1]}-{plan[2]}"
            manifest["paths"].append(execute(target, plan, start, tape, False, unlock))
            save(target / "run.json", manifest)
        phase = "report"
        for symbol, tape in tape_by_symbol.items():
            save(target / f"{symbol}.json", [candle(b) for b in tape.bars[HOUR]])
        manifest["status"] = "diagnostic" if diagnostic else "passed"
        save(target / "run.json", manifest)
        report(target)
    except Exception as e:
        manifest.update(status="failed", phase=phase, reason=str(e))
        save(target / "run.json", manifest)
        raise RuntimeError(f"{phase}: {e}") from e
