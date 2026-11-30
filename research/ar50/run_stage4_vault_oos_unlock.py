# -*- coding: utf-8 -*-
"""AR5.0 Stage 4 一次性解锁 2022-01-04 ~ 2026-11-27 盲测金库裁决脚本。

严格遵守《AR5.0 防污染实验协议》：
1. 本脚本仅在 Owner 书面确认冻结三套候选方案规格后执行一次（2026-11-28）；
2. 三套冻结方案（AR5.0-Core / AR5.0-Balanced / AR5.0-Alpha）一字不改，先在 2014~2021 复核与锁箱成绩一致，
   再严格连续跑通 2014-01-02 ~ 2026-11-27（13 年全周期），重点提取 2022-01-04 ~ 2026-11-27 纯 5 年盲测表现、
   2024-01-02 ~ 2024-02-08 微盘流动性股灾专项压力测试、以及盲测期 2x 滑点压测；
3. 绝不写入任何 ClickHouse 生产表，绝不修改现役 AR4.7 实盘代码与容器。
"""
from __future__ import annotations

import json
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

_REPO = str(Path(__file__).resolve().parents[2])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from research.ar50.panel_builder import AR50_ROOT, VAULT_UNLOCK_TOKEN, build_or_load_ar50_panel
from research.ar50.sim_engine import (
    AR50Config,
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

BJ_TZ = timezone(timedelta(hours=8))
REPORT_DIR = AR50_ROOT / "reports"
REPORT_DIR.mkdir(parents=True, exist_ok=True)


# ==============================================================================
# 方案 1 (AR5.0-Core) 冻结原版零微盘大中盘三核选股函数（与锁箱 S4-10/12 完全一致）
# ==============================================================================

def _core_common_mask(df: pd.DataFrame) -> pd.Series:
    nm = df["name"].astype(str)
    is_st = nm.str.contains("ST|退", case=False, regex=True)
    return (
        (~is_st)
        & (df["listed_days"] >= 60)
        & (df["has_earnings_mine"] == 0)
        & (df["amt_20d"] >= 30_000_000.0)
        & (df["close"] <= 150.0)
        & (df["ret_1d"] < 0.092)
        & (df["ret_1d"] > -0.092)
    )


def select_core_a(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    m = (
        _core_common_mask(df)
        & (df["amt_20d_pctile"] >= 0.30)
        & (df["amt_20d_pctile"] <= 0.88)
        & (df["pit_days_since_notice"].notna())
        & (df["pit_days_since_notice"] <= 185)
        & (df["revenue_yoy_pct"] >= 10.0)
        & (df["net_profit_yoy_pct"] >= 15.0)
        & (df["net_profit"] >= 30_000_000.0)
        & (df["pit_roe_pctile"] >= 0.65)
        & (df["pit_deduct_ratio"].fillna(0.8) >= 0.65)
        & (df["above_ma60"] == 1)
        & (df["ret_20d"].between(-0.08, 0.18))
    )
    sub = df.loc[m].copy()
    if sub.empty:
        return sub
    sub["w_score"] = (
        0.35 * (-sub["vol_20d"]).rank(pct=True).fillna(0.5)
        + 0.30 * sub["pit_roe_pctile"].fillna(0.5)
        + 0.20 * sub["net_profit_yoy_pct"].rank(pct=True).fillna(0.5)
        + 0.15 * sub["dist_hi20_pct"].rank(pct=True).fillna(0.5)
    )
    return sub.sort_values("w_score", ascending=False)


def select_core_b(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    m = (
        _core_common_mask(df)
        & (df["amt_20d_pctile"].between(0.22, 0.72))
        & (df["net_profit"].fillna(1.0) > 0.0)
        & (df["revenue_yoy_pct"].fillna(0.0) >= -10.0)
        & (df["ret_20d"].between(-0.18, 0.08))
        & (df["vol_ratio_5_20"] <= 1.25)
    )
    sub = df.loc[m].copy()
    if sub.empty:
        return sub
    sub["w_score"] = (
        0.35 * (-sub["vol_20d"]).rank(pct=True).fillna(0.5)
        + 0.30 * (-sub["corr_pv_5d"]).rank(pct=True).fillna(0.5)
        + 0.20 * (-sub["ret_20d"]).rank(pct=True).fillna(0.5)
        + 0.15 * (-sub["amt_20d_pctile"]).rank(pct=True).fillna(0.5)
    )
    return sub.sort_values("w_score", ascending=False)


def select_core_c(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    has_growth = (df["net_profit_yoy_pct"].fillna(-999.0) >= 20.0) | (df["fc_yoy_mid_pct"].fillna(-999.0) >= 30.0)
    m = (
        _core_common_mask(df)
        & (df["amt_20d"] >= 40_000_000.0)
        & (df["amt_20d_pctile"].between(0.30, 0.85))
        & (df["net_profit"].fillna(1.0) > 0.0)
        & (df["pit_roe_pctile"].fillna(0.5) >= 0.45)
        & has_growth
        & (df["above_ma20"] == 1)
        & (df["dist_hi20_pct"] >= -7.0)
        & (df["ret_20d"].between(-0.03, 0.16))
        & (df["vol_ratio_5_20"] <= 1.12)
    )
    sub = df.loc[m].copy()
    if sub.empty:
        return sub
    sub["w_score"] = (
        0.30 * (-sub["vol_20d"]).rank(pct=True).fillna(0.5)
        + 0.25 * sub["dist_hi20_pct"].rank(pct=True).fillna(0.5)
        + 0.25 * (-sub["corr_pv_5d"]).rank(pct=True).fillna(0.5)
        + 0.20 * sub["net_profit_yoy_pct"].rank(pct=True).fillna(0.5)
    )
    return sub.sort_values("w_score", ascending=False)


def _eval_full_splits(nav: pd.Series) -> dict[str, Any]:
    s_lock = nav[(nav.index >= "2014-01-02") & (nav.index <= "2021-12-31")]
    # 盲测区间衔接 2021 末最后一个交易日收盘净值，确保 2022 首日跳空不漏算
    idx_2022 = nav.index[nav.index >= "2022-01-01"]
    pos_first = nav.index.get_loc(idx_2022[0])
    s_oos = nav.iloc[max(0, pos_first - 1):]
    # 2024 年 1~2 月微盘股流动性踩踏专项压力窗
    s_micro = nav[(nav.index >= "2023-12-29") & (nav.index <= "2024-02-08")]
    # 2023~2026（与现役 AR4.7 实盘回测同口径对齐窗口）
    idx_2023 = nav.index[nav.index >= "2023-01-01"]
    p23 = nav.index.get_loc(idx_2023[0])
    s_23_26 = nav.iloc[max(0, p23 - 1):]

    return {
        "full_14_26": eval_nav_metrics(nav),
        "locked_14_21": eval_nav_metrics(s_lock),
        "vault_oos_22_26": eval_nav_metrics(s_oos),
        "oos_23_26_ar47_window": eval_nav_metrics(s_23_26),
        "stress_2024_microcap_crash": eval_nav_metrics(s_micro),
        "by_year": eval_by_year(nav),
    }


def _check_oos_liquidity(env: dict[str, Any], pre_cands: dict[str, dict[str, list[dict[str, Any]]]], weapon_key: str) -> dict[str, float]:
    amts, mvs = [], []
    dts = [d for d in sorted(pre_cands[weapon_key].keys()) if d >= "2022-01-01"][::10]
    for dt in dts:
        cands = pre_cands[weapon_key][dt][:4]
        g = env["by_date"].get(dt)
        if g is None or g.empty:
            continue
        s = g[g["code"].isin([x["code"] for x in cands])]
        amts.extend((s["amt_20d"] / 1e8).dropna().tolist())
        mvs.extend((s["circ_mv"] / 1e8).dropna().tolist())
    return {
        "med_amt_yi": round(float(np.median(amts)), 2) if amts else 0.0,
        "p10_amt_yi": round(float(np.percentile(amts, 10)), 2) if amts else 0.0,
        "med_mv_yi": round(float(np.median(mvs)), 1) if mvs else 0.0,
        "p10_mv_yi": round(float(np.percentile(mvs, 10)), 1) if mvs else 0.0,
    }


def main() -> int:
    t0 = time.time()
    print("=" * 100, flush=True)
    print("AR5.0 STAGE 4: 一次性解锁 2022-01-04 ~ 2026-11-27 盲测金库 (VAULT ONE-SHOT UNLOCK)", flush=True)
    print(f"开箱时间戳 (BJ): {datetime.now(BJ_TZ).strftime('%Y-%m-%d %H:%M:%S+08:00')}", flush=True)
    print("=" * 100, flush=True)

    # 1. 解锁构建 2013-01-01 ~ 2026-11-27 完整严格因果面板（PIT 违规硬断言 == 0）
    stock_df, mkt_df = build_or_load_ar50_panel(force_rebuild=True, unlock_token=VAULT_UNLOCK_TOKEN)
    env = build_sim_environment(stock_df, mkt_df, start_date="2014-01-02", end_date="2026-11-27")
    dates = env["dates"]
    print(f"[Vault Unlock] 全周期物理沙箱就绪: {dates[0]} ~ {dates[-1]} ({len(dates)} 交易日, {time.time()-t0:.1f}s)", flush=True)

    hs_nav = pd.Series(env["mkt_df"]["hs300_close"].astype(float).values / float(env["mkt_df"]["hs300_close"].iloc[0]), index=dates)
    eq_nav = pd.Series(env["mkt_df"]["eq_idx"].astype(float).values / float(env["mkt_df"]["eq_idx"].iloc[0]), index=dates)

    # 2. 预计算两套武器池候选（Core 零微盘大中盘池 vs Balanced/Alpha 双层漏斗池）
    w_core = {"A": select_core_a, "B": select_core_b, "C": select_core_c}
    w_v2 = {"A": select_weapon_a_quality_trend, "B": select_weapon_b_sector_momentum, "C": select_weapon_c_pullback_lowvol}

    t_pre = time.time()
    pre_core = precompute_weapon_candidates(env, w_core, top_k=15)
    pre_v2 = precompute_weapon_candidates(env, w_v2, top_k=15)
    print(f"[Vault Unlock] 冻结三方案每日候选预计算完成 ({time.time()-t_pre:.1f}s)", flush=True)

    liq_audit = {
        "Core_A_oos22_26": _check_oos_liquidity(env, pre_core, "A"),
        "Core_B_oos22_26": _check_oos_liquidity(env, pre_core, "B"),
        "V2_B_oos22_26": _check_oos_liquidity(env, pre_v2, "B"),
        "V2_C_oos22_26": _check_oos_liquidity(env, pre_v2, "C"),
    }
    print("\n=== 盲测期 (2022~2026) 持仓流动性与市值体检 ===", flush=True)
    for k, v in liq_audit.items():
        print(f"  {k:20s}: 日均成交中位数={v['med_amt_yi']:.2f}亿 (P10={v['p10_amt_yi']:.2f}亿), 流通市值中位数={v['med_mv_yi']:.1f}亿 (P10={v['p10_mv_yi']:.1f}亿)", flush=True)

    # 3. 严格按锁箱冻结规格定义三套方案 + B0 底座 + 2x 滑点压测
    cfg_b0 = AR50Config(off_stock_cap=0.0, neu_stock_cap=0.0)
    cfg_core = AR50Config(
        allocator_mode="equal",
        off_stock_cap=0.80,
        neu_stock_cap=0.25,
        max_slots_off=4,
        max_slots_neu=2,
        hard_stop_pct=-0.10,
        base_trail_pct=0.12,
        wide_trail_trigger=0.20,
        wide_trail_pct=0.14,
        dd_brake_enter=-0.08,
        dd_brake_deep=-0.13,
        dd_brake_recover=-0.04,
        dd_brake_mult=0.55,
        mkt_vol_target=24.0,
        enable_dd_brake=True,
    )
    cfg_balanced = AR50Config(
        allocator_mode="equal_b",
        off_stock_cap=1.00,
        neu_stock_cap=0.40,
        max_slots_off=4,
        max_slots_neu=2,
        hard_stop_pct=-0.11,
        base_trail_pct=0.13,
        wide_trail_trigger=0.25,
        wide_trail_pct=0.16,
        dd_brake_enter=-0.10,
        dd_brake_deep=-0.15,
        dd_brake_recover=-0.04,
        dd_brake_mult=0.65,
        mkt_vol_target=26.0,
        enable_dd_brake=True,
    )
    cfg_alpha = AR50Config(
        allocator_mode="equal_3b1a",
        breadth_off_enter=48.0,
        breadth_def_enter=30.0,
        off_stock_cap=1.00,
        neu_stock_cap=0.70,
        max_slots_off=4,
        max_slots_neu=3,
        neu_min_weapon_ret20=0.0,
        hard_stop_pct=-0.11,
        base_trail_pct=0.13,
        wide_trail_trigger=0.22,
        wide_trail_pct=0.15,
        dd_brake_enter=-0.15,
        dd_brake_deep=-0.22,
        dd_brake_recover=-0.07,
        dd_brake_mult=0.65,
        mkt_vol_target=32.0,
        enable_dd_brake=True,
    )

    dummy_sh_core = {k: pd.Series(1.0, index=dates) for k in w_core}
    dummy_sh_v2 = {k: pd.Series(1.0, index=dates) for k in w_v2}

    run_specs = [
        ("B0_纯跨资产防御ETF(0%个股)", w_v2, pre_v2, dummy_sh_v2, cfg_b0),
        ("方案1_AR5.0-Core(零微盘大中盘)_1x", w_core, pre_core, dummy_sh_core, cfg_core),
        ("方案1_AR5.0-Core(零微盘大中盘)_2x滑点", w_core, pre_core, dummy_sh_core, replace(cfg_core, cost_mult=2.0)),
        ("方案2_AR5.0-Balanced(1A2B1C)_1x", w_v2, pre_v2, dummy_sh_v2, cfg_balanced),
        ("方案2_AR5.0-Balanced(1A2B1C)_2x滑点", w_v2, pre_v2, dummy_sh_v2, replace(cfg_balanced, cost_mult=2.0)),
        ("方案3_AR5.0-Alpha(3B1A进取)_1x", w_v2, pre_v2, dummy_sh_v2, cfg_alpha),
        ("方案3_AR5.0-Alpha(3B1A进取)_2x滑点", w_v2, pre_v2, dummy_sh_v2, replace(cfg_alpha, cost_mult=2.0)),
        ("方案3_AR5.0-Alpha(3B1A进取)_3x滑点", w_v2, pre_v2, dummy_sh_v2, replace(cfg_alpha, cost_mult=3.0)),
    ]

    results: list[dict[str, Any]] = [
        {"name": "BENCH_沪深300", "perf": _eval_full_splits(hs_nav), "meta": {}},
        {"name": "BENCH_全市场等权", "perf": _eval_full_splits(eq_nav), "meta": {}},
    ]

    nav_table: dict[str, pd.Series] = {"BENCH_HS300": hs_nav, "BENCH_EQ": eq_nav}

    for name, w_sel, p_c, sh_m, cfg in run_specs:
        nav, meta = simulate_ar50_physical(env, w_sel, sh_m, cfg, precomputed_cands=p_c)
        results.append({"name": name, "perf": _eval_full_splits(nav), "meta": meta})
        nav_table[name] = nav

    # 4. 打印终极盲测核心对照表
    print("\n" + "=" * 116, flush=True)
    print("一、VAULT OOS 纯 5 年盲测成绩单 (2022-01-04 ~ 2026-11-27，全程零样本泄露)", flush=True)
    print("=" * 116, flush=True)
    h1 = f"{'方案':36s} | {'5年盲测':>8s} | {'盲测年化':>7s} | {'盲测回撤':>7s} | {'夏普':>5s} | {'卡玛':>5s} | {'24.1微盘灾':>9s} | {'23-26同口径':>9s} | {'13年累计':>9s}"
    print(h1, flush=True)
    print("-" * len(h1), flush=True)
    for r in results:
        o = r["perf"]["vault_oos_22_26"]
        mc = r["perf"]["stress_2024_microcap_crash"]
        w47 = r["perf"]["oos_23_26_ar47_window"]
        f13 = r["perf"]["full_14_26"]
        print(
            f"{r['name']:36s} | {o['cum_ret_pct']:+7.1f}% | {o['ann_ret_pct']:+6.1f}% | {o['max_dd_pct']:6.1f}% | {o['sharpe']:5.2f} | {o['calmar']:5.2f} | {mc['cum_ret_pct']:+8.1f}% | {w47['cum_ret_pct']:+8.1f}% | {f13['cum_ret_pct']:+8.1f}%",
            flush=True,
        )

    print("\n" + "=" * 116, flush=True)
    print("二、13 年全周期 (2014~2026) 汇总与锁箱复核 (2014~2021)", flush=True)
    print("=" * 116, flush=True)
    h2 = f"{'方案':36s} | {'锁箱14-21':>9s} | {'锁箱DD':>6s} | {'13年累计':>9s} | {'13年年化':>7s} | {'13年DD':>6s} | {'13年夏普':>7s} | {'13年卡玛':>7s} | {'总笔数':>5s}"
    print(h2, flush=True)
    print("-" * len(h2), flush=True)
    for r in results:
        lk = r["perf"]["locked_14_21"]
        f13 = r["perf"]["full_14_26"]
        trd = r["meta"].get("stock_trades", "-")
        print(
            f"{r['name']:36s} | {lk['cum_ret_pct']:+8.1f}% | {lk['max_dd_pct']:5.1f}% | {f13['cum_ret_pct']:+8.1f}% | {f13['ann_ret_pct']:+6.1f}% | {f13['max_dd_pct']:5.1f}% | {f13['sharpe']:7.2f} | {f13['calmar']:7.2f} | {str(trd):>5s}",
            flush=True,
        )

    print("\n" + "=" * 116, flush=True)
    print("三、盲测 5 年 (2022~2026) 逐年明细对比", flush=True)
    print("=" * 116, flush=True)
    for nm in (
        "BENCH_沪深300",
        "BENCH_全市场等权",
        "B0_纯跨资产防御ETF(0%个股)",
        "方案1_AR5.0-Core(零微盘大中盘)_1x",
        "方案2_AR5.0-Balanced(1A2B1C)_1x",
        "方案3_AR5.0-Alpha(3B1A进取)_1x",
        "方案3_AR5.0-Alpha(3B1A进取)_2x滑点",
    ):
        row = next(r for r in results if r["name"] == nm)
        by = row["perf"]["by_year"]
        oos_yrs = " | ".join(f"{y}:{by[y]['cum_ret_pct']:+6.1f}%(DD{by[y]['max_dd_pct']:.0f})" for y in ("2022", "2023", "2024", "2025", "2026") if y in by)
        print(f"  {nm:34s}: {oos_yrs}", flush=True)

    # 保存完整盲测报告与 13 年日度净值曲线
    nav_df = pd.DataFrame(nav_table)
    nav_df.index.name = "trade_date"
    nav_path = REPORT_DIR / "stage4_vault_oos_nav_2014_2026.parquet"
    nav_df.to_parquet(nav_path)

    out_p = REPORT_DIR / "stage4_vault_oos_final_report_2022_2026.json"
    out_p.write_text(
        json.dumps(
            {
                "schema": "ar50_vault_oos_verdict/1",
                "unlocked_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
                "full_period": f"{dates[0]} ~ {dates[-1]}",
                "vault_oos_period": "2022-01-04 ~ 2026-11-27",
                "elapsed_sec": round(time.time() - t0, 1),
                "oos_liquidity_audit": liq_audit,
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n[Stage 4 一次性盲测开箱完成] 报告: {out_p} | 净值: {nav_path} ({time.time()-t0:.1f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
