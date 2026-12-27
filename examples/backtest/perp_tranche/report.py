"""Rebuild the offline report solely from frozen outputs."""

import csv
import gzip
import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from plotly.offline import get_plotlyjs

from .archive import digest
from .archive import save
from .market import HOUR
from .market import MINUTE


def curve(path: Path, split: int, capital: int, metrics: dict) -> list:
    """Validate the minute ledger and segment balances before sampling the hourly curve."""
    dev = metrics["development"]
    final = metrics.get("oos", dev)

    if (
        Decimal(dev["initial"]) != capital
        or dev["end"] != split
        or any(Decimal(m["difference"]) for m in metrics.values())
        or ("oos" in metrics and (final["start"] != split or final["initial"] != dev["wealth"]))
    ):
        raise ValueError(f"inconsistent wealth metrics in {path}")
    peak = Decimal(capital)
    ts = dev["start"]
    data = []
    with gzip.open(path / "wealth.csv.gz", "rt", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            ts += MINUTE
            wealth = Decimal(row["wealth"])
            total = Decimal(row["account"]) + Decimal(row["reserve"]) + Decimal(row["withdrawn"])
            if int(row["ts"]) != ts or total != wealth:
                raise ValueError(f"invalid wealth ledger in {path} at {ts}")
            peak = max(peak, wealth)

            if ts % HOUR == 0 or ts == final["end"]:
                data.append(
                    [
                        ts // 1_000_000,
                        row["wealth"],
                        str((wealth / peak - 1) * 100),
                        row["account"],
                        row["reserve"],
                        row["withdrawn"],
                    ]
                )

            if ts == split:
                if wealth != Decimal(dev["wealth"]):
                    raise ValueError(f"development wealth mismatch in {path}")
                peak = wealth

    if not data or ts != final["end"] or Decimal(data[-1][1]) != Decimal(final["wealth"]):
        raise ValueError(f"terminal wealth mismatch in {path}")
    return data


def _save_manifest(folder: Path, manifest: dict) -> None:
    with TemporaryDirectory(dir=folder) as tmp:
        staging = Path(tmp) / "run.json"
        save(staging, manifest)
        staging.replace(folder / "run.json")


def _artifacts(folder: Path, paths: list[dict]) -> dict[str, str]:
    files = {folder / f"{p['symbol']}.json" for p in paths}
    for item in paths:
        trial = folder / item["id"]
        for name in ("events.jsonl", "wealth.csv.gz", "metrics.json", "terminal.json"):
            files.add(trial / name)

        if item.get("prefix_events") is not None:
            files.add(trial / "prefix.json")
    return {p.relative_to(folder).as_posix(): digest(p) for p in sorted(files)}


def publish(folder: Path, manifest: dict) -> Path:
    """Checkpoint the settled replay before attempting to publish the report."""
    artifacts = _artifacts(folder, manifest["paths"])
    _save_manifest(folder, dict(manifest, status="reconciled", artifacts=artifacts))
    return report(folder)


def _read_manifest(folder: Path) -> dict:
    manifest = json.loads((folder / "run.json").read_bytes())
    if manifest["status"] not in ("reconciled", "passed", "diagnostic") or not manifest["paths"]:
        raise ValueError("incomplete run")

    if digest(folder / "freeze.json") != manifest["freeze"]:
        raise ValueError("changed freeze.json")

    if "artifacts" in manifest:
        expected = manifest["artifacts"]
        actual = _artifacts(folder, manifest["paths"])
        for name in expected.keys() | actual.keys():
            if expected.get(name) != actual.get(name):
                raise ValueError(f"changed report input {name}")
    return manifest


def report(folder: Path) -> Path:
    """Embed the price history, path summaries and execution evidence into one HTML file."""
    manifest = _read_manifest(folder)
    run: dict = dict(manifest, paths=[p.copy() for p in manifest["paths"]])
    run["status"] = "diagnostic" if run["diagnostic"] else "passed"
    run["paths"].sort(key=lambda p: p["path"] not in ("adaptive", "stop_first"))
    frozen = json.loads((folder / "freeze.json").read_bytes())
    bars = {s: json.loads((folder / f"{s}.json").read_bytes()) for s in frozen["symbols"]}
    for item in run["paths"]:
        path = folder / item["id"]
        metrics = json.loads((path / "metrics.json").read_bytes())
        end = metrics.get("oos", metrics["development"])["end"]
        events = []
        levels = []
        working: dict[str, dict] = {}

        for line in (path / "events.jsonl").read_text(encoding="utf-8").splitlines():
            event = json.loads(line, parse_int=str)
            if "level" in event:
                key = event["order"]
                previous = working.pop(key, None)
                if previous is not None:
                    previous["end"] = event["ts"]

                if event["level"] is not None:
                    working[key] = {
                        "order": key,
                        "role": event["role"],
                        "price": event["level"],
                        "start": event["ts"],
                        "end": str(end),
                    }

                    levels.append(working[key])

            if event["kind"] in {
                "fill",
                "quote",
                "arrival",
                "queue",
                "friction",
                "pulse",
                "withdraw",
                "topup",
                "funding",
                "protect",
                "dual",
                "exhausted",
            }:
                events.append(event)
        item.update(
            curve=curve(path, run["split"], item["capital"], metrics),
            events=events,
            levels=[e for e in levels if e["start"] != e["end"]],
            metrics=metrics,
            terminal=json.loads((path / "terminal.json").read_bytes()),
        )
    payload = json.dumps(
        {"run": run, "frozen": frozen, "bars": bars}, ensure_ascii=False, separators=(",", ":")
    )
    template = Path(__file__).with_name("report.html").read_text(encoding="utf-8")
    html = template.replace("__PLOTLY__", get_plotlyjs()).replace(
        "__DATA__", payload.replace("<", "\\u003c")
    )
    output = folder / "report.html"
    with TemporaryDirectory(dir=folder) as tmp:
        staging = Path(tmp) / "report.html"
        staging.write_text(html, encoding="utf-8")
        staging.replace(output)

    if manifest["status"] == "reconciled":
        _save_manifest(folder, dict(manifest, status=run["status"]))
    return output
