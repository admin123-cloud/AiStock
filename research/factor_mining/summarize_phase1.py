# -*- coding: utf-8 -*-
"""汇总 Phase 1 全部调研对比、因子挖掘 IC/正交表与 AR4.6 7 年物理单账户折磨测试报告。"""
from __future__ import annotations

import json
from pathlib import Path

from research.factor_mining.ch_data_loader import REPORT_DIR


def main() -> None:
    with open(REPORT_DIR / "ar46_phase1_round3_torture_test.json", "r", encoding="utf-8") as f:
        r3 = json.load(f)

    targets = [
        "T00_AR4.6_现役冠军基线",
        "T01_进攻_LGBM3种子均值(a=0.40)",
        "T01_进攻_LGBM3种子均值(a=0.50)",
        "T01_进攻_LGBM3种子均值(a=0.60)",
        "T01_进攻_LGBM3种子均值(a=0.70)",
        "T03_冰点_短负量价+ROE_配基线进攻",
        "T04_双核_攻LGBM3(0.6)+冰点_短负量价+ROE",
        "T04_双核_攻LGBM3(0.6)+冰点_PIT_ROE(a=0.35)",
    ]
    by_name = {r["name"]: r for r in r3["details"]}
    for nm in targets:
        r = by_name.get(nm)
        if not r:
            continue
        by = r["perf"]["by_year"]
        yrs = " | ".join(f"{y}:{by[y]['cum_ret_pct']:+.2f}%(DD{by[y]['max_dd_pct']:.1f}%)" for y in sorted(by))
        print(f"=== {nm} ===")
        print("  full_7yr:", r["perf"]["full_7yr"])
        print("  IS(20-23):", r["perf"]["is_2020_2023"])
        print("  Val(24-25):", r["perf"]["val_2024_2025"])
        print("  OOS(26熊):", r["perf"]["oos_2026_bear"])
        print("  20-22:", r["perf"]["oos_2020_2022"], "| 23-26:", r["perf"]["recent_2023_2026"])
        print("  by_year:", yrs)
        print("  off_full:", r["legs"]["full_7yr"]["off_leg"])
        print("  off_20_22:", r["legs"]["oos_2020_2022"]["off_leg"])
        print("  off_23_26:", r["legs"]["recent_2023_2026"]["off_leg"])
        print("  off_ex1:", r["off_ex_top1"], "| off_ex2:", r["off_ex_top2"])
        print("  top3_off:", r["top3_off_trades"])
        print("  panic_20_22:", {k: v for k, v in r["legs"]["oos_2020_2022"]["panic_camp"].items() if k != "worst_campaign"})
        print("  panic_23_26:", {k: v for k, v in r["legs"]["recent_2023_2026"]["panic_camp"].items() if k != "worst_campaign"})
        print("  panic_full:", {k: v for k, v in r["legs"]["full_7yr"]["panic_camp"].items() if k != "worst_campaign"}, "| panic_ex1:", r["panic_ex_top1"])


if __name__ == "__main__":
    main()
