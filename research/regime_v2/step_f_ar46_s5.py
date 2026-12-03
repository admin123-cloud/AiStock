# -*- coding: utf-8 -*-
"""WP0 Step F：S5 周期引擎接入 AR4.6 物理单账户仿真（M1 换引擎 / M2 +高波单元 A 股宽基贝塔）。只读研究。

- 仿真器：对 research/factor_mining/jfe_uncapped_stock_sizing_ab.simulate_uncapped_jfe 做源码级字符串补丁（不改原文件）：
  新增 beta_map（日期->是否在高波单元持有 A 股宽基）与 beta_const（静态对照常数权重），以及非进攻日宽基权重统计。
  beta_map=None & beta_const=0 时与原函数逐位等价（脚本内自检 max_diff）。
- 事先登记（中心参数 er=0.25 / vol_pct=0.7 / MA60 / 确认2天，不调参）：
  M1：S5 UP→offensive，DOWN→defensive，RANGE→balanced（冰点 30m 模块沿用原宽度触发不变）
  M2：M1 + 在 RANGE_lo|hot / DOWN|hot 单元（T 收盘判定）把非个股资金池中 Σ_c min(1, 18%/vol20_c)/n 的权重
      等权配置全部 cn_broad 宽基 ETF，其余按原底座权重缩放（18% 沿用现役 AllVol_18% 常数，零新增参数）
  R0B：原五态 + 同一 S5 高波单元贝塔（拆分「换引擎」与「加贝塔」的贡献）
  M2_FIX：M1 + 全部非进攻日静态常数宽基权重 = M2 非进攻日平均宽基权重（风险预算解耦对照）
"""
from __future__ import annotations

import inspect
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(r"F:\Aistock\code")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "research" / "regime_v2"))

import research.factor_mining.ar48_defensive_etf_timing_3layer as etf3  # noqa: E402
import research.factor_mining.ar48_offensive_strong_buy_3layer as ob3  # noqa: E402
import research.factor_mining.jfe_uncapped_stock_sizing_ab as jfe  # noqa: E402
import research.factor_mining.jfe_vol_managed_momentum_ab as jm  # noqa: E402
import services.mining.backtest_benchmark as bb_mod  # noqa: E402
from scripts.ar1_alpha_experiment import _eval_nav  # noqa: E402
from regime_lib import load_market, s5_labels  # noqa: E402

OUT = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports")
FULL_START, FULL_END = jfe.FULL_START, jfe.FULL_END


# ---------------- 源码补丁 ----------------
def _patched_sim():
    src = inspect.getsource(jfe.simulate_uncapped_jfe)
    reps = [
        ("    min_rebal_gap_yuan: float = 1800.0,\n) -> tuple[pd.Series, dict[str, Any]]:",
         "    min_rebal_gap_yuan: float = 1800.0,\n    beta_map: Any = None,\n    beta_const: float = 0.0,\n    beta_vol_target: float = 0.18,\n) -> tuple[pd.Series, dict[str, Any]]:"),
        ("    cash = 1.0\n    stock_pos: dict[str, StockPos] = {}",
         "    cn_broad_set = set(cn_broad_codes)\n"
         "    beta_w_track: list[float] = []\n"
         "    def _beta_on(d):\n"
         "        return bool(beta_map.get(d, False)) if beta_map is not None else False\n"
         "    def _beta_overlay(prev_dt, is_off, w):\n"
         "        if is_off or prev_dt not in vol20.index:\n"
         "            return w\n"
         "        v_row = vol20.loc[prev_dt]\n"
         "        valid = [c for c in cn_broad_codes if pd.notna(v_row.get(c)) and float(v_row.get(c)) > 0]\n"
         "        if not valid:\n"
         "            return w\n"
         "        if beta_const > 0:\n"
         "            bw = {c: beta_const / len(valid) for c in valid}\n"
         "        elif _beta_on(prev_dt):\n"
         "            bw = {c: min(1.0, beta_vol_target / max(0.05, float(v_row[c]))) / len(valid) for c in valid}\n"
         "        else:\n"
         "            return w\n"
         "        tot_b = min(1.0, sum(bw.values()))\n"
         "        out = {c: x * (1.0 - tot_b) for c, x in w.items()}\n"
         "        for c, x in bw.items():\n"
         "            out[c] = out.get(c, 0.0) + x\n"
         "        return out\n"
         "\n    cash = 1.0\n    stock_pos: dict[str, StockPos] = {}"),
        ("        if reg_changed:\n            need_etf_eval = True\n        if need_etf_eval:\n            etf_target_norm = _pick_etf_weighted(prev_dt, is_off_prev, sig_prev)",
         "        if reg_changed or (i >= 2 and _beta_on(prev_dt) != _beta_on(dates[i - 2])):\n            need_etf_eval = True\n        if need_etf_eval:\n            etf_target_norm = _beta_overlay(prev_dt, is_off_prev, _pick_etf_weighted(prev_dt, is_off_prev, sig_prev))"),
        ("        nav_list.append(tot_c)\n",
         "        nav_list.append(tot_c)\n"
         "        if (not is_off_prev) and tot_c > 1e-9:\n"
         "            beta_w_track.append(sum(sh * _etf_close(dt, c) for c, sh in etf_shares.items() if c in cn_broad_set and sh > 1e-12) / tot_c)\n"),
        ("        \"stk_w_avg_pct\": round(float(np.mean(off_actual_stk_w)), 1) if off_actual_stk_w else 0.0,\n    }",
         "        \"stk_w_avg_pct\": round(float(np.mean(off_actual_stk_w)), 1) if off_actual_stk_w else 0.0,\n"
         "        \"beta_w_nonoff\": float(np.mean(beta_w_track)) if beta_w_track else 0.0,\n    }"),
    ]
    for a, b in reps:
        assert src.count(a) == 1, f"patch anchor not unique/found: {a[:60]!r}"
        src = src.replace(a, b)
    ns = dict(jfe.__dict__)
    exec(compile(src, "<sim_s5_patched>", "exec"), ns)
    return ns["simulate_uncapped_jfe"]


