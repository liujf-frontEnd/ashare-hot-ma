# 策略规则说明

> **维护约定**：改买入 / 卖出 / 选股 / 财务过滤 / 相关常量时，**必须同步改本文件**。  
> 参数以代码为准：`main.py`、`pick_gems.py`、`backtest.py` 顶部常量。

定位：**热点里找磨底启动或温和趋势中继**；均线交叉买、死叉卖；不做空、不加仓、满仓 0/1。

---

## 1. 信号定义

| 信号 | 定义 |
|---|---|
| **均线交叉（入场触发）** | MA5 / MA10 / MA20 / MA30 中**任意两根**当日交叉（上穿或下穿都算） |
| **完整多头** | **MA5 > MA10 > MA20 > MA30** |
| **入场信号日** | 当日有均线交叉，**且**满足完整多头 |
| **死叉（卖出）** | MA5 下穿 MA10 |
| **金叉（仅展示）** | MA5 上穿 MA10 / MA20 / MA30（日志用，不单独作为买点门槛） |

日线：**腾讯前复权**（按年分段拉取合并）。回测起点会再往前多取约 14 个月做年均 / MA 预热。

---

## 2. 买入规则

须同时满足：

1. 当日 **MA5/10/20/30 任意两线交叉**
2. 当日 **MA5 > MA10 > MA20 > MA30**
3. 通过下面两条通道之一

成交假设：信号日 **收盘价** 满仓买入。

含义：交叉当天若尚未排成完整多头则不买；之后若再出现任意两线交叉且已是完整多头，仍有机会买入（不必死等「MA5 金叉」那一天）。

### 2.1 启动通道（磨底 / 中枢附近转强）

对应常量：`YEAR_AVG_BAND`、`RECENT_DEATH_BARS`

| 条件 | 当前值 |
|---|---|
| 完整多头（已在公共条件） | 必须 |
| 贴近年均：\|现价/近250日均价 - 1\| | ≤ **15%**（`YEAR_AVG_BAND=0.15`） |
| 近 N 日（含当日）无死叉 | N=**3**（`RECENT_DEATH_BARS`） |

日志示例：`可买(启动) 年均偏离… MAxx×MAyy 完整多头`

### 2.2 延续通道（浅回撤后再上，非末端狂奔）

对应常量：`CONT_*`

| 条件 | 当前值 |
|---|---|
| 完整多头（已在公共条件） | 必须 |
| 距近 20 日高点回撤 | ≤ **3%**（`CONT_DD_20`） |
| 距近 60 日高点回撤 | ≤ **5%**（`CONT_DD_60`） |
| MA20 近 10 日上行 | 必须（`CONT_MA20_SLOPE_BARS=10`） |
| 前死叉（往前最多 15 根）相对局部高点回撤 | ≥ **-8%**（不够浅则否，`CONT_SHALLOW_DEATH`） |
| 相对近一年均价偏离 | ≤ **+35%**（`CONT_MAX_YAVG_DEV`） |
| 近 120 交易日涨幅 | ≤ **+70%**（`CONT_MAX_RET_120`） |
| 近 250 交易日涨幅 | ≤ **+120%**（`CONT_MAX_RET_250`） |

说明：延续可豁免「近 3 日无死叉」（浅死叉后可再买）；但中长期涨幅过大视为末端，不买。

日志示例：`可买(延续) MAxx×MAyy 近高dd20=… dd60=… MA20上行`

### 2.3 两通道对比（直觉）

| | 启动 | 延续 |
|---|---|---|
| 像什么 | 底部磨完刚转强 | 趋势里浅回调再创新高 |
| 价位 | 贴近年均 | 可贴近年高，但涨幅不能过大 |
| 防什么 | 假突破、来回打脸 | 追高、末日中继 |

---

## 3. 卖出规则

| 条件 | 行为 |
|---|---|
| 持仓中出现 **死叉**（MA5 下穿 MA10） | 当日收盘清仓（默认） |
| 回测区间结束仍持仓 | 按区间末日收盘结算（`sell(期末)`） |

`backtest.py` / `gems_ma.py` 会**同时**给出对比：

| 卖出模式 | 含义 |
|---|---|
| 死叉日卖 | `sell_mode=death`，信号日收盘卖 |
| 死叉前一日卖 | `sell_mode=pre_death`，知悉次日将死叉时于前一日收盘卖（回测含一日前瞻；实盘靠 `predict_death.py`） |

- 不做空、不加仓、同时最多 1 仓  
- 可选费用（`--fee`）：佣金万 1（买+卖）+ 卖出印花税 0.05%（`COMMISSION` / `STAMP`）  
- 回测本金默认 10000（`INITIAL_CASH`），满仓复利

### 3.1 死叉预警（提前卖参考，`predict_death.py`）

在仍多头（MA5≥MA10）时，反推明日收盘价 `x` 满足死叉的条件：

> `x < sum(近9日收盘) - 2 * sum(近4日收盘)`

| 风险档 | 含义 |
|---|---|
| 极高危 | 平盘附近就会死叉（阈值 ≥ 现价） |
| 高危 | 明日跌幅 ≤ **1.5%**（`DEATH_WARN_DROP`）即可死叉 |
| 警惕 | 所需跌幅 ≤ 近10日平均绝对涨跌幅 |
| 暂远 | 所需跌幅更大 |
| 已死叉/空头 | MA5 已在 MA10 下 |

用法：`python predict_death.py 000858 600519`

---

## 4. 选股规则

选股过滤 **只作用于选股脚本**；`backtest.py` 指定代码回测 **不受** 财务/价格选股限制。

