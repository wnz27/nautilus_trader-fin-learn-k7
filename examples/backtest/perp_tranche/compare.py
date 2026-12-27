"""Compare three completed development diagnostics without opening market data."""

import argparse
import json
from datetime import UTC
from datetime import datetime
from decimal import Decimal
from decimal import InvalidOperation
from pathlib import Path

from .archive import digest
from .market import DAY


_STAGES = ("修正前", "仅修正费率可见时间", "再加入摩擦模型")


def _metrics(folder: Path, run: dict, trial: dict) -> dict:
    name = f"{trial['id']}/metrics.json"
    path = folder / name
    if "artifacts" not in run:
        raise ValueError(f"unverified metrics, missing artifact digests in {folder}")
    if run["artifacts"].get(name) != digest(path):
        raise ValueError(f"changed metrics in {path}")
    sections = json.loads(path.read_bytes(), parse_float=Decimal)
    if set(sections) != {"development"}:
        raise ValueError(f"expected development metrics only in {path}")
    result = sections["development"]
    if (
        result["start"] != run["warmup"]
        or result["end"] != run["split"]
        or Decimal(result["initial"]) != trial["capital"]
        or Decimal(result["difference"])
        or result["counts"].get("transfer_failed")
    ):
        raise ValueError(f"window, capital or reconciliation mismatch in {path}")
    return result


def _load(folder: Path, stage: int) -> tuple[dict, dict, dict]:
    run = json.loads((folder / "run.json").read_bytes())
    if (
        run["status"] != "diagnostic"
        or run["diagnostic"] is not True
        or run["oos_started"] is not False
    ):
        raise ValueError(f"expected a development diagnostic in {folder}")
    path = folder / "freeze.json"
    if digest(path) != run["freeze"]:
        raise ValueError(f"changed freeze in {folder}")
    frozen = json.loads(path.read_bytes())
    start = run["start"]
    window = {
        "start": start,
        "warmup": start + 90 * DAY,
        "split": start + 335 * DAY,
        "end": start + 335 * DAY,
    }
    if any(run[k] != v or frozen[k] != v for k, v in window.items()):
        raise ValueError(f"invalid development window in {folder}")

    assumptions = frozen["assumptions"]
    if (
        ("funding_visibility" in assumptions) != (stage > 0)
        or (stage > 0 and not assumptions["funding_visibility"])
        or ("friction" in assumptions) != (stage == 2)
        or (
            stage == 2
            and not (isinstance(assumptions["friction"], dict) and assumptions["friction"])
        )
    ):
        raise ValueError(f"unexpected comparison stage for {folder}")

    planned = {f"{p['symbol']}-{p['capital']}-{p['path']}" for p in frozen["plans"]}
    trials = {p["id"]: p for p in run["paths"]}
    if (
        not planned
        or {p["symbol"] for p in frozen["plans"]} != frozen["symbols"].keys()
        or planned != trials.keys()
        or len(trials) != len(run["paths"])
        or len(planned) != len(frozen["plans"])
        or any(k != f"{p['symbol']}-{p['capital']}-{p['path']}" for k, p in trials.items())
    ):
        raise ValueError(f"incomplete or duplicate paths in {folder}")
    metrics = {name: _metrics(folder, run, item) for name, item in trials.items()}
    return run, frozen, metrics


def _execution(name: str, label: str, metrics: dict) -> str:
    legs = metrics["legs"].values()
    submitted = sum(leg["submitted"] for leg in legs)
    filled = sum(leg["filled"] for leg in legs)
    rate = f"{Decimal(filled) / submitted:.2%}" if submitted else "无样本"
    miss = metrics["miss_rate"]
    misses = f"{Decimal(miss):.2%}" if miss is not None else "无样本"
    fees = Decimal(metrics["maker"]) + Decimal(metrics["taker"])
    return (
        f"| {name} | {label} | {Decimal(metrics['drawdown']):.4%} | {metrics['counts'].get('signal', 0)} "
        f"| {metrics['closed']} | {rate} | {misses} | {metrics['counts'].get('OrderRejected', 0)} "
        f"| {fees:f} | {Decimal(metrics['funding']):+f} |"
    )


