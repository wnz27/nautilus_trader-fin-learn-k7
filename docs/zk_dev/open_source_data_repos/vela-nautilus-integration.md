# Vela 作为 NautilusTrader 通用图表模块的集成分析

核对日期为 2026 年 11 月 30 日。Vela 以 `@luxalgo/vela@0.10.19`（`6a691039b6`）为准，NautilusTrader
以本仓 `feature/zk_trading` 的 `a62756095e` 为准。结论基于源码、接口和仓库文档，浏览器原型及性能待验证。
[npm 发布元数据][vela-npm] · [Vela 源码][vela-source]

## 结论

**可以集成。建议把 Vela 接成独立的只读 Web 图表模块，供全系统复用。** 基础输入是标的、时间和行情。
有运行记录时，同一页面可叠加订单、逐笔成交和持仓。数据由系统统一导出或发布，现有策略无需为接图表修改代码。
`strategy_id` 只在需要筛选已有归属的订单、成交或持仓时使用。 [Vela 数据接口][vela-providers] · [Nautilus 报表][nautilus-reports]

Vela 的增量价值是浏览器里的看盘、逐笔核对、按时间播放和多图联动。Nautilus 已有 Plotly tearsheet，可继续用于净值、
回撤、统计和 K 线叠加成交。只有定期报告需求时，tearsheet 已覆盖主要用途。 [Vela 工作区][vela-workspace] · [Nautilus 可视化][nautilus-viz]

## 系统可复用的能力

- **独立行情页。** 按交易场所、标的和周期浏览 K 线与成交量。支持放大、拖动、十字光标、常用技术指标和手动画线。
  策略未启动时也可查历史行情。不同页面可嵌入同一图表组件。 [Vela 源码说明][vela-readme] · [Nautilus 行情目录][nautilus-catalog]
- **回测结果审阅。** 按运行 ID 查看原始行情和买卖成交。点选标记查看订单 ID、成交价、数量、手续费及部分成交。
  有记录时可查看提交、拒单、撤单和持仓变化。开源 Vela 提供回放控制及时间轴标记，成交价、限价、止损价等需要定位到价格轴
  的内容，可加渲染图层。 [逐笔成交报表][nautilus-fills] · [Vela 回放][vela-replay] · [标记][vela-marks] · [渲染层 SDK][vela-layers]
- **模拟与实盘只读监控。** 同一个图表组件显示实时行情和引擎发布的订单、成交、持仓快照，标明环境、账户、最后更新时间、
  断流及可用的对账状态。多策略可共用一个 `LiveNode`，每个节点接一次数据出口。 [节点配置][nautilus-live-config] · [实盘对账][nautilus-live]
- **跨运行比较。** 在相同标的和周期上同步视窗、对照不同运行的成交位置与敞口变化。多图可用开源
  `@luxalgo/vela/workspace`，已有页面也可以分别挂载单图。 [Vela 工作区][vela-workspace]

## 集成边界

```text
Nautilus 行情目录 / BacktestEngine / LiveNode
    → 系统统一的只读导出或查询服务
    → 前端 Vela 适配器
    → 行情、回测和监控页面
```

**Nautilus 管采集、行情口径、策略、风控、撮合及对账。** 只读导出或查询服务统一处理权限、时间窗口和账户范围。
前端适配器把系统数据转为 Vela 的 K 线和事件标记，并处理页面加载和销毁。Vela 依赖集中在前端，图表关闭、
重载或异常时，交易进程照常运行。 [Nautilus 架构][nautilus-architecture] · [Vela API][vela-api]

- **行情来源。** 用 `ParquetDataCatalog` 查询历史 `Bar`、`TradeTick` 或 `QuoteTick`，按 `InstrumentId`、`BarType` 和时间窗口取数。
  只有逐笔时，由系统按明确的价格来源和交易时段聚合展示用 K 线。浏览器和交易引擎使用同一数据来源及其版本，
  避免以另一家行情的蜡烛判断成交。Vela 包内提供 Binance、Coinbase、Hyperliquid 的可选 provider 实现，接入系统时注册自己的。
  [Nautilus 行情目录][nautilus-catalog] · [Vela 数据提供方][vela-providers]
