# -*- coding: utf-8 -*-
"""WP2：单票风险封顶 / 动态 4→5 弹性槽位 + 实盘排雷对齐核查（只读研究）。

仿真：AR4.9 候选主仿真 simulate_uncapped_jfe（源码字符串补丁，原文件不改；补丁默认参数下逐位等价）。
事先登记的消融（CD / DA 各自 × vt∈{0.25, 0.28}）：
  S0 基线 4 槽 w_max=1.00（单票上限 25%）
  S1 4 槽封顶 0.90（≤22.5%）  S2 4 槽封顶 0.85（≤21.25%）
  S3 动态 4→5 槽：stock_cap>0.70 时 5 槽（≤20%），否则 4 槽
  S4 固定 5 槽 w_max=1.00（≤20%）
  F1 S3 + 低价股过滤（昨收 <3 元不买）
单票风险指标：每日最大单票占净值（均值/p95/最大）、已实现最差单票亏损占净值、30% 连续跌停压力 = 最大单票权重×30%。
排雷核查：对基线实际买入记录检查 pit 名称含 ST、近 250 日名称曾含 ST（摘帽）、昨收 <3 元、has_earnings_mine。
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


def patched_sim():
    src = inspect.getsource(jfe.simulate_uncapped_jfe)
    reps = [
        ("    min_rebal_gap_yuan: float = 1800.0,\n) -> tuple[pd.Series, dict[str, Any]]:",
         "    min_rebal_gap_yuan: float = 1800.0,\n    dyn5: bool = False,\n    min_px: float = 0.0,\n) -> tuple[pd.Series, dict[str, Any]]:"),
        ("    cash = 1.0\n    stock_pos: dict[str, StockPos] = {}",
         "    wp2 = {'buys': [], 'maxw': [], 'loss_nav': [], 'px_skip': 0}\n    _ns = spec.max_slots\n"
         "    cash = 1.0\n    stock_pos: dict[str, StockPos] = {}"),
        ("        slot_w = dyn_stock_cap / max(1, spec.max_slots)\n",
         "        _ns = 5 if (dyn5 and dyn_stock_cap > 0.70) else spec.max_slots\n        slot_w = dyn_stock_cap / max(1, _ns)\n"),
        ("                if code in stock_pos or len(stock_pos) >= spec.max_slots:\n",
         "                if code in stock_pos or len(stock_pos) >= _ns:\n"),
        ("                op, _hi, _lo, _cl, prev_cl = px_t\n                if op <= 0 or (prev_cl > 0 and op >= prev_cl * 1.095):\n                    continue\n",
         "                op, _hi, _lo, _cl, prev_cl = px_t\n                if op <= 0 or (prev_cl > 0 and op >= prev_cl * 1.095):\n                    continue\n"
         "                if min_px > 0 and prev_cl > 0 and prev_cl < min_px:\n"
         "                    wp2['px_skip'] += 1\n"
         "                    continue\n"),
        ("                stock_trades += 1\n",
         "                stock_trades += 1\n                wp2['buys'].append((code, dt, prev_dt, op, prev_cl))\n"),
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
    exec(compile(src, "<sim_wp2>", "exec"), ns)
    return ns["simulate_uncapped_jfe"]


SIM = patched_sim()


def audit(env, buys, tag):
    cols = ["code", "trade_date_str", "name", "close", "has_earnings_mine"]
    p = pd.concat([g[cols] for g in env["by_date_pit"].values()], ignore_index=True)
    p["is_st"] = p["name"].astype(str).str.upper().str.contains("ST")
    nchg = p.groupby("code")["name"].nunique()
    st_rows = p[p["is_st"]]
    print(f"[audit] pit 名称随时间变化的代码数={int((nchg > 1).sum())}/{len(nchg)}；pit 中名称含 ST 的行={len(st_rows)}（代码 {st_rows['code'].nunique()}）", flush=True)
    st_dates = st_rows.groupby("code")["trade_date_str"].apply(lambda s: sorted(s)).to_dict()
    key = p.set_index(["code", "trade_date_str"])
    rows = []
    for code, dt, sig_dt, op, prev_cl in buys:
        r = key.loc[(code, sig_dt)] if (code, sig_dt) in key.index else None
        hist = st_dates.get(code, [])
        lo = str(pd.Timestamp(sig_dt) - pd.Timedelta(days=365))[:10]
        rows.append({"code": code, "dt": dt, "st_now": bool(r is not None and r["is_st"]),
                     "st_past12m": any(lo <= d < sig_dt for d in hist), "px_lt3": prev_cl < 3.0,
                     "mine": bool(r is not None and bool(r["has_earnings_mine"]))})
    A = pd.DataFrame(rows)
    print(f"[audit {tag}] 买入 {len(A)} 笔：信号日 ST={int(A.st_now.sum())} 近12月曾ST(摘帽)={int(A.st_past12m.sum())} 昨收<3元={int(A.px_lt3.sum())} 业绩雷={int(A.mine.sum())}", flush=True)
    if A.px_lt3.any() or A.st_past12m.any():
        print(A[A.px_lt3 | A.st_past12m].to_string(), flush=True)
    return A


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
        for k, sp in bases.items():
            a, _ = jfe.simulate_uncapped_jfe(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=0)
            b, m = SIM(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=0)
            md = float((a - b).abs().max()); print(f"[equiv] {k} max_diff={md:.2e}", flush=True); assert md < 1e-12
            audit(env, m["wp2"]["buys"], k)

    variants = {
        "S0_4slot_cap100": ({}, {}),
        "S1_4slot_cap90": ({"max_stock_cap": 0.90}, {}),
        "S2_4slot_cap85": ({"max_stock_cap": 0.85}, {}),
        "S3_dyn4to5": ({}, {"dyn5": True}),
        "S4_5slot_cap100": ({"max_slots": 5}, {}),
        "F1_dyn4to5_px3": ({}, {"dyn5": True, "min_px": 3.0}),
    }
    rows = []
    for k, sp0 in bases.items():
        for vt in (0.25, 0.28):
            for nm, (sp_kw, sim_kw) in variants.items():
                sp = dataclasses.replace(sp0, vol_target=vt, **sp_kw)
                res = {x: [] for x in ("ann", "dd", "sh", "cal", "sh3", "v17", "r26")}
                for ph in range(5):
                    with etf3.scale_costs(1.0, "full"):
                        nav, meta = SIM(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl1, spec=sp, anchor_phase=ph, **sim_kw)
                    e = _eval_nav(nav)
                    res["ann"].append(e["ann_ret_pct"]); res["dd"].append(e["max_dd_pct"]); res["sh"].append(e["sharpe"]); res["cal"].append(e["calmar"])
                    res["v17"].append(etf3.slice_metrics(nav, dates, *jfe.SEG_VAULT_L2)["cum_ret_pct"])
                    res["r26"].append(etf3.slice_metrics(nav, dates, *jfe.SEG_2026)["cum_ret_pct"])
                    if ph == 0:
                        meta0, yrs0, tail0 = meta, jfe._yearly_rets(nav), jm.compute_monthly_tail_and_ex2025(nav)
                    with etf3.scale_costs(3.0, "full"):
                        nav3, _ = SIM(env, pools, rv60, start_date=FULL_START, end_date=FULL_END, sl_wb=sl3, spec=sp, anchor_phase=ph, **sim_kw)
                    res["sh3"].append(_eval_nav(nav3)["sharpe"])
                with etf3.scale_costs(1.0, "full"):
                    nl, _ = SIM(env, pools, rv60, start_date=jfe.SEG_VAULT_L2[0], end_date=FULL_END, sl_wb=slv, spec=sp, anchor_phase=0, lot_mode=True, **sim_kw)
                w = meta0["wp2"]; mw = np.array(w["maxw"]); ln = np.array(w["loss_nav"])
                row = {"core": k, "vt": vt, "variant": nm, **{x: round(float(np.mean(v)), 3) for x, v in res.items()},
                       "ex25_ann": tail0.get("ex25_ann_pct"), "ex25_sh": tail0.get("ex25_sharpe"), "worst_m": tail0.get("worst_month_pct"),
                       "lot_v17": round(_eval_nav(nl)["cum_ret_pct"], 1), "stk_w_avg": meta0.get("stk_w_avg_pct"), "trades": meta0.get("stock_trades"),
                       "maxw_mean%": round(100 * mw.mean(), 1), "maxw_p95%": round(100 * np.percentile(mw, 95), 1), "maxw_max%": round(100 * mw.max(), 1),
                       "worst_pos_nav%": round(100 * ln.min(), 2), "stress30%": round(100 * 0.30 * np.percentile(mw, 95), 2), "px_skip": w["px_skip"], **yrs0}
                rows.append(row)
                print(f"  {k} vt{vt:.2f} {nm:16s} ann={row['ann']:+.2f} dd={row['dd']:.2f} sh={row['sh']:.3f} sh3={row['sh3']:.3f} cal={row['cal']:.2f} "
                      f"ex25={row['ex25_sh']} lot={row['lot_v17']} stkW={row['stk_w_avg']} maxW mean/p95/max={row['maxw_mean%']}/{row['maxw_p95%']}/{row['maxw_max%']} "
                      f"worstPos={row['worst_pos_nav%']}% pxskip={row['px_skip']} | " + " ".join(f"{y}:{row.get('y'+str(y))}" for y in range(2020, 2027)), flush=True)
    R = pd.DataFrame(rows)
    R.to_parquet(OUT / "wp2_slots_caps.parquet")
    pd.set_option("display.width", 260); pd.set_option("display.max_columns", 40)
    print(R.set_index(["core", "vt", "variant"])[["ann", "dd", "sh", "sh3", "cal", "ex25_sh", "lot_v17", "stk_w_avg", "maxw_p95%", "maxw_max%", "worst_pos_nav%"]].round(3).to_string())
    ok = R[(R["maxw_p95%"] <= 21.0) & (R["sh"] >= 1.58) & (R["sh3"] >= 1.10)]
    print("\n== 交付判据（单票 p95≤21%、夏普≥1.58、3x≥1.10）满足者 ==")
    print(ok[["core", "vt", "variant", "sh", "sh3", "lot_v17", "maxw_p95%"]].to_string() if len(ok) else "无")
    print(f"[DONE {time.time()-t0:.0f}s]")


if __name__ == "__main__":
    main()
