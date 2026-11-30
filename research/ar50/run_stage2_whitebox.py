# -*- coding: utf-8 -*-
"""AR5.0 Stage 2 纯白盒赛马实验与压测套件（严格锁箱 2014-01-02 ~ 2021-12-31，严禁读取 2022+）。

实验矩阵：
1. A / B / C 三武器独立影子净值与日收益相关矩阵（验证正交性）；
2. 核心对决：单武器（A / B / C） vs 静态等权 vs 内部影子赛马动态切换（核心命题：动态切换是否真打败单策略）；
3. 仓位与机制消融：进攻上限 80% vs 100%、震荡期结构仓 0% vs 35%、回撤降档保护器 ON vs OFF；
4. ±30% 核心参数高原测试（防针尖过拟合）；
5. 1x / 2x / 3x 滑点摩擦压力测试。
"""
from __future__ import annotations

import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

_REPO = str(Path(__file__).resolve().parents[2])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from research.ar50.panel_builder import AR50_ROOT, build_or_load_ar50_panel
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

REPORT_DIR = AR50_ROOT / "reports"
REPORT_DIR.mkdir(parents=True, exist_ok=True)


def _split_eval(nav: pd.Series) -> dict[str, Any]:
    s_is = nav[(nav.index >= "2014-01-02") & (nav.index <= "2019-12-31")]
    s_val = nav[(nav.index >= "2020-01-02") & (nav.index <= "2021-12-31")]
    return {
        "all_14_21": eval_nav_metrics(nav),
        "is_14_19": eval_nav_metrics(s_is),
        "val_20_21": eval_nav_metrics(s_val),
        "by_year": eval_by_year(nav),
    }


