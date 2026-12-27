# BTC 与 ETH 永续合约短线分份动量回测

从仓库根目录运行。使用同一检出的 NautilusTrader v2 和 `python/.venv`，
按 [开发说明](../../../CONTRIBUTING.md) 构建 Python 扩展。B 使用 `test` 依赖组，C 使用 `visualization` 扩展。
下列命令沿用[本地研究目录](../../../docs/zk_dev/deploy/README.md)，可替换为挂载路径。
只有 A 访问公开市场数据。无需交易密钥。

```bash
export PYTHONPATH="$PWD/python"
PY=python/.venv/bin/python
MODULE=examples.backtest.perp_tranche
DATA="$HOME/local_data/zk_n_data/catalog/perp"
RUNS="$HOME/local_data/zk_n_data/runs/perp"
CONFIG=examples/backtest/perp_tranche/phase1.json
END=2026-03-31
```

## A · 下载与校验

```bash
"$PY" -m "$MODULE" download --data "$DATA" --end "$END" --diagnostic
```

去掉 `--end` 自动查找共同归档日。指定日期须为 UTC 月末。
加 `--symbols ETHUSDT` 可单独补取 ETH。缓存位于 `$DATA/cache`，
每个标的的 `manifest.json` 记录来源、SHA-256、规则、资金费和盘口缺口。
重试复用已校验归档。已发布快照固定，采集新版本时使用新的数据目录。
损坏的校验文件会单独重取。整月 K 线归档返回 404 时，改为逐日校验同一个月，缺日仍阻断。
失败尝试的清单和错误保存在带唯一后缀的目录。

重取后每个标的的 455 天窗口最多允许 3 个孤立的资金费缺口，分别用 0.01% 补入并记录。
相距不足一天的缺口、连续三次等间隔缺同一 UTC 时点、超过上限的缺口均阻断采集及快照回读。

示例窗口为 2025-01-01 至 2026-04-01 UTC，右端不含。
BTC、ETH 各有成交价及标记价分钟柱各 655,200 根、小时柱 10,920 根、
四小时柱 2,730 根、日柱 455 根、结算点 1,365 个。
该窗口两标的各缺 10,919 个小时边界后的可验证 bookTicker 报价。
exchangeInfo 返回 HTTP 451，诊断采用 V1 规则假设，资金费取自 Binance Vision 月归档。
此时返回 `diagnostic`，不满足正式验收。

## B · 独立验证

```bash
"$PY" -m "$MODULE" verify --runs "$RUNS"
```

通过时输出场景总数及 `verify-<id>` 路径。该目录的 `validation.json` 保存
`status=passed`、场景、首个差异和版本摘要。包含合成行情 150 天与 455 天的独立回放，
比较 T150 的事件、分钟权益和账户状态。示例中 100,000 USDT 名义额的
Maker、Taker 费用分别为 14 和 40，正费率 0.01% 时多付空收各 10。

## C · 离线回放

```bash
"$PY" -m "$MODULE" run --snapshot "$DATA/$END" --runs "$RUNS" --config "$CONFIG" --diagnostic
```

诊断只到 T335，即示例的 2025-12-02 00:00 UTC，缺少报价时按确认收盘价向挂单侧退一跳。
示例中 BTC 的开发段信号数为 30，ETH 从 24 一次放宽到 30。
主实验两标的、三档本金、两条路径共 12 条，另有 14 条开发对照。
快速检查可用同目录的 `diagnostic.json`，只运行两标的 50,000 USDT 主路径及止损优先路径。

使用补录了部分历史报价的快照时，仍须加 `--diagnostic`。报告按路径统计策略实际取价次数，
展开「本路径首档取价」可查每次信号的确认时间、报价可见时间、买一、卖一和来源。
多个本金档可能使用同一条报价。核对整段数据覆盖率时，以各标的 `manifest.json` 中
的 `quotes` 和 `gaps` 为准。报价只用于首档定价，分钟柱撮合的只挂单拒单不能直接视为交易所拒单。

### 资金费时序与开发段摩擦对照

引擎仍在 UTC 00、08、16 时结算资金费。校准和回放都要等原始记录所在的毫秒结束后，
才允许过滤器使用新费率。整点同毫秒或稍晚发布的费率从下一次小时决策起可用。
缺失时的替代费率仅用于结算。预设的固定费率对照保持不变。
`events.jsonl` 中的 `rate.visible_ns` 记录允许使用的时间，决策事件保存 `filter_rate` 和
`filter_visible_ns`。原始毫秒是历史数据的时间下界，无法还原客户端收到资金费公告的延迟。

已有混合快照和逐包校验记录时，可在同一开发窗口做下列对照。先设置 `PUBLIC` 为含
`mixed/`、`tardis/`、`raw/` 和 `previous/` 的证据目录，`CHAINS` 为对应的
`quote-audit/chains.json`。没有原始证据的小时保留缺口。提取器检查原文件摘要、接收时间、
更新连续性和价格数量网格。运行只使用 T90 到 T335 之间的到单证据。

