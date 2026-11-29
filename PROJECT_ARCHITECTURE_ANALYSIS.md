# NautilusTrader 项目架构与开发导航

本文基于 `develop` 的 `82546a128c6ae25bfde04195dbf99ae6590c0ef5`。这个快照的 Rust workspace 版本为 `0.69.0`，Python 发行版本为 `2.0.0rc10`。分析覆盖共享内核、实盘、回测、沙盒、数据与状态存储、语言边界、扩展和工程验证。交易所能力以各集成文档和实际客户端实现为准。 [Cargo 工作区](Cargo.toml) · [Python 构建配置](python/pyproject.toml)

**接到任务先找业务动作的拥有者。** 场所协议进 adapter，市场数据处理进 `data`，策略行为进 `trading`，下单准入进 `risk`，订单与持仓的事件应用进 `execution`，账户派生和估值进 `portfolio`。跨组件的装配归 `system`，实盘调度和对账的编排归 `live`，历史重放和模拟交易所归 `backtest`。常见任务和测试入口见[任务定位表](#5-任务定位表)。

## 架构图与数据流程图

| 图 | 怎么读 |
| --- | --- |
| [系统架构图](.archify/architecture-nautilustrader-20261127-120000/nautilustrader-architecture.html) | 从 Rust / Python 入口看 LiveNode 或 BacktestNode，再看共享内核、交易链、客户端和可选存储。箭头表示运行时交互或装配，Cargo 方向见下文依赖矩阵。 |
| [交易数据流程图](.archify/dataflow-nautilustrader-20261127-120000/nautilustrader-dataflow.html) | 对照实时行情与历史数据两个入口，沿行情发布、策略回调、风控、执行回报、状态更新及可选记录走一遍。 |

图为 Archify 交互式 HTML。下载后可独立打开。选中节点可查看职责和固定到本次 commit 的源码证据。

## 1. 系统如何组成

`NautilusKernel` 是运行时装配根。它创建环境时钟、日志、本线程 MessageBus 和共享 Cache，再装配 Portfolio、RiskEngine、ExecutionEngine、OrderEmulator、DataEngine、Trader，注册各引擎的类型化端点。Catalog、Streaming Writer、Cache 数据库及 Event Store 由 feature、配置或注入决定。Node 拥有驱动方式，Kernel 拥有共享组件及生命周期。 [内核装配](crates/system/src/kernel.rs#L359) · [时钟工厂](crates/system/src/clock_factory.rs#L60)

| 环境 | 输入和时间 | 执行方式 | 入口与适用任务 |
| --- | --- | --- | --- |
| Backtest | 已准备的 `Data` / `DataBatch`，或 DataCatalog；虚拟时钟随 `ts_init` 推进 | `BacktestExecutionClient` 把命令交给 `SimulatedExchange`，由模拟撮合及费用、延迟、成交模型生成回报 | 低层 `BacktestEngine` 适合程序化组装；`BacktestNode` 适合配置驱动的多次运行、整批或流式加载。[引擎](crates/backtest/src/engine.rs) · [节点](crates/backtest/src/node.rs) |
| Live | 实盘客户端输入；实时时钟；Tokio 后台任务经通道把事件送回所属线程 | `ExecutionClient` 通过场所协议提交，处理回报及报告；可配置启动和周期性对账 | `LiveNodeBuilder` 注册工厂，`LiveNode` 管连接、调度、恢复和关停。[构建器](crates/live/src/node/builder.rs#L567) · [节点](crates/live/src/node/mod.rs) |
| Sandbox | LiveNode、真实行情、实时时钟 | `SandboxExecutionClient` 用本地模拟账户和每品种 `OrderMatchingEngine` 执行；撮合核心与回测共享 | 用于实时接入和订单演练。交易场所的真实执行语义仍由相应正式适配器及场所决定。[Sandbox 工厂](crates/adapters/sandbox/src/factory.rs) · [模拟客户端](crates/adapters/sandbox/src/execution.rs#L83) |

实盘普通启动沿数据客户端连接、品种就绪、执行客户端连接、按配置对账、启动用户组件推进。启动过程要处理连接期间进入的事件和超时；常规循环继续负责维护任务及有序关停。配置 Event Store 的 `replay_from_run_id` 是专门的状态恢复模式，需要 `load_state=true`，恢复时跳过启动交易引擎、连接客户端、启动策略和实盘对账。Python 的 `run()` 与宿主 asyncio 的 `run_async()` 共用主要生命周期，停止与信号归属随运行方式变化。 [LiveNode 启动与循环](crates/live/src/node/mod.rs#L1106) · [Kernel 恢复](crates/system/src/kernel.rs#L754) · [Python 运行模式](docs/concepts/live.md)

## 2. 四条需要能追到源码的链路

### 2.1 实盘行情、订阅和历史请求

1. Adapter 的 HTTP、WebSocket 或专用协议层处理认证、重连、快照和场所字段，再由 DataClient 映射为 `Data`、`DataEvent` 或请求响应。后台通道和 `AsyncRunner` 把输入交给类型化 DataEngine 端点。 [DataClient 端口](crates/common/src/clients/data.rs#L61) · [场所实现示例](crates/adapters/binance/src/spot/data.rs#L1039) · [Runner 派发](crates/live/src/runner.rs#L564)
2. DataEngine 按行情种类处理。报价、成交和 Bar 的常规路径尝试更新 Cache 后发布类型化主题；订单簿 delta / depth 则通过行情主题交给维护托管盘口的订阅者。合成行情、订单簿快照、聚合 Bar、连续期货、期权链及价差报价有各自的处理分支。Actor、Strategy 和 Portfolio 按订阅消费相应数据。 [行情派发](crates/data/src/engine/dispatch.rs) · [托管订单簿](crates/data/src/engine/book.rs) · [行情引擎](crates/data/src/engine/mod.rs)
3. 订阅路由按显式 `ClientId`、场所映射、默认客户端处理。显式 ID 找不到时保留失败语义；同一逻辑订阅可有多个 owner，最后一个 owner 释放后从原路退订。回测的特殊订阅路由与普通历史请求的客户端选择规则有独立分支。 [注册与路由](crates/data/src/engine/registry.rs) · [订阅所有权](crates/data/src/subscription.rs)
4. 历史请求用 correlation ID 匹配返回。启用并配置目录后，可读已覆盖区间，再从客户端补缺；多段或多腿结果按请求管线合并。写回取决于 `update_catalog`、成功与完整性条件，需保留 limit、类型与部分响应的语义。 [请求入口](crates/data/src/engine/mod.rs#L1593) · [目录计划与写回](crates/data/src/engine/streaming.rs) · [历史数据目录](docs/concepts/data/catalog.md)

### 2.2 订单意图、风控、执行和回报

1. 策略校验本地订单初始状态、重复 ID 等条件，加入 Cache、发 `OrderInitialized`。存在本地触发配置时先走 OrderEmulator，存在执行算法 ID 时交给注册算法，普通提交送 RiskEngine。模拟器可订阅行情并在触发时释放订单；执行算法可生成子单，例如 TWAP。修改、取消、查询及算法的实际命令路由要看各自入口。 [策略下单](crates/trading/src/strategy/mod.rs#L2403) · [本地订单模拟](crates/execution/src/order_emulator/emulator.rs) · [执行算法](crates/trading/src/algorithm/mod.rs)
2. RiskEngine 校验交易状态、限频、价格和数量、名义价值、reduce-only、账户余额或保证金及在途预留等。通过的普通提交交给 ExecutionEngine；本地拒绝形成相应业务事件。 [风控入口](crates/risk/src/engine/mod.rs#L584) · [配置](crates/risk/src/engine/config.rs)
3. ExecutionEngine 根据命令和缓存上下文选择显式客户端、账户相关路由、品种场所路由或默认客户端；外部客户端可经专用总线主题。随后执行客户端负责场所参数和 I/O。超时或断连时可能只有在途状态；是否接受、拒绝或成交，要用相应场所回报或合规的对账证据判定。 [执行路由](crates/execution/src/engine/mod.rs#L2203) · [执行客户端端口](crates/common/src/clients/execution.rs#L107) · [执行策略与证据](docs/concepts/execution/policies.md)
4. Live Runner 将订单事件交给 ExecutionEngine，执行报告交给对账端点，账户状态可直接交给 Portfolio。ExecutionEngine 用 client/venue order ID 找订单，应用订单状态机及成交，处理重复、超量、修订及持仓 ID，再更新 Cache，向策略或 Portfolio 发送相应订单、持仓事件。Portfolio 更新账户及估值，Submitted、Accepted 和 Filled 是不同订单状态。对账用外部证据校准本地状态。 [实盘回报派发](crates/live/src/runner.rs#L615) · [执行事件处理](crates/execution/src/engine/mod.rs#L3157) · [订单状态机](crates/model/src/orders/mod.rs#L823) · [组合事件注册](crates/portfolio/src/portfolio.rs#L348)
5. 实盘 `LiveNode` 管对账的启动、周期任务和超时；`ExecutionManager` 管协调和本地跟踪，`execution/reconciliation` 提供共用对账规则。看漏单、重复成交、外部订单或重启差异时，先定位证据来自场所报告、缓存历史、在途跟踪还是策略生成的意图，再修改对应拥有者。 [实盘对账入口](crates/live/src/node/reconciliation.rs) · [执行管理](crates/live/src/execution/manager.rs#L158) · [对账规则](crates/execution/src/reconciliation/mod.rs)

### 2.3 历史输入、时钟与模拟撮合

BacktestNode 可整批读入数据，也可把多个输入流按 `ts_init` 合并。分块读取保持同一时间戳及必要盘口帧的边界；同时间戳的细分排序走 replay iterator，DeFi 路径另含区块位置等排序信息。低层 Engine 也可以接收用户给定的数据批次。 [数据加载](crates/backtest/src/node.rs#L445) · [回放合并](crates/data/src/replay/iterator.rs) · [数据迭代器](crates/backtest/src/data_iterator.rs)

每轮推进模拟时钟后，对同一行先更新适用的模拟交易所，再进 DataEngine。因此策略观察这条行情之前，模拟市场已获得该行。该行派发之后，处理延迟的命令与交易所队列；在时间戳边界处理剩余定时器和模拟模块。成交通过共享执行语义返回。盘口级别、成交模型、手续费、延迟、账户类型、保证金和 Bar 内成交规则都会改变结果。 [逐行顺序](crates/backtest/src/engine.rs#L987) · [模拟交易所](crates/backtest/src/exchange.rs) · [执行模型](crates/execution/src/models/mod.rs) · [模拟成交文档](docs/concepts/backtesting/execution-flow.md)

### 2.4 工作状态、历史目录、跨进程消息和恢复

| 路径 | 保存或传输什么 | 拥有者、依赖和边界 |
| --- | --- | --- |
| Cache 与 Cache backing | 内存中的品种、订单、仓位、账户、部分市场数据、组件状态和索引 | `nautilus_common::cache::Cache` 提供工作集，`CacheView` 向适配器暴露受限只读视图；可注入 `CacheDatabaseAdapter`。Redis 与 PostgreSQL 是可选实现，异步写入的排队、提交与错误语义由后端决定。 [Cache](crates/common/src/cache/mod.rs) · [存储端口](crates/common/src/cache/database.rs#L150) · [后端](crates/infrastructure/src/lib.rs) |
| DataCatalog / Streaming Writer | 历史行情、参考数据、可查询的列式记录与可选运行输出 | `persistence` 提供 Catalog Reader/Writer 工厂和 Parquet 后端，Arrow Schema/RecordBatch 由 `serialization` 定义，DataFusion 查询，`object_store` 提供本地及 feature 启用的对象存储能力。可选 Streaming Writer 订阅记录，默认 Feather sink，可按配置提升到 Catalog。 [目录端口](crates/persistence/src/catalog/traits.rs) · [Parquet](crates/persistence/src/backend/parquet/catalog/mod.rs) · [记录端](crates/system/src/kernel.rs#L198) |
| 外部 MessageBus backing | 按配置跨进程发布或接收消息 | `common` 声明 backing 端口，Redis 提供 Stream 实现，LiveNode 作配置化 ingress。依赖过滤、序列化和订阅配置；恢复节点状态走专门的工作状态或事件恢复链。 [端口](crates/common/src/msgbus/backing.rs) · [Redis 消息流](crates/infrastructure/src/redis/msgbus.rs) |
| Event Store | 受支持的运行消息、序列、快照锚点和可选行情标记 | `system` 定义注入接缝，`event_store` 提供捕获、受限 writer、后端、校验及恢复。redb 后端按 run 保存日志；状态恢复依序号 `seq` 应用快照后的尾部。市场数据取证可能需要配对的 Catalog 切片和侧车标记。 [注入接口](crates/system/src/event_store.rs) · [Event Store](crates/event_store/src/kernel.rs) · [回放](crates/event_store/src/replay.rs) · [覆盖范围](docs/concepts/event_sourcing.md) |

## 3. 模块设计与编译依赖

下表按根 [Cargo 工作区](Cargo.toml) 及各 crate 的 `[dependencies]` 整理，覆盖 47 个 workspace member，包括 21 个适配器及 1 个教程 crate。箭头方向为「本行模块依赖目标」，列出直接的仓库内生产依赖，`（可选）` 来自 Cargo feature。开发测试依赖、外部依赖和对外运行消息另见相关段落。按当前版本开发时，优先在拥有业务规则的一层修复，再到上层约束公共调用路径。

### 3.1 领域、运行时与交易

| 模块 | 负责什么，从哪里进 | 直接内部依赖 |
| --- | --- | --- |
| [core](crates/core/src/lib.rs) | `UnixNanos`、UUID、正确性检查、时间、路径、参数、基础序列化；供各层复用的底层语义。 | 无 |
| [model](crates/model/src/lib.rs) | 标识、品种、定点数、行情、订单类型及事件状态机、持仓、账户、订单簿、执行报告、场所枚举及可选 DeFi 模型。领域约束在这里定义。 | core、macros |
| [common](crates/common/src/lib.rs) | Actor/Component 生命周期、Clock、MessageBus、Cache/CacheView、类型化消息和客户端/工厂端口、节流、日志、运行器桥接。多个核心组件通过此层共享契约。 | core、model；indicators、serialization（可选） |
| [data](crates/data/src/engine/mod.rs) | DataEngine、客户端路由、订阅所有权、历史请求和相关 ID、托管订单簿、Bar 聚合、合成行情、连续期货、价差、期权链、回放迭代。 | common、core、model；persistence（可选） |
| [execution](crates/execution/src/lib.rs) | ExecutionEngine、客户端选择、订单事件应用、成交与仓位、OMS、结算、对账规则、OrderEmulator、本地撮合及 fee/fill/latency models。场所适配器实现命令细节。 | common、core、model |
| [risk](crates/risk/src/engine/mod.rs) | RiskEngine 的交易状态、准入、可用资金、在途预留、reduce-only、额度和节流。修改风控时验证通过、拒绝和释放路径。 | common、core、execution、model、portfolio |
| [portfolio](crates/portfolio/src/portfolio.rs) | `AccountsManager` 及 Portfolio 状态。接收账户、订单、持仓和市场价格，计算余额相关输出、保证金、敞口、已实现和未实现 PnL。 | analysis、common、core、model |
| [trading](crates/trading/src/lib.rs) | Strategy、ExecAlgorithm、交易时段、Orders/positions 回调和用户策略的交易动作。独立的行情消费者可用 `nautilus_common::actor::DataActor`。 | analysis、common、core、execution、model、portfolio；indicators（可选） |
| [system](crates/system/src/kernel.rs) | Kernel、Trader、Controller、时钟工厂、组件注册和生命周期；在节点之下统一连接引擎与共享资源。 | common、core、data、execution、model、portfolio、risk、trading；persistence（可选） |
| [live](crates/live/src/lib.rs) | AsyncRunner、Node/Builder、场所连接与运行模式、调度、对账生命周期、恢复、实盘 socket 组件和订单簿同步辅助。 | common、core、execution、model、network；data、persistence、portfolio、risk、system、testkit、trading（可选） |
| [backtest](crates/backtest/src/lib.rs) | 模拟时钟驱动、单次/批量运行、历史分块和排序、模拟交易所、回测 clients、费用和延迟接线；含外汇展期、CFD 隔夜费等模拟模块和结果。 | analysis、common、core、data、execution、model、portfolio、risk、system、trading；persistence（可选） |

`trading` 通过 `common` 的消息端点把普通订单送给 `risk`，因此没有对 `risk` 的直接 Cargo 依赖。相似地，`execution` 经消息传递通知 Portfolio，依赖方向保留在领域和端口层。新增互调前先确认它需要命令端点、发布主题、只读状态查询，还是配置时注入的拥有者。 [策略提交](crates/trading/src/strategy/mod.rs#L2479) · [执行到组合端点](crates/execution/src/engine/mod.rs#L4268) · [消息路由](crates/common/src/msgbus/switchboard.rs)

### 3.2 数据、基础设施与工程模块

| 模块 | 负责什么，从哪里进 | 直接内部依赖 |
| --- | --- | --- |
| [serialization](crates/serialization/src/lib.rs) | Arrow Schema、RecordBatch、自定义数据编解码及显示；可选 SBE；公开 core 的 MessagePack 能力。适配器线协议也可能有自己的编码。 | core；macros、model（可选） |
| [persistence](crates/persistence/src/lib.rs) | Catalog 抽象、工厂和 worker、Parquet 读取与写入、DataFusion 会话、本地/对象存储、Feather Writer。 | common、core、model、serialization |
| [event_store](crates/event_store/src/lib.rs) | Bus capture、持久化序列、run 清单、快照锚点、完整性校验和恢复。停止交易与写入故障的关联由其接缝和配置决定。 | common、core、execution、model、system；persistence（可选） |
| [infrastructure](crates/infrastructure/src/lib.rs) | Redis Cache/Stream 与 PostgreSQL Cache 等可选实现，承接已定义的端口和后端连接、批次、查询及迁移。 | common、core、cryptography、model |
| [network](crates/network/src/lib.rs) | HTTP、WS、socket、transport、超时重试、退避及限频；场所协议和业务请求由 adapter 决定。 | core、cryptography |
| [cryptography](crates/cryptography/src/lib.rs) | 加密 provider 和 TLS 公共配置。签名输入和认证字段规则多在 adapter。 | 无 |
| [indicators](crates/indicators/src/lib.rs) | 指标 trait、移动平均、盘口、动量、比率和波动率；供 Actor/Strategy 调用或注册。 | core、model |
| [analysis](crates/analysis/src/lib.rs) | `PortfolioAnalyzer`、指标接口、统计和快照；Python 辅助层生成报表和可视化。 | core、model |
| [plugin](crates/plugin/src/lib.rs) | 原生 guest SDK、ABI 清单、FFI 边界和组件表。开源 LiveNode 保留配置及生命周期接缝，动态装载宿主在本仓库之外。 | model；core（可选） |
| [macros](crates/macros/src/lib.rs) | 编译期派生和代码生成，包括自定义数据相关宏；编码约定与实际消费者需一同核对。 | 无 |
| [testkit](crates/testkit/src/lib.rs) | fixtures、stubs、网络及客户端测试辅助、适配器规格验证支持。 | common、core；model、network、serialization、trading（可选） |
| [cli](crates/cli/src/bin/cli.rs) | 独立 `nautilus` CLI，面向数据库或数据目录运维，支持启用后的链上命令。 | common、core、infrastructure、model、persistence；blockchain（可选） |
| [pyo3](crates/pyo3/src/lib.rs) | 汇集各 crate 的 Python 扩展子模块，选择绑定 features 和 venue adapter，生成 Python 类型信息。业务实现的绑定靠近所属 crate。 | analysis、backtest、common、core、data、execution、indicators、infrastructure、live、model、network、persistence、portfolio、risk、serialization、system、testkit、trading；各 adapter（可选） |
| [nautilus-trader 聚合 crate](crates/lib.rs) | 聚合少量稳定核心入口，Rust 使用者按功能引入独立运行时和适配器 crate。 | common、core、model |
| [教程 workspace member](examples/tutorials/Cargo.toml) | Rust 教程与可运行示例，按示例选择依赖。 | backtest、coinapi、common、core、data、databento、execution、finfeed、lighter、live、model、persistence、trading（均可选） |

依赖的几个边界直接影响改动范围。Event Store 依赖 `system` 实现它声明的注入接口，Kernel 通过该接口使用实现。存储协议的改变应从端口和生产者查起。Cargo 约束 Arrow/Parquet 与 DataFusion 的版本，并要求 `object_store` 小版本兼容。CLI 和 Python 构建可以启用比单独 Rust crate 更宽的功能，因此需核对出问题的构建目标及 feature 组合。 [Event Store 清单](crates/event_store/Cargo.toml) · [Python 扩展清单](crates/pyo3/Cargo.toml) · [Workspace 依赖](Cargo.toml) · [插件说明](docs/developer_guide/plugins.md)

### 3.3 适配器怎么拆

| 所属能力 | Workspace 中的目录 |
| --- | --- |
| 场所数据与执行接口 | `architect_ax`、`betfair`、`binance`、`bybit`、`coinbase`、`deribit`、`derive`、`dydx`、`hyperliquid`、`interactive_brokers`、`kalshi`、`kraken`、`lighter`、`okx`、`polymarket` |
| 数据供应商和历史接入 | `coinapi`、`databento`、`finfeed`、`tardis` |
| 链上 | `blockchain` 提供 DeFi 数据能力，另含实验性的 Rust Uniswap V3 执行路径。 |
| 实盘模拟 | `sandbox` 消费实盘行情，用本地品种撮合和账户状态模拟执行。 |

单个适配器通常从 `config`、`factories`、底层协议/解析、`data`、`execution` 和可选 Python 导出进入。开发者先对照品种与订单能力表，再检查 HTTP 参数、WS 订阅、ID 映射、精度和回报。只有跨多个场所成立的规则，才适合进共享 DataEngine、ExecutionEngine、Network 或 Model。复用上的典型边界是 HTTP 重试机制在 Network，某场所的一次委托可否重试和如何判定结果在执行策略与 adapter。外部 Python adapter 也可独立发布，经 Python 客户端端口接入已安装 wheel，按端口约束使用只读缓存和所属线程。 [适配器目录](crates/adapters) · [维护范围](ADAPTERS.md) · [各场所能力](docs/integrations) · [实现指南](docs/developer_guide/adapters.md) · [Python 适配器](docs/developer_guide/python_adapters.md)

每个 adapter 都直接依赖 `common`、`core`、`model`，并把 `system` 声明为可选依赖。下表列出余下的仓库内直接生产依赖，便于判断改动是否会碰到撮合、网络或序列化。

| 适配器 | 其余直接依赖 |
| --- | --- |
| [architect_ax](crates/adapters/architect_ax/Cargo.toml)、[coinapi](crates/adapters/coinapi/Cargo.toml)、[coinbase](crates/adapters/coinbase/Cargo.toml)、[derive](crates/adapters/derive/Cargo.toml)、[dydx](crates/adapters/dydx/Cargo.toml)、[finfeed](crates/adapters/finfeed/Cargo.toml)、[kalshi](crates/adapters/kalshi/Cargo.toml)、[okx](crates/adapters/okx/Cargo.toml) | `live`、`network` |
| [betfair](crates/adapters/betfair/Cargo.toml)、[deribit](crates/adapters/deribit/Cargo.toml)、[hyperliquid](crates/adapters/hyperliquid/Cargo.toml) | `live`、`network`、`serialization`（可选） |
| [binance](crates/adapters/binance/Cargo.toml) | `live`、`network`、`serialization` |
| [blockchain](crates/adapters/blockchain/Cargo.toml) | `infrastructure`、`live`、`network` |
| [bybit](crates/adapters/bybit/Cargo.toml) | `execution`、`live`、`network`、`serialization`（可选） |
| [databento](crates/adapters/databento/Cargo.toml) | `live`（可选）、`network`（可选）、`serialization`（可选） |
| [interactive_brokers](crates/adapters/interactive_brokers/Cargo.toml) | `execution`（可选）、`live`、`network`（可选） |
| [kraken](crates/adapters/kraken/Cargo.toml) | `execution`（可选）、`live`、`network` |
| [lighter](crates/adapters/lighter/Cargo.toml)、[polymarket](crates/adapters/polymarket/Cargo.toml) | `execution`、`live`、`network` |
| [sandbox](crates/adapters/sandbox/Cargo.toml) | `execution` |
| [tardis](crates/adapters/tardis/Cargo.toml) | `live`、`network`、`persistence`（可选）、`serialization`（可选） |

### 3.4 外部技术依赖与影响范围

| 依赖 | 直接影响 |
| --- | --- |
| Tokio、Hyper、WebSocket transport、rustls | 实盘后台运行时、HTTP、WS、TLS；网络任务通过通道回核心。改重试、心跳、限频及连接管理查 `network` / `cryptography` 和场所配置。 |
| `rust_decimal`、Serde | 交易输入的十进制转换及序列化边界。交易值的内存和 wire 表示还须对照 Model 定点类型、品种精度及协议/目录 schema。 |
| Arrow、Parquet、DataFusion、`object_store` | 批、列式存储、查询和对象存储；一起核对版本与 feature，尤其 Arrow/Parquet 主版本及 pre-1.0 的 `object_store` 小版本。 |
| Redis、SQLx/PostgreSQL、redb | Redis 可承担工作状态和外部流，PostgreSQL 用于可选 Cache 后端，redb 用于 Event Store 日志。部署只需配置使用的路径。 |
| PyO3、maturin、uv | Rust 到 Python 类型/回调、wheel 构建和 Python 环境。修改绑定要核对 Rust feature、Python 导出、类型提示与运行时两端。 |
| Clap、madsim、cargo-nextest、pytest | 分别用于运维 CLI、受控模拟调度、Rust 测试和 Python 测试；与生产交易路径的依赖按各构建目标区分。 |

各 crate 如何启用这些能力见 [Cargo workspace](Cargo.toml)、[Network](crates/network/Cargo.toml)、[Persistence](crates/persistence/Cargo.toml)、[Infrastructure](crates/infrastructure/Cargo.toml)、[Event Store](crates/event_store/Cargo.toml) 与 [Python 构建](python/pyproject.toml)。

## 4. 工程思想与技术权衡

| 决策 | 收益 | 成本与开发约束 |
| --- | --- | --- |
| 统一领域模型，场所经端口接入 | 同一策略对接实盘、沙盒和回测；风险与订单逻辑共享。 | 映射要保留场所证据、能力差异及精度。跨场所抽象漏掉语义时，先用显式配置、类型和能力表描述。 |
| 价格、数量、金额使用定点及显式精度 | 避免二进制浮点污染交易和会计不变量。 | 标准型用 64 位原始整数、9 位全局小数刻度，高精度用 128 位、16 位。Price/Money 有符号、Quantity 无符号；精度组合影响尺寸、ABI、转换和旧数据读取。行级值的品种精度与全局刻度是两个概念，Arrow 目录 schema 也有独立契约。 |
| 单线程交易核心，I/O 并发 | 使用 `Rc<RefCell<_>>` 与线程本地 MessageBus 缩小共享状态并发面；网络、存储可在各自后台任务工作。 | 同步策略回调阻塞核心；Rust 和 Python 回调都受核心调度约束。实盘有七条内部无界 MPSC 通道，分优先级轮询，数据命令与事件可交替。拥塞时须区分哪条队列、哪个消费者，没有统一背压或跨通道全序。 |
| 类型化消息和不可变事件 | 清晰区分命令意图、观测事实及派生状态；多个组件能共享相同逻辑输入。 | Engine 通过端点和主题间接耦合。修改时要检查重入、可变借用、发布顺序和同类事件的订阅者。当前生产 actor/strategy 回调仍同步，已有私有排队原语与 drain 边界。回调读取运行时 Cache，可看到处理到该时刻的状态。 |
| 本地持仓状态与外部执行证据对账 | 可处理中断、重启、重送、外部订单与成交归属。 | 本地拒绝、场所拒绝、超时未知和对账推断的状态必须区分。缓存写入或入队的成功早于异步持久化提交时，不具备端到端 exactly-once。进程退出后，场所挂单可能继续工作。 |
| 可靠性优先，按故障边界停止 | 对非法数字、状态和输入尽早失败，以显式错误处理预期网络、存储及业务失败。 | Release `panic=abort`。故障须由可证明的隔离边界处理，严重状态失真依靠停止、监控重启、可用的恢复证据和对账。 |
| 时间、随机性和外部输入可控制 | 虚拟时钟、可配置成交模型、受控调度、固定 seed 提高实验及回归可复现性。 | 回测要保留数据序、模型与配置；生产场所、网络与真实账户行为仍有独立变量。DST 的支持边界由测试合同定义。 |
| 多种存储职责分立 | Cache 优化热读，Parquet/Arrow 优化列式研究，Redis Stream 提供传输，Event Store 提供运行状态恢复及审计。 | 四条路径不同步提交，恢复覆盖取决于已启用的记录、后端、事件类型和可复现市场输入；改 schema、持久化字段或恢复策略须验证历史兼容。 |
| Rust 核心与 PyO3 包装 | 交易路径复用 Rust 实现，Python 保留研究和策略表达、安装与类型提示体验。 | 需要检查 Python 所有权、GIL、线程归属、异常映射、wheel feature 和生成产物。带 I/O 的 Python adapter 还要检查自己的命令队列、顺序与容量策略。 |
| 可选 feature 和插件端口 | 能为独立 Rust 部署、Python wheel、数据处理、沙盒等场景选择依赖。 | 「已编译」和「运行时已启用」要逐项检查。插件 guest SDK 的边界、缓存后端、SBE、DeFi 和流式目录都有独立特性与运行配置。 |

交易数据的底层证据见[定点实现](crates/model/src/types/fixed.rs)、[Arrow 列格式](crates/serialization/src/arrow/mod.rs)、[执行策略](docs/concepts/execution/policies.md)和[事件存储合同](docs/concepts/event_sourcing.md)。当前实现、设计目标及它们的差距见[工程设计原则](docs/developer_guide/design_principles.md)、[回调派发设计](docs/developer_guide/callback_dispatch.md)、[运行时一致性合同](docs/developer_guide/runtime_conformance.md)和[实盘调度](docs/concepts/live.md#dispatch-priority-and-overload-behavior)。

## 5. 任务定位表

从「第一落点」读实际公共入口，再沿「联查」找行为依赖和跨层影响。最后选一项能复现业务错误的检查。场所差异用适配器测试覆盖，跨环境语义用共享模块和正常入口覆盖。

| 收到的任务 | 第一落点 | 联查及最小验证位置 |
| --- | --- | --- |
| 新策略信号、接行情、定时器、策略回调 | 应用策略或 [Strategy](crates/trading/src/strategy/mod.rs)、[DataActor](crates/common/src/actor/data_actor.rs) | [Trader 注册](crates/system/src/trader.rs)、[示例](examples)、[Python 策略测试](python/tests/unit/trading)。检查注册、订阅、生命周期和回调看到的状态。 |
| 新指标、波动率或研究统计 | [indicators](crates/indicators/src)，组合统计则 [analysis](crates/analysis/src) | Model 数据类型、Portfolio 快照、[Python 报表](python/nautilus_trader/analysis)。指标用固定输入验证更新与重置；统计核对手续费和样本尺度。 |
| 新场所、登录、HTTP/WS 字段、某场所读写异常 | [对应 adapter](crates/adapters) | [客户端端口](crates/common/src/clients)、[工厂](crates/common/src/factories/client.rs)、[Network](crates/network/src)。用协议 fixture 和相应 adapter 测试核对坏数据、断线、重订阅、ID 与精度。 |
| 行情重复订阅、缺行情、历史请求补缺、请求响应 | [DataEngine](crates/data/src/engine/mod.rs)、[订阅状态](crates/data/src/subscription.rs) | Actor、adapter、Catalog，定位 [DataEngine 集成测试](crates/data/tests/integration/engine) 的 subscriptions、historical、catalog 和 pipelines。 |
| 盘口错乱、合成报价、聚合 Bar、连续期货、期权链 | [data 引擎子模块](crates/data/src/engine)、[聚合器](crates/data/src/aggregation.rs) | [盘口模型](crates/model/src/orderbook)、[实盘簿同步](crates/live/src/book)，检查 snapshot/delta 顺序、边界帧和数据时间。 |
| 价格、数量、金额格式、品种、订单类型或事件约束 | [Model](crates/model/src)、[Core](crates/core/src) | [Model 集成测试](crates/model/tests/integration)、[Arrow](crates/serialization/src/arrow)、[Python Model 测试](python/tests/unit/model)。检查两种精度、序列化与旧数据。 |
| 风控限额、余额与预留、reduce-only、限速 | [RiskEngine](crates/risk/src/engine/mod.rs) | Cache、Portfolio、ExecutionEngine；[风控测试](crates/risk/tests/risk_engine.rs) 验证拒绝、通过、在途释放和批量交互。 |
| 委托路由、成交重复、撤单状态、订单/仓位归属 | [ExecutionEngine](crates/execution/src/engine/mod.rs) | Model 状态机、venue 回报映射、策略及 Portfolio 消费者；[执行集成测试](crates/execution/tests/integration) 检查部分成交、修订、乱序、净额/对冲。 |
| 本地止损触发、策略订单算法、模拟撮合 | [OrderEmulator](crates/execution/src/order_emulator)、[ExecAlgorithm](crates/trading/src/algorithm)、[MatchingEngine](crates/execution/src/matching_engine) | 前者由行情触发释放，中者负责算法与子单，撮合改动联查 [回测交易所](crates/backtest/src/exchange.rs) 及 [Sandbox](crates/adapters/sandbox/src/execution.rs)。 |
| 实盘卡住、连接/重启恢复、对账周期、外部订单 | [LiveNode](crates/live/src/node/mod.rs)、[AsyncRunner](crates/live/src/runner.rs)、[实盘对账](crates/live/src/node/reconciliation.rs) | [对账算法](crates/execution/src/reconciliation)、[实时执行管理](crates/live/src/execution)、[实盘集成测试](crates/live/tests/integration)，验证超时、重启、在途事件和停止条件。 |
| 回测与预期不一致、相同时间戳、Bar 成交假设 | [BacktestEngine](crates/backtest/src/engine.rs)、[BacktestNode](crates/backtest/src/node.rs) | [回测执行模型](crates/execution/src/models)、[回放迭代器](crates/data/src/replay/iterator.rs)、[回测测试](crates/backtest/tests)、[Python 回测验收](python/tests/acceptance/test_backtest.py)。 |
| 账户余额、保证金、PnL、换汇、敞口或报表 | [Portfolio](crates/portfolio/src/portfolio.rs)、[AccountsManager](crates/portfolio/src/manager.rs) | Model 账户和持仓、Cache 的估值来源、Analysis；按成交、费用、mark/quote、已实现与未实现拆验证。 |
| Parquet 列、目录性能、对象存储、导入导出 | [Persistence](crates/persistence/src)、[Arrow 编码](crates/serialization/src/arrow) | DataEngine 请求、Catalog 查询时钟、[Python 目录测试](python/tests/persistence)。分别用往返、范围查询、老数据和 feature 组合验证。 |
| 缓存索引、Redis/PostgreSQL、外部总线接入 | [Common Cache](crates/common/src/cache)、[Infrastructure](crates/infrastructure/src) | [MessageBus 端口](crates/common/src/msgbus/backing.rs)、[实盘测试](crates/live/tests/integration)、[基础设施测试](crates/infrastructure/tests)。区分内存应用、异步写入和外部订阅。 |
| 运行日志完整性、快照、恢复、审计回放 | [Event Store](crates/event_store/src) | [Kernel 注入](crates/system/src/event_store.rs)、[Event Store 测试](crates/event_store/tests)，验证捕获范围、序号、损坏/截断、快照后重放与缺失目录。 |
| Python 导入、签名、绑定异常、wheel 或类型提示 | 功能 crate 的 `src/python/`、[PyO3 扩展聚合](crates/pyo3/src/lib.rs)、[Python 公开包装](python/nautilus_trader) | [构建清单](python/pyproject.toml)、[Python 测试](python/tests)、`make py-stubs`。公开导入与可选绑定按实际 wheel 验证。 |
| 自定义行情或跨 Rust/Python 策略的数据类型 | [Model 数据注册](crates/model/src/data/registry.rs)、[自定义数据说明](docs/concepts/custom_data.md) | DataEngine、Actor、Arrow 注册与 Catalog，验证对象、订阅和历史存储的往返。 |
| 到期、现金结算、资金费或隔夜费 | [执行结算](crates/execution/src/engine/settlement.rs)；回测和沙盒联查 [撮合结算](crates/execution/src/matching_engine/settlement.rs) 与 [回测模块](crates/backtest/src/modules) | Model 事件及 Portfolio，检查价格证据、账户金额、重复事件和模拟规则。 |
| 策略状态恢复、组件移除或残留订阅 | [Trader 生命周期](crates/system/src/trader.rs#L1489)、[Actor hooks](crates/common/src/actor/data_actor.rs) | DataEngine 订阅所有权、Cache backing、Node 启动。验证恢复状态、解除 topic 和退订动作。 |
| 组件装配、配置默认值、关停顺序 | [Kernel](crates/system/src/kernel.rs)、[Live Builder](crates/live/src/node/builder.rs)、[Backtest 配置](crates/backtest/src/config.rs) | [Python 配置表面](python/nautilus_trader/config)、[组件行为](crates/common/src/component.rs)，测试默认、关掉可选能力、启动失败与部分初始化清理。 |

## 6. 构建、测试与发布入口

- **Rust 工作区。** 根 `Cargo.toml` 使用 resolver 2、Rust edition 2024，快照中 `rust-version` 是 `1.100.0`。工作区集中依赖与检查配置，`Cargo.lock` 固定解析结果。Release 使用 fat LTO、单 codegen unit、`panic=abort`；精度、I/O、数据库、Python 和测试能力按目标 feature 展开。 [构建清单](Cargo.toml) · [环境设置](docs/developer_guide/environment_setup.md)
- **Python 发行。** `python/pyproject.toml` 管理 CPython 3.13–3.15、uv 和 maturin。使用 `python/.venv`，`_libnautilus` 扩展聚合 Rust 子模块，公开 Python 包提供重导出及薄逻辑。项目描述的 v1 Cython 路径在 `develop_v1`；这个 v2 快照使用 PyO3。Python wheel 明确启用部分 Rust 可选能力，默认安装范围与 visualization extra 分开。改 PyO3 签名、公开导出或相关 Rust doc 后用 `make py-stubs` 重生成类型产物。 [构建配置](python/pyproject.toml) · [迁移说明](MIGRATION_V2.md) · [生成产物](docs/developer_guide/rust.md#generated-python-artifacts)
- **局部验证。** 先跑所属 crate 的小测试或对应 pytest 文件。Rust 测试归属通常在 `src` 附近或 `crates/<crate>/tests`，采用 `rstest` 与项目约定的异步测试。Python 测试分单元、集成、验收、缓存/目录和内存测试。场所适配器按实际能力核对请求、解析、回报与生命周期，使用已有 fixture 与规格测试。 [测试指南](docs/developer_guide/testing.md) · [行情规格](docs/developer_guide/spec_data_testing.md) · [执行规格](docs/developer_guide/spec_exec_testing.md)
- **高保证路径。** 模型和执行关键约束有属性测试、fuzz、Miri 或专门合同；性能走基准入口。DST 在支持目标上使用 `simulation` 和 `--cfg madsim`，控制时钟、调度、随机与相关 I/O，覆盖范围按合同核对。 [DST 合同](docs/concepts/dst.md) · [基准](docs/developer_guide/benchmarking.md)
- **集成门禁。** [Makefile](Makefile) 提供 `make cargo-test`、`make pytest`、`make format`、`make pre-commit`、`make pre-flight`；pre-flight 清理适配器环境变量后跑较广验证。CI 覆盖 wheel 和 Rust/Python 构建、性能、文档、夜间检查与 CLI 产物；贡献流程以本地完成关联验证为前提。 [贡献指南](CONTRIBUTING.md) · [CI 工作流](.github/workflows)

## 7. 改动前的依赖核对

1. 把需求归为协议接入、行情加工、交易决策、准入、执行事实、派生状态、持久化或运行时编排，选择任务表中的唯一主落点。多个入口共享的行为在共享层核对。
2. 用调用者和注册点确认入口。区分 Cargo 导入、MessageBus endpoint、主题和后台队列。跟到真实写入、回报或状态修改处，确认错误、重试和生命周期是由谁处理。
3. 检查跨边界的合同，特别是 ID、时间、数值精度、事件顺序、重复或缺失数据、环境 feature、重启和历史数据兼容。
4. 从最小正常入口验证。对跨语言、存储、交易地或运行模式的改动，加跑对应边界测试。提交前按 [AGENTS.md](AGENTS.md) 和 [贡献指南](CONTRIBUTING.md) 做本地检查。

本文依据仓库中的 Rust、Python、构建清单、运行时合同和代表性调用路径静态核对。扩展能力按当前源码描述，单个场所及账户的可用性需结合实际配置与集成测试。
