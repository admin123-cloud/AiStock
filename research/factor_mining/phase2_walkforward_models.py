# -*- coding: utf-8 -*-
"""Phase 2 机构级 100% 零泄露 Purged Expanding Walk-Forward 与多目标异构建模引擎。

核心设计：
1. 严格物理因果零泄露（Purged Embargo）：
   - 任何测试窗口 [w_start, w_end] 使用的所有训练样本与早停样本，强制满足：
     `fwd_trail10_exit_date < w_start`（真实 -10% 追踪止盈/止损/满60日已平仓结算！）；
   - 训练集与早停验证集之间也强制满足 `fit_exit_date < es_start_date`，杜绝时间窗边界重叠；
2. 对比 6 套模型范式（全部 3 随机种子 42/101/2026 集成）：
   - `wf_base60_mse`     : Phase 1 60特征 + Purged 半年扩窗 MSE（纯扩窗对照组）
   - `wf_v2_mse`         : Phase 1+2 91特征 + Purged 半年扩窗 MSE（验证新特征净增量）
   - `wf_v2_huber`       : 91特征 + Huber 稳健回归预测截尾收益 `fwd_trail10_clip`
   - `wf_v2_ranker`      : 91特征 + `LGBMRanker(lambdarank)` 专注 Top-K 头部排位精度
   - `wf_v2_calmar`      : 91特征 + 预测路径回撤调整效用 `fwd_trail10_calmar_u`
   - `wf_v2_fund_focus`  : 91特征 + 仅在绩优高增流动性池内聚焦训练（直击 AR4.6 候选宇宙）
   - `is_v2_purged_static`: 91特征 + 100% Purged (`exit_date < 2024-01-02`) 静态外推（与 Phase 1 公平对比）
   - `wf_v2_super_ens`   : 截面等权秩融合（MSE + Ranker + Calmar + FundFocus 四维异构集成）
3. 同时输出 Phase 2 新增 31 因子在全流动池 (>=2亿) 与 AR4.6 绩优池内的三段 IC/正交 IC 审计表。
"""
from __future__ import annotations

import json
import time
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

from research.factor_mining.alpha_factory import FACTOR_META
from research.factor_mining.ch_data_loader import CACHE_DIR, REPORT_DIR
from research.factor_mining.ic_evaluator import (
    _fast_daily_ic_and_qspread,
    _summarize_ic_tables,
)
from research.factor_mining.phase2_features import (
    PHASE2_FACTOR_META,
    build_or_load_phase2_factor_panel,
    build_or_load_targets_v2,
)

WF_WINDOWS: list[tuple[str, str]] = [
    ("2022-01-01", "2022-06-30"),
    ("2022-07-01", "2022-12-31"),
    ("2023-01-01", "2023-06-30"),
    ("2023-07-01", "2023-12-31"),
    ("2024-01-01", "2024-06-30"),
    ("2024-07-01", "2024-12-31"),
    ("2025-01-01", "2025-06-30"),
    ("2025-07-01", "2025-12-31"),
    ("2026-01-01", "2026-06-30"),
    ("2026-07-01", "2026-12-31"),
]

SEEDS: tuple[int, ...] = (42, 101, 2026)


def _rank_features_by_date(df: pd.DataFrame, feature_cols: list[str]) -> pd.DataFrame:
    """按交易日截面做百分位归一化（-0.5 ~ +0.5，纯当日截面零前视）。"""
    grp = df.groupby("trade_date", sort=False)
    out = pd.DataFrame(index=df.index, dtype=np.float32)
    for fc in feature_cols:
        out[fc] = (grp[fc].rank(pct=True) - 0.5).astype(np.float32)
    return out


def _make_purged_fit_es_masks(
    dates: pd.Series,
    exit_dates: pd.Series,
    valid_target: pd.Series,
    w_start: str,
    extra_pool_mask: pd.Series | None = None,
) -> tuple[pd.Series, pd.Series]:
    """构建严格 Purged 训练集与早停验证集掩码：
    - 全部样本满足 `exit_date < w_start`（绝对零未来穿越）；
    - 早停集取尾部 ~15% 交易日，训练集进一步满足 `exit_date < es_start_date`！
    """
    elig = valid_target & (exit_dates < w_start)
    if extra_pool_mask is not None:
        elig = elig & extra_pool_mask
    elig_dates = np.sort(dates.loc[elig].unique())
    if len(elig_dates) < 120:
        return pd.Series(False, index=dates.index), pd.Series(False, index=dates.index)

    n_es = max(35, int(len(elig_dates) * 0.15))
    es_start = str(elig_dates[-n_es])
    es_mask = elig & (dates >= es_start)
    # 训练集也严格 Purged，确保训练集平仓日早于早停集开始日（若样本太少则退化为 dates < es_start）
    fit_mask = elig & (exit_dates < es_start)
    if int(fit_mask.sum()) < 5000:
        fit_mask = elig & (dates < es_start)
    return fit_mask, es_mask


