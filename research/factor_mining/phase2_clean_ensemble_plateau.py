# -*- coding: utf-8 -*-
"""Phase 2.5 纯净双引擎/三引擎 Purged Walk-Forward 集成高原审计（零重训，基于既有100%零泄露缓存）。

动机（来自 Phase 2 Part 1 & Part 2 的严谨诊断）：
- Part 1 证明 `wf_base60_mse` (WF5年=+430.1%, OOS3年=+326.6%) 与 `wf_v2_ranker` (WF5年=+422.3%, OOS3年=+320.6%)
  是最强且核心特征高度互补的两个 100% Purged 半年扩窗引擎（前者偏低波/30m微观/预告惊喜，后者由扣非含金量/PEG/经营杠杆主导）；
- Part 2 发现 `wf_v2_super_ens` 混入了较弱的 `wf_v2_fund_focus` (+367.4%)，导致 `a=0.30~0.55` 出现高原凹陷；
- 本脚本零重训、零新调参，直接剔除弱成员，对以下 4 套纯净 100% Purged WF 信号做完整参数高原扫描 (`a = 0.30 ~ 1.00`) + 双核融合 + 1x/2x/3x 滑点终审：
  1. `wf_base60_mse` (精炼 60 特征 MSE)
  2. `wf_v2_ranker`  (91 特征 LambdaRank Top-K，扣非含金量主导)
  3. `wf_clean_dual` = 0.50 * rank(wf_base60_mse) + 0.50 * rank(wf_v2_ranker)
  4. `wf_clean_tri`  = 0.40 * rank(wf_base60_mse) + 0.40 * rank(wf_v2_ranker) + 0.20 * rank(wf_v2_calmar)
"""
from __future__ import annotations

import json
import time
from typing import Any

import numpy as np
import pandas as pd

from research.factor_mining.ar46_physical_gate import (
    load_or_build_ar46_7yr_env,
    make_augmented_ab_selector,
)
from research.factor_mining.ch_data_loader import CACHE_DIR, REPORT_DIR
from research.factor_mining.phase2_ar46_final_torture import _eval_full_audit, _row_from_res
from research.factor_mining.phase2_features import build_or_load_phase2_factor_panel


