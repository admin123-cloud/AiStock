# -*- coding: utf-8 -*-
"""Phase 1 第二轮（AR4.6 真实持有周期对齐）：发现真正增厚 AR4.6 物理单账户的强正交 Alpha 因子。

核心洞察（第一轮证伪与发现）：
- 第一轮以固定 5 日收益为目标挖掘出 -corr_pv_10d / vol_of_vol_20d / neg_idio_vol 等高 5日 RankIC 因子，
  但在 AR4.6 物理单账户门禁下被无情淘汰（7Y 从 +432.73% 降至 +243%~+372%）。
- 根因：AR4.6 进攻腿采用「日收盘 -10% 移动追踪 / 最多持有 60 日」捕捉右尾主升浪（avg payoff 2.21），
  固定 5 日均收益选出的是低弹性均值回归票，而 IS-only LightGBM 与 PIT ROE 显著拉升了 IS (+29%->+43%)、
  进攻腿 PF (1.97->2.26)、冰点腿 PF (2.19->2.37) 并降低最大回撤 (28.81%->25.67%)。

本轮目标（严格 IS 2020~2023 挖掘 / Val 2024~2025 验证 / OOS 2026 熊市盲测）：
1. 用 Numba 精确计算每只股票在 T+1 开盘买入、按 AR4.6 真实规则（-10% 硬止损 / -10% 追踪 / <=60日，扣 0.26% 摩擦）
   的因果复权前向真实交易收益 `fwd_trail10_ret_pct` 与 20 日持有收益 `fwd_ret_20d_oc_pct`；
2. 在 AR4.6 实战池（>=2亿）与绩优高增池内审计全量 62 个因子对 `fwd_trail10_ret_pct` 的三段 IC/正交 IC；
3. 严格仅在 IS (2020~2023) 训练 `lgbm_is_trail10_alpha`，外推预测 Val (2024~2025) 与 OOS (2026)；
4. 直接在 7 年 AR4.6 物理单账户引擎上验真（含分腿适配：进攻腿用 trail10 对齐因子，冰点 <=5日腿用 5d 对齐因子）。
"""
from __future__ import annotations

import json
import time
from typing import Any

import lightgbm as lgb
import numba
import numpy as np
import pandas as pd

from research.factor_mining.alpha_factory import FACTOR_META, build_or_load_factor_panel
from research.factor_mining.ar46_physical_gate import (
    eval_ar46_variant,
    load_or_build_ar46_7yr_env,
    make_augmented_ab_selector,
)
from research.factor_mining.ch_data_loader import CACHE_DIR, REPORT_DIR, build_or_load_7yr_research_panel
from research.factor_mining.ic_evaluator import (
    SPLITS,
    _fast_daily_ic_and_qspread,
    _summarize_ic_tables,
)