def _fit_predict_window_reg(
    X_rank: pd.DataFrame,
    y_val: pd.Series,
    fit_mask: pd.Series,
    es_mask: pd.Series,
    test_mask: pd.Series,
    *,
    objective: str = "regression",
    min_child_samples: int = 800,
    seeds: tuple[int, ...] = SEEDS,
) -> tuple[np.ndarray, dict[str, float]]:
    X_fit, y_fit = X_rank.loc[fit_mask], y_val.loc[fit_mask]
    X_es, y_es = X_rank.loc[es_mask], y_val.loc[es_mask]
    X_te = X_rank.loc[test_mask]
    preds_sum = np.zeros(len(X_te), dtype=np.float64)
    gain_acc: dict[str, float] = {c: 0.0 for c in X_rank.columns}

    for sd in seeds:
        params: dict[str, Any] = dict(
            objective=objective,
            n_estimators=450,
            learning_rate=0.03,
            max_depth=4,
            num_leaves=15,
            min_child_samples=min_child_samples,
            subsample=0.7,
            subsample_freq=1,
            colsample_bytree=0.65,
            reg_alpha=5.0,
            reg_lambda=25.0,
            random_state=sd,
            n_jobs=6,
            verbose=-1,
        )
        if objective == "huber":
            params["alpha"] = 10.0
        model = lgb.LGBMRegressor(**params)
        model.fit(
            X_fit,
            y_fit,
            eval_set=[(X_es, y_es)],
            callbacks=[lgb.early_stopping(stopping_rounds=35, verbose=False)],
        )
        preds_sum += model.predict(X_te)
        gains = model.booster_.feature_importance(importance_type="gain")
        for c, g in zip(X_rank.columns, gains):
            gain_acc[c] += float(g) / len(seeds)

    return (preds_sum / len(seeds)).astype(np.float32), gain_acc


def _fit_predict_window_ranker(
    X_rank: pd.DataFrame,
    dates: pd.Series,
    y_rel: pd.Series,
    fit_mask: pd.Series,
    es_mask: pd.Series,
    test_mask: pd.Series,
    *,
    seeds: tuple[int, ...] = SEEDS,
) -> tuple[np.ndarray, dict[str, float]]:
    """每日横截面 LambdaRank Top-K 排序模型（对头部 Top 10%/5% 给予指数级增益权重）。"""
    # 按交易日排序以确保 LGBMRanker group 连续
    fit_idx = dates.loc[fit_mask].sort_values(kind="mergesort").index
    es_idx = dates.loc[es_mask].sort_values(kind="mergesort").index
    X_fit, y_fit = X_rank.loc[fit_idx], y_rel.loc[fit_idx].astype(np.int32)
    X_es, y_es = X_rank.loc[es_idx], y_rel.loc[es_idx].astype(np.int32)
    g_fit = dates.loc[fit_idx].value_counts(sort=False).reindex(dates.loc[fit_idx].unique()).to_numpy()
    g_es = dates.loc[es_idx].value_counts(sort=False).reindex(dates.loc[es_idx].unique()).to_numpy()
    X_te = X_rank.loc[test_mask]

    preds_sum = np.zeros(len(X_te), dtype=np.float64)
    gain_acc: dict[str, float] = {c: 0.0 for c in X_rank.columns}

    for sd in seeds:
        model = lgb.LGBMRanker(
            objective="lambdarank",
            metric="ndcg",
            ndcg_eval_at=[5, 10, 20],
            lambdarank_truncation_level=30,
            label_gain=[0, 1, 2, 4, 8, 16],
            n_estimators=400,
            learning_rate=0.03,
            max_depth=4,
            num_leaves=15,
            min_child_samples=600,
            subsample=0.7,
            subsample_freq=1,
            colsample_bytree=0.65,
            reg_alpha=5.0,
            reg_lambda=25.0,
            random_state=sd,
            n_jobs=6,
            verbose=-1,
        )
        model.fit(
            X_fit,
            y_fit,
            group=g_fit,
            eval_set=[(X_es, y_es)],
            eval_group=[g_es],
            callbacks=[lgb.early_stopping(stopping_rounds=30, verbose=False)],
        )
        preds_sum += model.predict(X_te)
        gains = model.booster_.feature_importance(importance_type="gain")
        for c, g in zip(X_rank.columns, gains):
            gain_acc[c] += float(g) / len(seeds)

    return (preds_sum / len(seeds)).astype(np.float32), gain_acc


