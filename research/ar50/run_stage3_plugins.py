# -*- coding: utf-8 -*-
"""AR5.0 Stage 3 插件消融实验（严格锁箱 2014-01-02 ~ 2021-12-31，严禁读取 2022+）。

独立测试两项可选插件对纯白盒赛马底座的真实边际贡献：
1. 武器 D（Purged Expanding 半年度滚动极浅 LightGBM）：
   - 严格使用 <= test_start - 30 天（彻底隔绝 10 日前瞻标签泄露）的历史截面每周抽样训练；
   - 极浅强正则（max_depth=3, num_leaves=8, min_child_samples=500, reg_lambda=10），杜绝树模型过拟合；
   - 核验 Shadow_D 自身表现、与 A/B/C 的去大盘超额相关性、以及加入赛马（A+B+C+D）后 IS & Val 双段增量。
2. 极简冰点反抽插件（enable_panic_rebound=True）：
   - 核验在 2014~2019（含 2015 股灾 / 2018 熊市）与 2020~2021（含 2020-03 疫情急跌）的真实增量与回撤影响。

严守准入门槛：仅当某插件同时改善 IS14-19 与 Val20-21 且不破坏最大回撤 <=20% 纪律时才建议保留。
"""
from __future__ import annotations

import json
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

_REPO = str(Path(__file__).resolve().parents[2])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from research.ar50.panel_builder import AR50_ROOT, build_or_load_ar50_panel
from research.ar50.sim_engine import (
    AR50Config,
    _common_tradable_mask,
    build_sim_environment,
    eval_by_year,
    eval_nav_metrics,
    precompute_weapon_candidates,
    select_weapon_a_quality_trend,
    select_weapon_b_sector_momentum,
    select_weapon_c_pullback_lowvol,
    simulate_ar50_physical,
    simulate_standalone_weapon_shadow,
)

REPORT_DIR = AR50_ROOT / "reports"
REPORT_DIR.mkdir(parents=True, exist_ok=True)

ML_FEATURES = [
    "ret_5d",
    "ret_20d",
    "ret_60d",
    "ma10_bias_pct",
    "dist_hi20_pct",
    "vol_20d",
    "vol_ratio_5_20",
    "corr_pv_5d",
    "amt_20d_pctile",
    "ind_mom_score",
    "revenue_yoy_pct",
    "net_profit_yoy_pct",
    "pit_roe_pctile",
    "pit_deduct_ratio",
]


def _split_eval(nav: pd.Series) -> dict[str, Any]:
    s_is = nav[(nav.index >= "2014-01-02") & (nav.index <= "2019-12-31")]
    s_val = nav[(nav.index >= "2020-01-02") & (nav.index <= "2021-12-31")]
    return {
        "all_14_21": eval_nav_metrics(nav),
        "is_14_19": eval_nav_metrics(s_is),
        "val_20_21": eval_nav_metrics(s_val),
        "by_year": eval_by_year(nav),
    }


