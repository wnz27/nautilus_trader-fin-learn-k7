# Tier 1 · 可考虑作为生产环境「底座策略」（候选清单）

> 来源整理自 [paperswithbacktest/awesome-systematic-trading](https://github.com/paperswithbacktest/awesome-systematic-trading) 策略评估，适用于改造成本低、逻辑最硬、适合个人/中小资金的底座策略选型。

这三类策略的共同特点是：**逻辑来自人类行为偏差或经济风险补偿（不易被彻底消灭）、换手率低（月度/周度）、不拼微秒级速度、使用高流动性 ETF 或主流期货即可落地**。

---

## 1. 跨资产动量轮动 / 双动量配置

- **仓库对应**：
  - [`asset-class-momentum-rotational-system.py`](https://github.com/paperswithbacktest/awesome-systematic-trading/blob/main/static/strategies/asset-class-momentum-rotational-system.py)
  - [`asset-class-trend-following.py`](https://github.com/paperswithbacktest/awesome-systematic-trading/blob/main/static/strategies/asset-class-trend-following.py)
  - [`sector-momentum-rotational-system.py`](https://github.com/paperswithbacktest/awesome-systematic-trading/blob/main/static/strategies/sector-momentum-rotational-system.py)
- **底层逻辑**：在美股、非美股、美债、REITs、商品/黄金等低相关性大类资产 ETF 之间，定期持有过去动量最强的资产；叠加绝对动量过滤器，所有风险资产走弱时切入短债/现金避险。
- **为什么能上生产**：每月调仓 1 次，一年换手极低，对佣金、滑点、执行延迟几乎免疫，且**纯多头不需要融券做空**。
- **上生产前必须做的改造**：
  1. 原版 `asset-class-momentum-rotational-system.py` 没有**绝对动量避险开关**（全市场暴跌时会硬拿“跌得最少”的 3 个资产），实盘务必补上现金/短债避险规则。
  2. 不要押注单一回看周期（比如死守 12 个月），改用多窗口混合打分（如 1/3/6/12 个月平均动量）降低调仓时点运气成分。
  3. 用**波动率倒数加权（Inverse Volatility）**替代简单等权，防止高波动资产（如商品/权益）支配整个组合风险。

---

## 2. 时间序列动量 / 多资产 CTA 趋势跟踪

- **仓库对应**：
  - [`time-series-momentum-effect.py`](https://github.com/paperswithbacktest/awesome-systematic-trading/blob/main/static/strategies/time-series-momentum-effect.py)
  - `A Trend Factor in Commodity Futures Markets`
  - 配合 [**pysystemtrade**](https://github.com/robcarver17/pysystemtrade) 框架
- **底层逻辑**：过去 100 多年在股指、国债、商品、外汇四大类资产上均被反复验证的经典 Risk Premia。核心价值在于**危机 Alpha（Crisis Alpha）**——当股票大崩盘、通胀失控或利率剧烈单边变动时，趋势跟踪往往大赚，能极大平滑整体净值曲线。
- **为什么能上生产**：策略容量极大、逻辑透明，即使全市场都知道也没被消灭（因为需要忍受漫长的震荡期回撤，大多数人拿不住）。
- **上生产前必须做的改造**：
  1. 仓库原代码动用了 58 个期货品种和 1000 万美元初始资金；个人资金量较小时，需收缩为 **8–15 个低相关性核心品种**（微型期货或对应高流动性大类 ETF）。
  2. 必须引入 Rob Carver 体系的**波动率目标仓位控制**、**多周期趋势信号组合**（快/中/慢均线或通道混合）和**仓位变动缓冲带**（避免小幅波动频繁换手）。
  3. 若用期货，务必工程化处理**主力合约换月展期（Roll）**与**保证金占用上限**。

---

## 3. 长期防御性多因子 / 风险平价底仓（Smart Beta 增强）

- **仓库对应**：
  - [`value-and-momentum-factors-across-asset-classes.py`](https://github.com/paperswithbacktest/awesome-systematic-trading/blob/main/static/strategies/value-and-momentum-factors-across-asset-classes.py)
  - [`low-volatility-factor-effect-in-stocks.py`](https://github.com/paperswithbacktest/awesome-systematic-trading/blob/main/static/strategies/low-volatility-factor-effect-in-stocks.py)
  - [`betting-against-beta-factor-in-stocks.py`](https://github.com/paperswithbacktest/awesome-systematic-trading/blob/main/static/strategies/betting-against-beta-factor-in-stocks.py)
  - `1/N`
- **底层逻辑**：价值 + 动量天生负相关，组合在一起比单因子稳健得多；低波动（Low-Vol）利用投资者追逐彩票型高波动股票的行为偏差，以更低回撤获取接近甚至优于市场的长期收益。
- **为什么能上生产**：月度/季度再平衡，适合作为股票长期配置底仓的增强方案（而不是追逐短期暴利）。
- **上生产前必须做的改造**：
  1. 学术论文多为多空对冲（Long-Short），实盘中小资金做空成本与轧空风险太高，建议先改造成 **Long-Only（只做多头部组合）** 或叠加宽基指数对冲。
  2. 严格处理**幸存者偏差**（包含历史上退市股票）和**点时财务数据（Point-in-Time）**（财务指标必须以公告日而非报告期末生效）。
  3. 加上单票权重上限与行业分散约束，避免组合意外全押注在某一个周期行业。
