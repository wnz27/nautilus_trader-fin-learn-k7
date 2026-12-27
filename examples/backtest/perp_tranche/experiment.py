"""Freeze development choices before accessing out-of-sample market data."""

import json
import multiprocessing
import os
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import as_completed
from dataclasses import asdict
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from threading import BrokenBarrierError
from typing import NamedTuple

from .archive import digest
from .archive import save
from .audit import persist
from .catalog import candle
from .catalog import snapshot
from .download import SYMBOLS
from .market import DAY
from .market import HOUR
from .replay import IMPACT_SCALE
from .replay import PARTICIPATION
from .replay import Tape
from .replay import calibration
from .replay import load_development
from .replay import replay
from .risk import BUFFER
from .risk import CAP
from .risk import LATENCY_NS
from .risk import LEVERAGE
from .risk import MAINTENANCE
from .risk import MAKER
from .risk import STOP
from .signals import Settings


class Plan(NamedTuple):
    """One independently funded run with frozen settings."""

    symbol: str
    capital: int
    path: str
    settings: Settings


def register(folder: Path, start: int, identifier: str) -> None:
    """Reserve a window across output roots, honoring old per-output reservations."""
    root = os.getenv("NAUTILUS_PATH")
    research = Path(root) if root else Path.home() / "local_data" / "zk_n_data"
    registry = research / "runs" / "perp"
    name = f"oos-{start}.lock"
    if (folder / name).exists():
        raise FileExistsError(f"window already reserved at {folder / name}")
    registry.mkdir(parents=True, exist_ok=True)
    with (registry / name).open("x", encoding="utf-8") as file:
        file.write(identifier)


def controls(base: Settings) -> dict[str, Settings]:
    """Change one baseline assumption per development comparison."""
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
    plan: Plan,
    start: int,
    tape: Tape,
    diagnostic: bool,
    unlock: Callable[[], None] | None = None,
) -> dict:
    """Compare the independent prefix before persisting a single path."""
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
    if prefix:
        save(
            target / phase / "prefix.json",
            {
                "checkpoint": start + 150 * DAY,
                "events": len(prefix.events),
                "minutes": len(prefix.points),
                "terminal": prefix.terminal,
                "matched": True,
            },
        )
    return {
        "id": phase,
        "symbol": symbol,
        "capital": capital,
        "path": name,
        "prefix_events": len(prefix.events) if prefix else None,
    }


def development_path(
    folder: Path, target: Path, plan: Plan, diagnostic: bool, books: dict | None
) -> dict:
    """Load the frozen development data in a fresh worker."""
    path = folder / plan.symbol
    meta = snapshot(path, plan.symbol, diagnostic)
    tape = load_development(path, meta)
    if books is not None:
        tape.set_arrivals(books, meta["start"] + 90 * DAY, meta["start"] + 335 * DAY)
    return execute(target, plan, meta["start"], tape, diagnostic)


def preflight(folder: Path, validation: Path | None, manifest: dict) -> dict:
    """Check strategy evidence, experiment coverage and the common data window."""
    config = manifest["config"]
    diagnostic = manifest["diagnostic"]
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
            or any(evidence[k] != manifest[k] for k in ("engine", "sources", "lock"))
        ):
            raise ValueError("strategy validation missing or outdated")
        manifest["validation"] = digest(validation)
    inputs = {s: snapshot(folder / s, s, diagnostic) for s in config["symbols"]}
    starts = {m["start"] for m in inputs.values()}
    if len(starts) != 1:
        raise ValueError("mismatched snapshot windows")
    return inputs


def formal_paths(
    target: Path, plans: list[Plan], start: int, tapes: dict[str, Tape], unlock: Callable[[], None]
) -> list[dict]:
    """Hold all engines at T335 until every T150 comparison has passed."""
    gate = Barrier(len(plans), action=unlock)

    def wait_at_split() -> None:
        gate.wait()

    def run_path(plan: Plan) -> dict:
        try:
            return execute(target, plan, start, tapes[plan.symbol], False, wait_at_split)
        except BrokenBarrierError:
            error: Exception = BrokenBarrierError()
        except Exception as e:  # noqa: BLE001 - retain native traceback only in its owning thread
            gate.abort()
            error = RuntimeError(f"{plan.symbol}-{plan.capital}-{plan.path}: {e}")

        # Raise outside the handler so the future cannot retain the native replay traceback
        raise error

    paths = {}
    with ThreadPoolExecutor(max_workers=len(plans)) as pool:
        jobs = {pool.submit(run_path, plan): plan for plan in plans}
        try:
            for job in as_completed(jobs):
                try:
                    paths[jobs[job]] = job.result()
                except BrokenBarrierError:
                    continue
        finally:
            gate.abort()
    return [paths[p] for p in plans]


