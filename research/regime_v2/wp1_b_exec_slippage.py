# -*- coding: utf-8 -*-
"""WP1-B：AR4.9 两条候选（JFE_CD/DA_100_vt28_g13_bond）在真实分钟执行口径下的折损（只读研究）。

仿真器：research/factor_mining/jfe_uncapped_stock_sizing_ab.simulate_uncapped_jfe（即 AR4.9 候选的主仿真，
交接包 §2/§3 的 1.634/1.584 即由它产出；「AR4.6 物理单账户」是该仿真框架/门禁口径的名称）。源码字符串补丁，原文件不改：
  buy_ratio_map / sell_ratio_map：(code, date) -> 执行价/日线开盘价（VWAP 比例；缺失回落开盘价）
  gap_cap：开盘相对昨收高开 > gap_cap 放弃买入、顺延下一候选
  worst：买入取 max(开盘, VWAP)、卖出取 min(开盘, VWAP)（压力口径）
事先登记 9 个口径：V0 基线 / V1 买VWAP15 / V2 买卖VWAP15 / V3 买卖VWAP30 / V4 高开>3.5%放弃 / V5 高开>5%放弃 /
  V6 V4+买卖VWAP15 / V7 V5+买卖VWAP15 / V8 最差价压力（VWAP15）。
"""
from __future__ import annotations

import inspect
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(r"F:\Aistock\code")
sys.path.insert(0, str(ROOT))
import research.factor_mining.ar48_defensive_etf_timing_3layer as etf3  # noqa: E402
import research.factor_mining.ar48_offensive_strong_buy_3layer as ob3  # noqa: E402
import research.factor_mining.jfe_uncapped_stock_sizing_ab as jfe  # noqa: E402
import research.factor_mining.jfe_vol_managed_momentum_ab as jm  # noqa: E402
import services.mining.backtest_benchmark as bb_mod  # noqa: E402
from scripts.ar1_alpha_experiment import _eval_nav  # noqa: E402

OUT = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports")
VW = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_research\wp1_open_vwap_ratio_2020_2026.parquet")
FULL_START, FULL_END = jfe.FULL_START, jfe.FULL_END


def patched_sim():
    src = inspect.getsource(jfe.simulate_uncapped_jfe)
    reps = [
        ("    min_rebal_gap_yuan: float = 1800.0,\n) -> tuple[pd.Series, dict[str, Any]]:",
         "    min_rebal_gap_yuan: float = 1800.0,\n    buy_ratio_map: Any = None,\n    sell_ratio_map: Any = None,\n"
         "    gap_cap: Any = None,\n    worst: bool = False,\n) -> tuple[pd.Series, dict[str, Any]]:"),
        ("    cash = 1.0\n    stock_pos: dict[str, StockPos] = {}",
         "    wp1 = {'buys': 0, 'gap_skip': 0, 'miss_b': 0, 'miss_s': 0, 'slip_b': [], 'slip_s': [], 'gap': []}\n"
         "    def _ratio(mp, code, d, side):\n"
         "        if mp is None:\n"
         "            return 1.0\n"
         "        r = mp.get((code, d))\n"
         "        if r is None or not (0.85 < r < 1.15):\n"
         "            wp1['miss_' + side] += 1\n"
         "            return 1.0\n"
         "        if worst:\n"
         "            r = max(1.0, r) if side == 'b' else min(1.0, r)\n"
         "        wp1['slip_' + side].append(r - 1.0)\n"
         "        return r\n"
         "    cash = 1.0\n    stock_pos: dict[str, StockPos] = {}"),
        ("                op, _hi, _lo, _cl, prev_cl = px_t\n                if op <= 0 or (prev_cl > 0 and op >= prev_cl * 1.095):\n                    continue\n",
         "                op, _hi, _lo, _cl, prev_cl = px_t\n                if op <= 0 or (prev_cl > 0 and op >= prev_cl * 1.095):\n                    continue\n"
         "                if gap_cap is not None and prev_cl > 0 and op / prev_cl - 1.0 > gap_cap:\n"
         "                    wp1['gap_skip'] += 1\n"
         "                    continue\n"
         "                wp1['buys'] += 1\n"
         "                wp1['gap'].append(op / prev_cl - 1.0 if prev_cl > 0 else 0.0)\n"
         "                op = op * _ratio(buy_ratio_map, code, dt, 'b')\n"),
        ("            op = px_lookup[(code, dt)][0]\n            cash += pos.shares * op * (1.0 - sell_cost)",
         "            op = px_lookup[(code, dt)][0] * _ratio(sell_ratio_map, code, dt, 's')\n            cash += pos.shares * op * (1.0 - sell_cost)"),
        ("                    cash += sell_sh * op * (1.0 - sell_cost)",
         "                    cash += sell_sh * op * _ratio(sell_ratio_map, code, dt, 's') * (1.0 - sell_cost)"),
        ("        \"stk_w_avg_pct\": round(float(np.mean(off_actual_stk_w)), 1) if off_actual_stk_w else 0.0,\n    }",
         "        \"stk_w_avg_pct\": round(float(np.mean(off_actual_stk_w)), 1) if off_actual_stk_w else 0.0,\n        \"wp1\": wp1,\n    }"),
    ]
    for a, b in reps:
        assert src.count(a) == 1, f"anchor: {a[:70]!r} count={src.count(a)}"
        src = src.replace(a, b)
    ns = dict(jfe.__dict__)
    exec(compile(src, "<sim_wp1>", "exec"), ns)
    return ns["simulate_uncapped_jfe"]