- **回测来源。** 由统一运行器在引擎释放前导出订单、成交、持仓和账户快照。使用 `BacktestNode` 且需要缓存时，
  使用 `dispose_on_completion=False`，导出后再释放资源。订单状态可由订单报表查看，逐笔成交用
  `generate_fills_report()`，每笔单独保留。现有导出足以做结果审阅，完整时序回放还需要当时记录的事件顺序。
  [回测缓存生命周期][nautilus-cache-life] · [逐笔成交报表][nautilus-fills]
- **模拟和实盘来源。** 由节点级订阅或消息出口供给独立的只读服务。服务提供带游标的快照和增量，断流、缺序或历史更正时重拉快照。
  序列化和网络发送放在节点事件循环之外。浏览器连接只读服务，交易密钥及下单、撤单入口留在交易服务端。
  消息出口可能在压力或保留期限下丢失更新，完整审计依赖有记录的来源。
  [消息总线外部出口][nautilus-bus] · [事件存储范围][nautilus-event-store]

### 共用数据约定

- **身份与权限。** 用运行环境和运行 ID 或节点 ID 选择数据集，用账户、`InstrumentId`、`BarType` 和时间窗口限定视图。
  行情主键使用完整标的 ID。同账户多策略时，订单、成交和持仓可按有归属的 `strategy_id` 筛选，权益和保证金保持账户口径。
  若同屏展示引擎持仓与交易所净仓，分别标注口径。查看范围由服务端权限控制。 [订单及账户报表][nautilus-reports] · [持仓归属][nautilus-positions]
- **价格与时间。** Vela 的 OHLCV `time` 使用开盘 Unix 毫秒，Nautilus 完整 K 线的 `ts_init` 对齐收盘。导出显式保存
  开盘和收盘，原始纳秒时间、价格、数量和费用以字符串保留。只在绘图边界转为毫秒和 JavaScript `number`，详情和对账继续使用原值。
  [Vela K 线格式][vela-quickstart] · [Nautilus K 线时间约定][nautilus-bar-time]
- **标记与回放。** 按 `client_order_id` 关联订单与成交，保留 `trade_id` 和原始时间用于区分部分成交。Vela 时间轴标记会吸附到
  K 线，同一毫秒的多个事件在明细中仍可按原始记录分别查询。成交报表按订单 ID 排序，事件回放应按运行时保存的序号推进，
  并按光标过滤可见 K 线、事件和明细。只有报表的历史运行可做结果审阅。 [报表排序实现][nautilus-reporter] · [Vela 标记][vela-marks] · [事件存储范围][nautilus-event-store]

## 分阶段采用

1. **首版做单图和离线读数。** 用通用回测导出生成一个包含 K 线、订单及逐笔成交的 JSON 文件，
   放入现有 `/data/runs/<run_id>/`。前端通过 `new Vela(..., { data })` 显示 K 线，
   用 `chart.marks.set()` 和 `mark:click` 联动成交详情。普通行情窗口与回测窗口共用组件，有无运行数据只决定是否叠加交易标记。
   [本地挂载][zk-deploy] · [Vela 离线入口][vela-quickstart] · [Vela 标记][vela-marks]
1. **数据量增大后增加历史查询。** 用一个自定义 `DataProvider` 接只读查询服务。`getBars` 请求指定时间段和周期，
   需要跟盘时再实现 `subscribe`。首屏可用与全历史加载完成分开判断，显示空数据、失败和过期状态。切换标的、周期或运行时
   成组更新 K 线和事件。原生增量更新适合替换末根及追加新根，旧 K 线更正走重新加载。
   [提供方接口][vela-provider-sdk] · [加载生命周期][vela-providers] · [增量实现][vela-stream]
1. **复用到沙盒后再接实盘。** 用同一数据约定接实时快照与增量，验证重连与缺口恢复。按实际需求开多图同步、运行对比，
   或把系统已输出的量化指标做成可选研究图层。图表的基础功能只依赖行情和通用引擎数据。
   [节点配置][nautilus-live-config] · [Vela 工作区][vela-workspace]

### 首版验收

