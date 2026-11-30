# -*- coding: utf-8 -*-
"""Phase 1 第三轮折磨测试（参数高原 + 去Top1/2运气单 + 多种子稳定性 + 白盒可解释正交蒸馏 + 冰点分腿审计）。"""
from __future__ import annotations

import json
import time
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

from research.factor_mining.alpha_factory import FACTOR_META, build_or_load_factor_panel
from research.factor_mining.ar46_physical_gate import (
    _calc_trade_stats,
    _cap_ar45,
    build_panic_sleeve_with_selector,
    eval_ar46_variant,
    load_or_build_ar46_7yr_env,
    make_augmented_ab_selector,
    simulate_ar46_physical_with_trades,
    summarize_legs_split,
    summarize_nav_phase1,
)
from research.factor_mining.ch_data_loader import CACHE_DIR, REPORT_DIR
from research.factor_mining.ic_evaluator import SPLITS


def _train_lgbm_with_seed(df_sub: pd.DataFrame, feature_cols: list[str], target_col: str, seed: int) -> tuple[pd.Series, list[tuple[str, float]]]:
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
        random_state=seed,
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
    gains = model.booster_.feature_importance(importance_type="gain")
    top_gain = sorted(zip(feature_cols, [round(float(g), 1) for g in gains]), key=lambda x: x[1], reverse=True)
    return preds, top_gain


def _eval_with_trade_audit(env, by_date_pit, name: str, off_sel, pan_sel) -> dict[str, Any]:
    dates = env["dates"]
    reg_map = env["reg_map"]
    sig_map = env["sig_map"]
    breadth_map = env["breadth_map"]
    pre_off = {}
    for dt in dates:
        reg_t = reg_map.get(dt, "balanced")
        sig_t = sig_map.get(dt, {})
        if reg_t in ("offensive", "extreme_offensive") and _cap_ar45(dt, reg_t, sig_t) > 0:
            day_tbl = by_date_pit.get(dt)
            if day_tbl is not None and not day_tbl.empty:
                ranked = off_sel(day_tbl)
                if ranked is not None and not ranked.empty:
                    pre_off[dt] = [
                        {
                            "code": str(row["code"]),
                            "name": str(row.get("name") or row["code"]),
                            "ind": str(row.get("industry") or ""),
                            "notice_date": str(row.get("notice_date") or ""),
                            "report_date": str(row.get("report_date") or ""),
                            "pit_np_yoy": float(row.get("net_profit_yoy_pct") or 0.0),
                            "engine_src": str(row.get("engine_src") or ""),
                            "dd_from_high20_pct": round(float(row["dd_from_high20_pct"]), 2)
                            if pd.notna(row.get("dd_from_high20_pct")) else None,
                        }
                        for _, row in ranked.head(12).iterrows()
                    ]
    smap, camps = build_panic_sleeve_with_selector(env["cache_7yr"], dates, breadth_map, by_date_pit, pan_sel)
    nav, meta = simulate_ar46_physical_with_trades(
        env["day_df"], sig_map, env["px_lookup"], env["div_lookup"], env["piv_o"], env["piv_c"], env["code_to_class"],
        name=name, stock_cap_fn=_cap_ar45, precomputed_off_buys=pre_off, panic_ab_sleeve_map=smap, panic_ab_weight=0.50,
    )
    exec_set = {x["t0"] for x in meta["executed_entries"]}
    legs = summarize_legs_split(meta["off_trades"], camps, exec_set)
    perf = summarize_nav_phase1(nav)

    # 剥离 Top1 / Top2 最大单笔牛股，验证是否依赖单一彩票单！
    off_rets = sorted([t["net_ret_pct"] for t in meta["off_trades"]], reverse=True)
    ex1 = _calc_trade_stats(off_rets[1:]) if len(off_rets) > 1 else _calc_trade_stats([])
    ex2 = _calc_trade_stats(off_rets[2:]) if len(off_rets) > 2 else _calc_trade_stats([])
    top_trades = sorted(meta["off_trades"], key=lambda x: x["net_ret_pct"], reverse=True)[:3]

    # 冰点 2020-2022 vs 2023-2026 拆分
    exec_camps = [c for c in camps if c["t0"] in exec_set]
    camp_rets = sorted([c["camp_ret_pct"] for c in exec_camps], reverse=True)
    camp_ex1 = _calc_trade_stats(camp_rets[1:]) if len(camp_rets) > 1 else _calc_trade_stats([])

    return {
        "name": name,
        "perf": perf,
        "legs": legs,
        "off_ex_top1": ex1,
        "off_ex_top2": ex2,
        "top3_off_trades": [(t["code"], t["name"], t["entry_date"], t["net_ret_pct"]) for t in top_trades],
        "panic_ex_top1": camp_ex1,
    }