SIM = _patched_sim()


def regime_maps(day, env_dates, er=0.25, vp=0.7, ma=60, cf=2):
    lab = s5_labels(day, er, vp, ma, cf)
    m1, beta = {}, {}
    for d in env_dates:
        v = lab.get(d)
        if v is None or (isinstance(v, float) and np.isnan(v)):
            m1[d] = "balanced"; beta[d] = False; continue
        t = v.split("|")[0]
        m1[d] = "offensive" if t == "UP" else ("defensive" if t == "DOWN" else "balanced")
        beta[d] = v in ("RANGE_lo|hot", "DOWN|hot")
    return m1, beta, lab


def run_block(env, pools, rv60, sl1, sl3, slv, spec, reg_map, beta_map=None, beta_const=0.0, full=True):
    e2 = dict(env); e2["reg_map"] = reg_map
    dates = env["dates"]
    res = {"ann": [], "dd": [], "sh": [], "cal": [], "sh3": [], "anc": [], "l1": [], "v17": [], "r26": []}
    meta0, yrs0, tail0 = {}, {}, {}
    phases = range(5) if full else [0]
    with etf3.scale_costs(1.0, "full"):
        for ph in phases:
            nav, meta = SIM(e2, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=spec,
                            anchor_phase=ph, beta_map=beta_map, beta_const=beta_const)
            ev = _eval_nav(nav)
            res["ann"].append(ev["ann_ret_pct"]); res["dd"].append(ev["max_dd_pct"]); res["sh"].append(ev["sharpe"]); res["cal"].append(ev["calmar"])
            res["anc"].append(etf3.slice_metrics(nav, dates, *jfe.SEG_ANCIENT)["cum_ret_pct"])
            res["l1"].append(etf3.slice_metrics(nav, dates, *jfe.SEG_MODERN_L1)["cum_ret_pct"])
            res["v17"].append(etf3.slice_metrics(nav, dates, *jfe.SEG_VAULT_L2)["cum_ret_pct"])
            res["r26"].append(etf3.slice_metrics(nav, dates, *jfe.SEG_2026)["cum_ret_pct"])
            if ph == 0:
                meta0, yrs0, tail0 = meta, jfe._yearly_rets(nav), jm.compute_monthly_tail_and_ex2025(nav)
                nav0 = nav
        lot = None
        if full:
            nav_lot, _ = SIM(e2, pools, rv60, start_date=jfe.SEG_VAULT_L2[0], end_date=FULL_END, sl_wb=slv, spec=spec,
                             anchor_phase=0, lot_mode=True, beta_map=beta_map, beta_const=beta_const)
            lot = _eval_nav(nav_lot)["cum_ret_pct"]
    if full:
        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = SIM(e2, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl3, spec=spec,
                              anchor_phase=ph, beta_map=beta_map, beta_const=beta_const)
                res["sh3"].append(_eval_nav(nav3)["sharpe"])
    row = {k: round(float(np.mean(v)), 3) for k, v in res.items() if v}
    row.update({"ex25_ann": tail0.get("ex25_ann_pct"), "ex25_sh": tail0.get("ex25_sharpe"), "worst_m": tail0.get("worst_month_pct"),
                "lot_v17": lot, "stk_w_avg": meta0.get("stk_w_avg_pct"), "beta_w_nonoff": round(meta0.get("beta_w_nonoff", 0.0), 4),
                "trades": meta0.get("stock_trades"), **yrs0})
    return row, nav0


