"""Recover displayed size just before order arrival from audited development quotes."""

import argparse
import gzip
import json
from datetime import UTC
from datetime import datetime
from decimal import Decimal
from itertools import groupby
from itertools import pairwise
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .archive import digest
from .archive import save
from .market import DAY
from .market import HOUR
from .market import MS
from .risk import LATENCY_NS


_SECOND = 1000 * MS
Book = tuple[int, str, str, str, str]


def _checked(path: Path, expected: str) -> Path:
    if digest(path) != expected:
        raise ValueError(f"checksum mismatch for {path}")
    return path


def _native(path: Path, symbol: str, hour: int, limit: int, trace: list[dict]) -> Book:
    prefix = datetime.fromtimestamp(hour // _SECOND, UTC).strftime("%Y-%m-%dT%H:00:")
    seen: list[dict] = []
    book = None
    with gzip.open(path, "rt") as stream:
        for line, raw in enumerate(stream, 1):
            stamp, message = raw.split(" ", 1)
            if not stamp.startswith(prefix) or not stamp.endswith("Z"):
                raise ValueError(f"unexpected receipt time {stamp}")
            seconds, fraction = stamp[len(prefix) : -1].split(".")
            if not fraction.isdecimal() or len(fraction) > 9 or not 0 <= int(seconds) < 60:
                raise ValueError(f"invalid receipt time {stamp}")
            received = hour + int(seconds) * _SECOND + int(fraction.ljust(9, "0"))
            if received >= limit:
                break
            data = json.loads(message)["data"]
            if received <= hour or data["s"] != symbol:
                continue
            if (
                data["e"] != "bookTicker"
                or not data["T"] <= data["E"] <= received // MS
                or (seen and (received < seen[-1]["received"] or data["u"] <= seen[-1]["u"]))
            ):
                raise ValueError(f"invalid bookTicker at {received}")
            seen.append(
                {
                    "received": received,
                    "u": data["u"],
                    "event_ms": data["E"],
                    "bbo": [data["b"], data["a"]],
                    "line": line,
                }
            )
            book = received, data["b"], data["a"], data["B"], data["A"]
        else:
            raise ValueError(f"incomplete receipt window in {path}")
    if book is None or seen != trace:
        raise ValueError(f"unverified bookTicker sequence in {path}")
    return book


def _rows(path: Path, start: int, stop: int) -> list[dict]:
    with pa.input_stream(str(path), compression="zstd") as stream:
        data = pa.BufferReader(stream.read())
    filters = [("received_time", ">=", start), ("received_time", "<", stop)]
    return pq.read_table(data, filters=filters).to_pylist()


def _levels(
    rows: list[dict], symbol: str, tick: Decimal, expected: list[list[int]]
) -> dict[str, dict[Decimal, Decimal]]:
    """Reapply absolute level sizes once per unique, contiguous L2 update."""
    rows.sort(key=lambda r: r["received_time"])
    levels: dict[str, dict[Decimal, Decimal]] = {"bid": {}, "ask": {}}
    sequence = []
    updates = {}
    fields = (
        "prev_final_update_id",
        "first_update_id",
        "final_update_id",
        "event_time",
        "transaction_time",
    )
    for received, group in groupby(rows, key=lambda r: r["received_time"]):
        packet = list(group)
        header = tuple(packet[0][k] for k in fields)
        prev, first, final, event, transaction = header
        if not prev < first <= final or not transaction <= event <= received // MS:
            raise ValueError(f"invalid L2 packet at {received}")
        changes = {}
        for row in packet:
            price, qty = Decimal(row["price"]), Decimal(row["quantity"])
            side = row["side"]
            if (
                row["symbol"] != symbol
                or row["event_type"] != "update"
                or tuple(row[k] for k in fields) != header
                or not price.is_finite()
                or price <= 0
                or price % tick
                or not qty.is_finite()
                or qty < 0
                or side not in levels
            ):
                raise ValueError(f"invalid L2 update at {received}")
            if changes.setdefault((side, price), qty) != qty:
                raise ValueError(f"conflicting L2 size at {received}")
        content = header, changes, len(packet)
        if final in updates:
            if updates[final] != content:
                raise ValueError("conflicting duplicate L2 packet")
            continue
        updates[final] = content
        sequence.append([received, prev, first, final, len(packet)])
        for (side, price), qty in changes.items():
            levels[side][price] = qty
    if sequence != expected or any(a[3] != b[1] for a, b in pairwise(sequence)):
        raise ValueError("unverified L2 sequence")
    return levels


def _depth(
    root: Path,
    symbol: str,
    hour: int,
    limit: int,
    trace: list[dict],
    proof: dict,
    tick: Decimal,
) -> Book:
    def filename(start: int) -> str:
        stamp = datetime.fromtimestamp(start // _SECOND, UTC).strftime("%Y-%m-%d-%H")
        return f"{symbol}-{stamp}.parquet.zst"

    if proof["source"] != "raw/" + filename(hour):
        raise ValueError("wrong L2 source hour")
    rows = _rows(_checked(root / proof["source"], proof["sha"]), hour, limit)
    for prior in proof["context"]:
        if prior["file"] != "previous/" + filename(hour - HOUR):
            raise ValueError("wrong L2 context hour")
        rows.extend(
            _rows(
                _checked(root / prior["file"], prior["sha256"]),
                proof["history"][0][0],
                hour,
            )
        )
    expected = proof["history"] + [
        [p["received"], p["pu"], p["U"], p["u"], p["rows"]] for p in trace
    ]
    levels = _levels(rows, symbol, tick, expected)
    bid = max(p for p, q in levels["bid"].items() if q > 0)
    ask = min(p for p, q in levels["ask"].items() if q > 0)
    if not trace[-1]["bbo"] or [bid, ask] != list(map(Decimal, trace[-1]["bbo"])):
        raise ValueError("unverified L2 best prices")
    for i in range(1, int((ask - bid) / tick)):
        if any(side.get(bid + tick * i) != 0 for side in levels.values()):
            raise ValueError("unknown L2 level inside spread")
    return (
        trace[-1]["received"],
        str(bid),
        str(ask),
        str(levels["bid"][bid]),
        str(levels["ask"][ask]),
    )


def extract(root: Path, chains: dict) -> dict[str, dict[str, Book]]:
    """Read only the development hours certified by the mixed quote audit."""
    result: dict[str, dict[str, Book]] = {}
    manifests = {}
    for key, proof in chains.items():
        symbol, stamp = key.split("@")
        when = datetime.strptime(stamp, "%Y-%m-%dT%H:00:00Z").replace(tzinfo=UTC)
        if symbol not in ("BTCUSDT", "ETHUSDT"):
            raise ValueError(f"outside development scope: {key}")
        hour = int(when.timestamp()) * _SECOND
        if symbol not in manifests:
            path = root / "mixed" / symbol / "manifest.json"
            _checked(path, path.with_suffix(".sha256").read_text().strip())
            manifests[symbol] = json.loads(path.read_bytes())
        manifest = manifests[symbol]
        if not 90 * DAY < hour - manifest["start"] < 335 * DAY:
            raise ValueError(f"outside development scope: {key}")
        first, bid, ask, _ = manifest["quotes"][str(hour)]
        limit = first + LATENCY_NS
        if not hour < first < limit < hour + HOUR:
            raise ValueError(f"invalid receipt window for {key}")
        trace = [p for p in proof["trace"] if p["received"] < limit]
        if (
            not trace
            or trace[0]["received"] != first
            or list(map(Decimal, trace[0]["bbo"])) != [Decimal(bid), Decimal(ask)]
        ):
            raise ValueError(f"initial quote mismatch for {key}")
        tick = Decimal(manifest["rules"]["tick"])
        step = Decimal(manifest["rules"]["step"])
        if proof["data"] == "bookTicker" and proof["source"] == f"tardis/{stamp[:13]}.gz":
            path = _checked(root / proof["source"], proof["sha"])
            book = _native(path, symbol, hour, limit, trace)
        elif proof["data"] == "L2":
            book = _depth(root, symbol, hour, limit, trace, proof, tick)
        else:
            raise ValueError(f"unknown quote source for {key}")
        b, a, bq, aq = map(Decimal, book[1:])
        if not all(v.is_finite() and v > 0 for v in (b, a, bq, aq)) or (
            b >= a or b % tick or a % tick or bq % step or aq % step
        ):
            raise ValueError(f"invalid arrival price or size for {key}")
        result.setdefault(symbol, {})[str(hour)] = book
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("chains", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    save(args.output, extract(args.root, json.loads(args.chains.read_bytes())))