def main() -> None:
    t0 = time.time()
    fac_df = build_or_load_factor_panel()
    t10_df = pd.read_parquet(CACHE_DIR / "ar46_targets_7yr.parquet")
    df = fac_df.merge(t10_df, on=["code", "trade_date"], how="left")

    feature_cols = [c for c in FACTOR_META.keys() if c not in ("f2a_base_score", "f3a_base_score")]
    liq200 = df[(df["amt_20d_yi"] >= 2.0) & df["entry_tradable"]].copy()

    # 1. 多随机种子训练 IS-only LightGBM(Trail10) 并输出特征 Gain 重要性排行
    ens_preds = []
    gains_all: dict[str, list[float]] = {c: [] for c in feature_cols}
    for sd in (42, 101, 2026):
        p, g_list = _train_lgbm_with_seed(liq200, feature_cols, "fwd_trail10_ret_pct", sd)
        liq200[f"lgbm_t10_s{sd}"] = p
        ens_preds.append(p)
        for fn, gv in g_list:
            gains_all[fn].append(gv)
    liq200["lgbm_t10_ens3"] = (ens_preds[0] + ens_preds[1] + ens_preds[2]) / 3.0

    mean_gains = sorted(
        [(fn, round(float(np.mean(vs)), 1)) for fn, vs in gains_all.items()],
        key=lambda x: x[1],
        reverse=True,
    )
    print("\n=== IS-only LightGBM(Trail10) 3种子平均特征 Gain Top-20 (挖掘真实规律用于白盒蒸馏!) ===")
    for rank_i, (fn, gn) in enumerate(mean_gains[:20], 1):
        print(f"  #{rank_i:02d} {fn:25s} | Gain={gn:9.1f} | {FACTOR_META[fn]['desc']}")

    # 2. 组装注入面板
    env = load_or_build_ar46_7yr_env()
    pit_df = env["pit_df"].copy()
    existing_cols = set(pit_df.columns)
    merge_fac_cols = [c for c in FACTOR_META.keys() if c not in existing_cols and c in fac_df.columns]
    pit_m = pit_df.merge(
        fac_df[["code", "trade_date", *merge_fac_cols]].rename(columns={"trade_date": "trade_date_str"}),
        on=["code", "trade_date_str"],
        how="left",
    )
    lg_cols = ["code", "trade_date", "lgbm_t10_s42", "lgbm_t10_s101", "lgbm_t10_s2026", "lgbm_t10_ens3"]
    pit_m = pit_m.merge(
        liq200[lg_cols].rename(columns={"trade_date": "trade_date_str"}),
        on=["code", "trade_date_str"],
        how="left",
    )
    lg5 = pd.read_parquet(CACHE_DIR / "lgbm_is_alpha_7yr.parquet").rename(columns={"trade_date": "trade_date_str"})
    pit_m = pit_m.merge(lg5, on=["code", "trade_date_str"], how="left")

    # 白盒可解释正交蒸馏公式 (基于 Gain 前列且正交于 F2A/F3A 的全市场低波+微观+财报预期差)：
    # WhiteBox_V1: pit_fc_surprise + (-corr_pv_10d) + pit_roe + (-neg_overnight_ret_20d)
    # WhiteBox_V2: pit_rev_accel + (-corr_pv_5d) + pit_roe + neg_beta_60d(-方向=+beta? Wait: let's check sign in IC!)
    for wb_name, parts in [
        ("wb_v1_fc_roe_on", [("pit_fc_surprise", 1.0), ("pit_roe", 1.0), ("neg_overnight_ret_20d", -1.0)]),
        ("wb_v2_fc_rev_pv", [("pit_fc_surprise", 1.0), ("pit_rev_accel", 1.0), ("corr_pv_5d", -1.0)]),
        ("wb_v3_roe_on_gm", [("pit_roe", 1.0), ("neg_overnight_ret_20d", -1.0), ("pit_gm_chg", 1.0)]),
    ]:
        s_sum = pd.Series(0.0, index=pit_m.index, dtype=np.float64)
        cnt = pd.Series(0.0, index=pit_m.index, dtype=np.float64)
        for col, sgn in parts:
            rk = (pit_m[col] * sgn).groupby(pit_m["trade_date_str"]).rank(pct=True)
            s_sum += rk.fillna(0.0)
            cnt += rk.notna().astype(float)
        pit_m[wb_name] = np.where(cnt > 0, s_sum / cnt, 0.5)

    by_date_pit = {dt: g for dt, g in pit_m.groupby("trade_date_str", sort=False)}
    base_off = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None)
    base_pan = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8)

    cases: list[tuple[str, Any, Any]] = [
        ("T00_AR4.6_现役冠军基线", base_off, base_pan),
        # 参数高原扫描：3种子均值 lgbm_t10_ens3 注入进攻腿 alpha = 0.25 .. 1.20 + 纯替换
    ]
    for a in (0.25, 0.40, 0.50, 0.60, 0.70, 0.80, 1.00, 1.50):
        cases.append((
            f"T01_进攻_LGBM3种子均值(a={a:.2f})",
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_t10_ens3", 1.0, a)]),
            base_pan,
        ))
    # 多种子逐一检查 (a=0.60)
    for sd in (42, 101, 2026):
        cases.append((
            f"T02_进攻_单种子s{sd}(a=0.60)",
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[(f"lgbm_t10_s{sd}", 1.0, 0.60)]),
            base_pan,
        ))
    # 冰点分腿独立测试
    for pan_nm, p_terms in [
        ("冰点_PIT_ROE(a=0.35)", [("pit_roe", 1.0, 0.35)]),
        ("冰点_短负量价+ROE", [("pit_roe", 1.0, 0.30), ("corr_pv_5d", -1.0, 0.25)]),
        ("冰点_LGBM3种子(a=0.40)", [("lgbm_t10_ens3", 1.0, 0.40)]),
        ("冰点_隔夜抢筹+ROE", [("pit_roe", 1.0, 0.25), ("neg_overnight_ret_20d", -1.0, 0.25)]),
    ]:
        cases.append((f"T03_{pan_nm}_配基线进攻", base_off, make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=p_terms)))
        cases.append((f"T04_双核_攻LGBM3(0.6)+{pan_nm}", make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[("lgbm_t10_ens3", 1.0, 0.60)]), make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=p_terms)))

    # 白盒蒸馏测试
    for wb in ("wb_v1_fc_roe_on", "wb_v2_fc_rev_pv", "wb_v3_roe_on_gm"):
        cases.append((
            f"T05_白盒_{wb}(a=0.45)",
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None, score_terms=[(wb, 1.0, 0.45)]),
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=[(wb, 1.0, 0.45)]),
        ))

    rows = []
    details = []
    for nm, off_s, pan_s in cases:
        res = _eval_with_trade_audit(env, by_date_pit, nm, off_s, pan_s)
        details.append(res)
        p = res["perf"]
        f7 = p["full_7yr"]
        lg = res["legs"]["full_7yr"]
        row = {
            "方案": nm,
            "7Y%": f7["cum_ret_pct"],
            "年化%": f7["ann_ret_pct"],
            "DD%": f7["max_dd_pct"],
            "Cal": f7["calmar"],
            "Sh": f7["sharpe"],
            "IS(20-23)%": p["is_2020_2023"]["cum_ret_pct"],
            "Val(24-25)%": p["val_2024_2025"]["cum_ret_pct"],
            "OOS26%": p["oos_2026_bear"]["cum_ret_pct"],
            "20-22%": p["oos_2020_2022"]["cum_ret_pct"],
            "攻PF": lg["off_leg"]["pf"],
            "攻去Top1_PF": res["off_ex_top1"]["pf"],
            "攻去Top2_PF": res["off_ex_top2"]["pf"],
            "冰PF": lg["panic_camp"]["pf"],
            "冰去Top1_PF": res["panic_ex_top1"]["pf"],
        }
        rows.append(row)
        print(
            f"  {nm:40s} | 7Y={f7['cum_ret_pct']:+6.2f}% DD={f7['max_dd_pct']:5.2f}% Cal={f7['calmar']:4.2f} Sh={f7['sharpe']:4.2f} | "
            f"IS={row['IS(20-23)%']:+6.2f}% Val={row['Val(24-25)%']:+6.2f}% OOS26={row['OOS26%']:+6.2f}% | "
            f"攻PF={row['攻PF']:.2f}(去1:{row['攻去Top1_PF']:.2f}) 冰PF={row['冰PF']:.2f}(去1:{row['冰去Top1_PF']:.2f})",
            flush=True,
        )

    out_df = pd.DataFrame(rows)
    out_df.to_csv(REPORT_DIR / "ar46_phase1_round3_torture_test.csv", index=False, encoding="utf-8-sig")
    (REPORT_DIR / "ar46_phase1_round3_torture_test.json").write_text(
        json.dumps({"elapsed_sec": round(time.time() - t0, 1), "mean_gains": mean_gains, "table": rows, "details": details}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n折磨测试完成 ({time.time()-t0:.1f}s)，结果已保存至 {REPORT_DIR}", flush=True)


if __name__ == "__main__":
    main()