- 用同一个组件打开纯行情和两次交易逻辑不同的回测。两种策略都使用原有代码与通用导出。切换市场、周期和运行时，标记与明细始终跟随数据集。
- 逐笔对照 `generate_fills_report()`。覆盖无交易、同根内多次成交、部分成交和交易时段缺口。同账户多策略时确认筛选后的成交归属，
  并检查账户权益仍按账户汇总。
- 用代表性的行情长度和标记数量测首屏时间、滚动缩放流畅度和浏览器内存。覆盖 WebGL2 与 Canvas 2D 回退，
  多次切换及销毁后检查监听、缓存和订阅是否持续增长。为实时接入另测断网重连、缺序和图表停用时交易进程是否持续工作。
  [渲染选项][vela-options] · [图表生命周期][vela-api]

## 许可证与维护成本

- **开源范围。** `@luxalgo/vela` 与 `@luxalgo/vela-ui` 为 Apache-2.0。采用时保留默认可见署名，或按上游 `NOTICE`
  在同屏提供等效链接。发布分发包时保留许可证及 `NOTICE`。行情分发权益另按数据源条款核对。 [许可证][vela-license] · [署名要求][vela-notice]
- **扩展范围。** 开源核心覆盖基础工作区、自定义行情、绘图和回放 API。官方 Footprint、TPO、订单簿及交易面板等是商业 Pro 模块。
  可选脚本引擎 `@luxalgo/vela-pinets` 和 `pinets` 声明 `AGPL-3.0-only`。首版采用开源核心即可支撑上述验证。
  [开源与 Pro 能力][vela-pro]
- **升级成本。** Vela 仍处于 `0.x`，上游说明 API 会演进。首版固定版本及依赖锁文件，将 Vela 类型和调用集中在前端适配器，
  升级时复测数据加载、回放、标记、缩放及图表销毁。 [npm 发布元数据][vela-npm] · [API 稳定性][vela-faq]

[nautilus-architecture]: ../../concepts/architecture.md
[nautilus-bar-time]: ../../concepts/backtesting/bar-execution.md#bar-timestamp-convention
[nautilus-bus]: ../../concepts/message_bus.md#external-egress-and-ingress
[nautilus-cache-life]: ../../concepts/visualization.md#backtest-result-input
[nautilus-catalog]: ../../concepts/data/catalog.md
[nautilus-event-store]: ../../concepts/event_sourcing.md
[nautilus-fills]: ../../concepts/reports.md#fills-report
[nautilus-live]: ../../concepts/live.md#execution-reconciliation
[nautilus-live-config]: ../../how_to/configure_live_trading.md
[nautilus-positions]: ../../concepts/positions.md
[nautilus-reporter]: ../../../python/nautilus_trader/analysis/reporter.py
[nautilus-reports]: ../../concepts/reports.md
[nautilus-viz]: ../../concepts/visualization.md#available-charts
[vela-api]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/docs/user/api-reference.md#core-methods
[vela-faq]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/docs/user/faq.md#how-stable-is-the-api
[vela-layers]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/docs/contributing/plugin-sdk.md#renderer-layers--registerrendererlayer
[vela-license]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/LICENSE
[vela-marks]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/docs/user/timeline-marks.md
[vela-notice]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/NOTICE
[vela-npm]: https://registry.npmjs.org/@luxalgo%2fvela/0.10.19
[vela-options]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/docs/user/options.md
[vela-pro]: https://docs.luxalgo.com/vela-pro/get-started/why-vela-pro
[vela-provider-sdk]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/docs/contributing/adding-a-data-provider.md
[vela-providers]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/docs/user/data-providers.md
[vela-quickstart]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/docs/user/quickstart.md#step-1--create-a-chart
[vela-readme]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/README.md
[vela-replay]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/docs/user/api-reference.md#chartreplay--the-bar-replay-control-surface
[vela-source]: https://github.com/LuxAlgo/Vela/tree/6a691039b66d98269e952a1e110935f8dc3af233
[vela-stream]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/src/core/engine/EngineOrchestrator.ts#L1801-L1828
[vela-workspace]: https://github.com/LuxAlgo/Vela/blob/6a691039b66d98269e952a1e110935f8dc3af233/docs/user/workspace.md
[zk-deploy]: ../deploy/README.md#数据挂载
