# QuantJourney 策略插件化回测实验

2026 年 11 月 28 日。首个插件选 QuantJourney-BT 的 W01 日频 SMA 趋势策略。试验文件和 Python 环境放在 Nautilus 仓库外，执行器使用官方 Python wheel 的公开接口。Nautilus 仓库中只保存本文。

## 已验证的结果

- **规则一致。** 使用同一份 201 个合成交易日、两只标的的行情，QuantJourney-BT 本地 W01 原类的原始目标权重与 W01 插件逐日一致。第 200 日收盘首个非零目标为 `AAA=25%`、`BBB=0%`。
- **下单时点正确。** 第 200 日 AAA 收盘 299。第 201 日开盘报价 320 时，Nautilus 买入 78 股。初始现金 100,000 美元，零费用，剩余现金 75,040 美元。末日收盘 300，按收盘价估值的净值为 98,440 美元。
- **可换插件。** 同一个执行器改用 `--plugin cash_only` 后成交为零、现金 100,000 美元。切回 W01 后复跑，业务输出一致。只将最后一次开盘报价换成 400，前一日目标不变，成交改为 62 股。
- **版本。** Nautilus 实跑环境为 macOS ARM64、CPython 3.13、官方 `nautilus-trader==2.0.0rc9` wheel。仓库分支 `feature/zk_trading` 的本地包声明为 `2.0.0rc10`，本文的运行结果以 rc9 为准。QuantJourney 对照使用本地 `8d1a600` 和 `quantjourney_ti 0.3.2`。

