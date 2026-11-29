# 缠论交易策略缺口与决策地图

## 目标

首轮研究比较严格二买（B2）入场与首次观察到一买（B1）就入场。等待可能过滤失败的反弹，也会错过部分上涨并推迟成交。检验同一标的、周期和成本口径下，两组样本外净收益和回撤的差异。建议先做单标的、单周期、仅做多、最多一笔持仓的研究版，交付可复现的历史回放、逐笔对账和对照报告。

分析基于 NautilusTrader `feature/zk_trading` 的 `a62756095e` 和 Pine `feature/zk_trading` 的 `ec3b349f2b`。本次核对源码和仓库文档，尚无 Pine 事件对账、Nautilus 撮合试验或收益结果。研究发现已记录，标的、数据源和验收阈值仍待选择。 [Pine 参考分析（本机相邻仓库）][pine-analysis] · [Pine 指标源码][pine-source]

## 已查明的缺口

- **结构可复用，信号需要重建。** Pine 已提供 K 线包含、分型、构笔、笔级中枢和 MACD 背驰。分型依赖右侧合并 K 线，标签画在早于信号可用时点的结构锚点上。后续中枢重算还能撤掉旧 B1。需要逐根收盘重放，把当时观察到的信号写入只追加的事件记录。当前结构口径是单周期、笔级。 [Pine 包含与分型][pine-fractal] · [Pine 批量重算][pine-replay] · [Pine 画图位置][pine-labels]
- **入场规则需要明确首轮回踩。** Pine 二类点扫描到首组通过条件的回踩，早先破位后仍可能产生后续 B2。三类点在共享端点的连续笔序列上有中枢延伸与离开判定冲突。MA 样式、标签质量阈值、参考止损及接近提醒服务于图表和告警。策略需另定过滤、出入场和风控口径。 [Pine 三类点][pine-b3] · [Pine 二类点][pine-b2] · [Pine 标签和告警][pine-alerts]
- **框架有回测、撮合与报表，策略仍需定义成交时点。** 当前分支的 Bar 撮合先走完本根 OHLC，再调用 `on_bar`。零延迟下单可成交在本根收盘。仅靠 Bar 和延迟队列通常会成交在后续收盘。原生 Bar 撮合没有独立的下一开盘模式。 [Bar 报单时序][bar-execution] · [回放执行顺序][execution-flow]

## 当前待决问题

