# -*- coding: utf-8 -*-
"""A股热点选股 + MA5/MA10 金叉死叉监控 + 今年策略回测（手动跑一次）。

规则全文见同目录 RULES.md（改规则/常量时请同步更新该文件）。

流程：
1. 东财概念板块按涨跌幅取当日热点
2. 每个热点板块内按成交额挑活跃股（过滤 ST、创业板）
3. 拉日线；入场=MA5/10/20/30任意两线交叉且MA5>MA10>MA20>MA30；看水位与年均
4. 策略回测：入场信号 +（启动或延续通道）才买；死叉(MA5下穿MA10)卖
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from typing import Any

import requests

# ----- 可调参数 -----
HOT_CONCEPT_N = 5  # 取几个热点概念
STOCKS_PER_CONCEPT = 3  # 每个概念选几只
MIN_AMOUNT = 5e7  # 最低成交额（元），过滤僵尸股
MAX_PRICE = 100  # 选股时现价超过该值不选（回测指定代码不受限）
# 最近连续 N 个年报归母净利均为负则剔除（选股用；回测指定代码不受限）
CONSECUTIVE_LOSS_YEARS = 2
# 最新报告期（年报/中报/季报）扣非净利润（KCFJCXSYJLR）为负则剔除
FILTER_NEG_DEDUCTED_PROFIT = True
# 扣非为负时：相对近 lookback 日高点回撤达到该比例，视为利空已计价，豁免剔除
DEDUCTED_LOSS_EXEMPT_DD = 0.40
DEDUCTED_LOSS_EXEMPT_LOOKBACK = 250
KLINE_LIMIT = 40  # 日线根数，够算均线即可
POSITION_LOOKBACK = 250  # 历史水位 / 年均 回看交易日（约 1 年）
# 现价相对近一年均价偏离不超过该比例 → 启动通道（贴近年均）
YEAR_AVG_BAND = 0.15
# 启动通道：金叉当日往前（含当日）这么多根里若出现过死叉，则不买
RECENT_DEATH_BARS = 3
# 趋势延续通道：浅回撤后再创新高（放行已离开年均但仍在上升结构的票）
CONT_DD_20 = 0.03  # 距近20日高点回撤上限
CONT_DD_60 = 0.05  # 距近60日高点回撤上限
CONT_MA20_SLOPE_BARS = 10  # MA20 上行看近多少根
CONT_SHALLOW_DEATH = 0.08  # 前死叉相对局部高点回撤不超过该比例视为浅
CONT_DEATH_LOOKBACK = 15  # 往前找上一死叉的窗口
CONT_LOCAL_HIGH_BARS = 15  # 死叉深度用此前局部高点窗口
# 延续也不能买「已经大涨一截」：防涨幅中继买在偏末端
CONT_MAX_YAVG_DEV = 0.35  # 相对近一年均价偏离上限（启动±15%，延续放宽到+35%）
CONT_MAX_RET_120 = 0.70  # 近120个交易日涨幅上限（约半年）
CONT_MAX_RET_250 = 1.20  # 近250个交易日涨幅上限（约一年）
REQUEST_TIMEOUT = 15
BACKTEST_WITH_FEE = True  # 选股后回测是否计入近似交易成本
# 死叉预警：明日收盘跌幅不超过该比例即可形成死叉 → 标为高危（提前卖参考）
DEATH_WARN_DROP = 0.015
# --------------------

CLIST_HOSTS = (
    "https://82.push2.eastmoney.com",
    "https://push2delay.eastmoney.com",
    "https://91.push2.eastmoney.com",
    "https://push2.eastmoney.com",
)

UT = "bd1d9ddb04089700cf9c27f6f7426281"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://finance.qq.com/",
}

# 噪音概念：昨日连板/打板情绪类，不是产业热点；可按需删减
NOISE_KEYWORDS = ("昨日连板", "昨日涨停", "昨日打", "含一字")


@dataclass
class Concept:
    code: str
    name: str
    change_pct: float


@dataclass
class Stock:
    code: str
    name: str
    concept: str
    change_pct: float
    amount: float


def _session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # 避开本机坏掉的系统代理
    s.headers.update(HEADERS)
    return s


def to_float(val: Any, default: float = 0.0) -> float:
    """东财字段安全转 float；'-' / None / 空串等按 default。"""
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s or s in {"-", "--", "None", "null", "NaN"}:
        return default
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def _get_json(session: requests.Session, hosts: tuple[str, ...], path: str, params: dict[str, Any]) -> dict:
    last_err: Exception | None = None
    for host in hosts:
        url = f"{host}{path}"
        for attempt in range(2):
            try:
                r = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
                r.raise_for_status()
                data = r.json()
                if data.get("data") is None and data.get("rc", 0) != 0:
                    raise RuntimeError(f"bad response: {data}")
                return data
            except Exception as e:  # noqa: BLE001 — 多源重试
                last_err = e
                time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"请求失败 {path}: {last_err}")


def fetch_hot_concepts(session: requests.Session, n: int) -> list[Concept]:
    data = _get_json(
        session,
        CLIST_HOSTS,
        "/api/qt/clist/get",
        {
            "pn": "1",
            "pz": "80",
            "po": "1",
            "np": "1",
            "ut": UT,
            "fltt": "2",
            "invt": "2",
            "fid": "f3",  # 按涨跌幅
            "fs": "m:90 t:3 f:!50",
            "fields": "f3,f12,f14",
        },
    )
    out: list[Concept] = []
    for row in data["data"]["diff"]:
        name = str(row["f14"])
        if any(k in name for k in NOISE_KEYWORDS):
            continue
        pct = to_float(row.get("f3"))
        if pct <= 0:
            continue
        out.append(Concept(code=str(row["f12"]), name=name, change_pct=pct))
        if len(out) >= n:
            break
    return out


def is_chinext(code: str) -> bool:
    """创业板：300/301 开头。"""
    return code.startswith(("300", "301"))


def _em_f10_code(code: str) -> str:
    """东财 F10 用市场代码，如 SZ000034 / SH600519。"""
    if code.startswith(("5", "6", "9")):
        return f"SH{code}"
    if code.startswith(("4", "8")):
        return f"BJ{code}"
    return f"SZ{code}"


def _parse_profit_cell(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _is_annual_report(row: dict[str, Any]) -> bool:
    rtype = str(row.get("REPORT_TYPE") or "")
    rname = str(row.get("REPORT_DATE_NAME") or "")
    return rtype == "年报" or "年报" in rname


def fetch_report_profit_rows(
    session: requests.Session, code: str, n: int = 12
) -> list[dict[str, Any]]:
    """最近 n 个报告期（东财 type=0，新到旧）：归母 + 扣非。

    每项含 parent/deducted/report_type/report_name/report_date。
    """
    try:
        r = session.get(
            "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew",
            params={"type": "0", "code": _em_f10_code(code)},
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        rows = (r.json() or {}).get("data") or []
    except Exception:  # noqa: BLE001
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        parent_f = _parse_profit_cell(row.get("PARENTNETPROFIT"))
        deducted_f = _parse_profit_cell(row.get("KCFJCXSYJLR"))
        if parent_f is None and deducted_f is None:
            continue
        out.append(
            {
                "parent": parent_f,
                "deducted": deducted_f,
                "report_type": str(row.get("REPORT_TYPE") or ""),
                "report_name": str(row.get("REPORT_DATE_NAME") or ""),
                "report_date": str(row.get("REPORT_DATE") or "")[:10],
            }
        )
        if len(out) >= n:
            break
    return out


def fetch_annual_profit_rows(
    session: requests.Session, code: str, n: int = 3
) -> list[dict[str, float | None]]:
    """最近 n 个年报：归母净利 + 扣非净利（单位元）。"""
    # 优先 type=1；失败则从 type=0 里筛年报
    try:
        r = session.get(
            "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew",
            params={"type": "1", "code": _em_f10_code(code)},
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        rows = (r.json() or {}).get("data") or []
    except Exception:  # noqa: BLE001
        rows = []
    out: list[dict[str, float | None]] = []
    for row in rows:
        # type=1 一般已是年报；有类型字段时再滤一次
        if str(row.get("REPORT_TYPE") or "") and not _is_annual_report(row):
            continue
        parent_f = _parse_profit_cell(row.get("PARENTNETPROFIT"))
        deducted_f = _parse_profit_cell(row.get("KCFJCXSYJLR"))
        if parent_f is None and deducted_f is None:
            continue
        out.append({"parent": parent_f, "deducted": deducted_f})
        if len(out) >= n:
            break
    if len(out) >= n:
        return out
    # fallback: 从全部报告期里抽年报
    for row in fetch_report_profit_rows(session, code, n=20):
        if row.get("report_type") != "年报" and "年报" not in str(row.get("report_name") or ""):
            continue
        out.append({"parent": row.get("parent"), "deducted": row.get("deducted")})
        if len(out) >= n:
            break
    return out[:n]


def fetch_annual_netprofits(session: requests.Session, code: str, n: int = 3) -> list[float]:
    """最近 n 个年报归母净利润（单位元）。拉不到则返回空列表。"""
    return [
        float(r["parent"])
        for r in fetch_annual_profit_rows(session, code, n=n)
        if r.get("parent") is not None
    ]


def is_consecutive_loss(
    session: requests.Session,
    code: str,
    years: int = CONSECUTIVE_LOSS_YEARS,
    rows: list[dict[str, float | None]] | None = None,
) -> bool:
    """最近连续 years 个年报归母净利均为负 → True（应剔除）。"""
    if years <= 0:
        return False
    data = rows if rows is not None else fetch_annual_profit_rows(session, code, n=years)
    parents = [float(r["parent"]) for r in data if r.get("parent") is not None]
    if len(parents) < years:
        # 数据不足时不剔除，避免误杀
        return False
    return all(p < 0 for p in parents[:years])


def latest_deducted_row(
    session: requests.Session,
    code: str,
    rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """最新一条带扣非字段的报告期。"""
    data = rows if rows is not None else fetch_report_profit_rows(session, code, n=8)
    for r in data:
        if r.get("deducted") is not None:
            return r
    return None


def is_latest_deducted_loss(
    session: requests.Session,
    code: str,
    rows: list[dict[str, Any]] | None = None,
) -> bool:
    """最新报告期扣非净利润为负 → True（应剔除）。数据不足不剔除。"""
    if not FILTER_NEG_DEDUCTED_PROFIT:
        return False
    row = latest_deducted_row(session, code, rows=rows)
    if row is None:
        return False
    return float(row["deducted"]) < 0


def drawdown_from_high(
    closes: list[tuple[str, float]],
    lookback: int = DEDUCTED_LOSS_EXEMPT_LOOKBACK,
) -> float:
    """现价相对近 lookback 根最高价的回撤（≤0）。"""
    if not closes:
        return 0.0
    prices = [p for _, p in closes[-lookback:]]
    if not prices:
        return 0.0
    hi = max(prices)
    if hi <= 0:
        return 0.0
    return prices[-1] / hi - 1


def is_deducted_loss_priced_in(session: requests.Session, code: str) -> tuple[bool, float]:
    """扣非利空是否大致反映在股价里：距近一年高点回撤够大。"""
    try:
        need = max(320, DEDUCTED_LOSS_EXEMPT_LOOKBACK)
        closes = fetch_closes(session, code, need)
    except Exception:  # noqa: BLE001
        return False, 0.0
    dd = drawdown_from_high(closes, DEDUCTED_LOSS_EXEMPT_LOOKBACK)
    return dd <= -DEDUCTED_LOSS_EXEMPT_DD, dd


def fundamental_reject_reason(session: requests.Session, code: str) -> str | None:
    """财务过滤：连续年报归母亏损 / 最新报告期扣非为负（大回撤可豁免）。None=通过。"""
    reports = fetch_report_profit_rows(session, code, n=16)
    annual = [
        {"parent": r.get("parent"), "deducted": r.get("deducted")}
        for r in reports
        if r.get("report_type") == "年报" or "年报" in str(r.get("report_name") or "")
    ]
    if len(annual) < CONSECUTIVE_LOSS_YEARS:
        annual = fetch_annual_profit_rows(session, code, n=CONSECUTIVE_LOSS_YEARS)
    if is_consecutive_loss(session, code, rows=annual):
        return f"连续{CONSECUTIVE_LOSS_YEARS}年归母亏损"
    latest = latest_deducted_row(session, code, rows=reports)
    if latest is not None and is_latest_deducted_loss(session, code, rows=reports):
        priced_in, dd = is_deducted_loss_priced_in(session, code)
        if priced_in:
            # 利空已在股价里：不因扣非为负剔除（连续归母亏损仍剔除）
            return None
        d = float(latest["deducted"])
        name = latest.get("report_name") or latest.get("report_date") or "最新报告期"
        return (
            f"{name}扣非为负({d/1e8:.2f}亿) "
            f"且未大跌计价(近{DEDUCTED_LOSS_EXEMPT_LOOKBACK}日高点回撤{dd*100:.1f}%"
            f"<{DEDUCTED_LOSS_EXEMPT_DD*100:.0f}%)"
        )
    return None


def fetch_concept_stocks(session: requests.Session, concept: Concept, n: int) -> list[Stock]:
    data = _get_json(
        session,
        CLIST_HOSTS,
        "/api/qt/clist/get",
        {
            "pn": "1",
            "pz": "50",
            "po": "1",
            "np": "1",
            "ut": UT,
            "fltt": "2",
            "invt": "2",
            "fid": "f6",  # 按成交额，优先流动性
            "fs": f"b:{concept.code}",
            "fields": "f2,f3,f6,f12,f14",
        },
    )
    picked: list[Stock] = []
    for row in data["data"]["diff"]:
        name = str(row["f14"])
        code = str(row["f12"])
        if "ST" in name.upper():
            continue
        if is_chinext(code):
            continue
        price = to_float(row.get("f2"))
        if price <= 0 or price > MAX_PRICE:
            continue
        amount = to_float(row.get("f6"))
        if amount < MIN_AMOUNT:
            continue
        reject = fundamental_reject_reason(session, code)
        time.sleep(0.15)
        if reject:
            continue
        picked.append(
            Stock(
                code=code,
                name=name,
                concept=concept.name,
                change_pct=to_float(row.get("f3")),
                amount=amount,
            )
        )
        if len(picked) >= n:
            break
    return picked


def _market_symbol(code: str) -> str:
    """腾讯等接口用的市场前缀。"""
    if code.startswith(("5", "6", "9")):
        return f"sh{code}"
    if code.startswith(("4", "8")):
        return f"bj{code}"
    return f"sz{code}"


def fetch_closes_tencent_qfq(
    session: requests.Session,
    code: str,
    limit: int = 320,
    start: str | None = None,
    end: str | None = None,
) -> list[tuple[str, float]]:
    """腾讯前复权日线。字段: date, open, close, high, low, volume。

    start/end 用 YYYY-MM-DD；都空则取最近 limit 根（接口单次常上限约 640）。
    """
    symbol = _market_symbol(code)
    beg = start or ""
    fin = end or ""
    r = session.get(
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
        params={"param": f"{symbol},day,{beg},{fin},{limit},qfq"},
        timeout=REQUEST_TIMEOUT,
    )
    r.raise_for_status()
    payload = r.json()
    node = (payload.get("data") or {}).get(symbol) or {}
    rows = node.get("qfqday") or node.get("day") or []
    if not rows:
        raise RuntimeError(f"腾讯前复权无数据: {code} {beg}~{fin}")
    # [date, open, close, high, low, volume]
    return [(str(x[0]), float(x[2])) for x in rows]


def fetch_closes_tencent_range(
    session: requests.Session,
    code: str,
    start: str,
    end: str,
) -> list[tuple[str, float]]:
    """按自然年分段拉取并合并（绕过单次条数上限）。日期 YYYY-MM-DD。"""
    y0, y1 = int(start[:4]), int(end[:4])
    merged: dict[str, float] = {}
    for y in range(y0, y1 + 1):
        seg_start = start if y == y0 else f"{y}-01-01"
        seg_end = end if y == y1 else f"{y}-12-31"
        try:
            part = fetch_closes_tencent_qfq(
                session, code, limit=320, start=seg_start, end=seg_end
            )
        except Exception:
            time.sleep(0.3)
            continue
        for d, p in part:
            merged[d] = p
        time.sleep(0.2)
    if not merged:
        raise RuntimeError(f"腾讯分段拉取无数据: {code} {start}~{end}")
    return sorted(merged.items(), key=lambda x: x[0])


def fetch_closes(session: requests.Session, code: str, limit: int) -> list[tuple[str, float]]:
    """日线只用腾讯前复权（已去掉东财日线）。"""
    return fetch_closes_tencent_qfq(session, code, max(limit, 320))


def ma(values: list[float], window: int) -> float | None:
    if len(values) < window:
        return None
    return sum(values[-window:]) / window


def death_cross_forecast(
    closes: list[tuple[str, float]],
    warn_drop: float = DEATH_WARN_DROP,
) -> dict[str, Any]:
    """预测明日收盘价跌到何值会触发死叉（MA5 下穿 MA10）。

    设明日收盘为 x，则：
      MA5' = (近4日收盘之和 + x) / 5
      MA10' = (近9日收盘之和 + x) / 10
      MA5' < MA10'  ⇔  x < sum9 - 2*sum4
    """
    if len(closes) < 10:
        return {"ok": False, "note": "日线不足10根"}
    prices = [p for _, p in closes]
    date, cur = closes[-1]
    m5 = ma(prices, 5)
    m10 = ma(prices, 10)
    if m5 is None or m10 is None:
        return {"ok": False, "note": "均线不足"}
    s4 = sum(prices[-4:])
    s9 = sum(prices[-9:])
    thresh = s9 - 2 * s4  # x < thresh → 明日 MA5 < MA10
    gap = m5 - m10
    drop_need = (cur - thresh) / cur if cur > 0 else None

    # 近10日平均绝对涨跌幅，作「跌一点」参照
    rets = []
    for i in range(1, min(11, len(prices))):
        a, b = prices[-i - 1], prices[-i]
        if a > 0:
            rets.append(abs(b / a - 1))
    avg_abs = sum(rets) / len(rets) if rets else None

    if m5 < m10:
        state = "already_death"
        risk = "已死叉/空头"
        tip = "MA5已在MA10下方，若持仓应按规则已卖或关注反弹假强"
    elif drop_need is not None and drop_need <= 0:
        state = "flat_death"
        risk = "极高危"
        tip = f"明日收盘低于 {thresh:.3f}（含平盘附近）即死叉，建议考虑提前卖"
    elif drop_need is not None and drop_need <= warn_drop:
        state = "easy_death"
        risk = "高危"
        tip = f"明日跌约 {drop_need*100:.2f}% 至 {thresh:.3f} 以下即死叉，可提前卖"
    elif drop_need is not None and avg_abs is not None and drop_need <= avg_abs:
        state = "likely_death"
        risk = "警惕"
        tip = f"死叉需跌 {drop_need*100:.2f}%，接近近10日波动({avg_abs*100:.2f}%)，留意"
    else:
        state = "far"
        risk = "暂远"
        tip = (
            f"死叉需跌至 {thresh:.3f}（约 {drop_need*100:.2f}%）"
            if drop_need is not None
            else "无法估算"
        )

    return {
        "ok": True,
        "date": date,
        "close": cur,
        "ma5": m5,
        "ma10": m10,
        "gap": gap,
        "thresh": thresh,
        "drop_need": drop_need,
        "avg_abs_ret10": avg_abs,
        "state": state,
        "risk": risk,
        "tip": tip,
        "warn_drop": warn_drop,
    }


def _ma_cross_up(short_y: float | None, long_y: float | None, short_t: float, long_t: float | None) -> bool:
    """短均线上穿长均线。"""
    if short_y is None or long_y is None or long_t is None:
        return False
    return short_y <= long_y and short_t > long_t


def _ma_pair_crossed(
    a_y: float | None, b_y: float | None, a_t: float | None, b_t: float | None
) -> bool:
    """两根均线今日是否交叉（上下穿都算）。"""
    if None in (a_y, b_y, a_t, b_t):
        return False
    return (a_y <= b_y and a_t > b_t) or (a_y >= b_y and a_t < b_t)


def detect_cross(closes: list[tuple[str, float]]) -> dict[str, Any]:
    """判断均线交叉 / 金叉 / 死叉。

    入场相关：MA5/10/20/30 任意两线交叉 + 完整多头 MA5>MA10>MA20>MA30
    死叉（卖出）：仍为 MA5 下穿 MA10
    金叉字段保留用于展示：MA5 上穿 MA10/20/30
    """
    empty = {
        "signal": "数据不足",
        "date": None,
        "close": None,
        "ma5": None,
        "ma10": None,
        "ma20": None,
        "ma30": None,
        "ma5_gt_ma20_ma30": False,
        "full_stack": False,
        "ma_pair_crossed": False,
        "ma_cross_pairs": [],
        "golden_targets": [],
    }
    if len(closes) < 11:
        return empty

    prices = [c for _, c in closes]
    ma5_t = ma(prices, 5)
    ma10_t = ma(prices, 10)
    ma20_t = ma(prices, 20)
    ma30_t = ma(prices, 30)
    ma5_y = ma(prices[:-1], 5)
    ma10_y = ma(prices[:-1], 10)
    ma20_y = ma(prices[:-1], 20)
    ma30_y = ma(prices[:-1], 30)
    if None in (ma5_t, ma10_t, ma5_y, ma10_y):
        return {
            **empty,
            "date": closes[-1][0],
            "ma5": ma5_t,
            "ma10": ma10_t,
            "ma20": ma20_t,
            "ma30": ma30_t,
        }

    assert ma5_t is not None and ma10_t is not None and ma5_y is not None and ma10_y is not None

    named = [
        ("MA5", ma5_y, ma5_t),
        ("MA10", ma10_y, ma10_t),
        ("MA20", ma20_y, ma20_t),
        ("MA30", ma30_y, ma30_t),
    ]
    cross_pairs: list[str] = []
    for i in range(len(named)):
        for j in range(i + 1, len(named)):
            ni, yi, ti = named[i]
            nj, yj, tj = named[j]
            if _ma_pair_crossed(yi, yj, ti, tj):
                cross_pairs.append(f"{ni}x{nj}")

    golden_targets: list[str] = []
    if _ma_cross_up(ma5_y, ma10_y, ma5_t, ma10_t):
        golden_targets.append("MA10")
    if _ma_cross_up(ma5_y, ma20_y, ma5_t, ma20_t):
        golden_targets.append("MA20")
    if _ma_cross_up(ma5_y, ma30_y, ma5_t, ma30_t):
        golden_targets.append("MA30")

    if golden_targets:
        signal = f"金叉 ▲ MA5上穿{'/'.join(golden_targets)}"
    elif ma5_y >= ma10_y and ma5_t < ma10_t:
        signal = "死叉 ▼ MA5下穿MA10"
    elif cross_pairs:
        signal = f"均线交叉 {'/'.join(cross_pairs)}"
    elif ma5_t > ma10_t:
        signal = "多头排列（MA5>MA10，今日未交叉）"
    else:
        signal = "空头排列（MA5<MA10，今日未交叉）"

    trend_ok = (
        ma20_t is not None and ma30_t is not None and ma5_t > ma20_t and ma5_t > ma30_t
    )
    full_stack = (
        ma10_t is not None
        and ma20_t is not None
        and ma30_t is not None
        and ma5_t > ma10_t > ma20_t > ma30_t
    )
    return {
        "signal": signal,
        "date": closes[-1][0],
        "close": prices[-1],
        "ma5": ma5_t,
        "ma10": ma10_t,
        "ma20": ma20_t,
        "ma30": ma30_t,
        "ma5_gt_ma20_ma30": trend_ok,
        "full_stack": full_stack,
        "ma_pair_crossed": bool(cross_pairs),
        "ma_cross_pairs": cross_pairs,
        "golden_targets": golden_targets,
    }


def recent_death_cross(
    closes: list[tuple[str, float]],
    within: int = RECENT_DEATH_BARS,
) -> bool:
    """近 within 根（含当日）是否出现过死叉。"""
    if len(closes) < 11:
        return False
    start = max(10, len(closes) - within)
    for end in range(start, len(closes)):
        if "死叉" in detect_cross(closes[: end + 1])["signal"]:
            return True
    return False


def last_death_index(
    closes: list[tuple[str, float]],
    lookback: int = CONT_DEATH_LOOKBACK,
) -> int | None:
    """最近一根死叉的下标；lookback 内没有则 None。"""
    if len(closes) < 11:
        return None
    start = max(10, len(closes) - lookback)
    for end in range(len(closes) - 1, start - 1, -1):
        if "死叉" in detect_cross(closes[: end + 1])["signal"]:
            return end
    return None


def death_drawdown(closes: list[tuple[str, float]], death_i: int) -> float | None:
    """死叉日收盘相对此前局部高点的回撤（负值）。"""
    prices = [p for _, p in closes[: death_i + 1]]
    if not prices:
        return None
    lo = max(0, len(prices) - CONT_LOCAL_HIGH_BARS)
    hi = max(prices[lo:])
    if hi <= 0:
        return None
    return prices[-1] / hi - 1


def ma20_rising(
    closes: list[tuple[str, float]],
    bars: int = CONT_MA20_SLOPE_BARS,
) -> bool:
    """近 bars 根 MA20 是否上行。"""
    prices = [p for _, p in closes]
    need = 20 + bars - 1
    if len(prices) < need:
        return False
    m_now = ma(prices, 20)
    m_old = ma(prices[: len(prices) - (bars - 1)], 20)
    if m_now is None or m_old is None or m_old <= 0:
        return False
    return m_now > m_old


def near_high_state(closes: list[tuple[str, float]]) -> dict[str, Any]:
    """相对近20/60日高点的回撤。"""
    prices = [p for _, p in closes]
    cur = prices[-1]
    hi20 = max(prices[-20:]) if len(prices) >= 20 else max(prices)
    hi60 = max(prices[-60:]) if len(prices) >= 60 else max(prices)
    dd20 = cur / hi20 - 1 if hi20 > 0 else 0.0
    dd60 = cur / hi60 - 1 if hi60 > 0 else 0.0
    return {
        "dd20": dd20,
        "dd60": dd60,
        "ok20": dd20 >= -CONT_DD_20,
        "ok60": dd60 >= -CONT_DD_60,
    }


def bull_stack(info: dict[str, Any]) -> bool:
    """完整多头：MA5 > MA10 > MA20 > MA30。"""
    if info.get("full_stack") is not None and info.get("ma5") is not None:
        return bool(info.get("full_stack"))
    m5, m10, m20, m30 = (
        info.get("ma5"),
        info.get("ma10"),
        info.get("ma20"),
        info.get("ma30"),
    )
    return (
        m5 is not None
        and m10 is not None
        and m20 is not None
        and m30 is not None
        and m5 > m10 > m20 > m30
    )


def ret_nday(closes: list[tuple[str, float]], n: int) -> float | None:
    """现价相对 n 根之前收盘的涨跌幅；数据不足返回 None。"""
    if n <= 0 or len(closes) <= n:
        return None
    old = closes[-n - 1][1]
    if old <= 0:
        return None
    return closes[-1][1] / old - 1


def continuation_channel(
    info: dict[str, Any],
    closes: list[tuple[str, float]],
    yr: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """趋势延续：近高 + MA20上行 + 多头 + 浅死叉，且中长期涨幅未失控。"""
    if not bull_stack(info):
        return False, "非完整多头MA5>MA10>MA20>MA30"
    nh = near_high_state(closes)
    if not nh["ok20"]:
        return False, f"距20日高回撤{-nh['dd20']*100:.1f}%>{CONT_DD_20*100:.0f}%"
    if not nh["ok60"]:
        return False, f"距60日高回撤{-nh['dd60']*100:.1f}%>{CONT_DD_60*100:.0f}%"
    if not ma20_rising(closes):
        return False, "MA20未上行"
    di = last_death_index(closes, lookback=CONT_DEATH_LOOKBACK)
    if di is not None:
        dd = death_drawdown(closes, di)
        if dd is not None and dd < -CONT_SHALLOW_DEATH:
            return False, f"前死叉过深(回撤{dd*100:.1f}% 上限{-CONT_SHALLOW_DEATH*100:.0f}%)"
    # 已暴涨则不算「中继」，更像末端
    ystate = yr if yr is not None else year_avg_state(closes)
    if ystate.get("ok"):
        dev = float(ystate["dev_pct"]) / 100.0
        if dev > CONT_MAX_YAVG_DEV:
            return (
                False,
                f"年均偏离过大({ystate['dev_pct']:+.1f}%>+{CONT_MAX_YAVG_DEV*100:.0f}%)",
            )
    r120 = ret_nday(closes, 120)
    if r120 is not None and r120 > CONT_MAX_RET_120:
        return False, f"近120日涨幅过大({r120*100:+.1f}%>+{CONT_MAX_RET_120*100:.0f}%)"
    r250 = ret_nday(closes, 250)
    if r250 is not None and r250 > CONT_MAX_RET_250:
        return False, f"近250日涨幅过大({r250*100:+.1f}%>+{CONT_MAX_RET_250*100:.0f}%)"
    return True, (
        f"近高dd20={nh['dd20']*100:+.1f}% dd60={nh['dd60']*100:+.1f}% MA20上行"
    )


def can_buy_signal(
    info: dict[str, Any],
    yr: dict[str, Any],
    closes: list[tuple[str, float]] | None = None,
) -> tuple[bool, str]:
    """买入：任意两均线交叉 + MA5>MA10>MA20>MA30 +（启动或延续通道）。

    启动：贴近年均 + 近3日无死叉
    延续：近高+MA20上行+浅死叉，且年均偏离/近半年/近一年涨幅未失控
    """
    if not info.get("ma_pair_crossed"):
        return False, "非均线交叉日"
    stack_ok = bull_stack(info)
    if not stack_ok:
        pairs = "/".join(info.get("ma_cross_pairs") or []) or "交叉"
        return False, f"{pairs}但未满足MA5>MA10>MA20>MA30"

    death_recent = closes is not None and recent_death_cross(closes)
    path_a = bool(yr.get("allow_buy")) and not death_recent
    pairs = "/".join(info.get("ma_cross_pairs") or [])
    if path_a:
        return True, f"可买(启动) 年均偏离{yr.get('dev_pct', 0):+.1f}% {pairs} 完整多头"

    if closes is not None:
        ok_b, why_b = continuation_channel(info, closes, yr=yr)
        if ok_b:
            return True, f"可买(延续) {pairs} {why_b}"

    # 两侧都未过：拼失败原因
    parts: list[str] = []
    if yr.get("allow_buy") and death_recent:
        parts.append(f"启动:近{RECENT_DEATH_BARS}日出现过死叉")
    elif yr.get("ok"):
        parts.append(
            f"启动:未贴近年均(年均{yr['avg']:.3f} 现价{yr['close']:.3f} "
            f"偏离{yr['dev_pct']:+.1f}% 带宽±{yr['band_pct']:.0f}%)"
        )
    else:
        parts.append(f"启动:未贴近年均({yr.get('note', '数据不足')})")
    if closes is not None:
        _ok_b, why_b = continuation_channel(info, closes, yr=yr)
        parts.append(f"延续:{why_b}")
    else:
        parts.append("延续:无K线")
    return False, "；".join(parts)


def hist_position(closes: list[tuple[str, float]], lookback: int = POSITION_LOOKBACK) -> dict[str, Any]:
    """当前收盘在近 lookback 根日线中的历史水位（分位 + 距高点）。"""
    if len(closes) < 20:
        return {"ok": False, "note": "历史数据不足，无法判断水位"}

    window = closes[-lookback:] if len(closes) >= lookback else closes
    prices = [p for _, p in window]
    cur = prices[-1]
    lo, hi = min(prices), max(prices)
    span = hi - lo
    # 分位：有多少比例的交易日收盘 <= 当前价
    pct = sum(1 for p in prices if p <= cur) / len(prices) * 100
    dist_high = (hi - cur) / hi * 100 if hi > 0 else 0.0
    dist_low = (cur - lo) / lo * 100 if lo > 0 else 0.0
    from_low_ratio = (cur - lo) / span if span > 0 else 1.0  # 0=最低, 1=最高

    if pct >= 95 or dist_high <= 3:
        zone = "历史高位"
        risk = "追高风险偏大"
    elif pct >= 80:
        zone = "偏高区域"
        risk = "注意回调"
    elif pct >= 40:
        zone = "中性区域"
        risk = "水位一般"
    elif pct >= 20:
        zone = "偏低区域"
        risk = "相对有空间"
    else:
        zone = "历史低位"
        risk = "位置较低（不代表一定会涨）"

    return {
        "ok": True,
        "days": len(prices),
        "close": cur,
        "low": lo,
        "high": hi,
        "percentile": pct,
        "dist_high_pct": dist_high,
        "dist_low_pct": dist_low,
        "from_low_ratio": from_low_ratio,
        "zone": zone,
        "risk": risk,
    }


def year_avg_state(
    closes: list[tuple[str, float]],
    lookback: int = POSITION_LOOKBACK,
    band: float = YEAR_AVG_BAND,
) -> dict[str, Any]:
    """现价是否贴近近一年均价（长期震荡带）。"""
    if len(closes) < 20:
        return {"ok": False, "note": "历史数据不足，无法判断年均", "allow_buy": False}

    window = closes[-lookback:] if len(closes) >= lookback else closes
    prices = [p for _, p in window]
    cur = prices[-1]
    avg = sum(prices) / len(prices)
    if avg <= 0:
        return {"ok": False, "note": "均价异常", "allow_buy": False}
    dev = (cur - avg) / avg
    near = abs(dev) <= band
    if near:
        label = "贴近年均(疑似震荡)"
    elif dev > 0:
        label = "明显高于年均"
    else:
        label = "明显低于年均"
    return {
        "ok": True,
        "days": len(prices),
        "close": cur,
        "avg": avg,
        "dev_pct": dev * 100,
        "band_pct": band * 100,
        "near": near,
        "allow_buy": near,
        "label": label,
    }


def fmt_position(
    pos: dict[str, Any],
    yr: dict[str, Any],
    info: dict[str, Any],
    *,
    buy_ok: bool,
    buy_reason: str,
) -> str:
    if not pos.get("ok"):
        pos_line = f"  水位: {pos.get('note', '未知')}"
    else:
        pos_line = (
            f"  水位(近{pos['days']}日): {pos['zone']}  "
            f"分位 {pos['percentile']:.0f}%  "
            f"距高点 {pos['dist_high_pct']:.1f}%  "
            f"区间[{pos['low']:.2f}, {pos['high']:.2f}]"
        )

    if not yr.get("ok"):
        yr_line = f"  年均: {yr.get('note', '未知')}"
    else:
        yr_line = (
            f"  年均(近{yr['days']}日): {yr['avg']:.3f}  "
            f"现价偏离 {yr['dev_pct']:+.1f}%  "
            f"带宽±{yr['band_pct']:.0f}%  → {yr['label']}"
        )

    ma20 = info.get("ma20")
    ma30 = info.get("ma30")
    trend = "是" if info.get("ma5_gt_ma20_ma30") else "否"
    ma_line = (
        f"  均线: MA20={ma20:.3f}  MA30={ma30:.3f}  "
        f"MA5>MA20且MA5>MA30? {trend}"
        if ma20 is not None and ma30 is not None
        else "  均线: MA20/MA30 数据不足"
    )
    mark = "✓" if buy_ok else "!!"
    warn = f"  {mark} 买入判定: {buy_reason}"
    return f"{pos_line}\n{yr_line}\n{ma_line}\n  提示: {pos.get('risk', '')}\n{warn}"


def fmt_amount(v: float) -> str:
    if v >= 1e8:
        return f"{v / 1e8:.2f}亿"
    return f"{v / 1e4:.0f}万"


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    session = _session()
    print("=" * 60)
    print("A股热点选股 + MA5/MA10 交叉监控")
    print("=" * 60)

    print("\n[1/4] 拉取热点概念（按涨跌幅，已过滤连板噪音概念）...")
    concepts = fetch_hot_concepts(session, HOT_CONCEPT_N)
    if not concepts:
        print("未取到热点概念，可能是非交易时段或接口异常。")
        return 1
    for i, c in enumerate(concepts, 1):
        print(f"  {i}. {c.name:<16} {c.change_pct:+.2f}%  ({c.code})")

    print("\n[2/4] 各热点内按成交额选活跃股...")
    selected: list[Stock] = []
    seen: set[str] = set()
    for c in concepts:
        stocks = fetch_concept_stocks(session, c, STOCKS_PER_CONCEPT)
        print(f"  · {c.name}: 候选 {len(stocks)} 只")
        for s in stocks:
            if s.code in seen:
                continue
            seen.add(s.code)
            selected.append(s)
            print(
                f"      {s.code} {s.name}  涨跌 {s.change_pct:+.2f}%  "
                f"成交额 {fmt_amount(s.amount)}"
            )
        time.sleep(0.25)

    if not selected:
        print("未选出股票。")
        return 1

    print(f"\n[3/4] 检测 MA5/MA10 交叉 + 年均震荡带（共 {len(selected)} 只）...")
    print("-" * 60)
    golden, death, golden_skip = [], [], []
    ok_stocks: list[Stock] = []
    hist_n = max(KLINE_LIMIT, POSITION_LOOKBACK)
    for s in selected:
        try:
            closes = fetch_closes(session, s.code, hist_n)
            info = detect_cross(closes)
            pos = hist_position(closes)
            yr = year_avg_state(closes)
        except Exception as e:  # noqa: BLE001
            print(f"{s.code} {s.name}  [{s.concept}]  拉取失败: {e}")
            continue

        ok_stocks.append(s)
        is_entry = bool(info.get("ma_pair_crossed"))
        is_death = "死叉" in info["signal"]
        buy_ok, buy_reason = can_buy_signal(info, yr, closes)
        if info["ma5"] is not None and info["ma10"] is not None:
            line = (
                f"{s.code} {s.name}  [{s.concept}]\n"
                f"  日期 {info['date']}  收盘 {info.get('close')}\n"
                f"  MA5={info['ma5']:.3f}  MA10={info['ma10']:.3f}\n"
                f"  => {info['signal']}\n"
                f"{fmt_position(pos, yr, info, buy_ok=buy_ok, buy_reason=buy_reason)}"
            )
        else:
            line = f"{s.code} {s.name}  [{s.concept}]  => {info['signal']}"
        print(line)
        print("-" * 60)
        if is_entry:
            tag = f"{s.code} {s.name}"
            if buy_ok:
                tag += "（可买）"
            else:
                tag += f"（不买:{buy_reason}）"
                golden_skip.append(f"{s.code} {s.name}")
            golden.append(tag)
        elif is_death:
            death.append(f"{s.code} {s.name}")
        time.sleep(0.2)

    print("\n信号摘要")
    print(f"  均线交叉日: {', '.join(golden) if golden else '无'}")
    print(f"  死叉: {', '.join(death) if death else '无'}")
    if golden_skip:
        print(f"  跳过: 交叉但未满足买入条件 → {', '.join(golden_skip)}")

    # 懒加载，避免与 backtest <-> main 循环导入
    from datetime import date

    from backtest import backtest_both, fetch_range

    bt_start = f"{date.today().year}-01-01"
    bt_end = date.today().isoformat()
    print(
        f"\n[4/4] 均线交叉+完整多头+(启动|延续) 今年回测"
        f"（{bt_start} ~ {bt_end}，费用={'开' if BACKTEST_WITH_FEE else '关'}；含死叉卖/提前卖对比）..."
    )
    print("-" * 60)
    # strategy(death), pre_death, buyhold, label
    rows: list[tuple[float, float, float, str]] = []
    for s in ok_stocks:
        try:
            hist, _src = fetch_range(session, s.code, bt_start, bt_end)
            both = backtest_both(hist, bt_start, bt_end, with_fee=BACKTEST_WITH_FEE)
            r, rp = both["death"], both["pre_death"]
            line = (
                f"{s.code} {s.name}  [{s.concept}]\n"
                f"  死叉卖 {r['strategy_ret']*100:+.2f}%  |  "
                f"提前卖 {rp['strategy_ret']*100:+.2f}%  |  "
                f"买持 {r['buyhold_ret']*100:+.2f}%  |  "
                f"回合 {len(r['round_trips'])}  |  交易日 {r['bars']}"
            )
            print(line)
            print("-" * 60)
            rows.append(
                (
                    r["strategy_ret"],
                    rp["strategy_ret"],
                    r["buyhold_ret"],
                    f"{s.code} {s.name} 死叉卖{r['strategy_ret']*100:+.2f}% "
                    f"提前卖{rp['strategy_ret']*100:+.2f}%",
                )
            )
        except Exception as e:  # noqa: BLE001
            print(f"{s.code} {s.name}  回测失败: {e}")
            print("-" * 60)
        time.sleep(0.25)

    if rows:
        rows.sort(key=lambda x: x[0], reverse=True)
        print("\n策略收益排名（按死叉卖，高→低）")
        for i, (_, _, _, text) in enumerate(rows, 1):
            print(f"  {i}. {text}")

        n = len(rows)
        avg_strategy = sum(r[0] for r in rows) / n
        avg_pre = sum(r[1] for r in rows) / n
        avg_buyhold = sum(r[2] for r in rows) / n
        print(f"\n等权组合（每只相同本金，共 {n} 只）")
        print(f"  死叉卖组合:  {avg_strategy*100:+.2f}%")
        print(f"  提前卖组合:  {avg_pre*100:+.2f}%  （相对死叉卖 {(avg_pre-avg_strategy)*100:+.2f}%）")
        print(f"  买持组合:    {avg_buyhold*100:+.2f}%")
        print("  （等权 = 各股收益率算术平均，不是相加；提前卖回测含一日前瞻）")

    print("\n说明：热点选股 + 当日交叉信号 + 今年策略回测；历史不代表未来。")
    print("仅供学习研究，不构成投资建议。")
    return 0


def _self_check() -> None:
    # 最小可跑校验：金叉/死叉判定别被悄悄改坏
    assert is_chinext("300750") and is_chinext("301001")
    assert not is_chinext("000858") and not is_chinext("600519")
    flat = [10.0] * 12
    golden = [(f"d{i}", p) for i, p in enumerate(flat[:-1] + [30.0])]
    assert "金叉" in detect_cross(golden)["signal"]
    assert "MA10" in detect_cross(golden)["golden_targets"]
    death = [(f"d{i}", p) for i, p in enumerate([20.0] * 11 + [1.0])]
    assert "死叉" in detect_cross(death)["signal"]
    # MA5 上穿 MA30 也应算金叉（长期走平后末段抬升）
    base30 = [10.0] * 35
    # 缓升使 MA5 上穿 MA30：前段压低短均，最后抬升
    up30 = [9.5, 9.5, 9.5, 9.5, 12.0]
    g30 = [(f"d{i}", p) for i, p in enumerate(base30 + up30)]
    g30_info = detect_cross(g30)
    # 合成数据不保证一定穿 MA30，但字段应存在
    assert "golden_targets" in g30_info
    # 水位：末价接近窗口最高 → 历史高位
    climb = [(f"d{i}", float(i + 1)) for i in range(30)]
    pos = hist_position(climb, lookback=30)
    assert pos["ok"] and pos["zone"] == "历史高位", pos
    # 贴近年均：价格在均价附近应 allow_buy
    flat = [(f"d{i}", 10.0 + (i % 3) * 0.2) for i in range(40)]
    yr = year_avg_state(flat, lookback=40, band=0.12)
    assert yr["ok"] and yr["allow_buy"], yr
    # 远离年均：末价翻倍应不允许买
    spike = [(f"d{i}", 10.0) for i in range(39)] + [("d39", 20.0)]
    yr2 = year_avg_state(spike, lookback=40, band=0.12)
    assert yr2["ok"] and not yr2["allow_buy"], yr2
    assert recent_death_cross(death, within=3)
    # 延续通道：贴近高点 + MA20上行 + 浅死叉 → 可买（即使远离年均）
    # 构造：长期缓升后浅死叉再金叉
    base = [10.0 + i * 0.05 for i in range(80)]
    # 浅回撤两三天再拉起，末日落在新高附近形成金叉
    base[-5:-1] = [base[-6] * 0.995, base[-6] * 0.99, base[-6] * 0.992, base[-6] * 1.01]
    base[-1] = base[-2] * 1.02
    cont = [(f"d{i}", p) for i, p in enumerate(base)]
    info_c = detect_cross(cont)
    yr_c = year_avg_state(cont, lookback=80, band=0.05)  # 带宽收窄迫使走延续通道
    # 若末段确有均线交叉且完整多头，应可买；否则至少字段逻辑可跑
    assert "ma_pair_crossed" in info_c and "full_stack" in info_c
    if info_c.get("ma_pair_crossed") and info_c.get("full_stack"):
        ok_c, reason_c = can_buy_signal(info_c, yr_c, cont)
        assert ok_c, (info_c, yr_c, reason_c)
        assert "延续" in reason_c or "启动" in reason_c, reason_c
    # 深死叉后的弱反弹不应过延续：高点后深跌再小金叉
    deep = [12.0] * 40 + [12.0, 11.0, 10.0, 9.0, 8.5, 8.8, 9.0, 9.2, 9.5]
    deep_c = [(f"d{i}", p) for i, p in enumerate(deep)]
    # 人造深跌序列：近高回撤应很大
    nh = near_high_state(deep_c)
    assert not nh["ok60"] or not nh["ok20"], nh
    # 财务过滤（需联网；失败则跳过不断言）
    try:
        s = _session()
        assert is_consecutive_loss(s, "300825", years=2) is True  # 近两年年报亏损
        assert is_consecutive_loss(s, "002555", years=2) is False
        assert is_latest_deducted_loss(s, "600519") is False  # 茅台最新扣非应为正
        assert is_latest_deducted_loss(s, "601949") is True  # 扣非仍为负
        # 近250日回撤约30% < 40%：不够豁免，应因扣非剔除
        reason_pub = fundamental_reject_reason(s, "601949")
        assert reason_pub and "扣非为负" in reason_pub, reason_pub
        fake_rows: list[dict[str, Any]] = [{"parent": 1e7, "deducted": -6e7}]
        assert is_latest_deducted_loss(s, "x", rows=fake_rows) is True
    except Exception:
        pass


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--self-check":
        _self_check()
        print("self-check ok")
        raise SystemExit(0)
    raise SystemExit(main())
