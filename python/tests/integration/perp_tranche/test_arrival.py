# -------------------------------------------------------------------------------------------------
#  Copyright (C) 2015-2026 Nautech Systems Pty Ltd. All rights reserved.
#  https://nautechsystems.io
#
#  Licensed under the GNU Lesser General Public License Version 3.0 (the "License");
#  You may not use this file except in compliance with the License.
#  You may obtain a copy of the License at https://www.gnu.org/licenses/lgpl-3.0.en.html
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
# -------------------------------------------------------------------------------------------------
"""Check receipt-time cutoffs and displayed size in offline quote evidence."""

import gzip
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from examples.backtest.perp_tranche.archive import digest
from examples.backtest.perp_tranche.archive import save
from examples.backtest.perp_tranche.arrival import extract
from examples.backtest.perp_tranche.market import DAY
from examples.backtest.perp_tranche.market import MS


HOUR_NS = 1_746_118_800_000_000_000
JANUARY = 1_735_689_600_000_000_000
FIRST = HOUR_NS + MS
KEY = "BTCUSDT@2025-05-01T17:00:00Z"


def _manifest(root: Path, start: int = JANUARY) -> None:
    path = root / "mixed" / "BTCUSDT" / "manifest.json"
    path.parent.mkdir(parents=True)
    save(
        path,
        {
            "start": start,
            "rules": {"tick": "0.1", "step": "0.001"},
            "quotes": {str(HOUR_NS): [FIRST, "100", "100.1", "source"]},
        },
    )
    path.with_suffix(".sha256").write_text(digest(path))


def test_native_excludes_exact_arrival_and_verifies_source(tmp_path: Path) -> None:
    """Use only pre-arrival receipts from the audited file."""
    _manifest(tmp_path)
    source = tmp_path / "tardis" / "2025-05-01T17.gz"
    source.parent.mkdir()
    trace = []
    with gzip.open(source, "wt") as stream:
        for i, ms in enumerate((1, 200, 201), 1):
            event = HOUR_NS // MS + ms
            data = {
                "s": "BTCUSDT",
                "e": "bookTicker",
                "u": i,
                "T": event,
                "E": event,
                "b": "100",
                "a": "100.1",
                "B": str(i),
                "A": "4.001",
            }
            stream.write(f"2025-05-01T17:00:00.{ms:03d}Z " + json.dumps({"data": data}) + "\n")
            trace.append(
                {
                    "received": event * MS,
                    "line": i,
                    "event_ms": event,
                    "u": i,
                    "bbo": ["100", "100.1"],
                }
            )
    proof = {
        "data": "bookTicker",
        "source": "tardis/2025-05-01T17.gz",
        "sha": digest(source),
        "trace": trace,
    }
    assert extract(tmp_path, {KEY: proof})["BTCUSDT"][str(HOUR_NS)] == (
        HOUR_NS + 200 * MS,
        "100",
        "100.1",
        "2",
        "4.001",
    )
    proof["sha"] = "changed"
    with pytest.raises(ValueError, match="checksum"):
        extract(tmp_path, {KEY: proof})


def test_depth_updates_absolute_size_and_rejects_chain_gaps(tmp_path: Path) -> None:
    """Carry unchanged levels forward and apply absolute sizes in receipt order."""
    _manifest(tmp_path)
    source = tmp_path / "raw" / "BTCUSDT-2025-05-01-17.parquet.zst"
    source.parent.mkdir()
    rows = []
    trace = []
    for i, ms in enumerate((1, 200, 201), 1):
        seen = HOUR_NS + ms * MS
        levels = [("bid", "100", str(i))]
        if i == 1:
            levels.append(("ask", "100.1", "4"))
        trace.append(
            {
                "received": seen,
                "pu": i - 1,
                "U": i,
                "u": i,
                "rows": len(levels),
                "event_ms": seen // MS,
                "bbo": ["100", "100.1"],
            }
        )
        for side, price, quantity in levels:
            rows.append(
                {
                    "received_time": seen,
                    "symbol": "BTCUSDT",
                    "event_type": "update",
                    "event_time": seen // MS,
                    "transaction_time": seen // MS,
                    "prev_final_update_id": i - 1,
                    "first_update_id": i,
                    "final_update_id": i,
                    "side": side,
                    "price": price,
                    "quantity": quantity,
                }
            )
    with pa.output_stream(str(source), compression="zstd") as stream:
        pq.write_table(pa.Table.from_pylist(rows[::-1]), stream)
    proof = {
        "data": "L2",
        "source": "raw/BTCUSDT-2025-05-01-17.parquet.zst",
        "sha": digest(source),
        "trace": trace,
        "history": [],
        "context": [],
        "duplicates": [],
    }
    assert extract(tmp_path, {KEY: proof})["BTCUSDT"][str(HOUR_NS)] == (
        HOUR_NS + 200 * MS,
        "100",
        "100.1",
        "2",
        "4",
    )
    rows[2]["quantity"] = "0.0001"
    with pa.output_stream(str(source), compression="zstd") as stream:
        pq.write_table(pa.Table.from_pylist(rows), stream)
    proof["sha"] = digest(source)
    with pytest.raises(ValueError, match="invalid arrival price or size"):
        extract(tmp_path, {KEY: proof})

    trace[1]["pu"] = 0
    with pytest.raises(ValueError, match="sequence"):
        extract(tmp_path, {KEY: proof})


@pytest.mark.parametrize(
    ("start", "stamp"), [(JANUARY, "2025-12-02"), (JANUARY - 31 * DAY, "2025-11-01")]
)
def test_holdout_is_rejected_before_file_access(tmp_path: Path, start: int, stamp: str) -> None:
    """Reject out-of-scope chain keys before opening any raw market files."""
    _manifest(tmp_path, start)
    with pytest.raises(ValueError, match="outside development"):
        extract(tmp_path, {f"BTCUSDT@{stamp}T00:00:00Z": {}})