SIM = patched_sim()


def main():
    t0 = time.time()
    env = etf3.load_isolated_modern_env(FULL_START, FULL_END, include_commodity=True, use_layer1_cache=False)
    dates = env["dates"]
    rv60 = jm.build_whitebox_and_unscaled_vol_signals(env)["ar_rvol"][60]
    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])
    with etf3.scale_costs(1.0, "full"):
        sl1 = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
        slv = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if d >= jfe.SEG_VAULT_L2[0]], env["breadth_map"], env["by_date_pit"], sel_pan)
    with etf3.scale_costs(3.0, "full"):
        sl3 = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
    pools = ob3.build_offensive_pools_and_early_flags(env, FULL_START, FULL_END)["pools"]
    print("env/sleeves/pools", f"{time.time()-t0:.0f}s", flush=True)
    specs = {s.spec_id: s for s in jfe.make_specs()}
    SPECS = [specs["JFE_CD_100_vt28_g13_bond"], specs["JFE_DA_100_vt28_g13_bond"]]

    vw = pd.read_parquet(VW)
    r15 = dict(zip(zip(vw["code"], vw["trade_date"]), vw["r15"].astype(float)))
    r30 = dict(zip(zip(vw["code"], vw["trade_date"]), vw["r30"].astype(float)))
    print("vwap pairs", len(r15), "median r15-1 = %.4f%%" % ((vw["r15"].median() - 1) * 100), flush=True)

    # 等价自检
    with etf3.scale_costs(1.0, "full"):
        for sp in SPECS:
            a, _ = jfe.simulate_uncapped_jfe(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=0)
            b, _ = SIM(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=0)
            md = float((a - b).abs().max()); print(f"[equiv] {sp.spec_id} max_diff={md:.2e}", flush=True); assert md < 1e-12

    V = {
        "V0_base_open": {},
        "V1_buyVWAP15": {"buy_ratio_map": r15},
        "V2_bsVWAP15": {"buy_ratio_map": r15, "sell_ratio_map": r15},
        "V3_bsVWAP30": {"buy_ratio_map": r30, "sell_ratio_map": r30},
        "V4_gap3.5": {"gap_cap": 0.035},
        "V5_gap5.0": {"gap_cap": 0.05},
        "V6_gap3.5_bsVWAP15": {"gap_cap": 0.035, "buy_ratio_map": r15, "sell_ratio_map": r15},
        "V7_gap5.0_bsVWAP15": {"gap_cap": 0.05, "buy_ratio_map": r15, "sell_ratio_map": r15},
        "V8_worst_VWAP15": {"buy_ratio_map": r15, "sell_ratio_map": r15, "worst": True},
    }
    rows = []
    for sp in SPECS:
        for nm, kw in V.items():
            res = {k: [] for k in ("ann", "dd", "sh", "cal", "sh3", "v17", "r26")}
            for ph in range(5):
                with etf3.scale_costs(1.0, "full"):
                    nav, meta = SIM(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=ph, **kw)
                e = _eval_nav(nav)
                res["ann"].append(e["ann_ret_pct"]); res["dd"].append(e["max_dd_pct"]); res["sh"].append(e["sharpe"]); res["cal"].append(e["calmar"])
                res["v17"].append(etf3.slice_metrics(nav, dates, *jfe.SEG_VAULT_L2)["cum_ret_pct"])
                res["r26"].append(etf3.slice_metrics(nav, dates, *jfe.SEG_2026)["cum_ret_pct"])
                if ph == 0:
                    meta0, yrs0, tail0 = meta, jfe._yearly_rets(nav), jm.compute_monthly_tail_and_ex2025(nav)
                with etf3.scale_costs(3.0, "full"):
                    nav3, _ = SIM(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl3, spec=sp, anchor_phase=ph, **kw)
                res["sh3"].append(_eval_nav(nav3)["sharpe"])
            with etf3.scale_costs(1.0, "full"):
                nl, _ = SIM(env, pools, rv60, start_date=jfe.SEG_VAULT_L2[0], end_date=FULL_END, sl_wb=slv, spec=sp, anchor_phase=0, lot_mode=True, **kw)
            w = meta0["wp1"]
            row = {"spec": sp.spec_id[:6], "variant": nm, **{k: round(float(np.mean(v)), 3) for k, v in res.items()},
                   "ex25_ann": tail0.get("ex25_ann_pct"), "ex25_sh": tail0.get("ex25_sharpe"), "lot_v17": round(_eval_nav(nl)["cum_ret_pct"], 1),
                   "buys": w["buys"], "gap_skip": w["gap_skip"], "skip%": round(100 * w["gap_skip"] / max(1, w["buys"] + w["gap_skip"]), 1),
                   "slip_b_bp": round(1e4 * float(np.mean(w["slip_b"])), 1) if w["slip_b"] else 0.0,
                   "slip_s_bp": round(1e4 * float(np.mean(w["slip_s"])), 1) if w["slip_s"] else 0.0,
                   "miss_b": w["miss_b"], "miss_s": w["miss_s"],
                   "gap_mean%": round(100 * float(np.mean(w["gap"])), 2) if w["gap"] else 0.0,
                   "gap>3.5%": round(100 * float(np.mean(np.array(w["gap"]) > 0.035)), 1) if w["gap"] else 0.0, **yrs0}
            rows.append(row)
            print(f"  {row['spec']} {nm:20s} ann={row['ann']:+.2f} dd={row['dd']:.2f} sh={row['sh']:.3f} sh3={row['sh3']:.3f} cal={row['cal']:.2f} "
                  f"ex25={row['ex25_sh']} lot={row['lot_v17']} buys={row['buys']} skip%={row['skip%']} slipB={row['slip_b_bp']}bp slipS={row['slip_s_bp']}bp "
                  f"miss={row['miss_b']}/{row['miss_s']} gap={row['gap_mean%']}% gap>3.5={row['gap>3.5%']}% | "
                  + " ".join(f"{y}:{row.get('y'+str(y))}" for y in range(2020, 2027)), flush=True)
    R = pd.DataFrame(rows)
    R.to_parquet(OUT / "wp1_b_exec.parquet")
    base = R[R.variant == "V0_base_open"].set_index("spec")
    R["d_sh"] = R.apply(lambda r: r["sh"] - base.loc[r["spec"], "sh"], axis=1)
    R["d_ann"] = R.apply(lambda r: r["ann"] - base.loc[r["spec"], "ann"], axis=1)
    R["keep3x"] = R.apply(lambda r: r["sh3"] / r["sh"] if r["sh"] else np.nan, axis=1)
    pd.set_option("display.width", 260); pd.set_option("display.max_columns", 40)
    print(R.set_index(["spec", "variant"])[["ann", "d_ann", "dd", "sh", "d_sh", "sh3", "keep3x", "cal", "ex25_sh", "lot_v17", "skip%", "slip_b_bp", "slip_s_bp"]].round(3).to_string())
    print(f"[DONE {time.time()-t0:.0f}s]")


if __name__ == "__main__":
    main()