W01 原版快权重路径在目标移后一格后按收盘记账。本实验复用的是**原始目标权重**，执行采用你前面定义的「收盘决策、下一交易日开盘报价执行」。净值和成交需要按各自口径解释。这里用合成零价差报价演示时序，真实数据要接入当时可见的开盘报价或成交事件。 [QuantJourney W01 源码](https://github.com/QuantJourneyOrg/quantjourney-bt/blob/8d1a600a2b857e831560e4d552932b8d843fa90c/strategies/example_weights_01_sma_daily.py) · [QuantJourney 权重记账](https://github.com/QuantJourneyOrg/quantjourney-bt/blob/8d1a600a2b857e831560e4d552932b8d843fa90c/backtester/core.py#L2140) · [Nautilus 开盘与日线成交时序](../../concepts/backtesting/bar-execution.md#order-submission-timing)

## 插件接口与回放顺序

```text
仓库外的独立实验目录
├── replay.py
└── plugins/
    ├── w01.py
    └── cash_only.py
```

执行器按命令行参数加载 `plugins/<名称>.py`，把函数交给唯一的 Nautilus `Strategy` 适配器。权重插件只提供 `target_weights(as_of_ns, closes)`。第一个参数是决策时间的 UTC 纳秒，第二个参数将标的映射到按时序排列的收盘价 `Decimal` 元组。输入只包含该时点已收到的完整收盘数据。返回完整标的集合，每个标的为非负、有限的 `Decimal` 权重，总和至少为零且不超过 1，余量留现金。策略参数和指标计算放在插件文件里。

适配器按以下顺序执行。 [Nautilus 事件顺序](../../concepts/backtesting/execution-flow.md) · [低层回测示例](../../getting_started/backtest_low_level.py)

1. 收齐当天全部标的的 `Bar` 后生成一次目标，冻结决策时间和当时收盘估值。
2. 下一合成交易日收齐同一开盘时点的行情报价后，在 `on_quote` 回调内按可见价格换算整股数量，并扣除当前持仓。市场数据用 L1 报价，场所关闭 `bar_execution`，完整日线只给策略做决策。
3. 订单交给 Nautilus 仿真撮合。适配器从成交回调和引擎的账户、仓位读取结果。末日净值用现金加实仓乘末日收盘价，避免把开盘报价用于收盘估值。

样例限定一账户、一个场所、单币种、日线、整股、只做多，双边报价数量足够、零费用、零延迟。两个标的使用同一套合成交易时段。资金换算只使用已在账上的现金，卖单未成交的预期现金不计入本次买入预算。

## 在仓库外生成并运行

需要 CPython 3.13。下面整段从本 Markdown 提取三个示例文件，在仓库外创建独立目录并运行。初次安装 wheel 需要访问 PyPI，后续合成行情回放只读本地生成的数据。

```bash
(
set -e
guide="/Users/f27/learn/fin_ai/nautilus_trader-fin-learn-k7/docs/zk_dev/strategies/QuantJourney策略插件化回测实验.md"
lab_dir=$(mktemp -d "${TMPDIR:-/tmp}/nautilus-weight-lab.XXXXXX")
cd "$lab_dir"
python3.13 - "$guide" <<'PY'
from pathlib import Path
import sys

guide = Path(sys.argv[1]).read_text(encoding="utf-8")
fence = chr(96) * 3
for name in ("replay.py", "plugins/w01.py", "plugins/cash_only.py"):
    marker = f"<!-- example: {name} -->\n{fence}python\n"
    source = guide.split(marker, 1)[1].split("\n" + fence, 1)[0]
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as file:
        file.write(source + "\n")
PY
python3.13 -m venv .venv
.venv/bin/python -m pip install 'nautilus-trader==2.0.0rc9'
.venv/bin/python replay.py --plugin w01 > w01.json
.venv/bin/python replay.py --plugin cash_only > cash_only.json
.venv/bin/python replay.py --plugin w01 > w01-again.json
cmp w01.json w01-again.json
cat w01.json cash_only.json
pwd
)
```

每次试验用新进程启动。在该实验目录增加 `plugins/my_rule.py` 并实现同一个 `target_weights`，随后运行 `.venv/bin/python replay.py --plugin my_rule`。已有插件可以直接切回。日线权重类的下一步是把合成行情函数替换成自己的快照输入，然后沿用同一个插件入口。

## 复核与扩展

| 验收 | 预期 |
| --- | --- |
| W01 预热与封顶 | 前 199 日原始目标为零。SMA50 与 SMA200 相等时权重为零。两只同时激活，各为 25%。 |
| 首笔成交 | 第 200 日收盘生成 `AAA=.25`，第 201 日开盘以 320 买入 78 股。最后实仓为 AAA 78、BBB 0。 |
| 资金与估值 | 现金等于 `100000 - 78 × 320 = 75040`。收盘净值等于 `75040 + 78 × 300 = 98440`。 |
| 插件替换 | 同一份数据和执行器运行 `cash_only`，零成交。重复运行 `w01`，两个 JSON 内容完全一致。 |
| 防偷看 | 只扰动最后一天的开盘报价。之前的目标应一致，订单数量和成交价应随可见报价变化。 |

- **下一个同类策略。** 只依赖日线历史、返回目标权重且沿用同一执行规则时，只增加或改一个插件文件。若使用真实数据，行情入口应显式给出交易时段、复权收盘的可用时间，以及实际开盘能够看到的价格。多市场不同步、缺行情或停牌时，先制定等齐或跳过规则。
- **调仓频率变化。** W04 等策略要求季末与价格排名，先给运行器增加基于真实交易日历的调仓时点。滚动训练或参数扫描放在实验编排层，每个折独立生成目标、回放和保存结果。
- **新增订单策略。** O01、Bracket 和 OCO 用单独的订单意图接口，复用 Nautilus 的订单工厂和回报事件。挂单、收盘与开盘的时序、父子单激活和部分成交单独验收。本文已建立并验证权重插件路径。

## 可复制示例

### plugins/w01.py

<!-- example: plugins/w01.py -->
```python
from decimal import Decimal


def target_weights(_as_of_ns, closes):
    active = []
    for symbol, prices in closes.items():
        if len(prices) >= 200 and sum(prices[-50:]) * 4 > sum(prices[-200:]):
            active.append(symbol)
    weight = min(Decimal(1) / len(active), Decimal("0.25")) if active else Decimal(0)
    return {symbol: weight if symbol in active else Decimal(0) for symbol in closes}
```

### plugins/cash_only.py

<!-- example: plugins/cash_only.py -->
```python
from decimal import Decimal


def target_weights(_as_of_ns, closes):
    return dict.fromkeys(closes, Decimal(0))
```

### replay.py

<!-- example: replay.py -->
```python
import argparse
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from importlib import import_module
from importlib.metadata import version

from nautilus_trader.backtest import BacktestEngine
from nautilus_trader.common import LogLevel
from nautilus_trader.config import BacktestEngineConfig, LoggerConfig, StrategyConfig
from nautilus_trader.execution import MakerTakerFeeModel
from nautilus_trader.model import (
    AccountType, Bar, BarType, BookType, Currency, Equity, InstrumentId, Money,
    OmsType, OrderSide, Price, Quantity, QuoteTick, Symbol, Venue,
)
from nautilus_trader.trading import Strategy

VENUE = Venue("SIM")
USD = Currency.from_str("USD")
SYMBOLS = ("AAA", "BBB")


def price(value):
    return Price.from_str(f"{value:.2f}")


def fixture(ids, bar_types):
    first_open = datetime(2025, 1, 6, 14, 30, tzinfo=timezone.utc)
    dates = (first_open + timedelta(days=day) for day in range(290))
    sessions = [date for date in dates if date.weekday() < 5][:201]
    size = Quantity.from_int(10_000)
    events = []
    for index, session in enumerate(sessions):
        open_ns = int(session.timestamp()) * 10**9
        close_ns = open_ns + 6 * 3600 * 10**9 + 30 * 60 * 10**9
        for symbol, close in zip(SYMBOLS, (100 + index, 400 - index)):
            opening = 320 if (symbol, index) == ("AAA", 200) else close
            events.append(QuoteTick(ids[symbol], price(opening), price(opening),
                                    size, size, open_ns, open_ns))
            events.append(Bar(bar_types[symbol], price(opening),
                              price(max(opening, close)), price(min(opening, close)),
                              price(close), size, close_ns, close_ns))
    return sorted(events, key=lambda event: event.ts_init)


class ReplayConfig(StrategyConfig):
    def __init__(self, *, ids, bar_types, target_weights):
        super().__init__()
        self.ids = ids
        self.bar_types = bar_types
        self.target_weights = target_weights


class WeightReplay(Strategy):
    def __init__(self, config):
        super().__init__(config)
        ids = config.ids
        self.ids = ids
        self.symbols_by_id = {instrument_id: symbol for symbol, instrument_id in ids.items()}
        self.bar_types = config.bar_types
        self.target_weights = config.target_weights
        self.closes = {symbol: [] for symbol in ids}
        self.closing = {}
        self.opening = {}
        self.close_ts = None
        self.open_ts = None
        self.pending = None
        self.first_target = None
        self.fills = []

    def on_start(self):
        for symbol in self.ids:
            self.subscribe_bars(self.bar_types[symbol])
            self.subscribe_quotes(self.ids[symbol])

    def cash(self):
        return self.portfolio.account(VENUE).balance_total(USD).as_decimal()

    def position(self, symbol):
        return self.portfolio.net_position(self.ids[symbol])

    def equity_at_close(self):
        return self.cash() + sum(
            self.position(symbol) * self.closes[symbol][-1]
            for symbol in self.ids
        )

    def on_bar(self, bar):
        if self.close_ts != bar.ts_event:
            if self.close_ts is not None and len(self.closing) != len(self.ids):
                raise ValueError("Incomplete closing bars for a fixture session")
            if self.pending is not None:
                raise ValueError("Missing aligned opening quotes for a pending decision")
            self.close_ts, self.closing = bar.ts_event, {}
        symbol = self.symbols_by_id[bar.bar_type.instrument_id]
        if symbol in self.closing:
            raise ValueError("Duplicate closing bar for a fixture session")
        self.closing[symbol] = bar.close.as_decimal()
        if len(self.closing) != len(self.ids):
            return

        for symbol, close in self.closing.items():
            self.closes[symbol].append(close)
        history = {symbol: tuple(values) for symbol, values in self.closes.items()}
        weights = self.target_weights(bar.ts_event, history)
        if set(weights) != set(self.ids) or any(
            not isinstance(weight, Decimal) or not weight.is_finite() or weight < 0
            for weight in weights.values()
        ) or sum(weights.values()) > 1:
            raise ValueError("Plugin must return finite long-only Decimal weights totaling at most 1")
        self.pending = (bar.ts_event, weights, self.equity_at_close())
        if self.first_target is None and any(weights.values()):
            self.first_target = {"ts": bar.ts_event,
                                 "weights": {s: str(w) for s, w in weights.items()}}

    def on_quote(self, quote):
        if self.pending is None or quote.ts_event <= self.pending[0]:
            return
        if self.open_ts != quote.ts_event:
            self.open_ts, self.opening = quote.ts_event, {}
        self.opening[self.symbols_by_id[quote.instrument_id]] = quote.ask_price.as_decimal()
        if len(self.opening) != len(self.ids):
            return

        _, weights, budget = self.pending
        self.pending = None
        cash = self.cash()
        for symbol in self.ids:
            opening_price = self.opening[symbol]
            target = int(budget * weights[symbol] / opening_price)
            delta = target - int(self.position(symbol))
            if delta > 0:
                delta = min(delta, int(cash / opening_price))
                cash -= delta * opening_price
            if delta:
                order = self.order_factory.market(
                    self.ids[symbol], OrderSide.BUY if delta > 0 else OrderSide.SELL,
                    Quantity.from_int(abs(delta)),
                )
                self.submit_order(order)

    def on_order_filled(self, event):
        self.fills.append({"symbol": self.symbols_by_id[event.instrument_id],
                           "ts": event.ts_event, "qty": int(event.last_qty.as_decimal()),
                           "price": str(event.last_px.as_decimal())})


def run(plugin_name):
    if not plugin_name.isidentifier():
        raise ValueError("Plugin name must be a Python module name without a package path")
    plugin = import_module(f"plugins.{plugin_name}")
    ids = {symbol: InstrumentId.from_str(f"{symbol}.SIM") for symbol in SYMBOLS}
    bar_types = {
        symbol: BarType.from_str(f"{instrument_id}-1-DAY-LAST-EXTERNAL")
        for symbol, instrument_id in ids.items()
    }
    engine = BacktestEngine(BacktestEngineConfig(logging=LoggerConfig(stdout_level=LogLevel.ERROR)))
    try:
        engine.add_venue(
            venue=VENUE, oms_type=OmsType.NETTING, account_type=AccountType.CASH,
            starting_balances=[Money(100_000, USD)], book_type=BookType.L1_MBP,
            bar_execution=False,
            fee_model=MakerTakerFeeModel(maker_rate=Decimal(0), taker_rate=Decimal(0)),
        )
        for symbol, instrument_id in ids.items():
            engine.add_instrument(Equity(
                instrument_id=instrument_id, raw_symbol=Symbol(symbol), currency=USD,
                price_precision=2, price_increment=price(Decimal("0.01")),
                ts_event=0, ts_init=0, lot_size=Quantity.from_int(1),
            ))
        engine.add_data(fixture(ids, bar_types))
        strategy = WeightReplay(ReplayConfig(
            ids=ids, bar_types=bar_types, target_weights=plugin.target_weights,
        ))
        engine.add_strategy(strategy)
        engine.run()
        return {
            "version": version("nautilus-trader"), "plugin": plugin_name,
            "first_target": strategy.first_target, "fills": strategy.fills,
            "positions": {s: int(strategy.position(s)) for s in SYMBOLS},
            "cash": str(strategy.cash()), "nav_at_last_close": str(strategy.equity_at_close()),
        }
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--plugin", default="w01")
    args = parser.parse_args()
    print(json.dumps(run(args.plugin), ensure_ascii=False, indent=2))
```