### 4.1 热点龙头（`main.py`）

| 规则 | 当前值 |
|---|---|
| 热点概念数 | Top **5**（`HOT_CONCEPT_N`） |
| 每概念入选 | **3** 只（`STOCKS_PER_CONCEPT`） |
| 排序 | 概念内按成交额 |
| 过滤 ST | 是 |
| 过滤创业板 | 是（代码 `300`/`301` 开头，`is_chinext`） |
| 现价 | ≤ **100**（`MAX_PRICE`） |
| 成交额 | ≥ **5000 万**（`MIN_AMOUNT`） |
| 财务 | 见 §5 |

概念名含「昨日连板」等噪音关键字会跳过（`NOISE_KEYWORDS`）。

### 4.2 全市场可买扫描（`scan_buy.py`）

不限热点概念，直接在 **沪A（主板+科创）+ 深主板** 里找「**当日**已满足买入规则」的票。

| 规则 | 当前值 |
|---|---|
| 宇宙 | 东财 `m:1+t:2,m:1+t:23,m:0+t:6`（默认不含创业板） |
| 便宜过滤 | 非 ST、价 ≤ `MAX_PRICE`、成交额 ≥ `MIN_AMOUNT` |
| 技术条件 | 与回测买入相同：交叉 + 完整多头 +（启动\|延续） |
| 财务 | 默认开启（仅对技术命中再查，可用 `--no-fund` 关掉） |
| 试跑 | `--limit N` 只扫成交额靠前的 N 只 |
| 加速 | 先短日线筛交叉+多头，再对少数票拉长日线做通道/财务 |

说明：热点脚本是「先板块再挑股」；本脚本是「先全市场缩池再验信号」。多数交易日命中很少，属正常。候选池约两千量级时，全量通常几十分钟内（视网络而定）。

### 4.3 滞涨遗珠（`pick_gems.py` / `gems_ma.py`）

| 规则 | 当前值 |
|---|---|
| 热点概念 | 同 Top **5** |
| 每概念先拉候选 | **40**（`CANDIDATES_PER_CONCEPT`） |
| 每概念最终遗珠 | **3**（`GEMS_PER_CONCEPT`） |
| 过滤创业板 | 同龙头（`300`/`301`） |
| 现价 | ≤ **100** |
| 当日涨幅 | ≤ **5%**（`MAX_DAY_CHG`） |
| 近 5 日涨幅 | ≤ **12%**（`MAX_5D_CHG`） |
| 成交额 | **0.3 亿～20 亿**（`MIN_AMOUNT`～`MAX_AMOUNT`） |
| 贴近年均 | ±**15%**（与启动带宽一致） |
| 财务 | 见 §5 |
| 排序 | 滞涨分（板块强、个股相对滞涨、有适度流动性） |

---

## 5. 财务过滤（选股）

实现：`fundamental_reject_reason`（`main.py`）

| 规则 | 当前值 | 豁免 |
|---|---|---|
| 连续 N 年年报归母净利为负 | N=**2**（`CONSECUTIVE_LOSS_YEARS`） | 无 |
| 最新报告期（年/中/季报）扣非净利为负 | 开启（`FILTER_NEG_DEDUCTED_PROFIT`） | 近 **250** 日高点回撤 ≥ **40%** 视为利空已计价，可豁免扣非这条（`DEDUCTED_LOSS_EXEMPT_*`） |

数据不足时不误杀。数据源：东财 F10 主要指标（归母 `PARENTNETPROFIT`，扣非 `KCFJCXSYJLR`）。

---

## 6. 常用命令

```powershell
cd C:\study\ashare-hot-ma
python main.py                 # 热点龙头 + 信号 + 可选今年回测
python pick_gems.py            # 滞涨遗珠
python gems_ma.py              # 遗珠 → 回测对比
python backtest.py 600519 2024-01-01 2026-07-31 --fee
python predict_death.py 000858 600519   # 死叉预警（提前卖）
python main.py --self-check
python backtest.py --self-check
python predict_death.py --self-check
```

---

## 7. 常量名对照（改参时搜这些）

| 含义 | 常量 | 文件 |
|---|---|---|
| 启动年均带宽 | `YEAR_AVG_BAND` | main.py |
| 启动近死叉窗口 | `RECENT_DEATH_BARS` | main.py |
| 延续近高 / MA20 / 浅死叉 / 涨幅帽 | `CONT_*` | main.py |
| 扣非过滤与大跌豁免 | `FILTER_NEG_DEDUCTED_PROFIT`、`DEDUCTED_LOSS_EXEMPT_*` | main.py |
| 连续亏损年数 | `CONSECUTIVE_LOSS_YEARS` | main.py |
| 龙头选股 | `HOT_CONCEPT_N`、`STOCKS_PER_CONCEPT`、`MIN_AMOUNT`、`MAX_PRICE` | main.py |
| 遗珠选股 | `MAX_DAY_CHG`、`MAX_5D_CHG`、`MIN_AMOUNT`、`MAX_AMOUNT`… | pick_gems.py |
| 费用 / 本金 | `COMMISSION`、`STAMP`、`INITIAL_CASH` | backtest.py |
| 死叉预警跌幅阈值 | `DEATH_WARN_DROP` | main.py |

买入判定入口：`can_buy_signal`；交叉检测：`detect_cross`（`ma_pair_crossed` / `full_stack`）；延续：`continuation_channel`；卖出在 `backtest.backtest` 死叉分支；死叉预警：`death_cross_forecast` / `predict_death.py`。