def main() -> None:
    t0 = time.time()
    fac2 = build_or_load_phase2_factor_panel()
    preds_wf = pd.read_parquet(CACHE_DIR / "phase2_wf_preds_7yr.parquet")
    env = load_or_build_ar46_7yr_env()

    # 当日截面等权/定权秩融合（严格当日截面，零前视）
    grp = preds_wf.groupby("trade_date", sort=False)
    rk_b60 = grp["wf_base60_mse"].rank(pct=True)
    rk_rnk = grp["wf_v2_ranker"].rank(pct=True)
    rk_cal = grp["wf_v2_calmar"].rank(pct=True)
    preds_wf["wf_clean_dual"] = (0.50 * rk_b60 + 0.50 * rk_rnk).astype(np.float32)
    preds_wf["wf_clean_tri"] = (0.40 * rk_b60 + 0.40 * rk_rnk + 0.20 * rk_cal).astype(np.float32)

    pit_df = env["pit_df"].copy()
    existing_cols = set(pit_df.columns)
    needed_facs = [c for c in ["pit_roe", "corr_pv_5d"] if c not in existing_cols and c in fac2.columns]
    pit_m = pit_df.merge(
        fac2[["code", "trade_date", *needed_facs]].rename(columns={"trade_date": "trade_date_str"}),
        on=["code", "trade_date_str"],
        how="left",
    )
    pit_m = pit_m.merge(
        preds_wf[["code", "trade_date", "wf_base60_mse", "wf_v2_ranker", "wf_clean_dual", "wf_clean_tri"]]
        .rename(columns={"trade_date": "trade_date_str"}),
        on=["code", "trade_date_str"],
        how="left",
    )
    by_date_pit = {dt: g for dt, g in pit_m.groupby("trade_date_str", sort=False)}
    base_off = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None)
    base_pan = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8)
    best_pan = make_augmented_ab_selector(
        f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("pit_roe", 1.0, 0.30), ("corr_pv_5d", -1.0, 0.25)]
    )

    rows: list[dict[str, Any]] = []
    details: list[dict[str, Any]] = []

    def _run_one(nm: str, off_s, pan_s, mult: float = 1.0) -> dict[str, Any]:
        res = _eval_full_audit(env, by_date_pit, nm, off_s, pan_s, cost_mult=mult)
        row = _row_from_res(res)
        rows.append(row)
        details.append(res)
        print(
            f"  {nm:48s} | 7Y={row['7Y%']:+6.1f}% DD={row['7Y_DD%']:5.2f}% Cal={row['7Y_Cal']:4.2f} | "
            f"WF5年={row['WF5年(22-26)%']:+6.1f}%(DD={row['WF5_DD%']:4.1f}%,Cal={row['WF5_Cal']:4.2f}) | "
            f"OOS3年={row['OOS3年(24-26)%']:+6.1f}% OOS26={row['OOS26熊%']:+5.1f}% | "
            f"攻PF={row['攻PF']:.2f}(去1:{row['攻去1_PF']:.2f},去2:{row['攻去2_PF']:.2f}) 冰PF={row['冰PF']:.2f}",
            flush=True,
        )
        return res

    print("\n================ [纯净双/三引擎 Purged WF 参数高原审计 (配基线冰点)] ================", flush=True)
    _run_one("C00_AR4.6_现役冠军基线", base_off, base_pan)

    for col in ("wf_base60_mse", "wf_v2_ranker", "wf_clean_dual", "wf_clean_tri"):
        print(f"\n--- 引擎高原: {col} ---", flush=True)
        for a in (0.30, 0.45, 0.60, 0.75, 0.90, 1.10):
            _run_one(
                f"PLAT_{col}(a={a:.2f})",
                make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[(col, 1.0, a)]),
                base_pan,
            )

    print("\n================ [纯净双核终极组合 + 1x/2x/3x 滑点压力测试] ================", flush=True)
    final_specs = [
        ("CHAMP_00_AR4.6_现役冠军基线", base_off, base_pan),
        (
            "CHAMP_01_双核_Base60_WF(0.60)+冰点白盒",
            make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_base60_mse", 1.0, 0.60)]),
            best_pan,
        ),
        (
            "CHAMP_02_双核_CleanDual_WF(0.60)+冰点白盒",
            make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_clean_dual", 1.0, 0.60)]),
            best_pan,
        ),
        (
            "CHAMP_03_双核_CleanDual_WF(0.75)+冰点白盒",
            make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_clean_dual", 1.0, 0.75)]),
            best_pan,
        ),
        (
            "CHAMP_04_双核_CleanTri_WF(0.60)+冰点白盒",
            make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_clean_tri", 1.0, 0.60)]),
            best_pan,
        ),
        (
            "CHAMP_05_双核_CleanTri_WF(0.75)+冰点白盒",
            make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_clean_tri", 1.0, 0.75)]),
            best_pan,
        ),
    ]
    stress_rows = []
    for mult in (1.0, 2.0, 3.0):
        print(f"\n--- 滑点压力 {mult:.0f}x ---", flush=True)
        for nm, osel, psel in final_specs:
            res = _run_one(f"{nm}[{mult:.0f}x]", osel, psel, mult=mult)
            stress_rows.append(_row_from_res(res))

    print("\n================ [2020~2026 逐年明细 (1x 成本)] ================", flush=True)
    for res in details:
        if res["name"].startswith("CHAMP_") and res["cost_mult"] == 1.0:
            by = res["perf"]["by_year"]
            yr_str = " | ".join(f"{yr}:{by[yr]['cum_ret_pct']:+5.1f}%(DD{by[yr]['max_dd_pct']:4.1f}%)" for yr in sorted(by.keys()))
            print(f"  {res['name']}\n    {yr_str}", flush=True)
            print(
                f"    WF5年攻PF={res['off_wf5']['pf']:.2f}(去1:{res['off_wf5_ex1']['pf']:.2f}) | "
                f"全期攻PF去1={res['off_ex_top1']['pf']:.2f},去2={res['off_ex_top2']['pf']:.2f},去3={res['off_ex_top3']['pf']:.2f} | "
                f"冰20-22={res['legs']['oos_2020_2022']['panic_camp']['pf']:.2f} 冰23-26={res['legs']['recent_2023_2026']['panic_camp']['pf']:.2f}",
                flush=True,
            )

    pd.DataFrame(rows).to_csv(REPORT_DIR / "phase25_clean_plateau_ablation.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(stress_rows).to_csv(REPORT_DIR / "phase25_clean_slippage_stress.csv", index=False, encoding="utf-8-sig")
    print(f"\nPhase 2.5 纯净集成高原审计完成 ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