- [信号确认与回踩规则](#信号确认与回踩规则)可先用离线样例确定。
- [首个市场与数据](#首个市场与数据)可与信号规则并行。
- [策略与成交口径](#策略与成交口径)依赖信号规则和数据粒度。
- [样本外通过标准](#样本外通过标准)依赖市场和成交口径。

先回复**信号规则是否接受下方建议**，以及**想研究的市场、标的和周期**。有行情就附文件路径或来源链接。还没选市场或周期，可以回复“请先列候选”。[回复模板](#回复模板)里的成交和验收项可以等资料核对后再填。

### 信号确认与回踩规则

**待决问题。** 哪个收盘首次允许消费 B1/S1？尾笔端点改写、断笔或中枢重分类后，冻结的 B1 如何跟踪第一组相邻笔？

- **建议的发布方式。** 纯 Python 核心逐根消费已收盘 Bar，先用固定起点的逐前缀重算做正确性基准。冻结 Pine 结构参数和 MACD 面积模式。B1/S1 起步可用满足规则的首见收盘，另记末笔后续变动。按稳定的笔端点标识去重，同一末端多个前置背驰依据取最近的合格参考笔。记录标的、Bar 规格、信号类型、笔端点标识、图上锚点、形态价、首次可见收盘、决策收盘及父 B1。报单和成交用订单 ID 关联。Pine 默认面积为笔区间 MACD 柱代数和的绝对值，比例严格小于 `0.8`。Nautilus 自带 MACD 的信号线、柱值有预热门槛，先核对逐柱数值、缺值和端点包含规则。 [Pine 背驰面积和条件][pine-divergence] · [Nautilus `MovingAverageConvergenceDivergence` 实现][macd]
- **建议的严格 B2。** 空仓最多保留一个已观察到的 B1，冻结其低点和时间。只看其后紧接的第一上笔和第一下笔。回踩必须晚于 B1 首见时点才确认。B1 首见时已可见的回踩记为错过。从 B1 首见后的下一根起，任一已收盘原始 K 线 `low ≤ B1 低点`，或首组回踩低点触及该价，即作废。已有候选先处理，多个新 B1 同根出现时取最新结构锚点，并固定并列规则。中枢重分类只记日志。建议尾笔端点改写或断笔导致无法唯一追踪时作废，单独计数。例子 `10 → 14 → 9 → 15 → 11` 在 `9` 作废。 [Pine 二类点实现][pine-b2]
- **验收证据。** 固定数据起点，每个前缀独立重放，与完整逐根重放截至同根的已发布事件、策略意图和模拟成交对账，比较时排除关停结算。追加或改动后续行情，既有记录须一致。样例覆盖空集和短历史、包含导致锚点与极值时点分离、MACD 阈值等号、同端点重复和倒序、中枢重分类、尾笔改写与断笔、首组失败但第二组通过、同根已确认、触价等号和预热。预热只更新结构与首见记录，建议评估期以空仓、无待报单开始，并明确预热 B1 是否允许带入。 [回测关停行为][shutdown]
- **复用决定。** Pine 文件声明 `GPL-3.0-only`，Nautilus Python 包声明 `LGPL-3.0-only`。在引入 Pine 代码前，先确定代码来源、实现方式和预期分发范围。 [Pine 许可证声明][pine-source] · [Nautilus 包配置][package]

**你怎么定。** 可以直接回复“按建议做严格 B2”。如果你已有自己的缠论口径，从交易笔记或 TradingView 普通 K 线图找一例你认定的二买，或一例你认为应作废的回踩。发截图或标的、周期、起止时间，标出 B1、第一次回踩和你认为最早可下单的那根收盘。若规则区别只在一处，说明那一处即可，例如“回踩等于 B1 低点仍有效”。若你计划对外发布，也请说明预期分发范围。 [Pine 参考分析][pine-analysis]

**我来核对。** 用 Pine 源码、你给的例子和自建边界样例把规则写成可验证的输入与预期输出。确认标签锚点到首见收盘的延迟、回踩破位作废、尾笔改写、重复信号和预热怎么算，并列出与原 Pine 标签有差异的地方。

### 首个市场与数据

**待决问题。** 哪个标的、交易场所、信号周期和样本窗口，同时具备可核验的收盘 OHLCV、同标的细粒度执行行情及成本资料？

- 优先选同时有普通时间 OHLCV 和历史 bid/ask 报价及可用量的单市场标的。固定交易场所、`InstrumentId`、`BarType`、价格来源、交易日历、时区、数据版本与切分区间。使用 UTC 纳秒，完整信号 Bar 的 `ts_init` 对齐收盘。预先定好同时间戳顺序。记录重复、乱序、缺口和更正的处理规则，抽查跨日和休市边界。 [Bar 时间戳][bar-timestamp] · [同时间戳重放顺序][replay-order]
- 整理标的定义、价格与数量步长、最小下单量和名义金额、交易时段、初始余额、费率与报价覆盖率。按所选市场追加对应的复权、换月、资金费率或市场状态资料。仓库教程的样本可用于接线检验，研究样本要匹配该标的和观察窗口。 [模拟交易场所与数据][data-venues] · [低层回测样例][low-level]
- 交付一份固定的行情清单和短对账样本，能复现 OHLCV、区间收盘和成交报价顺序。只有 OHLCV 时，可以另算下一可用开盘的研究账本并标明假设，其结果单独报告。 [Bar 撮合限制][bar-execution]

**去哪里找。** 优先看你已有的行情 CSV、Parquet 或数据目录。没有现成文件时，给目标交易所、券商或数据商的历史行情页面，也可以只给市场和标的。已有样本最好包含一小段 OHLCV、同一时段的最优买卖报价及报价量。只有其中一种也可以先发，并注明已知的覆盖日期和时区。仓库的两份样例来自不同标的，可分别用来看字段与验证接线。 [ADABTC 一分钟 K 线样例][sample-bars] · [BTCUSDT 报价样例][sample-quotes] · [低层回测样例][low-level]

**你怎么回。** 发“市场类型、交易场所、标的、首测周期、已有数据路径或链接”即可。有想覆盖的历史区间就附上。**我来核对**数据字段、时间戳、缺口、报价覆盖率和标的规则。数据缺项时，我会指出具体缺哪种数据，以及缺项会影响哪一步验证。

### 策略与成交口径

**待决问题。** 如何把收盘决策变成可核验的订单与成交，并让 B1、B2 两组共用同一套口径？

- **规则。** 比较 B1 首见与严格 B2 确认两个入场点。持仓后遇首次 S1，或原始 Bar 的 `low ≤` 冻结的 B1 低点，在该根收盘生成退出意图。同根退出优先，有 S1 时抑制新入场。触价后收盘决策可产生跳空损失。首版固定目标名义仓位，以决策收盘估算数量，按标的步长向下取整，检查最小量、最小金额、可用余额和仓位上限。价格、数量和费用用 Nautilus 类型或 `Decimal`。
- **状态。** 策略根据接受、拒绝、撤销及成交回报维护挂单与实仓。入场待成交时禁止重复开仓，部分成交后只按实仓退出。事先约定首个可执行报价已越过失效价时入场意图是否取消，退出触发时入场余量如何撤销，以及退出遭拒如何处理。建议样本终点按最后已知可用报价估值，单列未平仓和待成交记录。 [策略订单与持仓处理][strategies] · [风险引擎][risk]
- **撮合。** 建议 `on_bar` 记录意图和数量，由 `on_quote` 在同标的首个符合条件的报价上提交市价单。报价时间须严格晚于决策，且达到约定的最早执行时刻。模拟延迟只计一次。信号 Bar 设置 `bar_execution=False`，让报价更新驱动撮合。买卖以当时的 ask 和 bid 为基准，单独计手续费和额外滑点。L1 模型可能以再差一跳的价格合成剩余成交量，主实验应控制下单规模并记录实际成交量和模型补量。 [执行顺序与延迟][execution-flow] · [成交价格与 L1 规则][fill-prices]
- **接入与验收。** 用 Python `Strategy` 在 `on_start` 订阅行情，收盘回调调用信号核心，执行回调提交订单。先用低层 `BacktestEngine` 跑可手算的样例，再按需用 `ParquetDataCatalog` 和 `BacktestNode` 固化数据及批量运行。样例设信号根收盘 `100`、次根开盘 `110`、次根收盘 `90`，提供与三者都不同的首个合格 bid/ask，逐笔对照意图、报单、成交、费用及净仓位。再覆盖同时间戳、休市或陈旧报价、正延迟、无后续报价、拒单和部分成交。用订单 ID 将策略日志与 `generate_fills_report()` 的逐笔成交对账。 [低层回测样例][low-level] · [高层回测样例][high-level] · [引擎报表][reports]

**你怎么定。** 从现有交易计划或你想模拟的账户规模，给出模拟本金、每笔固定名义金额和币种（或单仓上限）。确认是否接受“收盘判断退出、按后续首个可执行报价成交”，以及首个可执行买入价已跌到或跌破 B1 低点时是否取消入场。已有明确的手续费或滑点假设也可以附上。只有 OHLCV 时，请选“先做下一可用开盘的研究账本”或“等报价齐了再做成交验证”。 [Bar 报单时序][bar-execution]

**我来核对。** 从所选交易场所的产品说明、公开费率和订单规则核对步长、最小下单金额及手续费。然后用跳空、报价缺失、部分成交和拒单样例，核实订单何时提交、何时成交、实际持仓是多少。

### 样本外通过标准

**待决问题。** 需要多少笔已完成交易、多少成本后改进和多大可承受回撤，才值得继续研究？

- 按时间划分开发、验证和最终留出区间。揭晓留出表现前冻结版本、规则、成本、最小交易数和通过阈值，并约定分界处持仓及候选的处理方式。对照主组为同一 B1 事件流上的直接 B1 和严格 B2，使用相同资金、仓位、退出、撮合及费用。可用同一市场买入持有作背景基准，披露各组敞口差异。
- 报告成本后组合净收益及两组差值、最大回撤、单笔净期望、交易数、敞口、换手、费用、未成交与拒单。同时报告 B1 候选数、破位及错过数、B2 转化率、锚点到首见、决策到成交的延迟。主指标用同一时间窗的组合净收益差，辅以逐个 B1 候选分析，解释改善是否主要来自少交易或少暴露。
- 至少复算较高费用或滑点、较慢执行及小幅结构参数变化。前缀或撮合对账失败，先修回放。在事件和订单一致的前提下，再用预先冻结的留出阈值判定。若样本量不足、优势仅出现在个别行情或少数交易，结论记为证据不足。 [回测结果与统计][reports]

**去哪里找。** 最大回撤先看你已有的策略研究要求或风险上限。预期交易数从开发段的信号与成交统计估计，成本后改进门槛根据你想比较的目标设定。留出段先保留给最终验证。 [回测结果与统计][reports]

**你怎么回。** 已有要求就给最大回撤上限、最小已平仓交易数，以及 B2 相比 B1 至少改善多少成本后净收益（百分点）。还没有数字就回复“先用开发段提议门槛”。**我来核对**开发段信号频率和数据跨度，给出划分日期与门槛草案，等你确认后再评估留出段。

### 回复模板

```text
信号规则：接受严格 B2 草案 / 我想改的是……
市场类型、交易场所、标的和周期：…… / 请先列候选
已有行情的路径或链接、日期范围：…… / 暂无
成交与风控：模拟本金……，每笔名义金额……，币种……，规则按建议或改…… / 等数据核对后再定
样本外门槛：最大回撤……%，至少……笔，B2 净收益至少高……个百分点 / 先用开发段提议门槛
```

## 以后再定

- 有稳定的单周期证据后，再决定多周期过滤、参数整定、横向标的扩展和资金分配。届时依据 B1/B2 分歧及回撤来自哪些行情来切问题。
- 本轮研究边界是历史回放。B3/S3 重新定义、独立线段与递归级别、做空、杠杆、实盘接入和托管保护单都留作独立工作。

[pine-analysis]: ../../../chanlun_pine-fin-learn-k7/docs/chanlun-trading-strategy-analysis.md
[pine-source]: https://github.com/wnz27/chanlun_pine-fin-learn-k7/blob/ec3b349f2bb4247beb73ba5244f0ef5dc0467229/chanlun_core.pine#L1-L7
[pine-fractal]: https://github.com/wnz27/chanlun_pine-fin-learn-k7/blob/ec3b349f2bb4247beb73ba5244f0ef5dc0467229/chanlun_core.pine#L296-L346
[pine-replay]: https://github.com/wnz27/chanlun_pine-fin-learn-k7/blob/ec3b349f2bb4247beb73ba5244f0ef5dc0467229/chanlun_core.pine#L1397-L1527
[pine-labels]: https://github.com/wnz27/chanlun_pine-fin-learn-k7/blob/ec3b349f2bb4247beb73ba5244f0ef5dc0467229/chanlun_core.pine#L1745-L1846
[pine-divergence]: https://github.com/wnz27/chanlun_pine-fin-learn-k7/blob/ec3b349f2bb4247beb73ba5244f0ef5dc0467229/chanlun_core.pine#L609-L728
[pine-b2]: https://github.com/wnz27/chanlun_pine-fin-learn-k7/blob/ec3b349f2bb4247beb73ba5244f0ef5dc0467229/chanlun_core.pine#L904-L950
[pine-b3]: https://github.com/wnz27/chanlun_pine-fin-learn-k7/blob/ec3b349f2bb4247beb73ba5244f0ef5dc0467229/chanlun_core.pine#L843-L882
[pine-alerts]: https://github.com/wnz27/chanlun_pine-fin-learn-k7/blob/ec3b349f2bb4247beb73ba5244f0ef5dc0467229/chanlun_core.pine#L1759-L2022
[macd]: ../../crates/indicators/src/momentum/macd.rs
[package]: ../../python/pyproject.toml
[bar-timestamp]: ../concepts/backtesting/bar-execution.md#bar-timestamp-convention
[bar-execution]: ../concepts/backtesting/bar-execution.md#order-submission-timing
[execution-flow]: ../concepts/backtesting/execution-flow.md
[shutdown]: ../concepts/backtesting/execution-flow.md#shutdown-semantics
[replay-order]: ../concepts/backtesting/apis-and-runs.md#equal-timestamp-replay-ordering
[data-venues]: ../concepts/backtesting/data-and-venues.md
[sample-bars]: ../../test_data/ADABTC-1m-2021-11-27.csv
[sample-quotes]: ../../test_data/binance/btcusdt-quotes.parquet
[strategies]: ../concepts/strategies.md#order-management
[risk]: ../api_reference/risk.md
[fill-prices]: ../concepts/backtesting/fill-prices-and-matching.md
[low-level]: ../getting_started/backtest_low_level.py
[high-level]: ../getting_started/backtest_high_level.py
[reports]: ../concepts/reports.md#backtest-post-run-analysis
