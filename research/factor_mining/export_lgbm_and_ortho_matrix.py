# -*- coding: utf-8 -*-
"""导出 IS-only LightGBM Alpha 预测分数与核心正交因子相关性矩阵 + 分位数单调性诊断。"""
from __future__ import annotations

import json
import time

import numpy as np
import pandas as pd

from research.factor_mining.alpha_factory import FACTOR_META, build_or_load_factor_panel
from research.factor_mining.ch_data_loader import CACHE_DIR, REPORT_DIR
from research.factor_mining.ic_evaluator import SPLITS, run_walkforward_lgbm_alpha


def main() -> None:
    t0 = time.time()
    df = build_or_load_factor_panel()
    feature_cols = [c for c in FACTOR_META.keys() if c not in ("f2a_base_score", "f3a_base_score")]

    # 在全量 >= 5000万 可成交池生成严格 IS-only LightGBM 外推打分（仅用 2020~2023 训练！）
    work = df[df["entry_tradable"]].copy()
    preds = run_walkforward_lgbm_alpha(work, feature_cols)
    lgbm_df = work[["code", "trade_date"]].copy()
    lgbm_df["lgbm_is_alpha"] = preds.astype(np.float32)

    out_pq = CACHE_DIR / "lgbm_is_alpha_7yr.parquet"
    lgbm_df.to_parquet(out_pq, index=False)
    print(f"[落盘 lgbm_is_alpha_7yr] {len(lgbm_df):,} 行 -> {out_pq}", flush=True)

    # 合并并检验精选正交因子的 5 分位单调性与两两相关矩阵（在 Pool B amt20 >= 2亿 上）
    sub = df[(df["amt_20d_yi"] >= 2.0) & df["entry_tradable"]].merge(
        lgbm_df, on=["code", "trade_date"], how="left"
    )
    cand_cols = [
        ("f2a_base_score", 1.0),
        ("corr_pv_10d", -1.0),
        ("corr_pv_5d", -1.0),
        ("vol_of_vol_20d", 1.0),
        ("neg_idio_vol_20d", 1.0),
        ("neg_max_ret_20d", 1.0),
        ("shadow_imbal_10d", 1.0),
        ("tail_amt_share_20d", 1.0),
        ("pm_minus_am_20d", 1.0),
        ("amt_cv_20d", 1.0),
        ("pit_roe", 1.0),
        ("neg_intra_std_30m_20d", 1.0),
        ("lgbm_is_alpha", 1.0),
    ]

    # 5 分位单调性检验（按 IS / Val / OOS 分别看 5 日扣费后收益）
    mono_rows = []
    for seg_name, (d0, d1) in SPLITS.items():
        seg_df = sub[(sub["trade_date"] >= d0) & (sub["trade_date"] <= d1) & sub["fwd_ret_5d_oc_pct"].notna()]
        for col, d_sign in cand_cols:
            s_val = seg_df[col] * d_sign
            valid = s_val.notna()
            tmp = pd.DataFrame({
                "trade_date": seg_df.loc[valid, "trade_date"],
                "val": s_val.loc[valid],
                "ret": seg_df.loc[valid, "fwd_ret_5d_oc_pct"],
            })
            tmp["q"] = tmp.groupby("trade_date")["val"].transform(
                lambda x: pd.qcut(x.rank(method="first"), 5, labels=[1, 2, 3, 4, 5])
            )
            q_means = tmp.groupby(["trade_date", "q"], observed=False)["ret"].mean().groupby("q", observed=False).mean()
            q_dict = {f"Q{k}": round(float(q_means.get(k, 0.0)), 3) for k in range(1, 6)}
            mono_rows.append({
                "seg": seg_name,
                "factor": f"{'+' if d_sign > 0 else '-'}{col}",
                **q_dict,
                "Q5-Q1": round(q_dict["Q5"] - q_dict["Q1"], 3),
            })

    mono_df = pd.DataFrame(mono_rows)
    mono_df.to_csv(REPORT_DIR / "quantile_monotonicity_liq200m.csv", index=False, encoding="utf-8-sig")
    print("\n=== 精选因子 5 分位收益 (扣 0.26% 摩擦, 5日%) ===")
    print(mono_df[mono_df["seg"].isin(["val", "oos"])].to_string(index=False))

    # 因子截面相关性矩阵（代表正交性）
    ranked = pd.DataFrame(index=sub.index)
    for col, d_sign in cand_cols:
        ranked[col] = (sub[col] * d_sign).groupby(sub["trade_date"]).rank(pct=True)
    corr_mat = ranked.corr().round(3)
    corr_mat.to_csv(REPORT_DIR / "factor_orthogonality_corr_matrix.csv", encoding="utf-8-sig")
    print("\n=== 因子相关性矩阵（检验彼此正交性及与 f2a_base_score 相关性）===")
    print(corr_mat.to_string())
    print(f"\n完成 ({time.time()-t0:.1f}s)")


if __name__ == "__main__":
    main()
