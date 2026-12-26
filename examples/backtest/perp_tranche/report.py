"""Rebuild the offline report solely from frozen outputs."""

import csv
import gzip
import json
from decimal import Decimal
from pathlib import Path

from .market import HOUR


def curve(path: Path, split: int, capital: int) -> list:
    peak = Decimal(capital)
    data = []
    with gzip.open(path / "wealth.csv.gz", "rt", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            ts = int(row["ts"])
            wealth = Decimal(row["wealth"])
            peak = max(peak, wealth)
            point = [
                ts // 1_000_000,
                row["wealth"],
                str((wealth / peak - 1) * 100),
                row["account"],
                row["reserve"],
                row["withdrawn"],
            ]
            if ts % HOUR == 0:
                data.append(point)
            if ts == split:
                peak = wealth
        if not data or data[-1] != point:
            data.append(point)
    return data


def report(folder: Path) -> Path:
    from plotly.offline import get_plotlyjs

    run = json.loads((folder / "run.json").read_bytes())
    if run["status"] not in ("passed", "diagnostic"):
        raise ValueError("incomplete run")
    frozen = json.loads((folder / "freeze.json").read_bytes())
    bars = {s: json.loads((folder / f"{s}.json").read_bytes()) for s in frozen["symbols"]}
    for item in run["paths"]:
        path = folder / item["id"]
        events = []
        for line in (path / "events.jsonl").read_text(encoding="utf-8").splitlines():
            event = json.loads(line, parse_int=str)
            if event["kind"] in {
                "fill",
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
            curve=curve(path, run["split"], item["capital"]),
            events=events,
            metrics=json.loads((path / "metrics.json").read_bytes()),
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
    output.write_text(html, encoding="utf-8")
    return output
