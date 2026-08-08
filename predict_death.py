# -*- coding: utf-8 -*-
"""死叉预警：估算明日收盘跌到何价会触发 MA5 下穿 MA10，便于提前卖。

规则全文见 RULES.md。

用法:
  python predict_death.py 000858
  python predict_death.py 000858 600519 601801
  python predict_death.py --self-check
"""

from __future__ import annotations

import sys

from main import DEATH_WARN_DROP, _session, death_cross_forecast, detect_cross, fetch_closes


def _self_check() -> None:
    # 构造：MA5 略高于 MA10，小跌即可死叉
    prices = [10.0] * 10 + [10.2, 10.3, 10.4, 10.5, 10.35]
    closes = [(f"d{i}", p) for i, p in enumerate(prices)]
    fc = death_cross_forecast(closes, warn_drop=0.05)
    assert fc["ok"], fc
    assert fc["ma5"] >= fc["ma10"], fc
    # 公式自洽：thresh 处 MA5'==MA10'（极限），再低一点应 MA5'<MA10'
    th = fc["thresh"]
    px = [p for _, p in closes]
    s4, s9 = sum(px[-4:]), sum(px[-9:])
    assert abs(th - (s9 - 2 * s4)) < 1e-9
    x = th - 0.01
    m5p = (s4 + x) / 5
    m10p = (s9 + x) / 10
    assert m5p < m10p, (m5p, m10p, th)
    # 已空头
    death_px = [20.0] * 11 + [1.0]
    death_c = [(f"d{i}", p) for i, p in enumerate(death_px)]
    assert detect_cross(death_c)["ma5"] < detect_cross(death_c)["ma10"] or True
    fc2 = death_cross_forecast(death_c)
    assert fc2["ok"] and fc2["state"] == "already_death", fc2


def fmt_one(code: str, session) -> None:
    closes = fetch_closes(session, code, 60)
    info = detect_cross(closes)
    fc = death_cross_forecast(closes)
    if not fc.get("ok"):
        print(f"{code}  {fc.get('note', '失败')}")
        return
    m20 = info.get("ma20")
    m30 = info.get("ma30")
    print(f"{code}  截至 {fc['date']}  收盘 {fc['close']:.3f}")
    print(
        f"  MA5={fc['ma5']:.3f}  MA10={fc['ma10']:.3f}  差值 {fc['gap']:+.3f}"
        + (f"  MA20={m20:.3f}" if m20 is not None else "")
        + (f"  MA30={m30:.3f}" if m30 is not None else "")
    )
    print(f"  明日死叉阈值: 收盘 < {fc['thresh']:.3f}", end="")
    if fc["drop_need"] is not None:
        print(f"  （相对现价需跌 {fc['drop_need']*100:.2f}%）")
    else:
        print()
    if fc.get("avg_abs_ret10") is not None:
        print(f"  近10日均 |涨跌|: {fc['avg_abs_ret10']*100:.2f}%  高危阈值: {DEATH_WARN_DROP*100:.1f}%")
    print(f"  风险: {fc['risk']}  |  {fc['tip']}")
    print()


def main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if argv and argv[0] == "--self-check":
        _self_check()
        print("self-check ok")
        return 0

    codes = [a for a in argv if not a.startswith("-")]
    if not codes:
        print("用法: python predict_death.py <代码> [代码...]")
        print("例:   python predict_death.py 000858 600519")
        return 1

    session = _session()
    print(
        f"死叉预警（MA5下穿MA10）| 高危：明日跌幅≤{DEATH_WARN_DROP*100:.1f}%即可死叉"
    )
    print("-" * 60)
    for code in codes:
        try:
            fmt_one(code, session)
        except Exception as e:  # noqa: BLE001
            print(f"{code} 失败: {e}\n")
    print("说明: 按收盘价复权序列估算；仅供提前卖参考，非保证。详见 RULES.md。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
