# -*- coding: utf-8 -*-
"""遗珠选股 + 均线策略回测 + 盈亏对比。

规则全文见同目录 RULES.md（改规则/常量时请同步更新该文件）。

组合含义：
  pick_gems（热点滞涨遗珠）→ backtest（金叉/死叉等规则）→ 赚钱/亏钱对比

用法:
  python gems_ma.py
  python gems_ma.py --no-fee
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from datetime import date

from backtest import INITIAL_CASH, backtest_both, fetch_range
from main import _session
from pick_gems import Gem, select_gems


@dataclass
class Row:
    gem: Gem
    strategy_ret: float
    pre_death_ret: float
    buyhold_ret: float
    trips: int
    skipped: int
    final_cash: float
    ok: bool
    error: str = ""


def main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    with_fee = "--no-fee" not in argv
    bt_start = f"{date.today().year}-01-01"
    bt_end = date.today().isoformat()

    session = _session()
    print("\n>>> [1/3] 遗珠选股（pick_gems）")
    gems = select_gems(session, verbose=True)
    if not gems:
        print("无遗珠，结束。")
        return 1

    print(f"\n>>> [2/3] 均线策略回测（{bt_start} ~ {bt_end}，费用={'开' if with_fee else '关'}）")
    print("-" * 60)
    rows: list[Row] = []
    for g in gems:
        try:
            closes, src = fetch_range(session, g.code, bt_start, bt_end)
            both = backtest_both(closes, bt_start, bt_end, with_fee=with_fee)
            r, rp = both["death"], both["pre_death"]
            row = Row(
                gem=g,
                strategy_ret=float(r["strategy_ret"]),
                pre_death_ret=float(rp["strategy_ret"]),
                buyhold_ret=float(r["buyhold_ret"]),
                trips=len(r["round_trips"]),
                skipped=int(r["skipped_range"]),
                final_cash=INITIAL_CASH * (1 + float(r["strategy_ret"])),
                ok=True,
            )
            print(
                f"{g.code} {g.name}  [{g.concept}]  src={src}\n"
                f"  死叉卖 {row.strategy_ret*100:+.2f}%  |  "
                f"提前卖 {row.pre_death_ret*100:+.2f}%  |  "
                f"买持 {row.buyhold_ret*100:+.2f}%  |  "
                f"回合 {row.trips}  |  跳过 {row.skipped}  |  "
                f"本金{INITIAL_CASH:.0f}→{row.final_cash:.2f}"
            )
        except Exception as e:  # noqa: BLE001
            row = Row(
                gem=g,
                strategy_ret=0.0,
                pre_death_ret=0.0,
                buyhold_ret=0.0,
                trips=0,
                skipped=0,
                final_cash=INITIAL_CASH,
                ok=False,
                error=str(e),
            )
            print(f"{g.code} {g.name}  回测失败: {e}")
        rows.append(row)
        print("-" * 60)
        time.sleep(0.25)

    ok_rows = [x for x in rows if x.ok]
    print(f"\n>>> [3/3] 盈亏对比（本金按每只 {INITIAL_CASH:.0f} 等权）")
    if not ok_rows:
        print("全部回测失败。")
        return 1

    win = [x for x in ok_rows if x.strategy_ret > 0]
    lose = [x for x in ok_rows if x.strategy_ret < 0]
    flat = [x for x in ok_rows if x.strategy_ret == 0]

    print("\n赚钱:")
    if not win:
        print("  无")
    else:
        for x in sorted(win, key=lambda r: r.strategy_ret, reverse=True):
            print(
                f"  {x.gem.code} {x.gem.name}  死叉卖{x.strategy_ret*100:+.2f}%  "
                f"提前卖{x.pre_death_ret*100:+.2f}%  "
                f"买持{x.buyhold_ret*100:+.2f}%  → {x.final_cash:.2f}"
            )

    print("\n亏钱:")
    if not lose:
        print("  无")
    else:
        for x in sorted(lose, key=lambda r: r.strategy_ret):
            print(
                f"  {x.gem.code} {x.gem.name}  死叉卖{x.strategy_ret*100:+.2f}%  "
                f"提前卖{x.pre_death_ret*100:+.2f}%  "
                f"买持{x.buyhold_ret*100:+.2f}%  → {x.final_cash:.2f}"
            )

    if flat:
        print("\n持平/无交易:")
        for x in flat:
            print(f"  {x.gem.code} {x.gem.name}  策略{x.strategy_ret*100:+.2f}%  回合{x.trips}")

    n = len(ok_rows)
    avg_s = sum(x.strategy_ret for x in ok_rows) / n
    avg_p = sum(x.pre_death_ret for x in ok_rows) / n
    avg_b = sum(x.buyhold_ret for x in ok_rows) / n
    print(f"\n统计: 共{n}只  赚{len(win)}  亏{len(lose)}  平{len(flat)}")
    print(f"等权死叉卖组合:    {avg_s*100:+.2f}%")
    print(f"等权提前卖组合:    {avg_p*100:+.2f}%  （相对死叉卖 { (avg_p-avg_s)*100:+.2f}%）")
    print(f"等权买持组合:      {avg_b*100:+.2f}%")
    print("仅供学习研究，不构成投资建议。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