def main() -> int:
    t0 = time.time()
    # 严格锁箱：unlock_token=""，物理禁止加载 2022-01-01 之后数据
    stock_df, mkt_df = build_or_load_ar50_panel(force_rebuild=False, unlock_token="")
    assert str(stock_df["trade_date"].max()) <= "2021-12-31", "锁箱防污染断言失败！"
    assert str(mkt_df["trade_date"].max()) <= "2021-12-31", "锁箱防污染断言失败！"

    env = build_sim_environment(stock_df, mkt_df, start_date="2014-01-02", end_date="2021-12-31")
    dates = env["dates"]
    print(f"[Stage 2] 物理沙箱就绪: {dates[0]} ~ {dates[-1]} ({len(dates)} 交易日, {time.time()-t0:.1f}s)", flush=True)

    # 基准：沪深300 & 全市场等权 & 纯跨资产 ETF (0%个股)
    hs_nav = pd.Series(
        env["mkt_df"]["hs300_close"].astype(float).values / float(env["mkt_df"]["hs300_close"].iloc[0]),
        index=dates,
    )
    eq_nav = pd.Series(
        env["mkt_df"]["eq_idx"].astype(float).values / float(env["mkt_df"]["eq_idx"].iloc[0]),
        index=dates,
    )

    weapons = {
        "A": select_weapon_a_quality_trend,
        "B": select_weapon_b_sector_momentum,
        "C": select_weapon_c_pullback_lowvol,
    }

    # 1. 一次性预计算每日三武器候选并生成独立影子净值（1x 成本）
    t_pre = time.time()
    pre_cands = precompute_weapon_candidates(env, weapons, top_k=15)
    print(f"[Stage 2] 三武器每日候选预计算完成 ({time.time()-t_pre:.1f}s)", flush=True)

    base_cfg = AR50Config()
    shadow_1x: dict[str, pd.Series] = {}
    for wn, fn in weapons.items():
        shadow_1x[wn] = simulate_standalone_weapon_shadow(env, fn, weapon_name=wn, cfg=base_cfg, precomputed_cands=pre_cands[wn])

    # 正交性相关矩阵（按日超额收益相对全市场等权计算，剔除大盘 Beta 干扰）
    eq_r = eq_nav.pct_change().fillna(0.0)
    excess_df = pd.DataFrame({wn: shadow_1x[wn].pct_change().fillna(0.0) - eq_r for wn in weapons})
    corr_mat = excess_df.corr().round(3).to_dict()
    print("\n=== 1. 三武器独立影子净值 (2014~2021) & 去大盘超额相关性 ===", flush=True)
    for wn in weapons:
        m = _split_eval(shadow_1x[wn])
        print(
            f"  Shadow_{wn}: 8Y={m['all_14_21']['cum_ret_pct']:+7.1f}% (Ann {m['all_14_21']['ann_ret_pct']:+5.1f}%, DD {m['all_14_21']['max_dd_pct']:4.1f}%, Calmar {m['all_14_21']['calmar']:.2f})"
            f" | IS14-19={m['is_14_19']['cum_ret_pct']:+6.1f}% | Val20-21={m['val_20_21']['cum_ret_pct']:+6.1f}%",
            flush=True,
        )
    print("  Excess Corr:", corr_mat, flush=True)

    # 2. 核心实验矩阵（全面覆盖单武器、三核正交 S4/S5、动态赛马 M1~M4、参数高原与 2x/3x 滑点）
    experiments: list[tuple[str, AR50Config]] = [
        ("B0_纯跨资产防御ETF(0%个股)", replace(base_cfg, off_stock_cap=0.0, neu_stock_cap=0.0)),
        ("S1_单武器A(质优低波)_90%", replace(base_cfg, allocator_mode="single_A")),
        ("S2_单武器B(轻盘锁筹)_90%", replace(base_cfg, allocator_mode="single_B")),
        ("S3_单武器C(业绩PEAD)_90%", replace(base_cfg, allocator_mode="single_C")),
        ("S4_三核正交2A1B1C_85%_震荡35%", replace(base_cfg, allocator_mode="equal", off_stock_cap=0.85, neu_stock_cap=0.35)),
        ("S5_三核正交1A2B1C_85%_震荡35%", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.85, neu_stock_cap=0.35)),
        ("S5B_三核正交1A2B1C_95%_震荡40%", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.95, neu_stock_cap=0.40)),
        ("S5C_三核正交1A2B1C_85%_降档OFF", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.85, neu_stock_cap=0.35, enable_dd_brake=False)),
        ("M1_赛马动态ABC_85%_震荡35%_降档ON", replace(base_cfg, allocator_mode="race", off_stock_cap=0.85, neu_stock_cap=0.35, enable_dd_brake=True)),
        ("M2_赛马动态ABC_95%_震荡40%_降档ON", replace(base_cfg, allocator_mode="race", off_stock_cap=0.95, neu_stock_cap=0.40, enable_dd_brake=True)),
        ("M3_赛马动态ABC_95%_震荡0%_降档ON", replace(base_cfg, allocator_mode="race", off_stock_cap=0.95, neu_stock_cap=0.00, enable_dd_brake=True)),
        ("M4_赛马动态ABC_95%_震荡40%_降档OFF", replace(base_cfg, allocator_mode="race", off_stock_cap=0.95, neu_stock_cap=0.40, enable_dd_brake=False)),
        # 参数高原测试（±30% 核心参数扰动，围绕 S5 核心 -11%/-13% 黄金底座）
        ("P1_S5高原_止损-9%_追踪-11%", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.85, neu_stock_cap=0.35, hard_stop_pct=-0.09, base_trail_pct=0.11)),
        ("P2_S5高原_止损-13%_追踪-15%", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.85, neu_stock_cap=0.35, hard_stop_pct=-0.13, base_trail_pct=0.15)),
        ("P3_S5高原_波动锚20%", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.85, neu_stock_cap=0.35, mkt_vol_target=20.0)),
        ("P4_S5高原_波动锚30%", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.85, neu_stock_cap=0.35, mkt_vol_target=30.0)),
        ("P5_S5B_95%满血_波动锚26%", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.95, neu_stock_cap=0.40, mkt_vol_target=26.0)),
        ("P6_S5C_100%满血_波动锚26%", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=1.00, neu_stock_cap=0.40, mkt_vol_target=26.0)),
        # 滑点压测（2x / 3x）
        ("C2_S5_2x滑点压测", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.85, neu_stock_cap=0.35, cost_mult=2.0)),
        ("C3_S5_3x滑点压测", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.85, neu_stock_cap=0.35, cost_mult=3.0)),
        ("C4_S5B_2x滑点压测", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.95, neu_stock_cap=0.40, cost_mult=2.0)),
        ("C5_S5B_3x滑点压测", replace(base_cfg, allocator_mode="equal_b", off_stock_cap=0.95, neu_stock_cap=0.40, cost_mult=3.0)),
    ]

    results: list[dict[str, Any]] = [
        {"name": "BENCH_沪深300", "perf": _split_eval(hs_nav), "meta": {}},
        {"name": "BENCH_全市场等权", "perf": _split_eval(eq_nav), "meta": {}},
    ]

    print("\n=== 2. AR5.0 Stage 2 全量消融与压测对比 (2014~2021 锁箱) ===", flush=True)
    header = f"{'方案':34s} | {'8年累计':>8s} | {'年化':>6s} | {'回撤':>5s} | {'夏普':>4s} | {'卡玛':>4s} | {'IS14-19':>7s} | {'Val20-21':>8s} | {'笔数':>4s}"
    print(header, flush=True)
    print("-" * len(header), flush=True)

    for b_row in results:
        a = b_row["perf"]["all_14_21"]
        is_m = b_row["perf"]["is_14_19"]
        v_m = b_row["perf"]["val_20_21"]
        print(
            f"{b_row['name']:34s} | {a['cum_ret_pct']:+7.1f}% | {a['ann_ret_pct']:+5.1f}% | {a['max_dd_pct']:4.1f}% | {a['sharpe']:4.2f} | {a['calmar']:4.2f} | {is_m['cum_ret_pct']:+6.1f}% | {v_m['cum_ret_pct']:+7.1f}% |    -",
            flush=True,
        )

    for name, c in experiments:
        # 滑点压测时同步使用对应滑点下的影子净值，避免影子成本失真
        if c.cost_mult != 1.0:
            sh_use = {wn: simulate_standalone_weapon_shadow(env, fn, weapon_name=wn, cfg=c, precomputed_cands=pre_cands[wn]) for wn, fn in weapons.items()}
        else:
            sh_use = shadow_1x
        nav, meta = simulate_ar50_physical(env, weapons, sh_use, c, precomputed_cands=pre_cands)
        perf = _split_eval(nav)
        results.append({"name": name, "perf": perf, "meta": meta})
        a = perf["all_14_21"]
        is_m = perf["is_14_19"]
        v_m = perf["val_20_21"]
        print(
            f"{name:34s} | {a['cum_ret_pct']:+7.1f}% | {a['ann_ret_pct']:+5.1f}% | {a['max_dd_pct']:4.1f}% | {a['sharpe']:4.2f} | {a['calmar']:4.2f} | {is_m['cum_ret_pct']:+6.1f}% | {v_m['cum_ret_pct']:+7.1f}% | {meta['stock_trades']:4d}",
            flush=True,
        )

    # 输出核心主力方案逐年表现
    print("\n=== 3. 核心主力方案逐年表现 (2014~2021) ===", flush=True)
    for target_nm in ("S5_三核正交1A2B1C_85%_震荡35%", "S5B_三核正交1A2B1C_95%_震荡40%", "P5_S5B_95%满血_波动锚26%", "P6_S5C_100%满血_波动锚26%", "M1_赛马动态ABC_85%_震荡35%_降档ON", "BENCH_沪深300"):
        row = next(r for r in results if r["name"] == target_nm)
        yrs_txt = " | ".join(f"{y}:{m['cum_ret_pct']:+5.1f}%(DD{m['max_dd_pct']:.0f})" for y, m in row["perf"]["by_year"].items())
        print(f"  {target_nm:34s}: {yrs_txt}", flush=True)
        if row["meta"].get("weapon_trades"):
            print(f"    -> weapon_trades={row['meta']['weapon_trades']}, dd_brake_days={row['meta']['dd_brake_days']}, regimes={row['meta']['regime_days']}", flush=True)

    out_p = REPORT_DIR / "stage2_whitebox_results_2014_2021.json"
    out_p.write_text(
        json.dumps(
            {
                "period": "2014-01-02 ~ 2021-12-31 (VAULT 2022-2026 LOCKED)",
                "elapsed_sec": round(time.time() - t0, 1),
                "shadow_excess_corr": corr_mat,
                "shadow_metrics": {wn: _split_eval(shadow_1x[wn]) for wn in weapons},
                "experiments": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n[Stage 2 完成] 报告已保存: {out_p} ({time.time()-t0:.1f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
