# -*- coding: utf-8 -*-
"""AR5.0 高收益进取版消融与压测套件（严格锁箱 2014-01-02 ~ 2021-12-31，严禁读取 2022+）。

目标：在 Owner 授权放宽最大回撤预算至 25%~30% 的前提下，释放纯白盒高弹性多核引擎的复利潜力，
同时严格通过 ±30% 参数高原、2x/3x 地狱滑点与更高流动性门槛（>=4000万）反幻觉验真。
"""
from __future__ import annotations

import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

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


def select_weapon_b_liq40m(df: pd.DataFrame) -> pd.DataFrame:
    """高流动性压测版武器 B（强制 20日日均成交额 >= 4000万，验证非僵尸小票幻觉）。"""
    sub = select_weapon_b_sector_momentum(df)
    if sub.empty:
        return sub
    return sub[sub["amt_20d"] >= 40_000_000.0]


def main() -> int:
    t0 = time.time()
    stock_df, mkt_df = build_or_load_ar50_panel(force_rebuild=False, unlock_token="")
    assert str(stock_df["trade_date"].max()) <= "2021-12-31", "锁箱防污染断言失败！"

    env = build_sim_environment(stock_df, mkt_df, start_date="2014-01-02", end_date="2021-12-31")
    dates = env["dates"]
    hs_nav = pd.Series(env["mkt_df"]["hs300_close"].astype(float).values / float(env["mkt_df"]["hs300_close"].iloc[0]), index=dates)
    eq_nav = pd.Series(env["mkt_df"]["eq_idx"].astype(float).values / float(env["mkt_df"]["eq_idx"].iloc[0]), index=dates)

    weapons = {
        "A": select_weapon_a_quality_trend,
        "B": select_weapon_b_sector_momentum,
        "C": select_weapon_c_pullback_lowvol,
    }
    pre_cands = precompute_weapon_candidates(env, weapons, top_k=15)

    # 进取版基准配置：进攻100%、震荡70%(3槽)、单票-9%/-11%(适配轻盘快节奏)、深回撤气囊(-15%->0.65x / -22%->0.35x)、波动锚32%
    agg_base = AR50Config(
        breadth_off_enter=48.0,
        breadth_def_enter=30.0,
        off_stock_cap=1.00,
        neu_stock_cap=0.70,
        max_slots_off=4,
        max_slots_neu=3,
        neu_min_weapon_ret20=0.0,
        hard_stop_pct=-0.09,
        base_trail_pct=0.11,
        wide_trail_trigger=0.22,
        wide_trail_pct=0.15,
        dd_brake_enter=-0.15,
        dd_brake_deep=-0.22,
        dd_brake_recover=-0.07,
        dd_brake_mult=0.65,
        mkt_vol_target=32.0,
        enable_dd_brake=True,
    )

    sh_cache: dict[tuple[float, float, float], dict[str, pd.Series]] = {}

    def _get_sh(cfg: AR50Config) -> dict[str, pd.Series]:
        key = (cfg.cost_mult, cfg.hard_stop_pct, cfg.base_trail_pct)
        if key not in sh_cache:
            sh_cache[key] = {
                wn: simulate_standalone_weapon_shadow(env, fn, weapon_name=wn, cfg=cfg, precomputed_cands=pre_cands[wn])
                for wn, fn in weapons.items()
            }
        return sh_cache[key]

    experiments: list[tuple[str, AR50Config]] = [
        # 1. 核心进取架构横向对决
        ("G1_三核1A2B1C_进100_震70_气囊ON", replace(agg_base, allocator_mode="equal_b")),
        ("G2_双核3B1A_进100_震70_气囊ON", replace(agg_base, allocator_mode="equal_3b1a")),
        ("G3_纯主攻4B_进100_震70_气囊ON", replace(agg_base, allocator_mode="single_B")),
        ("G4_动态赛马ABC_进100_震70_气囊ON", replace(agg_base, allocator_mode="race", race_window=45)),
        ("G1B_三核1A2B1C_进100_震70_气囊OFF", replace(agg_base, allocator_mode="equal_b", enable_dd_brake=False)),
        ("G2B_双核3B1A_进100_震70_气囊OFF", replace(agg_base, allocator_mode="equal_3b1a", enable_dd_brake=False)),
        ("G3B_纯主攻4B_进100_震70_气囊OFF", replace(agg_base, allocator_mode="single_B", enable_dd_brake=False)),
        # 2. 止损与震荡仓位高原体检（围绕 G2 3B1A & G1 1A2B1C）
        ("P1_G2高原_止损-8%_追踪-10%", replace(agg_base, allocator_mode="equal_3b1a", hard_stop_pct=-0.08, base_trail_pct=0.10)),
        ("P2_G2高原_止损-11%_追踪-13%", replace(agg_base, allocator_mode="equal_3b1a", hard_stop_pct=-0.11, base_trail_pct=0.13)),
        ("P3_G2高原_震荡50%_2槽", replace(agg_base, allocator_mode="equal_3b1a", neu_stock_cap=0.50, max_slots_neu=2)),
        ("P4_G2高原_震荡90%_4槽", replace(agg_base, allocator_mode="equal_3b1a", neu_stock_cap=0.90, max_slots_neu=4)),
        ("P5_G1高原_止损-11%_追踪-13%", replace(agg_base, allocator_mode="equal_b", hard_stop_pct=-0.11, base_trail_pct=0.13)),
        ("P6_G3高原_止损-11%_追踪-13%", replace(agg_base, allocator_mode="single_B", hard_stop_pct=-0.11, base_trail_pct=0.13)),
        # 3. 2x / 3x 地狱滑点压测
        ("C2_G2(3B1A)_2x滑点压测", replace(agg_base, allocator_mode="equal_3b1a", cost_mult=2.0)),
        ("C3_G2(3B1A)_3x滑点压测", replace(agg_base, allocator_mode="equal_3b1a", cost_mult=3.0)),
        ("C4_G1(1A2B1C)_2x滑点压测", replace(agg_base, allocator_mode="equal_b", cost_mult=2.0)),
        ("C5_G3(4B)_2x滑点压测", replace(agg_base, allocator_mode="single_B", cost_mult=2.0)),
        ("C6_G3(4B)_3x滑点压测", replace(agg_base, allocator_mode="single_B", cost_mult=3.0)),
    ]

    print("\n=== AR5.0 高收益进取版全量消融与压测 (2014~2021 锁箱) ===", flush=True)
    header = f"{'方案':34s} | {'8年累计':>8s} | {'年化':>6s} | {'回撤':>5s} | {'夏普':>4s} | {'卡玛':>4s} | {'IS14-19':>7s} | {'Val20-21':>8s} | {'笔数':>4s}"
    print(header, flush=True)
    print("-" * len(header), flush=True)

    results: list[dict[str, Any]] = [
        {"name": "BENCH_沪深300", "perf": _split_eval(hs_nav), "meta": {}},
        {"name": "BENCH_全市场等权", "perf": _split_eval(eq_nav), "meta": {}},
    ]
    for b_row in results:
        a, is_m, v_m = b_row["perf"]["all_14_21"], b_row["perf"]["is_14_19"], b_row["perf"]["val_20_21"]
        print(f"{b_row['name']:34s} | {a['cum_ret_pct']:+7.1f}% | {a['ann_ret_pct']:+5.1f}% | {a['max_dd_pct']:4.1f}% | {a['sharpe']:4.2f} | {a['calmar']:4.2f} | {is_m['cum_ret_pct']:+6.1f}% | {v_m['cum_ret_pct']:+7.1f}% |    -", flush=True)

    for name, c in experiments:
        sh = _get_sh(c)
        nav, meta = simulate_ar50_physical(env, weapons, sh, c, precomputed_cands=pre_cands)
        perf = _split_eval(nav)
        results.append({"name": name, "perf": perf, "meta": meta})
        a, is_m, v_m = perf["all_14_21"], perf["is_14_19"], perf["val_20_21"]
        print(
            f"{name:34s} | {a['cum_ret_pct']:+7.1f}% | {a['ann_ret_pct']:+5.1f}% | {a['max_dd_pct']:4.1f}% | {a['sharpe']:4.2f} | {a['calmar']:4.2f} | {is_m['cum_ret_pct']:+6.1f}% | {v_m['cum_ret_pct']:+7.1f}% | {meta['stock_trades']:4d}",
            flush=True,
        )

    # 4. 额外高流动性门槛（>=4000万）防僵尸股幻觉压测
    w_liq = {"A": select_weapon_a_quality_trend, "B": select_weapon_b_liq40m, "C": select_weapon_c_pullback_lowvol}
    pre_liq = precompute_weapon_candidates(env, w_liq, top_k=15)
    sh_liq = {wn: simulate_standalone_weapon_shadow(env, fn, weapon_name=wn, cfg=agg_base, precomputed_cands=pre_liq[wn]) for wn, fn in w_liq.items()}
    for nm_l, mode_l in (("LIQ40M_G2(3B1A)_日均>=4000万", "equal_3b1a"), ("LIQ40M_G3(4B)_日均>=4000万", "single_B")):
        c_l = replace(agg_base, allocator_mode=mode_l)
        nav_l, meta_l = simulate_ar50_physical(env, w_liq, sh_liq, c_l, precomputed_cands=pre_liq)
        perf_l = _split_eval(nav_l)
        results.append({"name": nm_l, "perf": perf_l, "meta": meta_l})
        a, is_m, v_m = perf_l["all_14_21"], perf_l["is_14_19"], perf_l["val_20_21"]
        print(
            f"{nm_l:34s} | {a['cum_ret_pct']:+7.1f}% | {a['ann_ret_pct']:+5.1f}% | {a['max_dd_pct']:4.1f}% | {a['sharpe']:4.2f} | {a['calmar']:4.2f} | {is_m['cum_ret_pct']:+6.1f}% | {v_m['cum_ret_pct']:+7.1f}% | {meta_l['stock_trades']:4d}",
            flush=True,
        )

    print("\n=== 核心进取方案逐年表现 (2014~2021) ===", flush=True)
    for target_nm in ("G1_三核1A2B1C_进100_震70_气囊ON", "G2_双核3B1A_进100_震70_气囊ON", "G3_纯主攻4B_进100_震70_气囊ON", "G2B_双核3B1A_进100_震70_气囊OFF", "P2_G2高原_止损-11%_追踪-13%"):
        row = next(r for r in results if r["name"] == target_nm)
        yrs_txt = " | ".join(f"{y}:{m['cum_ret_pct']:+5.1f}%(DD{m['max_dd_pct']:.0f})" for y, m in row["perf"]["by_year"].items())
        print(f"  {target_nm:34s}: {yrs_txt}", flush=True)
        print(f"    -> weapon_trades={row['meta'].get('weapon_trades')}, dd_brake_days={row['meta'].get('dd_brake_days')}", flush=True)

    out_p = REPORT_DIR / "stage2_aggressive_results_2014_2021.json"
    out_p.write_text(
        json.dumps(
            {"period": "2014-01-02 ~ 2021-12-31 (VAULT 2022-2026 LOCKED)", "elapsed_sec": round(time.time() - t0, 1), "experiments": results},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n[进取版压测完成] 报告已保存: {out_p} ({time.time()-t0:.1f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