```bash
"$PY" -m "$MODULE.arrival" "$PUBLIC" "$CHAINS" "$RUNS/arrival-books.json"
"$PY" -m "$MODULE" run --snapshot "$PUBLIC/mixed" --runs "$RUNS" --config "$CONFIG" --diagnostic
"$PY" -m "$MODULE" run --snapshot "$PUBLIC/mixed" --runs "$RUNS" --config "$CONFIG" \
  --diagnostic --friction "$RUNS/arrival-books.json"
"$PY" -m "$MODULE.compare" "$BEFORE" "$TIMING" "$AFTER" --output "$RUNS/comparison.md"
```

`BEFORE` 指向修正前已保存的诊断目录，`TIMING`、`AFTER` 依次为上述两次运行的目录。
比较要求三次运行均有文件校验摘要、相同快照、固定参数和相同路径，输出文件应为新文件。
仅在 `--diagnostic` 下可启用 `--friction`。输入为按标的、小时纳秒分组的
`[接收纳秒, 买一, 卖一, 买量, 卖量]`，价格和数量用十进制字符串，原始内容和摘要随假设冻结。
输入 `{"BTCUSDT": {}, "ETHUSDT": {}}` 可单独测量未修正到单盘口时的成交限制和退出成本。

- 首条报价决定委托限价。在空仓且委托仍在途时，用严格早于提交后 200 ms 的最后可见盘口
  检查只挂单是否会吃单。行情缺口仍使用原诊断规则。到单盘口本身不产生交易。
- 分钟柱驱动成交。所有被动单每分钟共用成交量的 5%，同组同侧同价只扣一次可见排队量。
  仅触价时先消耗已知队列，未知队列要求穿价。穿价后仍受总量限制。
- 市价和止损退出在原基价上加半个入场价差（缺报价按一跳全价差），另加
  `0.25 × 前一分钟振幅 × sqrt(剩余委托量 / 前一分钟成交量)`，按不利方向取整。
  振幅和成交量分别以最小价格、数量步长为下限。压力对照另加原有 2 bp。
  `arrival`、`queue` 和 `friction` 事件记录各项输入。

5% 和 0.25 为诊断假设。入场时点的买卖一无法代表整段持仓期的价差或深度。
后续需补齐带接收时间的连续 BBO、L2 快照与增量、带主动方向的逐笔成交。
盘口断链后先重新同步。主动单按各档可用量计算加权成交价，限价单用对手方成交量推进队列。
仅有 L2 时仍需对撤单位置和自身冲击做敏感性分析。

### 正式运行

正式采集和回放均去掉 `--diagnostic`。A 必须返回两个 `verified`，
C 还需显式传入同版 B 的结果。以下命令中替换验证目录名。

```bash
"$PY" -m "$MODULE" download --data "$DATA" --end "$END"
"$PY" -m "$MODULE" run --snapshot "$DATA/$END" --runs "$RUNS" --config "$CONFIG" \
  --validation "$RUNS/verify-<id>/validation.json"
```

正式运行按窗口在研究目录的 `runs/perp/oos-<start>.lock` 独占登记，与 `--runs` 无关。
研究目录取 `NAUTILUS_PATH`，宿主默认 `$HOME/local_data/zk_n_data`，容器为 `/data`。
同一研究须共用此目录。原输出目录中的旧登记也继续生效。保留登记文件和所有旧运行。
只有 `run.json` 标为 `passed` 且各段 `difference` 均为零才通过回放。
失败返回非零，保留已生成的明细。正式样本外一旦开始，禁止通过换目录或删除登记文件重跑。

## 复核与重建

每个 `run-<id>` 有独立的 `freeze.json`、`run.json`、小时行情和 `report.html`。
每条路径的 `events.jsonl` 按顺序记录信号、订单、成交、资金费与金库事件。
`wealth.csv.gz` 保留分钟三账本，`terminal.json` 为停机前快照，
`metrics.json` 分段列出收益、最大回撤、交易统计和对账差额。
持仓时间从首次成交起算，24 小时到时发单，实际超时见 `overtime_ns`。
跨段交易按平仓时间计数，资金变动按发生时间归段。图表按小时抽样，最大回撤按分钟计算。
各档成交率只统计本段提交且截至段末已有成交的订单。前段提交、本段有成交的订单单列为
`carried_filled`，其中首次成交发生在本段的订单记为 `carried_first_filled`，均按订单去重。
入场和止盈实际吃单时标注 `unexpected_taker`。小时图的止损、止盈虚线按订单确认和更新事件绘制，
到触发、完全成交、撤销或该路径结束时截止。旧运行未记录生效价时不补画虚线。
分钟撮合不能还原队列位置和毫秒级成交。维持保证金率固定为 0.5%。

```bash
"$PY" -m "$MODULE" report "$RUNS/run-<id>"
"$PY" -m pytest -q python/tests/integration/perp_tranche
```

完成对账和输入摘要登记后，`run.json` 先进入 `reconciled`。若 HTML 写入失败，排除写入故障后
用上面的 `report` 命令继续发布，保留原样本外登记。重建检查冻结文件、分钟账本和分段期末财富，
新运行另核对 `artifacts` 下的输入摘要。重建不运行策略。报告内嵌 Plotly，可断网打开。