def build_weapon_d_purged_rolling_cands(
    stock_df: pd.DataFrame,
    mkt_df: pd.DataFrame,
    *,
    start_date: str = "2014-01-02",
    end_date: str = "2021-12-31",
    top_k: int = 15,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """严格 Purged Expanding 半年度滚动 LightGBM 生成武器 D 每日候选池（零未来泄露）。"""
    t0 = time.time()
    assert str(stock_df["trade_date"].max()) <= end_date, "锁箱断言失败！"

    # 1. 构造严格前瞻 10 日复权收益标签（仅用于训练集内 <= train_cutoff 的历史样本！）
    df = stock_df.sort_values(["code", "trade_date"]).copy()
    # 使用因果 ret_1d 还原连续复权净值序列，防除权日假暴跌污染标签
    r1 = df["ret_1d"].fillna(0.0).clip(-0.22, 0.22).astype(np.float64)
    df["_log1p"] = np.log1p(r1)
    df["_cumlog"] = df.groupby("code", sort=False)["_log1p"].cumsum()
    df["_fwd10_log"] = df.groupby("code", sort=False)["_cumlog"].shift(-10) - df["_cumlog"]
    df["fwd_10d"] = np.expm1(df["_fwd10_log"]).clip(-0.60, 1.50)

    # 过滤可交易宇宙（同公共底线）
    tradable = _common_tradable_mask(df) & (df["amt_20d_pctile"] >= 0.25)
    sub = df.loc[tradable, ["code", "name", "industry", "trade_date", "fwd_10d"] + ML_FEATURES].copy()

    # 每日截面目标：未来 10 日收益横截面百分位 rank [0, 1]（天然去大盘 Beta 且极度抗极值）
    sub["y_rank"] = sub.groupby("trade_date")["fwd_10d"].rank(pct=True)

    # 生成半年度严格滚动窗口（2014-H1 ~ 2021-H2，共 16 个半年度盲推窗口）
    all_dates = sorted(sub["trade_date"].unique())
    weekly_dates = set(all_dates[::5])  # 每 5 个交易日抽样一次训练，降低自相关重叠

    windows: list[tuple[str, str, str]] = []
    for yr in range(int(start_date[:4]), int(end_date[:4]) + 1):
        for s_md, e_md in (("01-01", "06-30"), ("07-01", "12-31")):
            w0, w1 = f"{yr}-{s_md}", f"{yr}-{e_md}"
            if w1 < start_date or w0 > end_date:
                continue
            # 严格 Purged 隔离带：训练集截止到 w0 往前 30 个自然日（> 18 个交易日 >> 10 日标签窗口，物理零泄露！）
            cut_dt = (datetime.strptime(w0, "%Y-%m-%d") - timedelta(days=30)).strftime("%Y-%m-%d")
            windows.append((cut_dt, max(w0, start_date), min(w1, end_date)))

    cands_by_dt: dict[str, list[dict[str, Any]]] = {}
    fold_stats: list[dict[str, Any]] = []

    lgb_params = {
        "objective": "regression",
        "metric": "rmse",
        "boosting_type": "gbdt",
        "max_depth": 3,
        "num_leaves": 8,
        "min_child_samples": 500,
        "learning_rate": 0.04,
        "n_estimators": 85,
        "subsample": 0.70,
        "subsample_freq": 1,
        "colsample_bytree": 0.70,
        "reg_alpha": 5.0,
        "reg_lambda": 10.0,
        "random_state": 42,
        "n_jobs": -1,
        "verbose": -1,
    }

    for cut_dt, w0, w1 in windows:
        tr = sub[(sub["trade_date"] <= cut_dt) & (sub["trade_date"].isin(weekly_dates)) & (sub["y_rank"].notna())]
        te = sub[(sub["trade_date"] >= w0) & (sub["trade_date"] <= w1)].copy()
        if len(tr) < 1000 or te.empty:
            continue

        model = lgb.LGBMRegressor(**lgb_params)
        model.fit(tr[ML_FEATURES], tr["y_rank"])
        te["pred"] = model.predict(te[ML_FEATURES])

        # 计算该半年窗口纯样本外 RankIC
        ics = []
        for dt, g in te.groupby("trade_date", sort=False):
            g_sorted = g.sort_values("pred", ascending=False)
            cands_by_dt[str(dt)] = [
                {"code": str(r.code), "name": str(r.name), "ind": str(r.industry)}
                for r in g_sorted.head(top_k).itertuples(index=False)
            ]
            valid = g[["pred", "fwd_10d"]].dropna()
            if len(valid) >= 50:
                ics.append(float(valid["pred"].corr(valid["fwd_10d"], method="spearman")))

        mean_ic = float(np.nanmean(ics)) if ics else 0.0
        fold_stats.append({
            "train_end": cut_dt,
            "test_span": f"{w0}~{w1}",
            "train_rows": int(len(tr)),
            "oos_rank_ic_10d": round(mean_ic, 4),
        })
        print(f"  [Weapon D Purged] train<={cut_dt} ({len(tr):6d} rows) -> test {w0}~{w1}: OOS_IC10={mean_ic:+.4f}", flush=True)

    meta = {
        "elapsed_sec": round(time.time() - t0, 1),
        "folds": fold_stats,
        "mean_oos_ic_is14_19": round(float(np.mean([f["oos_rank_ic_10d"] for f in fold_stats if f["test_span"][:4] <= "2019"])), 4),
        "mean_oos_ic_val20_21": round(float(np.mean([f["oos_rank_ic_10d"] for f in fold_stats if f["test_span"][:4] >= "2020"])), 4),
    }
    return cands_by_dt, meta


def main() -> int:
    t0 = time.time()
    # 严格锁箱：unlock_token=""
    stock_df, mkt_df = build_or_load_ar50_panel(force_rebuild=False, unlock_token="")
    assert str(stock_df["trade_date"].max()) <= "2021-12-31", "锁箱防污染断言失败！"

    env = build_sim_environment(stock_df, mkt_df, start_date="2014-01-02", end_date="2021-12-31")
    dates = env["dates"]
    eq_nav = pd.Series(env["mkt_df"]["eq_idx"].astype(float).values / float(env["mkt_df"]["eq_idx"].iloc[0]), index=dates)

    weapons_3 = {
        "A": select_weapon_a_quality_trend,
        "B": select_weapon_b_sector_momentum,
        "C": select_weapon_c_pullback_lowvol,
    }
    pre_cands = precompute_weapon_candidates(env, weapons_3, top_k=15)

    print("\n=== 1. 构建武器 D (Purged Expanding 半年度滚动极浅 LightGBM, 2014~2021) ===", flush=True)
    d_cands, d_meta = build_weapon_d_purged_rolling_cands(stock_df, mkt_df, start_date="2014-01-02", end_date="2021-12-31", top_k=15)
    print(f"  -> Weapon D 平均样本外 10日 RankIC: IS(14-19)={d_meta['mean_oos_ic_is14_19']:+.4f} | Val(20-21)={d_meta['mean_oos_ic_val20_21']:+.4f}", flush=True)

    weapons_4 = dict(weapons_3)
    weapons_4["D"] = lambda df: df.head(0)  # 全部走 pre_cands["D"]
    pre_cands_4 = dict(pre_cands)
    pre_cands_4["D"] = d_cands

    base_cfg = AR50Config()
    sh_1x = {
        wn: simulate_standalone_weapon_shadow(env, fn, weapon_name=wn, cfg=base_cfg, precomputed_cands=pre_cands_4[wn])
        for wn, fn in weapons_4.items()
    }
    sh_2x = {
        wn: simulate_standalone_weapon_shadow(env, fn, weapon_name=wn, cfg=replace(base_cfg, cost_mult=2.0), precomputed_cands=pre_cands_4[wn])
        for wn, fn in weapons_4.items()
    }

    eq_r = eq_nav.pct_change().fillna(0.0)
    excess_df = pd.DataFrame({wn: sh_1x[wn].pct_change().fillna(0.0) - eq_r for wn in weapons_4})
    corr_mat = excess_df.corr().round(3).to_dict()

    print("\n=== 2. 四武器影子净值 (A/B/C vs D) & 去大盘超额相关性 ===", flush=True)
    for wn in weapons_4:
        m = _split_eval(sh_1x[wn])
        print(
            f"  Shadow_{wn}: 8Y={m['all_14_21']['cum_ret_pct']:+7.1f}% (Ann {m['all_14_21']['ann_ret_pct']:+5.1f}%, DD {m['all_14_21']['max_dd_pct']:4.1f}%, Calmar {m['all_14_21']['calmar']:.2f})"
            f" | IS14-19={m['is_14_19']['cum_ret_pct']:+6.1f}% | Val20-21={m['val_20_21']['cum_ret_pct']:+6.1f}%",
            flush=True,
        )
    print("  Excess Corr (A/B/C/D):", corr_mat, flush=True)

    # 3. 严格插件消融对比矩阵
    tests: list[tuple[str, dict[str, Any], dict[str, Any], AR50Config]] = [
        ("BASE_纯白盒ABC赛马(75%)", weapons_3, pre_cands, replace(base_cfg, off_stock_cap=0.75)),
        ("BASE_纯白盒ABC赛马(90%)", weapons_3, pre_cands, replace(base_cfg, off_stock_cap=0.90)),
        ("PLUG1_单武器D(PurgedML)_75%", {"D": weapons_4["D"]}, {"D": d_cands}, replace(base_cfg, allocator_mode="single_D", off_stock_cap=0.75)),
        ("PLUG1_四武器赛马ABCD(75%)", weapons_4, pre_cands_4, replace(base_cfg, off_stock_cap=0.75)),
        ("PLUG1_四武器赛马ABCD(90%)", weapons_4, pre_cands_4, replace(base_cfg, off_stock_cap=0.90)),
        ("PLUG1_四武器赛马ABCD(75%)_2x滑点", weapons_4, pre_cands_4, replace(base_cfg, off_stock_cap=0.75, cost_mult=2.0)),
        ("PLUG2_纯白盒ABC+冰点反抽(75%)", weapons_3, pre_cands, replace(base_cfg, off_stock_cap=0.75, enable_panic_rebound=True)),
        ("PLUG3_四武器ABCD+冰点反抽(75%)", weapons_4, pre_cands_4, replace(base_cfg, off_stock_cap=0.75, enable_panic_rebound=True)),
        ("PLUG3_四武器ABCD+冰点反抽(90%)", weapons_4, pre_cands_4, replace(base_cfg, off_stock_cap=0.90, enable_panic_rebound=True)),
    ]

    print("\n=== 3. Stage 3 插件增量消融表 (2014~2021 锁箱) ===", flush=True)
    header = f"{'方案':34s} | {'8年累计':>8s} | {'年化':>6s} | {'回撤':>5s} | {'夏普':>4s} | {'卡玛':>4s} | {'IS14-19':>7s} | {'Val20-21':>8s} | {'笔数':>4s}"
    print(header, flush=True)
    print("-" * len(header), flush=True)

    rows = []
    for name, w_sel, p_c, cfg in tests:
        sh_use = {k: (sh_2x[k] if cfg.cost_mult != 1.0 else sh_1x[k]) for k in w_sel}
        nav, meta = simulate_ar50_physical(env, w_sel, sh_use, cfg, precomputed_cands=p_c)
        perf = _split_eval(nav)
        rows.append({"name": name, "perf": perf, "meta": meta})
        a, is_m, v_m = perf["all_14_21"], perf["is_14_19"], perf["val_20_21"]
        print(
            f"{name:34s} | {a['cum_ret_pct']:+7.1f}% | {a['ann_ret_pct']:+5.1f}% | {a['max_dd_pct']:4.1f}% | {a['sharpe']:4.2f} | {a['calmar']:4.2f} | {is_m['cum_ret_pct']:+6.1f}% | {v_m['cum_ret_pct']:+7.1f}% | {meta['stock_trades']:4d}",
            flush=True,
        )

    print("\n=== 4. 核心候选方案逐年对比 ===", flush=True)
    for target_nm in ("BASE_纯白盒ABC赛马(75%)", "PLUG1_四武器赛马ABCD(75%)", "PLUG1_四武器赛马ABCD(90%)", "PLUG2_纯白盒ABC+冰点反抽(75%)", "PLUG3_四武器ABCD+冰点反抽(75%)"):
        row = next(r for r in rows if r["name"] == target_nm)
        yrs_txt = " | ".join(f"{y}:{m['cum_ret_pct']:+5.1f}%(DD{m['max_dd_pct']:.0f})" for y, m in row["perf"]["by_year"].items())
        print(f"  {target_nm:34s}: {yrs_txt}", flush=True)
        print(f"    -> weapon_trades={row['meta'].get('weapon_trades')}, dd_brake_days={row['meta'].get('dd_brake_days')}", flush=True)

    out_p = REPORT_DIR / "stage3_plugins_results_2014_2021.json"
    out_p.write_text(
        json.dumps(
            {
                "period": "2014-01-02 ~ 2021-12-31 (VAULT 2022-2026 LOCKED)",
                "elapsed_sec": round(time.time() - t0, 1),
                "weapon_d_meta": d_meta,
                "shadow_excess_corr_4": corr_mat,
                "shadow_metrics_4": {wn: _split_eval(sh_1x[wn]) for wn in weapons_4},
                "experiments": rows,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n[Stage 3 完成] 报告已保存: {out_p} ({time.time()-t0:.1f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
