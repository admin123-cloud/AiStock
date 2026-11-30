# -*- coding: utf-8 -*-
"""Phase 1 AR4.6 7 年物理单账户终审：将 IS/Val/OOS 胜出正交因子注入 AR4.6 执行全面消融与参数稳健性检验。"""
from __future__ import annotations

import json
import time
from typing import Any

import numpy as np
import pandas as pd

from research.factor_mining.ar46_physical_gate import (
    _merge_ab_blend,
    _sel_f2a_base,
    _sel_f3a_base,
    attach_factors_to_ar46_pit,
    eval_ar46_variant,
    load_or_build_ar46_7yr_env,
    make_augmented_ab_selector,
)
from research.factor_mining.ch_data_loader import CACHE_DIR, REPORT_DIR


def main() -> None:
    t0 = time.time()
    env = load_or_build_ar46_7yr_env()

    factor_cols = [
        "corr_pv_5d",
        "corr_pv_10d",
        "corr_pv_20d",
        "vol_of_vol_20d",
        "neg_idio_vol_20d",
        "neg_max_ret_20d",
        "shadow_imbal_10d",
        "shadow_imbal_20d",
        "tail_amt_share_20d",
        "pm_minus_am_20d",
        "amt_cv_20d",
        "vwap_dev_5d",
        "pit_roe",
        "neg_intra_std_30m_20d",
    ]
    # 合并 IS-only LightGBM Alpha
    lgbm_path = CACHE_DIR / "lgbm_is_alpha_7yr.parquet"
    pit_df = env["pit_df"].copy()
    fac_path = CACHE_DIR / "factor_panel_7yr_2020_2026.parquet"
    fac = pd.read_parquet(fac_path, columns=["code", "trade_date", *factor_cols]).rename(
        columns={"trade_date": "trade_date_str"}
    )
    pit_merged = pit_df.merge(fac, on=["code", "trade_date_str"], how="left")
    if lgbm_path.exists():
        lg = pd.read_parquet(lgbm_path).rename(columns={"trade_date": "trade_date_str"})
        pit_merged = pit_merged.merge(lg, on=["code", "trade_date_str"], how="left")

    # 预构建跨家族正交复合因子 Ortho5 (纯粹由 IS 阶段胜出的 5 大独立家族等秩合成)
    # 家族1: -corr_pv_10d (量价相关性)
    # 家族2: vol_of_vol_20d (振幅稳定度)
    # 家族3: shadow_imbal_10d (K线承接力)
    # 家族4: tail_amt_share_20d (30m 尾盘聪明钱)
    # 家族5: amt_cv_20d (成交额平稳度)
    ortho_parts = [
        ("corr_pv_10d", -1.0),
        ("vol_of_vol_20d", 1.0),
        ("shadow_imbal_10d", 1.0),
        ("tail_amt_share_20d", 1.0),
        ("amt_cv_20d", 1.0),
    ]
    ortho_sum = pd.Series(0.0, index=pit_merged.index, dtype=np.float64)
    ortho_cnt = pd.Series(0.0, index=pit_merged.index, dtype=np.float64)
    for col, sgn in ortho_parts:
        rk = (pit_merged[col] * sgn).groupby(pit_merged["trade_date_str"]).rank(pct=True)
        valid = rk.notna()
        ortho_sum = ortho_sum + rk.fillna(0.0)
        ortho_cnt = ortho_cnt + valid.astype(float)
    pit_merged["ortho5_score"] = np.where(ortho_cnt > 0, ortho_sum / ortho_cnt, 0.5)

    by_date_pit = {dt: g for dt, g in pit_merged.groupby("trade_date_str", sort=False)}

    def _run_pair(name: str, off_sel, pan_sel) -> dict[str, Any]:
        return eval_ar46_variant(env, by_date_pit, name=name, off_selector=off_sel, panic_selector=pan_sel)

    experiments: list[tuple[str, Any, Any]] = []

    # 0. 基线：AR4.6 现役冠军
    base_off = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None)
    base_pan = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8)
    experiments.append(("00_AR4.6_现役冠军基线", base_off, base_pan))

    # 1. 单正交因子增强（同时注入进攻腿与冰点腿排序，alpha=0.35）
    single_candidates = [
        ("01_+负量价相关(-corr_pv_10d,a=0.35)", [("corr_pv_10d", -1.0, 0.35)]),
        ("02_+短负量价(-corr_pv_5d,a=0.35)", [("corr_pv_5d", -1.0, 0.35)]),
        ("03_+振幅稳定度(vol_of_vol_20d,a=0.35)", [("vol_of_vol_20d", 1.0, 0.35)]),
        ("04_+特质低波(neg_idio_vol_20d,a=0.35)", [("neg_idio_vol_20d", 1.0, 0.35)]),
        ("05_+下影承接(shadow_imbal_10d,a=0.35)", [("shadow_imbal_10d", 1.0, 0.35)]),
        ("06_+尾盘聪明钱(tail_amt_share_20d,a=0.35)", [("tail_amt_share_20d", 1.0, 0.35)]),
        ("07_+午后推升(pm_minus_am_20d,a=0.35)", [("pm_minus_am_20d", 1.0, 0.35)]),
        ("08_+量能平稳(amt_cv_20d,a=0.35)", [("amt_cv_20d", 1.0, 0.35)]),
        ("09_+PIT_ROE深度(pit_roe,a=0.35)", [("pit_roe", 1.0, 0.35)]),
        ("10_+5日VWAP均值回归(-vwap_dev_5d,a=0.35)", [("vwap_dev_5d", -1.0, 0.35)]),
    ]
    for label, terms in single_candidates:
        experiments.append((
            label,
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=terms),
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=terms),
        ))

    # 2. 五维正交复合因子 Ortho5（敏感性扰动 alpha=0.25 / 0.40 / 0.60）
    for a in (0.25, 0.40, 0.60):
        experiments.append((
            f"11_Ortho5五维正交复合(a={a:.2f})",
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("ortho5_score", 1.0, a)]),
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("ortho5_score", 1.0, a)]),
        ))

    # 3. IS-only LightGBM Alpha 对照（alpha=0.35 / 0.60，以及纯 LGBM 替代打分）
    if "lgbm_is_alpha" in pit_merged.columns:
        for a in (0.35, 0.60):
            experiments.append((
                f"12_IS_LightGBM增强(a={a:.2f})",
                make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_is_alpha", 1.0, a)]),
                make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("lgbm_is_alpha", 1.0, a)]),
            ))
        # 分腿专属测试：仅冰点腿用 LGBM/Ortho5，或仅进攻腿用
        experiments.append((
            "13_分腿测试_仅冰点用(-corr_pv_5d+lgbm)",
            base_off,
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("corr_pv_5d", -1.0, 0.40), ("lgbm_is_alpha", 1.0, 0.40)]),
        ))
        experiments.append((
            "14_分腿测试_仅进攻用IS_LGBM(a=0.40)",
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_is_alpha", 1.0, 0.40)]),
            base_pan,
        ))

    # 4. 尾部护栏/门禁测试：剔除极端高换手放量见顶股 (corr_pv_10d <= 0.70)
    def _filter_no_pv_climax(df: pd.DataFrame) -> pd.Series:
        return df["corr_pv_10d"].isna() | (df["corr_pv_10d"] <= 0.70)

    experiments.append((
        "15_护栏_剔除极端量价正相关(corr_pv_10d<=0.70)",
        make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, extra_filter_fn=_filter_no_pv_climax),
        make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, extra_filter_fn=_filter_no_pv_climax),
    ))

    results: list[dict[str, Any]] = []
    table_rows: list[dict[str, Any]] = []
    for idx, (nm, off_s, pan_s) in enumerate(experiments):
        t_one = time.time()
        r = _run_pair(nm, off_s, pan_s)
        results.append(r)
        p = r["perf"]
        f7 = p["full_7yr"]
        s_is = p["is_2020_2023"]
        s_val = p["val_2024_2025"]
        s_oos = p["oos_2026_bear"]
        s_2022 = p["oos_2020_2022"]
        lg_f = r["legs"]["full_7yr"]
        row = {
            "方案": nm,
            "7年累%": f7["cum_ret_pct"],
            "年化%": f7["ann_ret_pct"],
            "MaxDD%": f7["max_dd_pct"],
            "卡玛": f7["calmar"],
            "夏普": f7["sharpe"],
            "IS(20-23)%": s_is["cum_ret_pct"],
            "IS_DD%": s_is["max_dd_pct"],
            "Val(24-25)%": s_val["cum_ret_pct"],
            "Val_DD%": s_val["max_dd_pct"],
            "OOS(26熊)%": s_oos["cum_ret_pct"],
            "OOS_DD%": s_oos["max_dd_pct"],
            "20-22%": s_2022["cum_ret_pct"],
            "攻笔/PF": f"{lg_f['off_leg']['n']}/{lg_f['off_leg']['pf']}",
            "冰战/PF": f"{lg_f['panic_camp']['n_campaigns']}/{lg_f['panic_camp']['pf']}",
        }
        table_rows.append(row)
        print(
            f"[{idx:02d}] {nm:42s} | 7Y={f7['cum_ret_pct']:+6.2f}% DD={f7['max_dd_pct']:5.2f}% Cal={f7['calmar']:4.2f} Sh={f7['sharpe']:4.2f} | "
            f"IS={s_is['cum_ret_pct']:+6.2f}% Val={s_val['cum_ret_pct']:+6.2f}% OOS26={s_oos['cum_ret_pct']:+6.2f}% | "
            f"({time.time()-t_one:.1f}s)",
            flush=True,
        )

    out_df = pd.DataFrame(table_rows)
    out_df.to_csv(REPORT_DIR / "ar46_phase1_physical_ablation.csv", index=False, encoding="utf-8-sig")
    (REPORT_DIR / "ar46_phase1_physical_ablation.json").write_text(
        json.dumps({"elapsed_sec": round(time.time() - t0, 1), "table": table_rows, "details": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("\n" + "=" * 155)
    print("【Phase 1 终审榜：AR4.6 7 年物理单账户零杠杆消融总表（2020-01-02 ~ 2026-11-26）】")
    print("=" * 155)
    print(out_df.to_string(index=False))


if __name__ == "__main__":
    main()