def _validate(runs: list[tuple[dict, dict, dict]]) -> None:
    base, frozen, results = runs[0]
    inputs = {s: data["digest"] for s, data in frozen["symbols"].items()}
    for run, freeze, metrics in runs[1:]:
        if (
            run["start"] != base["start"]
            or run["engine"] != base["engine"]
            or metrics.keys() != results.keys()
        ):
            raise ValueError("incompatible window, engine or paths")
        if {s: data["digest"] for s, data in freeze["symbols"].items()} != inputs:
            raise ValueError("different market snapshots")
        if freeze["plans"] != frozen["plans"]:
            raise ValueError("different frozen path settings")
        shared = {
            k: v
            for k, v in freeze["assumptions"].items()
            if k not in ("funding_visibility", "friction")
        }
        if shared != frozen["assumptions"]:
            raise ValueError("different execution assumptions")
    timing, after = (freeze["assumptions"] for _, freeze, _ in runs[1:])
    if timing["funding_visibility"] != after["funding_visibility"]:
        raise ValueError("different funding visibility across corrected stages")


def compare(before: Path, timing: Path, after: Path) -> str:
    """Attribute return changes to rate visibility and then to execution assumptions."""
    runs = [_load(folder, i) for i, folder in enumerate((before, timing, after))]
    _validate(runs)
    base, _, results = runs[0]

    start, end = (
        datetime.fromtimestamp(base[k] // 1_000_000_000, UTC).date() for k in ("warmup", "split")
    )
    lines = [
        "# 永续合约开发段对比",
        "",
        f"开发诊断区间为 UTC ({start} 00:00, {end} 00:00]。未使用样本外。金额单位为 USDT。",
        "收益率增量以百分点表示。时间修正与原结果比较。加入摩擦后与仅修正时间的结果比较。",
        "摩擦增量包含到单前盘口对只挂单拒单的修正、排队和流动性限制、主动退出价差与冲击。哪些订单成交也会改变。增量可正可负。",
        "成交率按有成交的入场单数除以全部入场单数。踏空率按零成交组数除以已结束入场组数。净资金费正数表示收入。",
        "",
    ]
    for label, (run, _, _) in zip(_STAGES, runs, strict=True):
        lines.append(f"- {label} `{run['run_id']}`")

    main = [p["id"] for p in base["paths"] if p["path"] == "adaptive"]
    for title, names in [
        ("自适应主路径", main),
        ("止损优先与开发对照", [n for n in results if n not in main]),
    ]:
        if not names:
            continue
        lines.extend(
            [
                "",
                f"## {title}",
                "",
                "| 路径 | 原收益率 | 时间修正后 | 加入摩擦后 | 时间增量 | 摩擦增量 | 总增量 |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for name in names:
            original, timed, final = (Decimal(metrics[name]["return"]) for _, _, metrics in runs)
            lines.append(
                f"| {name} | {original:.4%} | {timed:.4%} | {final:.4%} "
                f"| {(timed - original) * 100:+.4f} | {(final - timed) * 100:+.4f} "
                f"| {(final - original) * 100:+.4f} |"
            )
        lines.extend(
            [
                "",
                "| 路径 | 阶段 | 最大回撤 | 信号 | 平仓 | 成交率 | 踏空率 | 拒单 | 手续费 | 净资金费 |",
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for name in names:
            for label, (_, _, metrics) in zip(_STAGES, runs, strict=True):
                lines.append(_execution(name, label, metrics[name]))
    return "\n".join(lines) + "\n"


def main() -> None:
    """Write a Markdown comparison while preserving previous reports."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("before", "timing", "after"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = compare(args.before, args.timing, args.after)
        with args.output.open("x", encoding="utf-8") as file:
            file.write(result)
    except (KeyError, OSError, ValueError, InvalidOperation) as e:
        parser.exit(1, f"comparison failed: {e}\n")


if __name__ == "__main__":
    main()
