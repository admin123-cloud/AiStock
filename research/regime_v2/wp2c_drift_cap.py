# -*- coding: utf-8 -*-
"""WP2-C：持仓漂移单票上限（drift cap）消融（只读研究）。

事先登记：在 AR4.9 主仿真上加「单票占净值上限」再平衡——检查日若某持仓开盘市值 / 总权益 > cap，按开盘价减到 cap（卖出成本照计，
资金回流现金→ETF/国债）。检查频率：W5 = 仅 5 日评估日（与 JFE 缩仓同频）；D1 = 每日。
cap ∈ {0.20, 0.22, 0.25}；CD / DA × vt0.28（主）与 vt0.25（交叉）。
判据：单票 p95≤21%、夏普≥1.58、3x≥1.10、Lot10w 无显著退化；同时报告进攻均仓 stkW 以识别「借降仓位」的伪改善。
"""
from __future__ import annotations

import dataclasses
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
FULL_START, FULL_END = jfe.FULL_START, jfe.FULL_END

DRIFT = (
    "        # WP2-C 单票漂移上限\n"
    "        if drift_cap is not None and stock_pos and total_eq_open > 1e-9 and (drift_daily or need_etf_eval):\n"
    "            for code in list(stock_pos.keys()):\n"
    "                px_t = px_lookup.get((code, dt))\n"
    "                if px_t is None:\n"
    "                    continue\n"
    "                op, _hi, _lo, _cl, prev_cl = px_t\n"
    "                if op <= 0 or (prev_cl > 0 and op <= prev_cl * 0.905):\n"
    "                    continue\n"
    "                pos = stock_pos[code]\n"
    "                val = pos.shares * op\n"
    "                excess = val - drift_cap * total_eq_open\n"
    "                if excess <= 0.01 * total_eq_open:\n"
    "                    continue\n"
    "                sell_sh = excess / op\n"
    "                if lot_mode:\n"
    "                    lot_sh = 100.0 / capital_yuan\n"
    "                    nl = int(sell_sh / lot_sh)\n"
    "                    if nl <= 0:\n"
    "                        continue\n"
    "                    sell_sh = min(pos.shares, nl * lot_sh)\n"
    "                pos.shares -= sell_sh\n"
    "                cash += sell_sh * op * (1.0 - sell_cost)\n"
    "                wp2['trims'] += 1\n"
    "                if pos.shares <= 1e-12:\n"
    "                    del stock_pos[code]\n"
    "\n        # B2. 冰点 30m\n"
)


