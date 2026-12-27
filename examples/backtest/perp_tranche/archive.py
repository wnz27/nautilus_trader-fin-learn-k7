"""Fetch integrity-checked Binance USDT perpetual archives."""

import csv
import hashlib
import io
import json
import re
import shutil
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import date
from datetime import timedelta
from pathlib import Path
from pathlib import PurePosixPath
from urllib.parse import urlparse
from zipfile import ZipFile


STREAMS = ("klines", "markPriceKlines")
VISION = "https://data.binance.vision/data/futures/um"


def digest(path: Path) -> str:
    """Compute the SHA-256 of a file without loading it into memory."""
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def fetch(url: str, target: Path) -> None:
    """Replace the destination only after receiving a complete HTTPS response."""
    if urlparse(url).scheme != "https":
        raise ValueError("only public HTTPS archives are supported")
    temporary = target.with_suffix(target.suffix + ".part")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=45) as response, temporary.open("wb") as file:  # noqa: S310 - HTTPS checked above
                shutil.copyfileobj(response, file)
        except OSError as e:
            if attempt == 2 or (isinstance(e, urllib.error.HTTPError) and e.code in {404, 451}):
                raise
            time.sleep(attempt + 1)
        else:
            temporary.replace(target)
            return


def _parse_checksum(path: Path, name: str) -> str | None:
    fields = path.read_bytes().split()

    if (
        len(fields) != 2
        or not re.fullmatch(rb"[0-9a-fA-F]{64}", fields[0])
        or fields[1].removeprefix(b"*") != name.encode("ascii")
    ):
        return None
    return fields[0].decode("ascii").lower()


def checksum(root: Path, url: str) -> tuple[Path, str]:
    """Resolve the cached path and expected digest for one archive."""
    parts = PurePosixPath(urlparse(url).path)
    root.mkdir(parents=True, exist_ok=True)
    name = parts.name
    checksum = root / (name + ".CHECKSUM")
    if checksum.exists() and (expected := _parse_checksum(checksum, name)):
        return root / name, expected

    pending = root / (name + ".CHECKSUM.pending")
    fetch(url + ".CHECKSUM", pending)
    expected = _parse_checksum(pending, name)
    if expected is None:
        pending.unlink()
        raise ValueError(f"invalid checksum for {url}")
    pending.replace(checksum)
    return root / name, expected


def archive(root: Path, url: str) -> Path:
    """Reuse verified bytes or retrieve and validate a replacement."""
    path, expected = checksum(root, url)
    if not path.exists() or digest(path) != expected:
        fetch(url, path)
        if digest(path) != expected:
            raise ValueError(f"checksum mismatch for {url}")
    return path


def rows(path: Path) -> Iterator[list[str]]:
    """Read the expected CSV member, allowing a single heading row."""
    with ZipFile(path) as z:
        if z.namelist() != [path.with_suffix(".csv").name]:
            raise ValueError(f"unexpected contract or filename in {path}")
        with z.open(z.namelist()[0]) as file:
            for index, row in enumerate(csv.reader(io.TextIOWrapper(file, encoding="utf-8-sig"))):
                if index or row[0].isdigit():
                    yield row


def next_month(start: date) -> date:
    """Return the first UTC date of the next month."""
    return (start.replace(day=28) + timedelta(days=4)).replace(day=1)


def periods(start: date, end: date) -> Iterator[tuple[str, str]]:
    """Partition a half-open date range into complete months and boundary days."""
    while start < end:
        following = next_month(start)
        if start.day == 1 and following <= end:
            yield "monthly", start.strftime("%Y-%m")
            start = following
        else:
            yield "daily", start.isoformat()
            start += timedelta(days=1)


def source(symbol: str, kind: str, frequency: str, period: str) -> str:
    """Construct the Binance Vision archive URL for one period."""
    base = f"{VISION}/{frequency}/{kind}/{symbol}"
    if kind in {"klines", "markPriceKlines"}:
        return f"{base}/1m/{symbol}-1m-{period}.zip"
    return f"{base}/{symbol}-{kind}-{period}.zip"


def download(root: Path, url: str) -> Path:
    """Keep mark and trade archives with identical basenames in separate directories."""
    folder = root / PurePosixPath(urlparse(url).path).relative_to("/data/futures/um").parts[1]
    return archive(folder, url)


def save(path: Path, value: object) -> None:
    """Serialize audit data without converting decimals to floats."""
    path.write_text(json.dumps(value, default=str, ensure_ascii=False, indent=2), encoding="utf-8")
