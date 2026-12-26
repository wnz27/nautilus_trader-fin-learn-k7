"""Fetch integrity-checked Binance USDT perpetual archives."""

import csv
import hashlib
import io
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


VISION = "https://data.binance.vision/data/futures/um"


def digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def fetch(url: str, target: Path) -> None:
    if urlparse(url).scheme != "https":
        raise ValueError("only public HTTPS archives are supported")
    temporary = target.with_suffix(target.suffix + ".part")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=45) as response, temporary.open("wb") as file:
                shutil.copyfileobj(response, file)
            temporary.replace(target)
            return
        except OSError as e:
            if attempt == 2 or (isinstance(e, urllib.error.HTTPError) and e.code in {404, 451}):
                raise
            time.sleep(attempt + 1)


def checksum(root: Path, url: str) -> tuple[Path, str]:
    parts = PurePosixPath(urlparse(url).path)
    root.mkdir(parents=True, exist_ok=True)
    name = parts.name
    checksum = root / (name + ".CHECKSUM")
    if not checksum.exists():
        fetch(url + ".CHECKSUM", checksum)
    expected, filename = checksum.read_text(encoding="ascii").split()
    if filename.lstrip("*") != name:
        raise ValueError(f"checksum filename differs for {url}")
    return root / name, expected


def archive(root: Path, url: str) -> Path:
    path, expected = checksum(root, url)
    if not path.exists() or digest(path) != expected:
        fetch(url, path)
        if digest(path) != expected:
            raise ValueError(f"checksum mismatch for {url}")
    return path


def rows(path: Path) -> Iterator[list[str]]:
    with ZipFile(path) as z:
        if z.namelist() != [path.with_suffix(".csv").name]:
            raise ValueError(f"unexpected contract or filename in {path}")
        with z.open(z.namelist()[0]) as file:
            for index, row in enumerate(csv.reader(io.TextIOWrapper(file, encoding="utf-8-sig"))):
                if index or row[0].isdigit():
                    yield row


def periods(start: date, end: date) -> Iterator[tuple[str, str]]:
    while start < end:
        following = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        if start.day == 1 and following <= end:
            yield "monthly", start.strftime("%Y-%m")
            start = following
        else:
            yield "daily", start.isoformat()
            start += timedelta(days=1)


def source(symbol: str, kind: str, frequency: str, period: str) -> str:
    base = f"{VISION}/{frequency}/{kind}/{symbol}"
    if kind in {"klines", "markPriceKlines"}:
        return f"{base}/1m/{symbol}-1m-{period}.zip"
    return f"{base}/{symbol}-{kind}-{period}.zip"


def download(root: Path, url: str) -> Path:
    folder = root / PurePosixPath(urlparse(url).path).relative_to("/data/futures/um").parts[1]
    return archive(folder, url)