def run_purged_walkforward_suite(force_rebuild: bool = False) -> pd.DataFrame:
    cache_pred = CACHE_DIR / "phase2_wf_preds_7yr.parquet"
    gain_path = REPORT_DIR / "phase2_wf_feature_gains.json"
    if not force_rebuild and cache_pred.exists():
        print(f"[加载Phase2 Walk-Forward预测缓存] {cache_pred}", flush=True)
        return pd.read_parquet(cache_pred)

    t0_all = time.time()
    fac2 = build_or_load_phase2_factor_panel()
    tgt2 = build_or_load_targets_v2()
    df = fac2.merge(tgt2, on=["code", "trade_date"], how="left")

    # 流动性池 (>=2亿且可成交)
    liq = df[(df["amt_20d_yi"] >= 2.0) & df["entry_tradable"]].copy().reset_index(drop=True)
    base60_cols = [c for c in FACTOR_META.keys() if c not in ("f2a_base_score", "f3a_base_score")]
    v2_new_cols = list(PHASE2_FACTOR_META.keys())
    all91_cols = base60_cols + v2_new_cols
    print(f"[Walk-Forward样本池] liq200={len(liq):,} 行 | base60={len(base60_cols)} | all91={len(all91_cols)}", flush=True)

    # 1. 先审计新增 31 因子在池 B (>=2亿) 与池 C (绩优池) 对 Trail10 目标的 3 段 IC
    print("\n[步骤1] 审计 Phase 2 新增 31 因子对 fwd_trail10_ret_pct 的三段正交 IC...", flush=True)
    FACTOR_META.update(PHASE2_FACTOR_META)
    date_regimes = df.drop_duplicates("trade_date").set_index("trade_date")["ar1_regime"]
    for pool_nm, sub_p in [
        ("p2_new31_trail10_liq200m", liq),
        (
            "p2_new31_trail10_fund_pool",
            liq[
                (liq["np_yoy_pct"] >= 30.0)
                & (liq["pit_roe"] >= 6.0)
                & (~liq["has_earnings_mine"])
                & (liq["above_ma20"] > 0)
            ],
        ),
    ]:
        ic_pack = _fast_daily_ic_and_qspread(sub_p, v2_new_cols, target_col="fwd_trail10_ret_pct")
        summ = _summarize_ic_tables(ic_pack, v2_new_cols, date_regimes)
        summ.to_csv(REPORT_DIR / f"ic_summary_{pool_nm}.csv", index=False, encoding="utf-8-sig")
        print(f"  -> {pool_nm} Top-8 (按 Val ICIR):", flush=True)
        for _, r in summ.head(8).iterrows():
            print(
                f"     {r['factor']:24s} ({r['is_dir']}) | IS={r['is_ic']:+.4f}({r['is_t_hac']:+.1f}) "
                f"Val={r['val_ic']:+.4f}({r['val_t_hac']:+.1f}) OOS26={r['oos_ic']:+.4f}({r['oos_t_hac']:+.1f}) "
                f"| Orth={r['full_orth_ic']:+.4f} | corrF2A={r['corr_f2a']:+.2f}",
                flush=True,
            )

    # 2. 预计算当日截面秩特征与多维目标标签（100% 当日截面独立计算）
    print("\n[步骤2] 构造当日截面归一化特征矩阵与多目标标签...", flush=True)
    t_rk = time.time()
    X_all91 = _rank_features_by_date(liq, all91_cols)
    X_base60 = X_all91[base60_cols]
    grp_d = liq.groupby("trade_date", sort=False)
    y_t10_rank = (grp_d["fwd_trail10_ret_pct"].rank(pct=True) - 0.5).astype(np.float32)
    y_cal_rank = (grp_d["fwd_trail10_calmar_u"].rank(pct=True) - 0.5).astype(np.float32)
    y_clip_raw = liq["fwd_trail10_clip"].astype(np.float32)
    # 6 档整数相关性标签（0:倒数40%, 1:40-65%, 2:65-80%, 3:80-90%, 4:90-95%, 5:Top5%）
    pct_t10 = grp_d["fwd_trail10_ret_pct"].rank(pct=True)
    y_rel6 = pd.Series(
        np.select(
            [pct_t10 >= 0.95, pct_t10 >= 0.90, pct_t10 >= 0.80, pct_t10 >= 0.65, pct_t10 >= 0.40],
            [5, 4, 3, 2, 1],
            default=0,
        ),
        index=liq.index,
        dtype=np.int32,
    )
    valid_t10 = y_t10_rank.notna() & (liq["fwd_trail10_exit_date"] < "9999-12-31")
    valid_cal = y_cal_rank.notna() & (liq["fwd_trail10_exit_date"] < "9999-12-31")
    fund_focus_mask = (
        (liq["np_yoy_pct"] >= 15.0)
        & (liq["pit_roe"] >= 3.0)
        & (~liq["has_earnings_mine"])
    )
    print(f"  截面矩阵就绪 ({time.time()-t_rk:.1f}s) | fund_focus 占比={fund_focus_mask.mean()*100:.1f}%", flush=True)

    pred_cols = [
        "wf_base60_mse",
        "wf_v2_mse",
        "wf_v2_huber",
        "wf_v2_ranker",
        "wf_v2_calmar",
        "wf_v2_fund_focus",
        "is_v2_purged_static",
    ]
    out_preds = pd.DataFrame(
        {c: np.full(len(liq), np.nan, dtype=np.float32) for c in pred_cols},
        index=liq.index,
    )
    gains_summary: dict[str, dict[str, float]] = {c: {} for c in pred_cols}

    # 3. Purged 静态对照（严格 exit_date < 2024-01-02，预测 2020-2026 以便与 Phase 1 对比，2024-2026 为 100% 严格零泄露样本外）
    print("\n[步骤3] 训练 100% Purged 静态外推模型 (exit_date < 2024-01-02)...", flush=True)
    fit_st, es_st = _make_purged_fit_es_masks(liq["trade_date"], liq["fwd_trail10_exit_date"], valid_t10, "2024-01-02")
    all_mask = pd.Series(True, index=liq.index)
    p_st, g_st = _fit_predict_window_reg(X_all91, y_t10_rank, fit_st, es_st, all_mask)
    out_preds["is_v2_purged_static"] = p_st
    gains_summary["is_v2_purged_static"] = g_st
    print(
        f"  [is_v2_purged_static] fit={int(fit_st.sum()):,} (max_exit={liq.loc[fit_st, 'fwd_trail10_exit_date'].max()}) | "
        f"es={int(es_st.sum()):,} (max_exit={liq.loc[es_st, 'fwd_trail10_exit_date'].max()})",
        flush=True,
    )

    # 4. 10 个半年度 100% Purged Expanding Walk-Forward 滚动重训（2022-01 ~ 2026-11 全 5 年纯盲测！）
    print("\n[步骤4] 执行 10 窗口半年度 100% Purged Expanding Walk-Forward (2022~2026)...", flush=True)
    for wi, (w_start, w_end) in enumerate(WF_WINDOWS, 1):
        tw = time.time()
        te_mask = (liq["trade_date"] >= w_start) & (liq["trade_date"] <= w_end)
        if int(te_mask.sum()) == 0:
            continue

        fit_m, es_m = _make_purged_fit_es_masks(liq["trade_date"], liq["fwd_trail10_exit_date"], valid_t10, w_start)
        max_ex_fit = str(liq.loc[fit_m, "fwd_trail10_exit_date"].max())
        max_ex_es = str(liq.loc[es_m, "fwd_trail10_exit_date"].max())
        assert max_ex_fit < w_start and max_ex_es < w_start, f"Purged 违规: {max_ex_fit}, {max_ex_es} vs {w_start}"

        # M1: Base60 MSE
        p1, g1 = _fit_predict_window_reg(X_base60, y_t10_rank, fit_m, es_m, te_mask)
        out_preds.loc[te_mask, "wf_base60_mse"] = p1
        # M2: V2 All91 MSE
        p2, g2 = _fit_predict_window_reg(X_all91, y_t10_rank, fit_m, es_m, te_mask)
        out_preds.loc[te_mask, "wf_v2_mse"] = p2
        # M3: V2 Huber Clip
        p3, g3 = _fit_predict_window_reg(X_all91, y_clip_raw, fit_m, es_m, te_mask, objective="huber")
        out_preds.loc[te_mask, "wf_v2_huber"] = p3
        # M4: V2 LambdaRank Top-K
        p4, g4 = _fit_predict_window_ranker(X_all91, liq["trade_date"], y_rel6, fit_m, es_m, te_mask)
        out_preds.loc[te_mask, "wf_v2_ranker"] = p4
        # M5: V2 Calmar Path Risk-Adjusted
        fit_c, es_c = _make_purged_fit_es_masks(liq["trade_date"], liq["fwd_trail10_exit_date"], valid_cal, w_start)
        p5, g5 = _fit_predict_window_reg(X_all91, y_cal_rank, fit_c, es_c, te_mask)
        out_preds.loc[te_mask, "wf_v2_calmar"] = p5
        # M6: V2 Fund-Focused Pool
        fit_f, es_f = _make_purged_fit_es_masks(
            liq["trade_date"], liq["fwd_trail10_exit_date"], valid_t10, w_start, extra_pool_mask=fund_focus_mask
        )
        p6, g6 = _fit_predict_window_reg(X_all91, y_t10_rank, fit_f, es_f, te_mask, min_child_samples=250)
        out_preds.loc[te_mask, "wf_v2_fund_focus"] = p6

        for k_nm, gd in [
            ("wf_base60_mse", g1),
            ("wf_v2_mse", g2),
            ("wf_v2_huber", g3),
            ("wf_v2_ranker", g4),
            ("wf_v2_calmar", g5),
            ("wf_v2_fund_focus", g6),
        ]:
            for fn, gv in gd.items():
                gains_summary[k_nm][fn] = gains_summary[k_nm].get(fn, 0.0) + gv / len(WF_WINDOWS)

        print(
            f"  [WF {wi:02d}/10 {w_start}~{w_end}] te={int(te_mask.sum()):,} | fit={int(fit_m.sum()):,} "
            f"(max_exit={max_ex_es} < {w_start}) | fund_fit={int(fit_f.sum()):,} ({time.time()-tw:.1f}s)",
            flush=True,
        )

    # 5. 构造四维异构多目标集成（严格当日截面秩平均，零参数拟合）
    res_df = pd.concat([liq[["code", "trade_date"]], out_preds], axis=1)
    grp_r = res_df.groupby("trade_date", sort=False)
    ens_components = ["wf_v2_mse", "wf_v2_ranker", "wf_v2_calmar", "wf_v2_fund_focus"]
    r_sum = pd.Series(0.0, index=res_df.index, dtype=np.float64)
    r_cnt = pd.Series(0.0, index=res_df.index, dtype=np.float64)
    for col in ens_components:
        rk = grp_r[col].rank(pct=True)
        r_sum += rk.fillna(0.0)
        r_cnt += rk.notna().astype(float)
    res_df["wf_v2_super_ens"] = np.where(r_cnt > 0, r_sum / r_cnt, np.nan).astype(np.float32)

    # 再加一个纯非排序双核融合（MSE + Calmar + Huber）
    r_sum2 = pd.Series(0.0, index=res_df.index, dtype=np.float64)
    r_cnt2 = pd.Series(0.0, index=res_df.index, dtype=np.float64)
    for col in ("wf_v2_mse", "wf_v2_huber", "wf_v2_calmar"):
        rk = grp_r[col].rank(pct=True)
        r_sum2 += rk.fillna(0.0)
        r_cnt2 += rk.notna().astype(float)
    res_df["wf_v2_reg3_ens"] = np.where(r_cnt2 > 0, r_sum2 / r_cnt2, np.nan).astype(np.float32)

    res_df.to_parquet(cache_pred, index=False)

    # 保存平均 Gain Top-25
    top_gains_out = {
        k: sorted([(fn, round(v, 1)) for fn, v in gd.items()], key=lambda x: x[1], reverse=True)[:25]
        for k, gd in gains_summary.items()
    }
    gain_path.write_text(json.dumps(top_gains_out, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== wf_v2_mse (91特征 Purged 10窗平均) Gain Top-15 ===")
    for rk_i, (fn, gn) in enumerate(top_gains_out["wf_v2_mse"][:15], 1):
        tag = "★NEW" if fn in PHASE2_FACTOR_META else "base"
        print(f"  #{rk_i:02d} [{tag}] {fn:25s} | Gain={gn:9.1f}")
    print("\n=== wf_v2_ranker (LambdaRank Top-K 10窗平均) Gain Top-15 ===")
    for rk_i, (fn, gn) in enumerate(top_gains_out["wf_v2_ranker"][:15], 1):
        tag = "★NEW" if fn in PHASE2_FACTOR_META else "base"
        print(f"  #{rk_i:02d} [{tag}] {fn:25s} | Gain={gn:9.1f}")
    print(f"\n[Phase 2 Walk-Forward 全部预测完成] {len(res_df):,} 行 ({time.time()-t0_all:.1f}s) -> {cache_pred}", flush=True)
    return res_df


if __name__ == "__main__":
    run_purged_walkforward_suite()