def patched_sim():
    src = inspect.getsource(jfe.simulate_uncapped_jfe)
    reps = [
        ("    min_rebal_gap_yuan: float = 1800.0,\n) -> tuple[pd.Series, dict[str, Any]]:",
         "    min_rebal_gap_yuan: float = 1800.0,\n    drift_cap: Any = None,\n    drift_daily: bool = False,\n) -> tuple[pd.Series, dict[str, Any]]:"),
        ("    cash = 1.0\n    stock_pos: dict[str, StockPos] = {}",
         "    wp2 = {'maxw': [], 'loss_nav': [], 'trims': 0}\n    cash = 1.0\n    stock_pos: dict[str, StockPos] = {}"),
        ("        # B2. 冰点 30m\n", DRIFT),
        ("            op = px_lookup[(code, dt)][0]\n            cash += pos.shares * op * (1.0 - sell_cost)",
         "            op = px_lookup[(code, dt)][0]\n            wp2['loss_nav'].append(pos.shares * (op - pos.entry_px) / max(1e-9, nav_list[-1]))\n"
         "            cash += pos.shares * op * (1.0 - sell_cost)"),
        ("        nav_list.append(tot_c)\n",
         "        nav_list.append(tot_c)\n"
         "        if stock_pos and tot_c > 1e-9:\n"
         "            wp2['maxw'].append(max(p.shares * p.last_close for p in stock_pos.values()) / tot_c)\n"),
        ("        \"stk_w_avg_pct\": round(float(np.mean(off_actual_stk_w)), 1) if off_actual_stk_w else 0.0,\n    }",
         "        \"stk_w_avg_pct\": round(float(np.mean(off_actual_stk_w)), 1) if off_actual_stk_w else 0.0,\n        \"wp2\": wp2,\n    }"),
    ]
    for a, b in reps:
        assert src.count(a) == 1, f"anchor: {a[:70]!r} count={src.count(a)}"
        src = src.replace(a, b)
    ns = dict(jfe.__dict__)
    exec(compile(src, "<sim_wp2c>", "exec"), ns)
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
    bases = {"CD": specs["JFE_CD_100_vt28_g13_bond"], "DA": specs["JFE_DA_100_vt28_g13_bond"]}
    with etf3.scale_costs(1.0, "full"):
        for kname, sp in bases.items():
            a, _ = jfe.simulate_uncapped_jfe(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=0)
            b, _ = SIM(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=0)
            md = float((a - b).abs().max()); print(f"[equiv] {kname} max_diff={md:.2e}", flush=True); assert md < 1e-12

    variants = {"base": {}}
    for cap in (0.20, 0.22, 0.25):
        variants[f"W5_cap{int(cap*100)}"] = {"drift_cap": cap}
        variants[f"D1_cap{int(cap*100)}"] = {"drift_cap": cap, "drift_daily": True}
    rows = []
    for kname, sp0 in bases.items():
        for vt in (0.28, 0.25):
            sp = dataclasses.replace(sp0, vol_target=vt)
            for nm, kw in variants.items():
                res = {x: [] for x in ("ann", "dd", "sh", "cal", "sh3")}
                for ph in range(5):
                    with etf3.scale_costs(1.0, "full"):
                        nav, meta = SIM(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=ph, **kw)
                    e = _eval_nav(nav)
                    res["ann"].append(e["ann_ret_pct"]); res["dd"].append(e["max_dd_pct"]); res["sh"].append(e["sharpe"]); res["cal"].append(e["calmar"])
                    if ph == 0:
                        meta0, yrs0, tail0 = meta, jfe._yearly_rets(nav), jm.compute_monthly_tail_and_ex2025(nav)
                    with etf3.scale_costs(3.0, "full"):
                        res["sh3"].append(_eval_nav(SIM(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl3, spec=sp, anchor_phase=ph, **kw)[0])["sharpe"])
                with etf3.scale_costs(1.0, "full"):
                    nl, _ = SIM(env, pools, rv60, start_date=jfe.SEG_VAULT_L2[0], end_date=FULL_END, sl_wb=slv, spec=sp, anchor_phase=0, lot_mode=True, **kw)
                w = meta0["wp2"]; mw = np.array(w["maxw"]); ln = np.array(w["loss_nav"])
                row = {"core": kname, "vt": vt, "variant": nm, **{x: round(float(np.mean(v)), 3) for x, v in res.items()},
                       "ex25_sh": tail0.get("ex25_sharpe"), "lot_v17": round(_eval_nav(nl)["cum_ret_pct"], 1), "stk_w_avg": meta0.get("stk_w_avg_pct"),
                       "trims": w["trims"], "maxw_p95%": round(100 * np.percentile(mw, 95), 1), "maxw_max%": round(100 * mw.max(), 1),
                       "worst_pos_nav%": round(100 * ln.min(), 2), **yrs0}
                rows.append(row)
                print(f"  {kname} vt{vt:.2f} {nm:10s} ann={row['ann']:+.2f} dd={row['dd']:.2f} sh={row['sh']:.3f} sh3={row['sh3']:.3f} cal={row['cal']:.2f} "
                      f"ex25={row['ex25_sh']} lot={row['lot_v17']} stkW={row['stk_w_avg']} trims={row['trims']} maxW p95/max={row['maxw_p95%']}/{row['maxw_max%']} | "
                      + " ".join(f"{y}:{row.get('y'+str(y))}" for y in range(2020, 2027)), flush=True)
    R = pd.DataFrame(rows)
    R.to_parquet(OUT / "wp2c_drift_cap.parquet")
    ok = R[(R["maxw_p95%"] <= 21.0) & (R["sh"] >= 1.58) & (R["sh3"] >= 1.10)]
    print("\n== 交付判据满足者 ==")
    print(ok[["core", "vt", "variant", "sh", "sh3", "lot_v17", "stk_w_avg", "maxw_p95%"]].to_string() if len(ok) else "无")
    print(f"[DONE {time.time()-t0:.0f}s]")


if __name__ == "__main__":
    main()
