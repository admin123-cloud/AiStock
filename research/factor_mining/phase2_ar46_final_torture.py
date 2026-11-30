# -*- coding: utf-8 -*-
"""Phase 2 完整物理单账户终审与拷打测试：
1. 100% Purged Expanding Walk-Forward（2022~2026 5年全盲测 / 2024~2026 3年外推 / 2026熊市OOS）对比；
2. 进攻腿 8 套异构多目标模型消融 + 参数高原扫描（alpha = 0.30 ~ 1.00）；
3. 冰点 30m 腿纯透明白盒精炼（零黑盒：对比扣非含金量、动态估值EP、30m聪明钱、日内IBS、行业广度）；
4. 双核冠军组合的 `1x / 2x / 3x` 真实交易滑点压力测试 + 去 Top1/Top2/Top3 极值幸存者测试 + 2020~2026 逐年分解。
"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from typing import Any

import numpy as np
import pandas as pd

from research.factor_mining.ar46_physical_gate import (
    _calc_trade_stats,
    _cap_ar45,
    _slice_nav_dates,
    build_panic_sleeve_with_selector,
    load_or_build_ar46_7yr_env,
    make_augmented_ab_selector,
    simulate_ar46_physical_with_trades,
    summarize_legs_split,
    summarize_nav_phase1,
)
import audit_ar46_7year_2020_2026 as sim_mod
from research.factor_mining.ch_data_loader import CACHE_DIR, REPORT_DIR
from research.factor_mining.phase2_features import (
    PHASE2_FACTOR_META,
    build_or_load_phase2_factor_panel,
)
from research.factor_mining.phase2_walkforward_models import run_purged_walkforward_suite


@contextmanager
def _cost_multiplier(mult: float):
    """安全临时放大仿真引擎交易摩擦成本（1x/2x/3x 滑点压力测试，绝不修改源码文件）。"""
    orig_buy = sim_mod.BUY_COST
    orig_sell = sim_mod.SELL_COST
    orig_etf = sim_mod.ETF_ONE_WAY_COST
    try:
        sim_mod.BUY_COST = orig_buy * mult
        sim_mod.SELL_COST = orig_sell * mult
        sim_mod.ETF_ONE_WAY_COST = orig_etf * mult
        yield
    finally:
        sim_mod.BUY_COST = orig_buy
        sim_mod.SELL_COST = orig_sell
        sim_mod.ETF_ONE_WAY_COST = orig_etf


def _eval_full_audit(
    env: dict[str, Any],
    by_date_pit: dict[str, pd.DataFrame],
    name: str,
    off_sel,
    pan_sel,
    cost_mult: float = 1.0,
) -> dict[str, Any]:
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

    with _cost_multiplier(cost_mult):
        smap, camps = build_panic_sleeve_with_selector(env["cache_7yr"], dates, breadth_map, by_date_pit, pan_sel)
        nav, meta = simulate_ar46_physical_with_trades(
            env["day_df"],
            sig_map,
            env["px_lookup"],
            env["div_lookup"],
            env["piv_o"],
            env["piv_c"],
            env["code_to_class"],
            name=name,
            stock_cap_fn=_cap_ar45,
            precomputed_off_buys=pre_off,
            panic_ab_sleeve_map=smap,
            panic_ab_weight=0.50,
        )

    exec_set = {x["t0"] for x in meta["executed_entries"]}
    legs = summarize_legs_split(meta["off_trades"], camps, exec_set)
    perf = summarize_nav_phase1(nav)
    # 关键新增：2022~2026 5年 100% Purged 纯样本外绩效，及 2024~2026 3年纯样本外绩效
    perf["wf_oos_5yr_22_26"] = _slice_nav_dates(nav, "2022-01-04", "2026-11-26")
    perf["oos_3yr_24_26"] = _slice_nav_dates(nav, "2024-01-02", "2026-11-26")

    # 仅统计 2022~2026 样本外交易与全期去 Top1/2/3
    off_all = [t["net_ret_pct"] for t in meta["off_trades"]]
    off_sorted = sorted(off_all, reverse=True)
    ex1 = _calc_trade_stats(off_sorted[1:]) if len(off_sorted) > 1 else _calc_trade_stats([])
    ex2 = _calc_trade_stats(off_sorted[2:]) if len(off_sorted) > 2 else _calc_trade_stats([])
    ex3 = _calc_trade_stats(off_sorted[3:]) if len(off_sorted) > 3 else _calc_trade_stats([])

    off_wf5 = [t["net_ret_pct"] for t in meta["off_trades"] if str(t.get("entry_date", "")) >= "2022-01-01"]
    wf5_sorted = sorted(off_wf5, reverse=True)
    wf5_stats = _calc_trade_stats(off_wf5)
    wf5_ex1 = _calc_trade_stats(wf5_sorted[1:]) if len(wf5_sorted) > 1 else _calc_trade_stats([])

    exec_camps = [c for c in camps if c["t0"] in exec_set]
    camp_rets = sorted([c["camp_ret_pct"] for c in exec_camps], reverse=True)
    camp_ex1 = _calc_trade_stats(camp_rets[1:]) if len(camp_rets) > 1 else _calc_trade_stats([])
    worst_camp = min(exec_camps, key=lambda c: c["camp_ret_pct"])["camp_ret_pct"] if exec_camps else 0.0

    # 最大连亏笔数与平均持有交易日估算
    max_consec_loss = 0
    cur_l = 0
    for r in off_all:
        if r < 0:
            cur_l += 1
            max_consec_loss = max(max_consec_loss, cur_l)
        else:
            cur_l = 0

    return {
        "name": name,
        "cost_mult": cost_mult,
        "perf": perf,
        "legs": legs,
        "off_n": len(off_all),
        "off_ex_top1": ex1,
        "off_ex_top2": ex2,
        "off_ex_top3": ex3,
        "off_wf5": wf5_stats,
        "off_wf5_ex1": wf5_ex1,
        "panic_ex_top1": camp_ex1,
        "panic_worst_camp_pct": worst_camp,
        "max_consec_loss": max_consec_loss,
    }


def _row_from_res(res: dict[str, Any]) -> dict[str, Any]:
    p = res["perf"]
    f7 = p["full_7yr"]
    wf5 = p["wf_oos_5yr_22_26"]
    o3 = p["oos_3yr_24_26"]
    lg = res["legs"]["full_7yr"]
    return {
        "方案": res["name"],
        "滑点": f"{res['cost_mult']:.0f}x",
        "7Y%": f7["cum_ret_pct"],
        "7Y年化%": f7["ann_ret_pct"],
        "7Y_DD%": f7["max_dd_pct"],
        "7Y_Cal": f7["calmar"],
        "7Y_Sh": f7["sharpe"],
        "WF5年(22-26)%": wf5["cum_ret_pct"],
        "WF5_DD%": wf5["max_dd_pct"],
        "WF5_Cal": wf5["calmar"],
        "OOS3年(24-26)%": o3["cum_ret_pct"],
        "Val(24-25)%": p["val_2024_2025"]["cum_ret_pct"],
        "OOS26熊%": p["oos_2026_bear"]["cum_ret_pct"],
        "攻笔数": res["off_n"],
        "攻PF": lg["off_leg"]["pf"],
        "攻去1_PF": res["off_ex_top1"]["pf"],
        "攻去2_PF": res["off_ex_top2"]["pf"],
        "攻WF5_PF": res["off_wf5"]["pf"],
        "冰PF": lg["panic_camp"]["pf"],
        "冰去1_PF": res["panic_ex_top1"]["pf"],
        "冰最差战%": res["panic_worst_camp_pct"],
        "最大连亏": res["max_consec_loss"],
    }


def main() -> None:
    t0 = time.time()
    fac2 = build_or_load_phase2_factor_panel()
    preds_wf = run_purged_walkforward_suite()
    env = load_or_build_ar46_7yr_env()

    # 合并全部 Phase 2 因子 + Walk-Forward 预测至 AR4.6 pit_df
    pit_df = env["pit_df"].copy()
    existing_cols = set(pit_df.columns)
    needed_facs = [
        c for c in ["pit_roe", "corr_pv_5d", "corr_pv_10d", "vol_of_vol_20d", *PHASE2_FACTOR_META.keys()]
        if c not in existing_cols and c in fac2.columns
    ]
    pit_m = pit_df.merge(
        fac2[["code", "trade_date", *needed_facs]].rename(columns={"trade_date": "trade_date_str"}),
        on=["code", "trade_date_str"],
        how="left",
    )
    pred_cols = [c for c in preds_wf.columns if c not in ("code", "trade_date")]
    pit_m = pit_m.merge(
        preds_wf.rename(columns={"trade_date": "trade_date_str"}),
        on=["code", "trade_date_str"],
        how="left",
    )
    by_date_pit = {dt: g for dt, g in pit_m.groupby("trade_date_str", sort=False)}
    base_off = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None)
    base_pan = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8)

    # =========================================================================
    # Part 1: 进攻腿 100% Purged Expanding Walk-Forward 8 模型正面决战
    # =========================================================================
    print("\n================ [Part 1] 进攻腿 100% Purged Walk-Forward 模型决战 ================", flush=True)
    off_cases: list[tuple[str, Any, Any]] = [
        ("P2_00_AR4.6_现役冠军基线", base_off, base_pan),
        ("P2_01_进攻_Base60_WF扩窗(a=0.60)", make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_base60_mse", 1.0, 0.60)]), base_pan),
        ("P2_02_进攻_V2全91_WF扩窗MSE(a=0.60)", make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_v2_mse", 1.0, 0.60)]), base_pan),
        ("P2_03_进攻_V2全91_WF扩窗Huber(a=0.60)", make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_v2_huber", 1.0, 0.60)]), base_pan),
        ("P2_04_进攻_V2全91_WF扩窗LambdaRank(a=0.60)", make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_v2_ranker", 1.0, 0.60)]), base_pan),
        ("P2_05_进攻_V2全91_WF扩窗Calmar(a=0.60)", make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_v2_calmar", 1.0, 0.60)]), base_pan),
        ("P2_06_进攻_V2全91_WF绩优聚焦(a=0.60)", make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_v2_fund_focus", 1.0, 0.60)]), base_pan),
        ("P2_07_进攻_V2全91_WF四维异构集成(a=0.60)", make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_v2_super_ens", 1.0, 0.60)]), base_pan),
        ("P2_08_进攻_V2全91_WF三回归集成(a=0.60)", make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_v2_reg3_ens", 1.0, 0.60)]), base_pan),
        ("P2_09_进攻_V2全91_Purged静态20-23(a=0.60)", make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("is_v2_purged_static", 1.0, 0.60)]), base_pan),
    ]

    all_details: list[dict[str, Any]] = []
    all_rows: list[dict[str, Any]] = []

    def _run_and_log(cases: list[tuple[str, Any, Any]], cost_mult: float = 1.0) -> list[dict[str, Any]]:
        res_list = []
        for nm, off_s, pan_s in cases:
            res = _eval_full_audit(env, by_date_pit, nm, off_s, pan_s, cost_mult=cost_mult)
            row = _row_from_res(res)
            all_details.append(res)
            all_rows.append(row)
            res_list.append(res)
            print(
                f"  {nm:44s} | 7Y={row['7Y%']:+6.1f}% DD={row['7Y_DD%']:5.2f}% Cal={row['7Y_Cal']:4.2f} | "
                f"WF5年={row['WF5年(22-26)%']:+6.1f}%(DD={row['WF5_DD%']:4.1f}%,Cal={row['WF5_Cal']:4.2f}) | "
                f"OOS3年={row['OOS3年(24-26)%']:+6.1f}% OOS26={row['OOS26熊%']:+5.1f}% | "
                f"攻PF={row['攻PF']:.2f}(去1:{row['攻去1_PF']:.2f}) 冰PF={row['冰PF']:.2f}(去1:{row['冰去1_PF']:.2f})",
                flush=True,
            )
        return res_list

    off_results = _run_and_log(off_cases)

    # 选出 WF5年(22-26) Calmar 与 收益综合最优的 2 个 Purged WF 进攻模型进入高原与双核测试
    wf_only = [r for r in off_results if "_WF" in r["name"]]
    wf_only.sort(key=lambda r: (r["perf"]["wf_oos_5yr_22_26"]["calmar"], r["perf"]["wf_oos_5yr_22_26"]["cum_ret_pct"]), reverse=True)
    name_to_col = {
        "P2_01_进攻_Base60_WF扩窗(a=0.60)": "wf_base60_mse",
        "P2_02_进攻_V2全91_WF扩窗MSE(a=0.60)": "wf_v2_mse",
        "P2_03_进攻_V2全91_WF扩窗Huber(a=0.60)": "wf_v2_huber",
        "P2_04_进攻_V2全91_WF扩窗LambdaRank(a=0.60)": "wf_v2_ranker",
        "P2_05_进攻_V2全91_WF扩窗Calmar(a=0.60)": "wf_v2_calmar",
        "P2_06_进攻_V2全91_WF绩优聚焦(a=0.60)": "wf_v2_fund_focus",
        "P2_07_进攻_V2全91_WF四维异构集成(a=0.60)": "wf_v2_super_ens",
        "P2_08_进攻_V2全91_WF三回归集成(a=0.60)": "wf_v2_reg3_ens",
    }
    best_wf_col = name_to_col[wf_only[0]["name"]]
    second_wf_col = name_to_col[wf_only[1]["name"]]
    print(f"\n>>> Part 1 Purged WF 前两名胜出: #1={best_wf_col} | #2={second_wf_col}", flush=True)

    # =========================================================================
    # Part 2: 胜出 Purged WF 进攻模型参数高原扫描 (alpha = 0.30 ~ 1.00)
    # =========================================================================
    print(f"\n================ [Part 2] {best_wf_col} 参数高原扫描 ================", flush=True)
    plat_cases = [
        (
            f"P2_高原_{best_wf_col}(a={a:.2f})",
            make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[(best_wf_col, 1.0, a)]),
            base_pan,
        )
        for a in (0.30, 0.45, 0.55, 0.65, 0.80, 1.00)
    ]
    _run_and_log(plat_cases)

    # =========================================================================
    # Part 3: 冰点 30m 纯透明白盒因子精炼（配基线进攻，彻底隔离验证）
    # =========================================================================
    print("\n================ [Part 3] 冰点 30m 纯白盒因子精炼消融 ================", flush=True)
    panic_wb_defs: list[tuple[str, list[tuple[str, float, float]]]] = [
        ("P1冠军_ROE+短负量价", [("pit_roe", 1.0, 0.30), ("corr_pv_5d", -1.0, 0.25)]),
        ("WB1_+扣非含金量", [("pit_roe", 1.0, 0.25), ("corr_pv_5d", -1.0, 0.25), ("pit_deduct_ratio", 1.0, 0.20)]),
        ("WB2_+动态盈利EP", [("pit_roe", 1.0, 0.25), ("corr_pv_5d", -1.0, 0.25), ("pit_ep_ann", 1.0, 0.20)]),
        ("WB3_+30m聪明钱", [("pit_roe", 1.0, 0.25), ("corr_pv_5d", -1.0, 0.25), ("smart_money_10d", -1.0, 0.20)]),
        ("WB4_+日内IBS承接", [("pit_roe", 1.0, 0.25), ("corr_pv_5d", -1.0, 0.25), ("intra_ibs_5d", 1.0, 0.20)]),
        ("WB5_+行业抗跌广度", [("pit_roe", 1.0, 0.25), ("corr_pv_5d", -1.0, 0.25), ("ind_breadth_ma20", 1.0, 0.20)]),
        ("WB6_ROE+扣非+EP三基本面", [("pit_roe", 1.0, 0.25), ("pit_deduct_ratio", 1.0, 0.20), ("pit_ep_ann", 1.0, 0.20)]),
        ("WB7_ROE+短量价+扣非+EP", [("pit_roe", 1.0, 0.20), ("corr_pv_5d", -1.0, 0.25), ("pit_deduct_ratio", 1.0, 0.15), ("pit_ep_ann", 1.0, 0.15)]),
    ]
    pan_cases = [
        (f"P2_冰点白盒_{nm}", base_off, make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=terms))
        for nm, terms in panic_wb_defs
    ]
    pan_results = _run_and_log(pan_cases)

    # 选出冰点去Top1 PF 与 20-22/23-26 综合最稳健的冰点白盒
    pan_scored = sorted(
        zip(panic_wb_defs, pan_results),
        key=lambda x: (x[1]["panic_ex_top1"]["pf"], x[1]["legs"]["full_7yr"]["panic_camp"]["pf"]),
        reverse=True,
    )
    best_pan_nm, best_pan_terms = pan_scored[0][0]
    p1_pan_terms = panic_wb_defs[0][1]
    print(f"\n>>> Part 3 冰点白盒冠军: {best_pan_nm}", flush=True)

    # =========================================================================
    # Part 4: 双核协同冠军组合 + 1x / 2x / 3x 真实滑点压力测试
    # =========================================================================
    print("\n================ [Part 4] 双核协同组合 + 1x/2x/3x 滑点压力测试 ================", flush=True)
    dual_specs: list[tuple[str, Any, Any]] = [
        ("FINAL_00_AR4.6_现役冠军基线", base_off, base_pan),
        (
            f"FINAL_01_双核_{best_wf_col}(0.60)+P1冰点白盒",
            make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[(best_wf_col, 1.0, 0.60)]),
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=p1_pan_terms),
        ),
        (
            f"FINAL_02_双核_{best_wf_col}(0.60)+{best_pan_nm}",
            make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[(best_wf_col, 1.0, 0.60)]),
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=best_pan_terms),
        ),
        (
            f"FINAL_03_双核_{second_wf_col}(0.60)+{best_pan_nm}",
            make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[(second_wf_col, 1.0, 0.60)]),
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=best_pan_terms),
        ),
        (
            f"FINAL_04_双核_WF四维集成(0.60)+{best_pan_nm}",
            make_augmented_ab_selector(f3a_dd_min=-20.0, score_terms=[("wf_v2_super_ens", 1.0, 0.60)]),
            make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8, score_terms=best_pan_terms),
        ),
    ]

    stress_rows: list[dict[str, Any]] = []
    for mult in (1.0, 2.0, 3.0):
        print(f"\n--- 滑点压力倍率: {mult:.0f}x (BUY={sim_mod.BUY_COST*mult*10000:.1f}bp / SELL={sim_mod.SELL_COST*mult*10000:.1f}bp) ---", flush=True)
        for nm, off_s, pan_s in dual_specs:
            res = _eval_full_audit(env, by_date_pit, f"{nm}[{mult:.0f}x]", off_s, pan_s, cost_mult=mult)
            row = _row_from_res(res)
            stress_rows.append(row)
            if mult == 1.0:
                all_details.append(res)
                all_rows.append(row)
            print(
                f"  {row['方案']:52s} | 7Y={row['7Y%']:+6.1f}% DD={row['7Y_DD%']:5.2f}% Cal={row['7Y_Cal']:4.2f} | "
                f"WF5年={row['WF5年(22-26)%']:+6.1f}%(DD={row['WF5_DD%']:4.1f}%,Cal={row['WF5_Cal']:4.2f}) | "
                f"OOS26={row['OOS26熊%']:+5.1f}% | 攻PF={row['攻PF']:.2f}(去1:{row['攻去1_PF']:.2f},去2:{row['攻去2_PF']:.2f}) "
                f"冰PF={row['冰PF']:.2f}(去1:{row['冰去1_PF']:.2f})",
                flush=True,
            )

    # 输出逐年对比（基线 vs FINAL 方案）
    print("\n================ [Part 5] 2020~2026 逐年收益/回撤分解 (1x 成本) ================", flush=True)
    for res in all_details:
        if res["name"].startswith("FINAL_") and res["cost_mult"] == 1.0:
            by = res["perf"]["by_year"]
            yr_str = " | ".join(f"{yr}:{by[yr]['cum_ret_pct']:+5.1f}%(DD{by[yr]['max_dd_pct']:4.1f}%)" for yr in sorted(by.keys()))
            print(f"  {res['name']:50s}\n    {yr_str}", flush=True)
            print(
                f"    去Top3攻PF={res['off_ex_top3']['pf']:.2f} | WF5年攻PF={res['off_wf5']['pf']:.2f}(去1:{res['off_wf5_ex1']['pf']:.2f}) | "
                f"冰20-22 PF={res['legs']['oos_2020_2022']['panic_camp']['pf']:.2f} | "
                f"冰23-26 PF={res['legs']['recent_2023_2026']['panic_camp']['pf']:.2f} | 最大连亏={res['max_consec_loss']}",
                flush=True,
            )

    pd.DataFrame(all_rows).to_csv(REPORT_DIR / "phase2_ar46_walkforward_ablation.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(stress_rows).to_csv(REPORT_DIR / "phase2_ar46_slippage_stress.csv", index=False, encoding="utf-8-sig")
    (REPORT_DIR / "phase2_ar46_walkforward_details.json").write_text(
        json.dumps(all_details, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\nPhase 2 物理单账户终审全部完成 ({time.time()-t0:.1f}s) -> {REPORT_DIR}", flush=True)


if __name__ == "__main__":
    main()