def main():
    t0 = time.time()
    env = etf3.load_isolated_modern_env(FULL_START, FULL_END, include_commodity=True, use_layer1_cache=False)
    dates = env["dates"]
    print("env loaded", len(dates), f"{time.time()-t0:.0f}s", flush=True)
    jfe_sig = jm.build_whitebox_and_unscaled_vol_signals(env)
    rv60 = jfe_sig["ar_rvol"][60]
    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])
    with etf3.scale_costs(1.0, "full"):
        sl1 = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
        slv = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if d >= jfe.SEG_VAULT_L2[0]], env["breadth_map"], env["by_date_pit"], sel_pan)
    with etf3.scale_costs(3.0, "full"):
        sl3 = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
    print("sleeves built", f"{time.time()-t0:.0f}s", flush=True)

    pools_orig = ob3.build_offensive_pools_and_early_flags(env, FULL_START, FULL_END)["pools"]
    env_all = dict(env); env_all["reg_map"] = {d: "offensive" for d in dates}
    pools_all = ob3.build_offensive_pools_and_early_flags(env_all, FULL_START, FULL_END)["pools"]
    print("pools built", f"{time.time()-t0:.0f}s", flush=True)

    specs = {s.spec_id: s for s in jfe.make_specs()}
    CD, DA = specs["JFE_CD_100_vt28_g13_bond"], specs["JFE_DA_100_vt28_g13_bond"]

    # ---- 门禁 2：基线等价自检 ----
    with etf3.scale_costs(1.0, "full"):
        for sp in (CD, DA):
            n_ref, _ = jfe.simulate_uncapped_jfe(env, pools_orig, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=0)
            n_pat, _ = SIM(env, pools_all, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=0)
            md = float((n_ref - n_pat).abs().max())
            print(f"[equiv] {sp.spec_id} max_diff={md:.3e}", flush=True)
            assert md < 1e-12, "patched simulator not equivalent"

    day = load_market()
    m1, beta, lab = regime_maps(day, dates)
    r0 = env["reg_map"]
    lab_env = lab.reindex(dates)
    print("S5 off-days %.1f%% vs R0 off-days %.1f%%; beta-days %.1f%%" % (
        100 * np.mean([m1[d] == "offensive" for d in dates]),
        100 * np.mean([r0.get(d) in ("offensive", "extreme_offensive") for d in dates]),
        100 * np.mean([beta[d] for d in dates])), flush=True)
    print("S5 cell share 2020-2026:", (lab_env.value_counts(normalize=True) * 100).round(1).to_dict(), flush=True)

    rows = []
    for sp in (CD, DA):
        variants = [("R0", r0, None, 0.0), ("M1", m1, None, 0.0), ("M2", m1, beta, 0.0), ("R0B", r0, beta, 0.0)]
        m2_bw = None
        for name, rm, bm, bc in variants:
            row, _ = run_block(env, pools_all, rv60, sl1, sl3, slv, sp, rm, bm, bc)
            row.update({"spec": sp.spec_id, "variant": name}); rows.append(row)
            if name == "M2":
                m2_bw = row["beta_w_nonoff"]
            print(f"  {sp.spec_id:26s} {name:7s} ann={row['ann']:+.2f} dd={row['dd']:.2f} sh={row['sh']:.3f} sh3={row['sh3']:.3f} "
                  f"ex25={row['ex25_ann']}/{row['ex25_sh']} lot={row['lot_v17']} betaW={row['beta_w_nonoff']} | "
                  + " ".join(f"{y}:{row.get('y'+str(y))}" for y in range(2020, 2027)), flush=True)
        row, _ = run_block(env, pools_all, rv60, sl1, sl3, slv, sp, m1, None, float(m2_bw or 0.0))
        row.update({"spec": sp.spec_id, "variant": f"M2_FIX@{m2_bw:.3f}"}); rows.append(row)
        print(f"  {sp.spec_id:26s} M2_FIX  ann={row['ann']:+.2f} dd={row['dd']:.2f} sh={row['sh']:.3f} sh3={row['sh3']:.3f} "
              f"ex25={row['ex25_ann']}/{row['ex25_sh']} lot={row['lot_v17']} betaW={row['beta_w_nonoff']}", flush=True)
    R = pd.DataFrame(rows)
    R.to_parquet(OUT / "wp0_stepf_ar46_s5.parquet")
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 40)
    print(R.set_index(["spec", "variant"]).round(3).to_string())

    # ---- 参数高原（相位0、1x，27 组；M1 与 M2）----
    prow = []
    for er in (0.20, 0.25, 0.30):
        for vp in (0.6, 0.7, 0.8):
            for ma in (40, 60, 90):
                m1g, bg, _ = regime_maps(day, dates, er, vp, ma, 2)
                for sp in (CD, DA):
                    for name, bm in (("M1", None), ("M2", bg)):
                        row, _ = run_block(env, pools_all, rv60, sl1, sl3, slv, sp, m1g, bm, 0.0, full=False)
                        prow.append({"er": er, "vp": vp, "ma": ma, "spec": sp.spec_id, "variant": name,
                                     "ann": row["ann"], "dd": row["dd"], "sh": row["sh"], "ex25_sh": row["ex25_sh"]})
        print("plateau er", er, "done", f"{time.time()-t0:.0f}s", flush=True)
    P = pd.DataFrame(prow)
    P.to_parquet(OUT / "wp0_stepf_plateau.parquet")
    print(P.groupby(["spec", "variant"])[["ann", "dd", "sh", "ex25_sh"]].describe().T.round(3).to_string())
    print(f"[DONE {time.time()-t0:.0f}s]")


if __name__ == "__main__":
    main()
