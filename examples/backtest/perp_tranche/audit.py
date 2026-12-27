"""Persist exact ledgers and attribute wealth changes independently of venue balances."""

import csv
import gzip
import json
from collections import Counter
from collections import defaultdict
from datetime import UTC
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from .archive import save
from .execution import Point
from .market import DAY
from .market import MINUTE


if TYPE_CHECKING:
    from .replay import Result


def ratio(n: int, d: int) -> Decimal | None:
    """Return no sample when the denominator is zero."""
    return Decimal(n) / d if d else None


def month(ts: int) -> str:
    """Attribute a minute ending at midnight to the preceding UTC minute."""
    return datetime.fromtimestamp((ts - 1) // 1_000_000_000, UTC).strftime("%Y-%m")


def _closed_trades(events: list[dict], start: int, end: int) -> list[dict]:
    net = defaultdict(lambda: Decimal(0))
    trades = []
    for event in events:
        ts = event["ts"]
        if ts > end:
            continue
        if event["kind"] == "funding":
            net[event["group"]] += event["amount"]
        elif event["kind"] == "fill":
            key = event["group"]
            net[key] += event["gross"] - event["fee"]
            if not event["net"]:
                pnl = net.pop(key)
                if ts > start:
                    trades.append(
                        {
                            "group": key,
                            "first": event["first"],
                            "close": ts,
                            "duration_ns": ts - event["first"],
                            "net": pnl,
                        }
                    )

    return trades


def summary(
    events: list[dict], points: list, start: int, end: int, initial: Decimal, floating: Decimal
) -> dict:
    """Attribute cash flows and drawdown over a left-open, right-closed interval."""
    peak = wealth = initial
    unrealized = floating
    drawdown = Decimal(0)
    monthly = {}
    current = ""
    base = initial
    for ts, account, reserve, withdrawn, unrealized_now, total in points:
        if not start < ts <= end:
            continue
        if account + reserve + withdrawn != total:
            raise ValueError(f"unbalanced wealth at {ts}")
        if ts % 86_400_000_000_000 == 60_000_000_000 or not current:
            key = month(ts)
            if current != key:
                current, base = key, wealth
        wealth, unrealized = total, unrealized_now
        peak = max(peak, wealth)
        drawdown = max(drawdown, (peak - wealth) / peak)
        monthly[current] = wealth / base - 1 if base else None

    period = [e for e in events if start < e["ts"] <= end]
    counts = Counter(e["kind"] for e in period)
    fills = [e for e in period if e["kind"] == "fill"]
    maker = sum((e["fee"] for e in fills if e["liquidity"] == "MAKER"), Decimal(0))
    taker = sum((e["fee"] for e in fills if e["liquidity"] == "TAKER"), Decimal(0))
    gross = sum((e["gross"] for e in fills), Decimal(0))
    funding = sum((e["amount"] for e in period if e["kind"] == "funding"), Decimal(0))
    trades = _closed_trades(events, start, end)
    rates = {}
    filled = {e["order"] for e in fills}
    earlier = {e["order"] for e in events if e["kind"] == "fill" and e["ts"] <= start}

    for i in range(1, 4):
        role = f"entry{i}"
        orders = {e["order"] for e in period if e["kind"] == "submit" and e["role"] == role}
        carried = {
            e["order"]
            for e in events
            if e["ts"] <= start and e["kind"] == "submit" and e["role"] == role
        } & filled

        rates[i] = {
            "submitted": len(orders),
            "filled": len(orders & filled),
            "rate": ratio(len(orders & filled), len(orders)),
            "carried_filled": len(carried),
            "carried_first_filled": len(carried - earlier),
        }
    plans = [e for e in period if e["kind"] == "plan"]
    missed = sum(not e["filled"] for e in period if e["kind"] == "group_end")
    return dict(
        start=start,
        end=end,
        initial=initial,
        wealth=wealth,
        drawdown=drawdown,
        monthly=monthly,
        gross=gross,
        maker=maker,
        taker=taker,
        funding=funding,
        floating=unrealized,
        initial_floating=floating,
        difference=wealth - initial - (gross + unrealized - floating - maker - taker + funding),
        trades=trades,
        closed=len(trades),
        cross_boundary=sum(t["first"] <= start for t in trades),
        win_rate=ratio(sum(t["net"] > 0 for t in trades), len(trades)),
        legs=rates,
        splits=Counter(p["legs"] for p in plans),
        rounding_loss=sum((p["loss"] for p in plans), Decimal(0)),
        miss_rate=ratio(missed, counts["group_end"]),
        missed=missed,
        liquidations=sum(e["role"] == "liquidation" for e in fills),
        unexpected_taker=sum(e.get("unexpected_taker", False) for e in fills),
        consumed=counts["topup"] + counts["exhausted"] + counts["transfer_failed"],
        topup=sum((e["amount"] for e in period if e["kind"] == "topup"), Decimal(0)),
        withdrawn=sum((-e["amount"] for e in period if e["kind"] == "withdraw"), Decimal(0)),
        counts=counts,
        **{"return": wealth / initial - 1},
    )


def persist(path: Path, run: "Result", capital: Decimal, warmup: int, end: int) -> dict:
    """Write the business trace and require an exactly balanced minute ledger."""
    path.mkdir()
    with (path / "events.jsonl").open("w", encoding="utf-8") as file:
        for index, event in enumerate(run.events):
            print(
                json.dumps(dict(sequence=index, **event), default=str, ensure_ascii=False),
                file=file,
            )
    with gzip.open(
        path / "wealth.csv.gz", "wt", encoding="utf-8", newline="", compresslevel=1
    ) as file:
        writer = csv.writer(file)
        writer.writerow(Point._fields)
        writer.writerows(run.points)
    save(path / "terminal.json", run.terminal)
    for expected, point in zip(range(warmup + MINUTE, end + 1, MINUTE), run.points, strict=True):
        if point.ts != expected:
            raise ValueError(f"{path.name} missing minute {expected}")
    split = warmup + 245 * DAY
    dev = summary(run.events, run.points, warmup, split, capital, Decimal(0))
    sections = {"development": dev}
    if end > split:
        sections["oos"] = summary(
            run.events, run.points, split, end, dev["wealth"], dev["floating"]
        )
    save(path / "metrics.json", sections)
    for name, result in sections.items():
        if result["difference"] or result["counts"]["transfer_failed"]:
            raise ValueError(f"{path.name} {name} reconciliation failed {result['difference']}")
    return sections