def _development(
    folder: Path,
    target: Path,
    plans: list[Plan],
    diagnostic: bool,
    manifest: dict,
    books: dict | None,
) -> list[Plan]:
    formal = []
    # Spawn independent interpreters so native trader state never crosses paths
    with ProcessPoolExecutor(
        max_workers=4, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        jobs = []
        for plan in plans:
            if not diagnostic and plan.path in ("adaptive", "stop_first"):
                formal.append(plan)
            else:
                rows = books[plan.symbol] if books is not None else None
                jobs.append(pool.submit(development_path, folder, target, plan, diagnostic, rows))
        for job in jobs:
            manifest["paths"].append(job.result())
            save(target / "run.json", manifest)
    return formal


def _friction(
    friction: Path | None, config: dict, diagnostic: bool, assumptions: dict
) -> dict | None:
    if friction is not None and not diagnostic:
        raise ValueError("--friction requires --diagnostic")
    books = None
    if friction is not None:
        raw = friction.read_bytes()
        books = json.loads(raw)
        if books.keys() != set(config["symbols"]):
            raise ValueError("arrival book symbols differ from experiment")
        assumptions["friction"] = {
            "sha256": sha256(raw).hexdigest(),
            "arrival_books": books,
            "post_only": "last received before submission + latency, flat venue only",
            "passive": "five percent shared per minute, trade through or exhaust displayed queue",
            "participation": PARTICIPATION,
            "impact_scale": IMPACT_SCALE,
            "market": "half entry spread (one tick fallback) + scale * prior range * sqrt(size / prior volume)",
        }
    return books


def run(
    folder: Path,
    target: Path,
    diagnostic: bool,
    validation: Path | None,
    config: dict,
    version: dict,
    friction: Path | None = None,
) -> None:
    """Freeze the plan and publish status, evidence and an offline report."""
    import plotly  # noqa: PLC0415 - required before starting C

    from .report import publish  # noqa: PLC0415 - visualization is optional for A and B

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
        inputs = preflight(folder, validation, manifest)
        start = next(iter(inputs.values()))["start"]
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
                "maker": MAKER,
                "buffer": BUFFER,
                "leverage": LEVERAGE,
                "cap": CAP,
                "maintenance": MAINTENANCE,
                "stop": STOP,
                "latency_ns": LATENCY_NS,
                "cancel_hours": 2,
                "exit_hours": 24,
                "topup": "0.15",
                "withdraw": 3,
                "indicators": "EMA20 SMA seed, ATR14 Wilder, prior 20 volumes, wick floor one tick",
                "matching": "adaptive; stop-first reorders ambiguous active dual touches only, gaps preserved",
                "funding": "UTC 00/08/16, same-timestamp mark, exchange settlement",
                "funding_visibility": "filter after raw millisecond ends, no substituted observations",
                "holding": "timeout submitted 24h from first fill, overtime measured at actual fill",
                "periods": "closed at right, trades counted at final exit, PnL attributed when realized",
                "impact": "adverse 2bp on taker exits in stress, rounded away from the mid",
                "rules_scope": "one snapshot for the entire window",
                "quotes": "模拟盘口 if missing (one tick passive)"
                if diagnostic
                else "Binance Vision bookTicker",
            },
        }
        books = _friction(friction, config, diagnostic, frozen["assumptions"])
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
                plans.extend(Plan(symbol, 50000, name, p) for name, p in controls(settings).items())
            plans.extend(
                Plan(symbol, c, path, settings)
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

        phase = "development"
        formal = _development(folder, target, plans, diagnostic, manifest, books)
        if formal:
            phase = "formal replay"

            def unlock() -> None:
                register(target.parent, start, target.name)
                manifest.update(oos_started=True)
                save(target / "run.json", manifest)
                for name, history in tape_by_symbol.items():
                    history.extend(folder / name, split, end, inputs[name])

            manifest["paths"].extend(formal_paths(target, formal, start, tape_by_symbol, unlock))
            save(target / "run.json", manifest)
        phase = "report"
        for symbol, tape in tape_by_symbol.items():
            save(target / f"{symbol}.json", [candle(b) for b in tape.bars[HOUR]])
    except Exception as e:
        manifest.update(status="failed", phase=phase, reason=str(e))
        save(target / "run.json", manifest)
        raise RuntimeError(f"{phase}: {e}") from e

    publish(target, manifest)
