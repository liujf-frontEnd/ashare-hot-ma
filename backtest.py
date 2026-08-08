# -*- coding: utf-8 -*-
"""MA5/MA10 金叉买、死叉卖 简单回测。

规则全文见同目录 RULES.md（改规则/常量时请同步更新该文件）。

用法:
  python backtest.py 600519
  python backtest.py 600519 2026-01-01 2026-07-30
  python backtest.py 000858 --fee   # 计入近似交易成本

规则（简化）:
  - 买入：MA5/10/20/30任意两线交叉 + MA5>MA10>MA20>MA30 +（启动|延续）；收盘满仓
  - 卖出对比：死叉当日收盘  vs  死叉前一交易日收盘（含一日前瞻）
  - 区间结束仍持仓则按末日收盘结算
  - 不做空、不加仓、一次只持有 0/1 仓
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

from main import (
    CONT_DD_20,
    CONT_DD_60,
    CONT_MAX_RET_120,
    CONT_MAX_RET_250,
    CONT_MAX_YAVG_DEV,
    CONT_SHALLOW_DEATH,
    POSITION_LOOKBACK,
    RECENT_DEATH_BARS,
    YEAR_AVG_BAND,
    _session,
    can_buy_signal,
    detect_cross,
    fetch_closes_tencent_range,
    year_avg_state,
)

# 近似成本：佣金万1（买卖各一次）+ 卖出印花税 0.05%
COMMISSION = 0.0001
STAMP = 0.0005
INITIAL_CASH = 10000.0  # 回测本金（元），满仓复利累计


@dataclass
class Trade:
    side: str  # buy / sell / skip
    date: str
    price: float
    note: str = ""


def fetch_range(
    session, code: str, start: str, end: str
) -> tuple[list[tuple[str, float]], str]:
    """拉日线（腾讯前复权，按年分段合并）；返回 (closes, source)。

    为年均/MA30 预热，起点再往前多取约 14 个月。
    """
    y, m = int(start[:4]), int(start[5:7])
    m -= 14
    while m <= 0:
        y -= 1
        m += 12
    warm_start = f"{y:04d}-{m:02d}-01"
    closes = fetch_closes_tencent_range(session, code, warm_start, end)
    return closes, "tencent_qfq"


def _next_day_is_death(
    closes: list[tuple[str, float]], i: int, end: str
) -> tuple[bool, str]:
    """i 的下一交易日（且 <= end）是否死叉。用于「死叉前一日卖」回测（允许看未来一根）。"""
    if i + 1 >= len(closes):
        return False, ""
    nd, _np = closes[i + 1]
    if nd > end:
        return False, ""
    ninfo = detect_cross(closes[: i + 2])
    if "死叉" in (ninfo.get("signal") or ""):
        return True, nd
    return False, ""


def backtest(
    closes: list[tuple[str, float]],
    start: str,
    end: str,
    with_fee: bool = False,
    sell_mode: str = "death",
) -> dict:
    """sell_mode: death=死叉日卖；pre_death=死叉前一交易日收盘卖（对比用，含一日前瞻）。"""
    if sell_mode not in ("death", "pre_death"):
        raise ValueError(f"未知 sell_mode: {sell_mode}")

    trades: list[Trade] = []
    skipped_range = 0
    holding = False
    buy_price = 0.0
    equity = 1.0
    round_trips: list[float] = []

    for i in range(29, len(closes)):  # 至少 30 根才有 MA30
        date, price = closes[i]
        if date < start:
            continue
        if date > end:
            break
        hist = closes[: i + 1]
        info = detect_cross(hist)
        sig = info["signal"]
        if (not holding) and info.get("ma_pair_crossed"):
            yr = year_avg_state(hist, lookback=POSITION_LOOKBACK, band=YEAR_AVG_BAND)
            buy_ok, reason = can_buy_signal(info, yr, hist)
            if not buy_ok:
                skipped_range += 1
                trades.append(Trade("skip", date, price, note=reason))
                continue
            cost = price * (1 + COMMISSION) if with_fee else price
            buy_price = cost
            holding = True
            trades.append(Trade("buy", date, price, note=reason))

        if holding:
            sell_now = False
            sell_note = ""
            if sell_mode == "death" and "死叉" in sig:
                sell_now = True
            elif sell_mode == "pre_death":
                is_pre, death_d = _next_day_is_death(closes, i, end)
                if is_pre:
                    sell_now = True
                    sell_note = f"死叉前一日→{death_d}"
            if sell_now:
                # 若当日刚买入又触发卖出（次日即死叉），按同日价平仓
                sell = price * (1 - COMMISSION - STAMP) if with_fee else price
                ret = sell / buy_price - 1
                equity *= 1 + ret
                round_trips.append(ret)
                holding = False
                trades.append(Trade("sell", date, price, note=sell_note))

    last_date, last_price = None, None
    for d, p in closes:
        if start <= d <= end:
            last_date, last_price = d, p
    open_ret = None
    if holding and last_price is not None:
        sell = last_price * (1 - COMMISSION - STAMP) if with_fee else last_price
        open_ret = sell / buy_price - 1
        equity *= 1 + open_ret
        trades.append(Trade("sell(期末)", last_date or end, last_price))

    in_range = [(d, p) for d, p in closes if start <= d <= end]
    bh = (in_range[-1][1] / in_range[0][1] - 1) if len(in_range) >= 2 else 0.0

    return {
        "trades": trades,
        "round_trips": round_trips,
        "open_ret": open_ret,
        "strategy_ret": equity - 1,
        "buyhold_ret": bh,
        "start_px": in_range[0][1] if in_range else None,
        "end_px": in_range[-1][1] if in_range else None,
        "bars": len(in_range),
        "skipped_range": skipped_range,
        "sell_mode": sell_mode,
    }


def backtest_both(
    closes: list[tuple[str, float]],
    start: str,
    end: str,
    with_fee: bool = False,
) -> dict[str, dict]:
    """同时跑死叉日卖 / 死叉前一日卖，便于对比。"""
    return {
        "death": backtest(closes, start, end, with_fee=with_fee, sell_mode="death"),
        "pre_death": backtest(closes, start, end, with_fee=with_fee, sell_mode="pre_death"),
    }


def _self_check() -> None:
    # 构造：抬升后出现均线交叉且能算出 full_stack / pair_cross 字段
    prices = [10.0] * 40
    prices += [10.2, 10.4, 10.6, 10.8, 11.5]
    prices += [11.5] * 8
    prices += [11.5, 11.2, 10.8, 10.4, 9.5]  # 死叉
    closes = [(f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}", p) for i, p in enumerate(prices)]
    info = detect_cross(closes)
    assert "ma_pair_crossed" in info and "full_stack" in info

    spike = [(f"d{i}", 10.0) for i in range(40)] + [("d40", 20.0)]
    assert not year_avg_state(spike, lookback=40, band=0.12)["allow_buy"]
    flat_low_end = [(f"d{i}", 20.0) for i in range(40)] + [(f"d{40 + j}", 10.0) for j in range(10)]
    info2 = detect_cross(flat_low_end)
    assert info2["full_stack"] is False

    from main import recent_death_cross

    death_series = [(f"d{i}", p) for i, p in enumerate([20.0] * 11 + [1.0])]
    assert "死叉" in detect_cross(death_series)["signal"]
    assert recent_death_cross(death_series, within=3)
    # 两套卖出模式字段齐全
    both = backtest_both(closes, "2026-01-01", "2026-12-31", with_fee=False)
    assert both["death"]["sell_mode"] == "death"
    assert both["pre_death"]["sell_mode"] == "pre_death"


def main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if argv and argv[0] == "--self-check":
        _self_check()
        print("self-check ok")
        return 0

    if not argv:
        print("用法: python backtest.py <代码> [开始日期] [结束日期] [--fee]")
        print("例:   python backtest.py 600519 2026-01-01 2026-07-30 --fee")
        return 1

    code = argv[0]
    args = [a for a in argv[1:] if a != "--fee"]
    with_fee = "--fee" in argv
    start = args[0] if len(args) >= 1 else f"{__import__('datetime').date.today().year}-01-01"
    end = args[1] if len(args) >= 2 else __import__("datetime").date.today().isoformat()

    session = _session()
    print(
        f"回测 {code}  |  {start} ~ {end}  |  均线交叉+完整多头+(启动|延续)  |  "
        f"费用={'开' if with_fee else '关'}"
    )
    closes, source = fetch_range(session, code, start, end)
    print(f"行情源: {source}（腾讯前复权）")
    print(
        f"买入过滤: MA5/10/20/30任意交叉 + MA5>MA10>MA20>MA30 + "
        f"[启动]年均±{YEAR_AVG_BAND*100:.0f}%且近{RECENT_DEATH_BARS}日无死叉 | "
        f"[延续]近高≤{CONT_DD_20*100:.0f}%/{CONT_DD_60*100:.0f}%+MA20上行+浅死叉"
        f"+年均偏≤+{CONT_MAX_YAVG_DEV*100:.0f}%+120/250日涨≤"
        f"{CONT_MAX_RET_120*100:.0f}%/{CONT_MAX_RET_250*100:.0f}%"
    )
    if len(closes) < 30:
        print("日线太少，无法回测（需至少30根算MA30）。")
        return 1

    both = backtest_both(closes, start, end, with_fee=with_fee)
    r = both["death"]
    rp = both["pre_death"]
    cash = INITIAL_CASH
    print(
        f"区间交易日: {r['bars']}  起点价 {r['start_px']}  终点价 {r['end_px']}  "
        f"本金 {INITIAL_CASH:.0f}  条件不足跳过 {r['skipped_range']} 次"
    )
    print("-" * 50)
    print("[卖出=死叉当日]")
    for t in r["trades"]:
        extra = f"  ({t.note})" if t.note else ""
        print(f"  {t.date}  {t.side:<10}  {t.price:.3f}{extra}")
    print("-" * 50)
    print(f"完整回合: {len(r['round_trips'])} 次")
    for i, ret in enumerate(r["round_trips"], 1):
        cash *= 1 + ret
        print(f"  第{i}笔  {ret*100:+.2f}%  → 资金 {cash:.2f}")
    if r["open_ret"] is not None:
        cash *= 1 + r["open_ret"]
        print(f"  期末未平仓按收盘计  {r['open_ret']*100:+.2f}%  → 资金 {cash:.2f}")
    print()
    print("[卖出=死叉前一交易日]（对比；回测含一日前瞻）")
    cash_p = INITIAL_CASH
    for t in rp["trades"]:
        if t.side.startswith("sell") or t.side == "buy":
            extra = f"  ({t.note})" if t.note else ""
            print(f"  {t.date}  {t.side:<10}  {t.price:.3f}{extra}")
    for i, ret in enumerate(rp["round_trips"], 1):
        cash_p *= 1 + ret
        print(f"  第{i}笔  {ret*100:+.2f}%  → 资金 {cash_p:.2f}")
    if rp["open_ret"] is not None:
        cash_p *= 1 + rp["open_ret"]
        print(f"  期末未平仓按收盘计  {rp['open_ret']*100:+.2f}%  → 资金 {cash_p:.2f}")
    print()
    final_cash = INITIAL_CASH * (1 + r["strategy_ret"])
    final_pre = INITIAL_CASH * (1 + rp["strategy_ret"])
    diff = rp["strategy_ret"] - r["strategy_ret"]
    print(f"死叉日卖出累计:    {r['strategy_ret']*100:+.2f}%  → 期末 {final_cash:.2f}")
    print(f"死叉前一日卖累计:  {rp['strategy_ret']*100:+.2f}%  → 期末 {final_pre:.2f}")
    print(f"提前卖相对死叉卖:  {diff*100:+.2f}%  （正=提前卖更好）")
    print(
        f"同期买入持有:      {r['buyhold_ret']*100:+.2f}%  → 期末 "
        f"{INITIAL_CASH * (1 + r['buyhold_ret']):.2f}"
    )
    print()
    print(
        "说明: 收盘价成交、满仓进出；买入规则相同；两套卖出独立复利；"
        "提前卖回测知悉次日死叉（实盘需 predict_death 辅助）。"
        "含费时佣金万1+卖出印花税0.05%。"
    )
    print(f"金额按本金 {INITIAL_CASH:.0f} 满仓复利测算（忽略整手限制）。")
    print("历史回测不代表未来收益。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
