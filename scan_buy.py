# -*- coding: utf-8 -*-
"""全市场扫描：找「今日符合买入规则」的票（不限热点概念）。

规则全文见 RULES.md。

漏斗：
1. 东财拉 沪A+深主板（默认剔除创业板 300/301）
2. 便宜过滤：ST / 现价 / 成交额
3. 先拉短日线（~40根）筛：均线交叉 + 完整多头
4. 通过后再拉长日线做启动/延续 + 财务

用法:
  python scan_buy.py              # 全量扫描
  python scan_buy.py --limit 80   # 先扫前 80 只候选试跑
  python scan_buy.py --no-fund    # 跳过财务（更快，仅看技术条件）
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass

from main import (
    CLIST_HOSTS,
    KLINE_LIMIT,
    MAX_PRICE,
    MIN_AMOUNT,
    POSITION_LOOKBACK,
    UT,
    _get_json,
    _session,
    bull_stack,
    can_buy_signal,
    detect_cross,
    fetch_closes,
    fmt_amount,
    fundamental_reject_reason,
    is_chinext,
    to_float,
    year_avg_state,
)

# 沪主板 + 科创 + 深主板（不含创业板）
UNIVERSE_FS = "m:1+t:2,m:1+t:23,m:0+t:6"
PAGE_SIZE = 100
SLEEP_SHORT = 0.08
SLEEP_LONG = 0.12
SLEEP_FUND = 0.12
SHORT_BARS = max(KLINE_LIMIT, 40)  # 够算 MA30 + 交叉


@dataclass
class Cand:
    code: str
    name: str
    change_pct: float
    amount: float
    price: float


@dataclass
class Hit:
    cand: Cand
    reason: str
    date: str
    close: float


def fetch_universe(session, *, min_amount: float, max_price: float) -> list[Cand]:
    """分页拉全市场候选（已按成交额降序）。"""
    out: list[Cand] = []
    pn = 1
    while True:
        data = _get_json(
            session,
            CLIST_HOSTS,
            "/api/qt/clist/get",
            {
                "pn": str(pn),
                "pz": str(PAGE_SIZE),
                "po": "1",
                "np": "1",
                "ut": UT,
                "fltt": "2",
                "invt": "2",
                "fid": "f6",
                "fs": UNIVERSE_FS,
                "fields": "f2,f3,f6,f12,f14",
            },
        )
        block = (data.get("data") or {}).get("diff") or []
        if not block:
            break
        for row in block:
            name = str(row["f14"])
            code = str(row["f12"])
            if "ST" in name.upper():
                continue
            if is_chinext(code):
                continue
            price = to_float(row.get("f2"))
            amount = to_float(row.get("f6"))
            if price <= 0 or price > max_price:
                continue
            if amount < min_amount:
                continue
            out.append(
                Cand(
                    code=code,
                    name=name,
                    change_pct=to_float(row.get("f3")),
                    amount=amount,
                    price=price,
                )
            )
        total = int((data.get("data") or {}).get("total") or 0)
        if pn * PAGE_SIZE >= total:
            break
        pn += 1
        time.sleep(0.05)
    return out


def scan(
    session,
    cands: list[Cand],
    *,
    with_fund: bool,
    sleep_short: float,
    sleep_long: float,
) -> tuple[list[Hit], dict[str, int]]:
    hits: list[Hit] = []
    stats = {
        "scanned": 0,
        "kline_fail": 0,
        "no_cross_stack": 0,
        "channel_fail": 0,
        "fund_reject": 0,
        "hit": 0,
    }
    n = len(cands)
    for i, c in enumerate(cands, 1):
        stats["scanned"] += 1
        # 阶段1：短日线，只看交叉+完整多头（绝大多数当天会被刷掉）
        try:
            short = fetch_closes(session, c.code, SHORT_BARS)
            info = detect_cross(short)
        except Exception:  # noqa: BLE001
            stats["kline_fail"] += 1
            time.sleep(sleep_short)
            _progress(i, n, stats)
            continue
        if not info.get("ma_pair_crossed") or not bull_stack(info):
            stats["no_cross_stack"] += 1
            time.sleep(sleep_short)
            _progress(i, n, stats)
            continue

        # 阶段2：长日线做启动/延续
        try:
            closes = fetch_closes(session, c.code, POSITION_LOOKBACK)
            info = detect_cross(closes)
            yr = year_avg_state(closes)
            buy_ok, reason = can_buy_signal(info, yr, closes)
        except Exception:  # noqa: BLE001
            stats["kline_fail"] += 1
            time.sleep(sleep_long)
            _progress(i, n, stats)
            continue
        if not buy_ok:
            stats["channel_fail"] += 1
            time.sleep(sleep_long)
            _progress(i, n, stats)
            continue

        if with_fund:
            reject = fundamental_reject_reason(session, c.code)
            time.sleep(SLEEP_FUND)
            if reject:
                stats["fund_reject"] += 1
                print(f"  · {c.code} {c.name} 技术过、财务剔: {reject}", flush=True)
                time.sleep(sleep_short)
                _progress(i, n, stats)
                continue

        hits.append(
            Hit(
                cand=c,
                reason=reason,
                date=str(info.get("date") or ""),
                close=float(info.get("close") or c.price),
            )
        )
        stats["hit"] += 1
        print(
            f"  ✓ {c.code} {c.name}  {c.change_pct:+.2f}%  "
            f"额{fmt_amount(c.amount)}  {reason}",
            flush=True,
        )
        time.sleep(sleep_long)
        _progress(i, n, stats)
    return hits, stats


def _progress(i: int, n: int, stats: dict[str, int]) -> None:
    if i == 1 or i % 100 == 0 or i == n:
        passed = stats["scanned"] - stats["no_cross_stack"] - stats["kline_fail"]
        print(f"  …进度 {i}/{n}  进长检{passed}  命中 {stats['hit']}", flush=True)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    p = argparse.ArgumentParser(description="全市场扫描今日可买信号")
    p.add_argument("--limit", type=int, default=0, help="只扫前 N 只候选（0=全量）")
    p.add_argument("--no-fund", action="store_true", help="跳过财务过滤")
    p.add_argument("--min-amount", type=float, default=MIN_AMOUNT, help="最低成交额(元)")
    p.add_argument("--max-price", type=float, default=MAX_PRICE, help="最高现价")
    p.add_argument("--sleep", type=float, default=SLEEP_SHORT, help="短日线间隔秒")
    args = p.parse_args(argv)

    session = _session()
    print("=" * 60)
    print("全市场买入信号扫描（沪A+深主板，已剔除创业板）")
    print("=" * 60)
    print(
        f"便宜过滤: 非ST  价≤{args.max_price}  成交额≥{fmt_amount(args.min_amount)}  "
        f"财务={'关' if args.no_fund else '开'}"
    )
    print("技术条件: 与回测相同（交叉+完整多头+启动|延续）")

    print("\n[1/2] 拉取市场列表并做便宜过滤...")
    cands = fetch_universe(session, min_amount=args.min_amount, max_price=args.max_price)
    print(f"  候选池: {len(cands)} 只（已按成交额降序）")
    if args.limit and args.limit > 0:
        cands = cands[: args.limit]
        print(f"  --limit → 本次只扫前 {len(cands)} 只")
    if not cands:
        print("候选为空。")
        return 1

    # 多数只打短日线；预估偏保守按短请求计
    eta_min = len(cands) * (args.sleep + 0.35) / 60
    print(f"\n[2/2] 两阶段扫描（预计约 {eta_min:.0f} 分钟，视网络而定）...")
    t0 = time.time()
    hits, stats = scan(
        session,
        cands,
        with_fund=not args.no_fund,
        sleep_short=args.sleep,
        sleep_long=SLEEP_LONG,
    )
    elapsed = time.time() - t0

    print("\n" + "=" * 60)
    print(f"扫描完成  耗时 {elapsed/60:.1f} 分钟")
    print(
        f"  扫过 {stats['scanned']}  日线失败 {stats['kline_fail']}  "
        f"无交叉多头 {stats['no_cross_stack']}  通道未过 {stats['channel_fail']}  "
        f"财务剔除 {stats['fund_reject']}  命中 {stats['hit']}"
    )
    if not hits:
        print(
            "今日无一票同时满足：均线交叉 + 完整多头 +（启动|延续）"
            + (" + 财务" if not args.no_fund else "")
        )
        print("（多数交易日命中会很少，属正常）")
        return 0

    print(f"\n可买名单（{len(hits)}）:")
    for h in hits:
        c = h.cand
        print(
            f"  {c.code} {c.name}  收盘{h.close:.3f}  今日{c.change_pct:+.2f}%  "
            f"额{fmt_amount(c.amount)}\n    {h.date}  {h.reason}"
        )
    print("\n可再跑: python backtest.py <code> --fee")
    print("仅供学习研究，不构成投资建议。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
