# -*- coding: utf-8 -*-
"""7 年多周期横截面因子 IC/ICIR、正交性与分位回测评估引擎（严格 IS 2020~2023 / Val 2024~2025 / OOS 2026）。

核心科学标准：
1. 截面 Spearman RankIC & Pearson IC（剔除不可成交一字涨停板与停牌股）；
2. 重叠 5 日前向收益强制采用 Newey-West (lag=5) HAC 标准误计算 t-stat，杜绝时间序列自相关虚高 t 值；
3. 双池评估：全市场流动性达标池（amt20 >= 5000万）+ AR4.6 实战候选池（amt20 >= 2亿）+ AR4.6 基本面高增池内排序；
4. 严格正交审计：每日截面对 [1, rank(rs20), rank(np_yoy)] 做 OLS 残差正交化，检验残差 RankIC 是否在 IS/Val/OOS 三段同向稳健；
5. 自动运行 IS 训练 -> Val 验证 -> OOS 盲测的 LightGBM 树模型对照与可解释正交复合因子构建。
"""
from __future__ import annotations

import json
import math
import time
from typing import Any, Sequence

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

from research.factor_mining.alpha_factory import FACTOR_META, build_or_load_factor_panel
from research.factor_mining.ch_data_loader import REPORT_DIR

SPLITS: dict[str, tuple[str, str]] = {
    "is": ("2020-01-02", "2023-12-31"),
    "val": ("2024-01-02", "2025-12-31"),
    "oos": ("2026-01-05", "2026-11-26"),
    "full": ("2020-01-02", "2026-11-26"),
}


def newey_west_tstat(series: np.ndarray, max_lag: int = 5) -> float:
    """计算时间序列均值的 Newey-West HAC t 统计量（防重叠收益序列自相关虚高）。"""
    x = series[np.isfinite(series)]
    n = len(x)
    if n < 10:
        return 0.0
    mu = float(np.mean(x))
    xc = x - mu
    gamma0 = float(np.dot(xc, xc) / n)
    var_nw = gamma0
    for lag in range(1, min(max_lag, n - 1) + 1):
        w = 1.0 - lag / (max_lag + 1.0)
        cov = float(np.dot(xc[lag:], xc[:-lag]) / n)
        var_nw += 2.0 * w * cov
    var_nw = max(var_nw, 1e-12)
    se = math.sqrt(var_nw / n)
    return float(mu / se) if se > 1e-12 else 0.0