@numba.njit
def _calc_trail10_and_20d_for_arrays(
    code_starts: np.ndarray,
    code_ends: np.ndarray,
    adj_open: np.ndarray,
    adj_close: np.ndarray,
    entry_tradable: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Numba 高速逐股计算 T+1 开盘买入 -> (-10% 硬止损 / -10% 追踪 / <=60日) 净收益与 20 日开收净收益。"""
    n = len(adj_open)
    trail_ret = np.full(n, np.nan, dtype=np.float32)
    ret_20d = np.full(n, np.nan, dtype=np.float32)

    n_codes = len(code_starts)
    for ci in range(n_codes):
        s = code_starts[ci]
        e = code_ends[ci]
        for i in range(s, e - 2):
            if not entry_tradable[i]:
                continue
            epx = adj_open[i + 1]
            if not (epx > 0.0):
                continue

            # 20日固定开收净收益（若未来不足20根bar则为 NaN）
            if i + 21 < e:
                c20 = adj_close[i + 21]
                if c20 > 0.0:
                    ret_20d[i] = np.float32((c20 / epx - 1.0) * 100.0 - 0.26)

            # AR4.6 真实 -10% 硬止损 + -10% 追踪止盈 + <= 60日（至少需持有至 T+2 收盘检查）
            if i + 2 >= e:
                continue
            peak_c = epx
            exit_px = np.nan
            max_j = min(e - 1, i + 60)
            # T+1 当日收盘先更新峰值（A股 T+1 不可当日卖出）
            c1 = adj_close[i + 1]
            if c1 > peak_c:
                peak_c = c1
            # 从 T+2 起逐日检查昨日收盘是否触发，触发则在今日开盘卖出（严格因果 T-1判定->T开盘卖）
            prev_c = c1
            sold = False
            for j in range(i + 2, max_j + 1):
                # 昨日收盘 prev_c 检查止损/追踪
                if prev_c / epx - 1.0 <= -0.10 or prev_c / peak_c - 1.0 <= -0.10 or (j - (i + 1)) >= 60:
                    op_j = adj_open[j]
                    if op_j > 0.0:
                        exit_px = op_j
                        sold = True
                        break
                cj = adj_close[j]
                if cj > 0.0:
                    prev_c = cj
                    if cj > peak_c:
                        peak_c = cj
            if not sold:
                # 序列末尾不足60日：以最后已知收盘估算
                exit_px = prev_c
            if exit_px > 0.0:
                trail_ret[i] = np.float32((exit_px / epx - 1.0) * 100.0 - 0.26)

    return trail_ret, ret_20d


def build_ar46_targets() -> pd.DataFrame:
    cache_t = CACHE_DIR / "ar46_targets_7yr.parquet"
    if cache_t.exists():
        return pd.read_parquet(cache_t)
    t0 = time.time()
    raw_panel, _ = build_or_load_7yr_research_panel()
    raw_panel = raw_panel.sort_values(["code", "trade_date"]).reset_index(drop=True)
    codes = raw_panel["code"].astype(str).to_numpy()
    # 找出每个 code 的起始与结束索引
    starts = []
    ends = []
    n = len(codes)
    if n > 0:
        cur = codes[0]
        s = 0
        for i in range(1, n):
            if codes[i] != cur:
                starts.append(s)
                ends.append(i)
                cur = codes[i]
                s = i
        starts.append(s)
        ends.append(n)

    trail_ret, ret_20d = _calc_trail10_and_20d_for_arrays(
        np.array(starts, dtype=np.int64),
        np.array(ends, dtype=np.int64),
        raw_panel["adj_open"].to_numpy(dtype=np.float64),
        raw_panel["adj_close"].to_numpy(dtype=np.float64),
        raw_panel["entry_tradable"].to_numpy(dtype=np.bool_),
    )
    out = raw_panel.loc[
        raw_panel["trade_date"] >= "2020-01-02", ["code", "trade_date"]
    ].copy()
    mask_20 = (raw_panel["trade_date"] >= "2020-01-02").to_numpy()
    out["fwd_trail10_ret_pct"] = trail_ret[mask_20]
    out["fwd_ret_20d_oc_pct"] = ret_20d[mask_20]
    out.to_parquet(cache_t, index=False)
    print(f"[AR4.6 追踪止盈收益目标构建完成] {len(out):,} 行 ({time.time()-t0:.1f}s)", flush=True)
    return out


def train_is_lgbm_target(
    df_sub: pd.DataFrame,
    feature_cols: list[str],
    target_col: str,
) -> pd.Series:
    """严格仅在 IS (2020~2023) 训练 LightGBM 预测 AR4.6 真实持有周期收益。"""
    t0 = time.time()
    work = df_sub[["trade_date", target_col, *feature_cols]].copy()
    grp = work.groupby("trade_date", sort=False)
    X_rank = pd.DataFrame(index=work.index, dtype=np.float32)
    for fc in feature_cols:
        X_rank[fc] = (grp[fc].rank(pct=True) - 0.5).astype(np.float32)
    y_rank = (grp[target_col].rank(pct=True) - 0.5).astype(np.float32)

    is_mask = (work["trade_date"] >= SPLITS["is"][0]) & (work["trade_date"] <= SPLITS["is"][1]) & y_rank.notna()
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
    preds = pd.Series(model.predict(X_rank), index=df_sub.index, dtype=np.float32)
    imp = sorted(zip(feature_cols, model.feature_importances_), key=lambda x: x[1], reverse=True)[:12]
    print(f"[IS-only LightGBM({target_col}) 训练完成] best_iter={model.best_iteration_} ({time.time()-t0:.1f}s) | Top={imp}", flush=True)
    return preds


def main() -> None:
    t0 = time.time()
    # 0. 先打印第一轮物理消融里几个重点对照的年度/腿级细节
    with open(REPORT_DIR / "ar46_phase1_physical_ablation.json", "r", encoding="utf-8") as f:
        ab1 = json.load(f)
    print("=== 第一轮物理消融关键对比 (分年 & 双腿期望) ===")
    for r in ab1["details"]:
        if r["name"].startswith(("00_", "02_", "09_", "12_", "14_")):
            by = r["perf"]["by_year"]
            yrs = " | ".join(f"{y}:{by[y]['cum_ret_pct']:+.1f}%" for y in sorted(by))
            print(f"  {r['name']}")
            print(f"    7Y={r['perf']['full_7yr']} | 分年: {yrs}")
            print(f"    进攻20-22={r['legs']['oos_2020_2022']['off_leg']} | 进攻23-26={r['legs']['recent_2023_2026']['off_leg']}")
            print(f"    冰点全期={r['legs']['full_7yr']['panic_camp']}")

    # 1. 构建 AR4.6 真实持有周期收益目标 + 因子宽表
    targets = build_ar46_targets()
    fac_df = build_or_load_factor_panel()
    df = fac_df.merge(targets, on=["code", "trade_date"], how="left")
    date_regimes = df.drop_duplicates("trade_date").set_index("trade_date")["ar1_regime"]

    feature_cols = [c for c in FACTOR_META.keys() if c not in ("f2a_base_score", "f3a_base_score")]
    lgt_path = CACHE_DIR / "lgbm_is_trail10_7yr.parquet"
    b_t10_csv = REPORT_DIR / "ic_summary_trail10_liq200m.csv"
    c_t10_csv = REPORT_DIR / "ic_summary_trail10_fund_pool.csv"

    if lgt_path.exists() and b_t10_csv.exists() and c_t10_csv.exists():
        tbl_b_t10 = pd.read_csv(b_t10_csv)
        tbl_c_t10 = pd.read_csv(c_t10_csv)
    else:
        liq200 = df[(df["amt_20d_yi"] >= 2.0) & df["entry_tradable"]].copy()
        liq200["lgbm_is_trail10"] = train_is_lgbm_target(liq200, feature_cols, "fwd_trail10_ret_pct")
        liq200[["code", "trade_date", "lgbm_is_trail10"]].to_parquet(lgt_path, index=False)

        FACTOR_META["lgbm_is_trail10"] = {"group": "ML_TRAIL10", "desc": "IS(20-23)训练预测AR4.6(-10%追踪)收益"}
        cols_eval = [*list(FACTOR_META.keys())]

        print("\n=== [池 B · AR4.6 追踪周期目标 fwd_trail10_ret_pct] (amt20 >= 2亿) ===", flush=True)
        ic_b_t10 = _fast_daily_ic_and_qspread(liq200, cols_eval, target_col="fwd_trail10_ret_pct")
        tbl_b_t10 = _summarize_ic_tables(ic_b_t10, cols_eval, date_regimes)
        tbl_b_t10.to_csv(b_t10_csv, index=False, encoding="utf-8-sig")

        fund_pool = liq200[
            (~liq200["has_earnings_mine"])
            & (liq200["pit_days_since_notice"] <= 185)
            & (liq200["net_profit_yoy_pct"] >= 30.0)
            & (liq200["revenue_yoy_pct"] >= 15.0)
            & (liq200["roe_pct"] >= 6.0)
            & (liq200["net_profit"] >= 50_000_000.0)
        ].copy()
        print("\n=== [池 C · AR4.6 追踪周期目标 fwd_trail10_ret_pct] (AR4.6 绩优高增池内) ===", flush=True)
        ic_c_t10 = _fast_daily_ic_and_qspread(fund_pool, cols_eval, target_col="fwd_trail10_ret_pct")
        tbl_c_t10 = _summarize_ic_tables(ic_c_t10, cols_eval, date_regimes)
        tbl_c_t10.to_csv(c_t10_csv, index=False, encoding="utf-8-sig")

    # 3. 挑出在 Trail10 口径 IS/Val/OOS 表现最佳的单因子与 lgbm_is_trail10，直接跑 Round 2 物理单账户终审！
    env = load_or_build_ar46_7yr_env()
    pit_df = env["pit_df"].copy()

    # 合并全部不在 pit_df 中的因子列（防重名后缀冲突）
    existing_cols = set(pit_df.columns)
    merge_cols = [c for c in FACTOR_META.keys() if c not in existing_cols and c in fac_df.columns]
    fac_sub = fac_df[["code", "trade_date", *merge_cols]].rename(columns={"trade_date": "trade_date_str"})
    pit_m = pit_df.merge(fac_sub, on=["code", "trade_date_str"], how="left")
    lg5 = pd.read_parquet(CACHE_DIR / "lgbm_is_alpha_7yr.parquet").rename(columns={"trade_date": "trade_date_str"})
    lgt = pd.read_parquet(lgt_path).rename(columns={"trade_date": "trade_date_str"})
    pit_m = pit_m.merge(lg5, on=["code", "trade_date_str"], how="left").merge(lgt, on=["code", "trade_date_str"], how="left")
    by_date_pit = {dt: g for dt, g in pit_m.groupby("trade_date_str", sort=False)}

    # 自动选取池 C 中 IS_t_hac >= 1.5 且 Val_ic > 0 的前 4 个单因子加入消融
    c_cands = tbl_c_t10[
        (~tbl_c_t10["factor"].isin(["f2a_base_score", "f3a_base_score", "rs_20d_vs_hs300", "np_yoy_pct", "lgbm_is_trail10"]))
        & (tbl_c_t10["is_ic"] > 0.008)
        & (tbl_c_t10["val_ic"] > 0.005)
    ].head(6)
    print("\n自动入选 Round 2 池C追踪周期单因子:", list(zip(c_cands["factor"], c_cands["is_dir"], c_cands["val_ic"], c_cands["oos_ic"])))

    base_off = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None)
    base_pan = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8)

    r2_exps: list[tuple[str, Any, Any]] = [
        ("R2_00_AR4.6_现役冠军基线", base_off, base_pan),
        ("R2_01_进攻用IS_LGBM_Trail10(a=0.25)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_is_trail10", 1.0, 0.25)]), base_pan),
        ("R2_02_进攻用IS_LGBM_Trail10(a=0.40)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_is_trail10", 1.0, 0.40)]), base_pan),
        ("R2_03_进攻用IS_LGBM_Trail10(a=0.60)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_is_trail10", 1.0, 0.60)]), base_pan),
        ("R2_04_双腿用IS_LGBM_Trail10(a=0.40)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_is_trail10", 1.0, 0.40)]), make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("lgbm_is_trail10", 1.0, 0.40)])),
        # 分腿最优化组合：进攻用 LGBM_5d/Trail10 + 冰点用 PIT_ROE / -corr_pv_5d
        ("R2_05_分腿_攻Trail10(0.4)+冰PIT_ROE(0.35)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_is_trail10", 1.0, 0.40)]), make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("pit_roe", 1.0, 0.35)])),
        ("R2_06_分腿_攻LGBM5d(0.4)+冰PIT_ROE(0.35)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_is_alpha", 1.0, 0.40)]), make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("pit_roe", 1.0, 0.35)])),
        ("R2_07_分腿_攻LGBM5d(0.4)+冰ROE+短量价", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_is_alpha", 1.0, 0.40)]), make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("pit_roe", 1.0, 0.30), ("corr_pv_5d", -1.0, 0.25)])),
        ("R2_08_双腿_PIT_ROE(0.20)+LGBM_T10(0.30)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("pit_roe", 1.0, 0.20), ("lgbm_is_trail10", 1.0, 0.30)]), make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("pit_roe", 1.0, 0.20), ("lgbm_is_trail10", 1.0, 0.30)])),
        ("R2_09_双腿_+毛利率改善(pit_gm_chg,a=0.30)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("pit_gm_chg", 1.0, 0.30)]), make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("pit_gm_chg", 1.0, 0.30)])),
        ("R2_10_双腿_+隔夜机构抢筹(-neg_on20,a=0.30)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("neg_overnight_ret_20d", -1.0, 0.30)]), make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("neg_overnight_ret_20d", -1.0, 0.30)])),
        ("R2_11_双腿_+营收加速度(pit_rev_accel,a=0.30)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("pit_rev_accel", 1.0, 0.30)]), make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("pit_rev_accel", 1.0, 0.30)])),
        ("R2_12_组合_攻LGBM5d(0.4)+gmchg(0.2)_冰ROE(0.3)+gmchg(0.2)", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_is_alpha", 1.0, 0.40), ("pit_gm_chg", 1.0, 0.20)]), make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[("pit_roe", 1.0, 0.30), ("pit_gm_chg", 1.0, 0.20)])),
    ]
    for _, row in c_cands.iterrows():
        fc = str(row["factor"])
        sgn = 1.0 if row["is_dir"] == "+" else -1.0
        r2_exps.append((
            f"R2_单因子_{row['is_dir']}{fc}(a=0.35)",
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[(fc, sgn, 0.35)]),
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[(fc, sgn, 0.35)]),
        ))

    r2_rows = []
    r2_details = []
    for nm, off_s, pan_s in r2_exps:
        res = eval_ar46_variant(env, by_date_pit, name=nm, off_selector=off_s, panic_selector=pan_s)
        r2_details.append(res)
        p = res["perf"]
        f7 = p["full_7yr"]
        s_is, s_val, s_oos = p["is_2020_2023"], p["val_2024_2025"], p["oos_2026_bear"]
        lg = res["legs"]["full_7yr"]
        r2_rows.append({
            "方案": nm,
            "7年累%": f7["cum_ret_pct"],
            "年化%": f7["ann_ret_pct"],
            "MaxDD%": f7["max_dd_pct"],
            "卡玛": f7["calmar"],
            "夏普": f7["sharpe"],
            "IS(20-23)%": s_is["cum_ret_pct"],
            "Val(24-25)%": s_val["cum_ret_pct"],
            "OOS(26熊)%": s_oos["cum_ret_pct"],
            "OOS_DD%": s_oos["max_dd_pct"],
            "20-22%": p["oos_2020_2022"]["cum_ret_pct"],
            "攻笔/PF": f"{lg['off_leg']['n']}/{lg['off_leg']['pf']}",
            "冰战/PF": f"{lg['panic_camp']['n_campaigns']}/{lg['panic_camp']['pf']}",
        })
        print(
            f"  {nm:42s} | 7Y={f7['cum_ret_pct']:+6.2f}% DD={f7['max_dd_pct']:5.2f}% Cal={f7['calmar']:4.2f} Sh={f7['sharpe']:4.2f} | "
            f"IS={s_is['cum_ret_pct']:+6.2f}% Val={s_val['cum_ret_pct']:+6.2f}% OOS26={s_oos['cum_ret_pct']:+6.2f}% | "
            f"攻PF={lg['off_leg']['pf']:.2f} 冰PF={lg['panic_camp']['pf']:.2f}",
            flush=True,
        )

    r2_df = pd.DataFrame(r2_rows)
    r2_df.to_csv(REPORT_DIR / "ar46_phase1_round2_ablation.csv", index=False, encoding="utf-8-sig")
    (REPORT_DIR / "ar46_phase1_round2_ablation.json").write_text(
        json.dumps({"elapsed_sec": round(time.time() - t0, 1), "table": r2_rows, "details": r2_details}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\nPhase 1 Round 2 完成 ({time.time()-t0:.1f}s)，产物已保存至 {REPORT_DIR}", flush=True)


if __name__ == "__main__":
    main()
