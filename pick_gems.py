# -*- coding: utf-8 -*-
"""热点板块内找滞涨遗珠（手动跑一次）。

规则全文见同目录 RULES.md（改规则/常量时请同步更新该文件）。

逻辑：
1. 东财概念涨幅取热点（过滤连板噪音）
2. 板块内不选领涨，选：价<=100、有量但不极端拥挤、当日/近5日涨幅不大、贴近年均
3. 按滞涨分排序输出，便于再丢给 backtest.py

用法:
  python pick_gems.py
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass

from main import (
    CLIST_HOSTS,
    HOT_CONCEPT_N,
    MAX_PRICE,
    POSITION_LOOKBACK,
    UT,
    YEAR_AVG_BAND,
    Concept,
    _get_json,
    _session,
    fetch_closes,
    fetch_hot_concepts,
    fmt_amount,
    fundamental_reject_reason,
    is_chinext,
    to_float,
    year_avg_state,
)

# ----- 遗珠专用参数 -----
CANDIDATES_PER_CONCEPT = 40  # 每个概念先拉多少只再筛
GEMS_PER_CONCEPT = 3
MIN_AMOUNT = 3e7  # 最低成交额（略低于龙头门槛）
MAX_AMOUNT = 2e9  # 成交额过大往往已拥挤
MAX_DAY_CHG = 5.0  # 当日涨幅上限(%)
MAX_5D_CHG = 12.0  # 近5日涨幅上限(%)
# ------------------------


@dataclass
class Gem:
    code: str
    name: str
    concept: str
    concept_chg: float
    price: float
    day_chg: float
    chg_5d: float
    amount: float
    year_avg: float
    dev_pct: float
    score: float


def fetch_concept_pool(session, concept: Concept, limit: int) -> list[dict]:
    data = _get_json(
        session,
        CLIST_HOSTS,
        "/api/qt/clist/get",
        {
            "pn": "1",
            "pz": str(limit),
            "po": "1",
            "np": "1",
            "ut": UT,
            "fltt": "2",
            "invt": "2",
            "fid": "f3",
            "fs": f"b:{concept.code}",
            "fields": "f2,f3,f6,f12,f14",
        },
    )
    return list(data["data"]["diff"])


def chg_nday(closes: list[tuple[str, float]], n: int = 5) -> float | None:
    if len(closes) < n + 1:
        return None
    a, b = closes[-1 - n][1], closes[-1][1]
    if a <= 0:
        return None
    return (b / a - 1) * 100


def dedupe_gems(gems: list[Gem]) -> list[Gem]:
    """多概念重复出现时保留最高分。"""
    best: dict[str, Gem] = {}
    for g in gems:
        if g.code not in best or g.score > best[g.code].score:
            best[g.code] = g
    return sorted(best.values(), key=lambda x: x.score, reverse=True)


def select_gems(session, *, verbose: bool = True) -> list[Gem]:
    """选出遗珠列表（已按代码去重）。"""
    if verbose:
        print("=" * 60)
        print("热点滞涨遗珠选股")
        print(
            f"规则: 热点Top{HOT_CONCEPT_N} | 价≤{MAX_PRICE} | "
            f"今日涨幅≤{MAX_DAY_CHG}% | 5日涨幅≤{MAX_5D_CHG}% | "
            f"贴近年均±{YEAR_AVG_BAND*100:.0f}% | 成交额区间 | "
            f"剔除连续归母亏损/扣非为负(近高回撤≥40%可豁免)"
        )
        print("=" * 60)

    concepts = fetch_hot_concepts(session, HOT_CONCEPT_N)
    if not concepts:
        if verbose:
            print("未取到热点概念，可能是非交易时段或接口异常。")
        return []

    if verbose:
        for i, c in enumerate(concepts, 1):
            print(f"  {i}. {c.name:<16} {c.change_pct:+.2f}%  ({c.code})")

    gems: list[Gem] = []
    for c in concepts:
        if verbose:
            print(f"\n扫描: {c.name}  {c.change_pct:+.2f}%")
        try:
            rows = fetch_concept_pool(session, c, CANDIDATES_PER_CONCEPT)
        except Exception as e:  # noqa: BLE001
            if verbose:
                print(f"  成分股拉取失败: {e}")
            continue

        local: list[Gem] = []
        for row in rows:
            name = str(row["f14"])
            code = str(row["f12"])
            if "ST" in name.upper():
                continue
            if is_chinext(code):
                continue
            price = to_float(row.get("f2"))
            day_chg = to_float(row.get("f3"))
            amount = to_float(row.get("f6"))
            if price <= 0 or price > MAX_PRICE:
                continue
            if day_chg > MAX_DAY_CHG:
                continue
            if amount < MIN_AMOUNT or amount > MAX_AMOUNT:
                continue
            reject = fundamental_reject_reason(session, code)
            time.sleep(0.15)
            if reject:
                if verbose:
                    print(f"  {code} {name} 跳过: {reject}")
                continue

            try:
                closes = fetch_closes(session, code, POSITION_LOOKBACK)
            except Exception as e:  # noqa: BLE001
                if verbose:
                    print(f"  {code} {name} 日线失败: {e}")
                continue

            c5 = chg_nday(closes, 5)
            yr = year_avg_state(closes, lookback=POSITION_LOOKBACK, band=YEAR_AVG_BAND)
            if c5 is None or not yr.get("ok"):
                continue
            if c5 > MAX_5D_CHG:
                continue
            if not yr.get("allow_buy"):
                continue

            score = c.change_pct - day_chg - c5 * 0.5 + min(amount, 5e8) / 5e8
            local.append(
                Gem(
                    code=code,
                    name=name,
                    concept=c.name,
                    concept_chg=c.change_pct,
                    price=price,
                    day_chg=day_chg,
                    chg_5d=c5,
                    amount=amount,
                    year_avg=float(yr["avg"]),
                    dev_pct=float(yr["dev_pct"]),
                    score=score,
                )
            )
            time.sleep(0.2)

        local.sort(key=lambda g: g.score, reverse=True)
        picked = local[:GEMS_PER_CONCEPT]
        if verbose:
            if not picked:
                print("  （无符合条件的遗珠）")
            for g in picked:
                print(
                    f"  {g.code} {g.name}  价{g.price:.2f}  今日{g.day_chg:+.2f}%  "
                    f"5日{g.chg_5d:+.2f}%  年均{g.year_avg:.2f}(偏离{g.dev_pct:+.1f}%)  "
                    f"额{fmt_amount(g.amount)}  分{g.score:.2f}"
                )
        gems.extend(picked)
        time.sleep(0.3)

    return dedupe_gems(gems)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    session = _session()
    gems = select_gems(session, verbose=True)

    print("\n" + "=" * 60)
    print("遗珠汇总（可再: python backtest.py <代码> --fee 或 python gems_ma.py）")
    if not gems:
        print("  无")
    else:
        for g in gems:
            print(f"  {g.code} {g.name}  [{g.concept}]  score={g.score:.2f}")
    print("仅供学习研究，不构成投资建议。")
    return 0 if gems else 1


if __name__ == "__main__":
    raise SystemExit(main())