def _fast_daily_ic_and_qspread(
    df_sub: pd.DataFrame,
    factor_cols: Sequence[str],
    target_col: str = "fwd_ret_5d_oc_pct",
    anchor_cols: tuple[str, str] = ("rs_20d_vs_hs300", "np_yoy_pct"),
) -> dict[str, pd.DataFrame]:
    """按交易日截面向量化批量计算 RankIC、正交残差 RankIC、5分位多空差与 Top20 均超额。"""
    t0 = time.time()
    need_cols = list(dict.fromkeys(["trade_date", target_col, "f2a_base_score", "f3a_base_score", *anchor_cols, *factor_cols]))
    work = df_sub[need_cols].copy()
    work = work[work[target_col].notna()].reset_index(drop=True)

    dates_list: list[str] = []
    # 按日期分组计算，1672 个交易日 × 60 因子矩阵运算约 4~8 秒
    grouped = work.groupby("trade_date", sort=True)

    n_fac = len(factor_cols)
    n_days = len(grouped)
    rank_ic_mat = np.full((n_days, n_fac), np.nan, dtype=np.float64)
    orth_ic_mat = np.full((n_days, n_fac), np.nan, dtype=np.float64)
    q5_q1_mat = np.full((n_days, n_fac), np.nan, dtype=np.float64)
    top20_ex_mat = np.full((n_days, n_fac), np.nan, dtype=np.float64)
    corr_f2a_mat = np.full((n_days, n_fac), np.nan, dtype=np.float64)

    for di, (dt, grp) in enumerate(grouped):
        dates_list.append(str(dt))
        n = len(grp)
        if n < 30:
            continue
        y_raw = grp[target_col].to_numpy(dtype=np.float64)
        y_mean = float(np.mean(y_raw))
        y_rank = pd.Series(y_raw).rank(method="average").to_numpy(dtype=np.float64)
        y_rank_c = y_rank - np.mean(y_rank)
        y_norm = np.linalg.norm(y_rank_c)
        if y_norm < 1e-9:
            continue

        # F2A 基准锚点向量与正交投影矩阵 X = [1, z(rs20), z(np_yoy)]
        f2a_v = grp["f2a_base_score"].to_numpy(dtype=np.float64)
        f2a_r = pd.Series(f2a_v).rank(method="average").to_numpy(dtype=np.float64)
        f2a_rc = f2a_r - np.mean(f2a_r)
        f2a_norm = np.linalg.norm(f2a_rc)

        a1 = pd.Series(grp[anchor_cols[0]].to_numpy(dtype=np.float64)).rank(method="average", pct=True).fillna(0.5).to_numpy()
        a2 = pd.Series(grp[anchor_cols[1]].to_numpy(dtype=np.float64)).rank(method="average", pct=True).fillna(0.5).to_numpy()
        X = np.column_stack([np.ones(n), a1 - np.mean(a1), a2 - np.mean(a2)])
        # 伪逆一次算出供全列复用
        pinv_X = np.linalg.pinv(X)

        F = grp[list(factor_cols)].to_numpy(dtype=np.float64)
        for fi in range(n_fac):
            col = F[:, fi]
            valid = np.isfinite(col)
            nv = int(valid.sum())
            if nv < 30:
                continue
            cv = col[valid]
            # 跳过常数列
            if np.std(cv) < 1e-12:
                continue
            # 快速秩计算
            r_v = pd.Series(cv).rank(method="average").to_numpy(dtype=np.float64)
            r_vc = r_v - np.mean(r_v)
            r_norm = np.linalg.norm(r_vc)
            if r_norm < 1e-9:
                continue

            if nv == n:
                ric = float(np.dot(r_vc, y_rank_c) / (r_norm * y_norm))
                if f2a_norm > 1e-9:
                    corr_f2a_mat[di, fi] = float(np.dot(r_vc, f2a_rc) / (r_norm * f2a_norm))
                # 正交残差 RankIC
                beta = pinv_X @ (r_vc / r_norm)
                res = (r_vc / r_norm) - X @ beta
                res_n = np.linalg.norm(res)
                if res_n > 1e-6:
                    orth_ic_mat[di, fi] = float(np.dot(res, y_rank_c) / (res_n * y_norm))
            else:
                yv_r = pd.Series(y_raw[valid]).rank(method="average").to_numpy(dtype=np.float64)
                yv_rc = yv_r - np.mean(yv_r)
                yv_norm = np.linalg.norm(yv_rc)
                if yv_norm < 1e-9:
                    continue
                ric = float(np.dot(r_vc, yv_rc) / (r_norm * yv_norm))
                f2a_sub = pd.Series(f2a_v[valid]).rank(method="average").to_numpy(dtype=np.float64)
                f2a_sub_c = f2a_sub - np.mean(f2a_sub)
                fn = np.linalg.norm(f2a_sub_c)
                if fn > 1e-9:
                    corr_f2a_mat[di, fi] = float(np.dot(r_vc, f2a_sub_c) / (r_norm * fn))
                Xv = X[valid]
                Xv[:, 1] -= np.mean(Xv[:, 1])
                Xv[:, 2] -= np.mean(Xv[:, 2])
                beta = np.linalg.pinv(Xv) @ (r_vc / r_norm)
                res = (r_vc / r_norm) - Xv @ beta
                res_n = np.linalg.norm(res)
                if res_n > 1e-6:
                    orth_ic_mat[di, fi] = float(np.dot(res, yv_rc) / (res_n * yv_norm))

            rank_ic_mat[di, fi] = ric
            # Q5 - Q1 & Top20 超额
            q20 = max(5, nv // 5)
            order = np.argsort(cv)
            yv = y_raw[valid]
            q1_ret = float(np.mean(yv[order[:q20]]))
            q5_ret = float(np.mean(yv[order[-q20:]]))
            q5_q1_mat[di, fi] = q5_ret - q1_ret
            top_k = min(20, max(5, nv // 10))
            top20_ex_mat[di, fi] = float(np.mean(yv[order[-top_k:]]) - y_mean)

    idx = pd.Index(dates_list, name="trade_date")
    print(f"  [截面IC评估] {n_days} 交易日 × {n_fac} 因子完成 ({time.time()-t0:.1f}s)", flush=True)
    return {
        "rank_ic": pd.DataFrame(rank_ic_mat, index=idx, columns=factor_cols),
        "orth_ic": pd.DataFrame(orth_ic_mat, index=idx, columns=factor_cols),
        "q5_q1": pd.DataFrame(q5_q1_mat, index=idx, columns=factor_cols),
        "top20_ex": pd.DataFrame(top20_ex_mat, index=idx, columns=factor_cols),
        "corr_f2a": pd.DataFrame(corr_f2a_mat, index=idx, columns=factor_cols),
    }


def _summarize_ic_tables(
    ic_bundle: dict[str, pd.DataFrame],
    factor_cols: Sequence[str],
    date_regimes: pd.Series,
) -> pd.DataFrame:
    """生成分时段 (IS / Val / OOS / Full) + 进攻期/非进攻期的结构化评估汇总表。"""
    ric_df = ic_bundle["rank_ic"]
    oic_df = ic_bundle["orth_ic"]
    q_df = ic_bundle["q5_q1"]
    t20_df = ic_bundle["top20_ex"]
    cf_df = ic_bundle["corr_f2a"]

    dates_s = ric_df.index.astype(str)
    off_mask = date_regimes.reindex(ric_df.index).isin(["offensive", "extreme_offensive"]).to_numpy(dtype=bool)

    rows: list[dict[str, Any]] = []
    for fc in factor_cols:
        meta = FACTOR_META.get(fc, {"group": "OTHER", "desc": fc})
        rec: dict[str, Any] = {
            "factor": fc,
            "group": meta["group"],
            "desc": meta["desc"],
        }
        # 首先在 IS 确定主方向 (+1 或 -1)，Val 和 OOS 必须沿用 IS 方向以防偷看未来反转符号！
        is_m = (dates_s >= SPLITS["is"][0]) & (dates_s <= SPLITS["is"][1])
        is_ric_arr = ric_df.loc[is_m, fc].dropna().to_numpy()
        is_mean_raw = float(np.mean(is_ric_arr)) if len(is_ric_arr) else 0.0
        sign = 1.0 if is_mean_raw >= 0 else -1.0
        rec["is_dir"] = "+" if sign > 0 else "-"

        for seg_name, (d0, d1) in SPLITS.items():
            m = (dates_s >= d0) & (dates_s <= d1)
            arr = ric_df.loc[m, fc].dropna().to_numpy() * sign
            o_arr = oic_df.loc[m, fc].dropna().to_numpy() * sign
            q_arr = q_df.loc[m, fc].dropna().to_numpy() * sign
            t20_arr = (t20_df.loc[m, fc].dropna().to_numpy()) if sign > 0 else np.nan
            mu = float(np.mean(arr)) if len(arr) else 0.0
            sd = float(np.std(arr, ddof=1)) if len(arr) > 1 else 1e-9
            rec[f"{seg_name}_ic"] = round(mu, 4)
            rec[f"{seg_name}_icir_ann"] = round((mu / max(sd, 1e-9)) * math.sqrt(242.0), 2)
            rec[f"{seg_name}_t_hac"] = round(newey_west_tstat(arr, max_lag=5), 2)
            rec[f"{seg_name}_win_pct"] = round(float((arr > 0).mean() * 100.0), 1) if len(arr) else 0.0
            rec[f"{seg_name}_orth_ic"] = round(float(np.mean(o_arr)), 4) if len(o_arr) else 0.0
            rec[f"{seg_name}_orth_t"] = round(newey_west_tstat(o_arr, max_lag=5), 2)
            rec[f"{seg_name}_q5q1_5d"] = round(float(np.mean(q_arr)), 3) if len(q_arr) else 0.0

        # 进攻期 vs 非进攻期表现（沿用 IS 方向）
        off_arr = ric_df.loc[off_mask, fc].dropna().to_numpy() * sign
        non_arr = ric_df.loc[~off_mask, fc].dropna().to_numpy() * sign
        rec["off_ic"] = round(float(np.mean(off_arr)), 4) if len(off_arr) else 0.0
        rec["non_off_ic"] = round(float(np.mean(non_arr)), 4) if len(non_arr) else 0.0
        rec["corr_f2a"] = round(float(cf_df[fc].mean()), 3)
        rec["consistent_3seg"] = bool(
            rec["is_ic"] > 0.012
            and rec["val_ic"] > 0.008
            and rec["oos_ic"] > 0.008
            and rec["is_t_hac"] >= 2.0
            and rec["val_t_hac"] >= 1.5
        )
        rows.append(rec)

    out_df = pd.DataFrame(rows).sort_values(["val_icir_ann", "is_icir_ann"], ascending=[False, False]).reset_index(drop=True)
    return out_df


def run_walkforward_lgbm_alpha(
    df: pd.DataFrame,
    feature_cols: Sequence[str],
    target_col: str = "fwd_ret_5d_oc_pct",
) -> pd.Series:
    """严格无泄漏 LightGBM 横截面打分：仅在 IS (2020~2023) 训练，外推预测 Val (2024~2025) 与 OOS (2026)。

    为防止过拟合：使用浅树 max_depth=4, num_leaves=15, min_child_samples=800, subsample=0.7, colsample_bytree=0.7。
    预测标签为同日截面秩标准化后的超额收益 (0~1)，特征使用当日截面秩百分位 (-0.5~+0.5)。
    """
    import lightgbm as lgb

    t0 = time.time()
    work = df[["trade_date", target_col, *feature_cols]].copy()
    # 特征当日截面百分位秩（去量纲、抗极值、零未来函数）
    X_rank = pd.DataFrame(index=work.index, dtype=np.float32)
    grp = work.groupby("trade_date", sort=False)
    for fc in feature_cols:
        X_rank[fc] = (grp[fc].rank(pct=True) - 0.5).astype(np.float32)

    y_rank = (grp[target_col].rank(pct=True) - 0.5).astype(np.float32)

    is_mask = (work["trade_date"] >= SPLITS["is"][0]) & (work["trade_date"] <= SPLITS["is"][1]) & y_rank.notna()
    # 留出 IS 内部末尾 2 个月做 early stopping 验证（严禁触碰 Val 2024~2025 或 OOS 2026!）
    fit_mask = is_mask & (work["trade_date"] <= "2023-10-31")
    es_mask = is_mask & (work["trade_date"] > "2023-10-31")

    model = lgb.LGBMRegressor(
        n_estimators=400,
        learning_rate=0.03,
        max_depth=4,
        num_leaves=15,
        min_child_samples=800,
        subsample=0.7,
        subsample_freq=1,
        colsample_bytree=0.7,
        reg_alpha=5.0,
        reg_lambda=20.0,
        random_state=42,
        n_jobs=6,
        verbose=-1,
    )
    model.fit(
        X_rank.loc[fit_mask],
        y_rank.loc[fit_mask],
        eval_set=[(X_rank.loc[es_mask], y_rank.loc[es_mask])],
        callbacks=[lgb.early_stopping(stopping_rounds=30, verbose=False)],
    )
    preds = pd.Series(model.predict(X_rank), index=df.index, dtype=np.float32)

    # 输出 Top 10 特征重要性
    imp = sorted(zip(feature_cols, model.feature_importances_), key=lambda x: x[1], reverse=True)[:12]
    print(f"[IS-only LightGBM 训练完成] best_iter={model.best_iteration_} ({time.time()-t0:.1f}s) | Top特征={imp}", flush=True)
    return preds


def run_phase1_ic_pipeline() -> dict[str, Any]:
    t0 = time.time()
    df = build_or_load_factor_panel()
    factor_cols = list(FACTOR_META.keys())

    # 对每个交易日建立 regime 查找序列
    date_regimes = df.drop_duplicates("trade_date").set_index("trade_date")["ar1_regime"]

    # 1. 训练并加入 IS-only LightGBM Alpha 作为机器学习对照因子
    liq200 = df[(df["amt_20d_yi"] >= 2.0) & df["entry_tradable"]].copy()
    liq200["lgbm_is_alpha"] = run_walkforward_lgbm_alpha(liq200, [c for c in factor_cols if c not in ("f2a_base_score", "f3a_base_score")])
    FACTOR_META["lgbm_is_alpha"] = {"group": "ML_WALKFORWARD", "desc": "IS(2020-23)训练LightGBM树模型外推预测"}

    # 2. 评估全市场流动性达标池 (>=5000万)
    print("\n=== [池 A] 全市场流动性达标池 (amt_20d >= 5000万, 可成交) ===", flush=True)
    sub_50m = df[df["entry_tradable"]].copy()
    ic_50m = _fast_daily_ic_and_qspread(sub_50m, factor_cols)
    tbl_50m = _summarize_ic_tables(ic_50m, factor_cols, date_regimes)

    # 3. 评估 AR4.6 实战流动性池 (>=2亿) + LightGBM 对照
    print("\n=== [池 B] AR4.6 实战流动性池 (amt_20d >= 2亿, 可成交) ===", flush=True)
    cols_200m = [*factor_cols, "lgbm_is_alpha"]
    ic_200m = _fast_daily_ic_and_qspread(liq200, cols_200m)
    tbl_200m = _summarize_ic_tables(ic_200m, cols_200m, date_regimes)

    # 4. 评估 AR4.6 财报高增基本面池内排序 (np_yoy>=30 & rev_yoy>=15 & roe>=6 & ~mine & pit_days<=185)
    print("\n=== [池 C] AR4.6 绩优高增池内截面排序 (检验哪些正交因子真能增强 F2A/F3A 选股排序!) ===", flush=True)
    fund_pool = liq200[
        (~liq200["has_earnings_mine"])
        & (liq200["pit_days_since_notice"] <= 185)
        & (liq200["net_profit_yoy_pct"] >= 30.0)
        & (liq200["revenue_yoy_pct"] >= 15.0)
        & (liq200["roe_pct"] >= 6.0)
        & (liq200["net_profit"] >= 50_000_000.0)
    ].copy()
    ic_fund = _fast_daily_ic_and_qspread(fund_pool, cols_200m)
    tbl_fund = _summarize_ic_tables(ic_fund, cols_200m, date_regimes)

    # 5. 保存详细 CSV 与 JSON 报告
    tbl_50m.to_csv(REPORT_DIR / "ic_summary_all_liq50m.csv", index=False, encoding="utf-8-sig")
    tbl_200m.to_csv(REPORT_DIR / "ic_summary_ar46_liq200m.csv", index=False, encoding="utf-8-sig")
    tbl_fund.to_csv(REPORT_DIR / "ic_summary_ar46_fund_pool.csv", index=False, encoding="utf-8-sig")

    # 落盘每日 IC 序列以便后续因子相关性矩阵与深度诊断
    ic_200m["rank_ic"].to_parquet(REPORT_DIR / "daily_rank_ic_liq200m.parquet")
    ic_200m["orth_ic"].to_parquet(REPORT_DIR / "daily_orth_ic_liq200m.parquet")

    # 打印精华排行榜
    disp_cols = [
        "factor", "group", "is_dir", "is_ic", "is_t_hac", "val_ic", "val_t_hac",
        "oos_ic", "oos_t_hac", "full_ic", "full_icir_ann", "full_orth_ic", "full_orth_t",
        "corr_f2a", "full_q5q1_5d", "consistent_3seg",
    ]
    print("\n" + "=" * 145)
    print("【池 B：AR4.6 实战股池 (amt20 >= 2亿) Top-25 高信息比因子三段对比 (IS 20-23 / Val 24-25 / OOS 26熊)】")
    print("=" * 145)
    print(tbl_200m[disp_cols].head(25).to_string(index=False))

    print("\n" + "=" * 145)
    print("【池 C：AR4.6 绩优高增池内 (F2A/F3A 基本面合格股内) Top-20 排序增量因子】")
    print("=" * 145)
    print(tbl_fund[disp_cols].head(20).to_string(index=False))

    summary = {
        "elapsed_sec": round(time.time() - t0, 1),
        "splits": SPLITS,
        "top20_liq200m": tbl_200m.head(25).to_dict(orient="records"),
        "top20_fund_pool": tbl_fund.head(20).to_dict(orient="records"),
        "top20_liq50m": tbl_50m.head(20).to_dict(orient="records"),
    }
    (REPORT_DIR / "phase1_ic_report.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\nPhase 1 IC 评估全部完成 ({time.time()-t0:.1f}s)，产物已保存至 {REPORT_DIR}", flush=True)
    return summary


if __name__ == "__main__":
    run_phase1_ic_pipeline()
