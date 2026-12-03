# -*- coding: utf-8 -*-
"""WP0 Step I：同自由度重建交易腿的公平对比（S5 vs 现役五态 R0），只读研究。

事先登记（运行前固定，不按结果改）：
- 腿菜单（各周期引擎共用、参数一律不为任何周期调）：
    OFF  = AR4.6 进攻腿（CleanDual 全天候候选池 pools_all + JFE 波动仓位 + cn_broad 动量 ETF/国债）
    XA   = 跨资产 ETF 腿（非 A 股宽基 15 只池 Top2 + AllVol_18% 缩放 + 国债）
    BOND = 纯国债
  冰点 30m 模块按原宽度触发，对所有引擎相同（只在非 OFF 日生效）。
- 学习器（对所有引擎完全相同）：状态 s 在训练期内各腿「T 状态 -> T+2 日收益」的平均对数收益最大者胜出；
  样本 <30 天的状态用语义先验（R0: 进攻/极端进攻->OFF，其余->XA；S5: UP->OFF，其余->XA；MA60: up->OFF）。
  腿收益来自整段常数模式物理仿真（相位0、1x 成本）的日收益拼接，仅用于「选映射」；最终成绩一律用真实物理仿真复跑。
- 选择方式：
    WF   ：扩展窗口，测试年 Y∈2021..2026 只用 [2020, Y) 学习；2020 年用语义先验（对称）。
    LOYO ：测试年 Y 用除 Y 及前后各 1 年外的 2020~2026 年份学习（非实时，仅检验单元语义稳定性）。
- 快速刹车（对所有引擎相同的叠加层）：EW 5 日收益 <= -6% 时 T 收盘触发，T..T+4 强制 BOND；高原 X∈{5,6,8}%。
- 自由度对照：S5 8 单元、S5T4（仅趋势 4 态）、R0 5 态、MA60 2 态、常数 OFF/XA。
Part A 先用长历史（2011~2026，EW / CSI1000 代理资产）检验刹车对 2015 股灾的作用（沿用 Step H2 学习器）。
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
sys.path.insert(0, str(ROOT / "research" / "regime_v2"))

from regime_lib import load_market, ar1_regime, s5_labels  # noqa: E402

OUT = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports")
CACHE = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_research")
pd.set_option("display.width", 260); pd.set_option("display.max_columns", 50); pd.set_option("display.max_rows", 300)

DAY = load_market()
DAY = DAY[DAY.index >= "2010-01-01"].copy()


def brake_series(idx, x=0.06, hold=5) -> pd.Series:
    """EW 5 日收益 <= -x 于 T 收盘触发，T..T+hold-1 生效（因果）。"""
    r5 = DAY["ew_close"].pct_change(5).reindex(idx)
    trig = (r5 <= -x).fillna(False).values
    out = np.zeros(len(idx), dtype=bool)
    for i in np.where(trig)[0]:
        out[i:i + hold] = True
    return pd.Series(out, index=idx)


def trend4(lab: pd.Series) -> pd.Series:
    return lab.map(lambda v: v.split("|")[0] if isinstance(v, str) else None)


def ma60_lab(idx) -> pd.Series:
    c = DAY["ew_close"]
    return pd.Series(np.where(c > c.rolling(60).mean(), "up", "dn"), index=DAY.index).reindex(idx)


# ======================= Part A：长历史刹车检验 =======================
def part_a():
    RF = (1.02) ** (1 / 242) - 1
    yr = pd.Series(DAY.index.str[:4].astype(int), index=DAY.index)
    assets = {"EW": DAY["ew_r1"], "CSI1000": DAY["idx_000852"].pct_change()}
    labs = {"S5": s5_labels(DAY, 0.25, 0.7, 60, 2), "R0": ar1_regime(DAY, "idx_000001"), "MA60": ma60_lab(DAY.index)}

    def run(lab, r_eq, mode, brk, cost=0.001):
        fwd = r_eq.shift(-2); ex = fwd - RF
        expo = pd.Series(np.nan, index=DAY.index)
        years = range(2014, 2027) if mode == "loyo" else range(2017, 2027)
        for y in years:
            tr = ((yr >= 2011) & (abs(yr - y) > 1)) if mode == "loyo" else ((yr >= 2011) & (yr < y))
            tr = tr & lab.notna() & ex.notna()
            st = ex[tr].groupby(lab[tr]).agg(["mean", "size"])
            on = set(st[(st["mean"] > 0) & (st["size"] >= 30)].index)
            m = yr == y
            expo[m] = lab[m].isin(on).astype(float)
        if brk is not None:
            expo[brk.reindex(expo.index).fillna(False) & expo.notna()] = 0.0  # 仅作用于测试期
        expo = expo.dropna()
        r = (expo * fwd.reindex(expo.index) + (1 - expo) * RF - expo.diff().abs().fillna(0) * cost).fillna(RF)
        return r

    def ev(r):
        nav = (1 + r).cumprod(); yrs = len(r) / 242
        return (nav.iloc[-1] ** (1 / yrs) - 1) * 100, -(nav / nav.cummax() - 1).min() * 100, r.mean() / r.std() * np.sqrt(242)

    rows = []
    for mode in ("loyo", "wf2017"):
        for an, req in assets.items():
            for nm, lab in labs.items():
                for x in (None, 0.05, 0.06, 0.08):
                    brk = None if x is None else brake_series(DAY.index, x)
                    r = run(lab, req, mode, brk)
                    a, d, s = ev(r)
                    r15 = r[r.index.str.startswith("2015")]
                    rows.append({"mode": mode, "asset": an, "scheme": nm, "brake": "none" if x is None else f"{int(x*100)}%",
                                 "ann": a, "dd": d, "sh": s, "y2015": ((1 + r15).prod() - 1) * 100 if len(r15) else np.nan,
                                 "brk_days%": 0.0 if brk is None else brk.mean() * 100})
    R = pd.DataFrame(rows)
    print("== Part A：长历史刹车检验（策略无关学习器，同 Step H2）==")
    print(R.set_index(["mode", "asset", "scheme", "brake"]).round(2).to_string(), flush=True)
    R.to_parquet(OUT / "wp0_stepi_partA.parquet")


# ======================= Part B：AR4.6 物理仿真 =======================
def part_b():
    import research.factor_mining.ar48_defensive_etf_timing_3layer as etf3
    import research.factor_mining.ar48_offensive_strong_buy_3layer as ob3
    import research.factor_mining.jfe_uncapped_stock_sizing_ab as jfe
    import research.factor_mining.jfe_vol_managed_momentum_ab as jm
    import services.mining.backtest_benchmark as bb_mod
    from scripts.ar1_alpha_experiment import _eval_nav

    FULL_START, FULL_END = jfe.FULL_START, jfe.FULL_END
    src = inspect.getsource(jfe.simulate_uncapped_jfe)
    a = "            etf_target_norm = _pick_etf_weighted(prev_dt, is_off_prev, sig_prev)\n"
    assert src.count(a) == 1
    src = src.replace(a, "            etf_target_norm = ({SAFE_BOND_CODE: 1.0} if reg_prev == 'bond' else _pick_etf_weighted(prev_dt, is_off_prev, sig_prev))\n")
    ns = dict(jfe.__dict__); exec(compile(src, "<sim_stepi>", "exec"), ns)
    SIM = ns["simulate_uncapped_jfe"]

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
    env_all = dict(env); env_all["reg_map"] = {d: "offensive" for d in dates}
    pools_all = ob3.build_offensive_pools_and_early_flags(env_all, FULL_START, FULL_END)["pools"]
    print("sleeves+pools built", f"{time.time()-t0:.0f}s", flush=True)
    specs = {s.spec_id: s for s in jfe.make_specs()}
    SPECS = [specs["JFE_CD_100_vt28_g13_bond"], specs["JFE_DA_100_vt28_g13_bond"]]
    MODE2REG = {"OFF": "offensive", "XA": "balanced", "BOND": "bond"}
    idx = pd.Index(dates)
    yrs = pd.Series(idx.str[:4].astype(int), index=idx)

    def sim1(reg_map, sp, ph=0, cost=1.0, sl=None, start=FULL_START, lot=False):
        e2 = dict(env); e2["reg_map"] = reg_map
        with etf3.scale_costs(cost, "full"):
            nav, meta = SIM(e2, pools_all, rv60, start_date=start, end_date=FULL_END, sl_wb=sl if sl is not None else sl1,
                            spec=sp, anchor_phase=ph, lot_mode=lot)
        return nav, meta

    # ---- 1) 腿收益（常数模式）----
    legs = {}
    for sp in SPECS:
        L = {}
        for m, rg in MODE2REG.items():
            nav, _ = sim1({d: rg for d in dates}, sp)
            L[m] = nav.reindex(idx).pct_change()
        legs[sp.spec_id] = pd.DataFrame(L)
        print(f"legs {sp.spec_id}: " + " ".join(f"{m} sh={_eval_nav((1+legs[sp.spec_id][m].fillna(0)).cumprod())['sharpe']:.2f}" for m in L), flush=True)

    # ---- 2) 周期引擎 ----
    r0 = pd.Series({d: env["reg_map"].get(d, "balanced") for d in dates})
    engines = {"R0": (r0, lambda s: "OFF" if s in ("offensive", "extreme_offensive") else "XA"),
               "MA60": (ma60_lab(idx), lambda s: "OFF" if s == "up" else "XA")}
    s5p = lambda s: "OFF" if isinstance(s, str) and s.startswith("UP") else "XA"
    for cf in (1, 2, 3):
        lab = s5_labels(DAY, 0.25, 0.7, 60, cf).reindex(idx)
        engines[f"S5_cf{cf}"] = (lab, s5p)
        if cf == 2:
            engines["S5T4_cf2"] = (trend4(lab), s5p)

    def learn(lab, leg, train_mask, prior):
        fwd = np.log1p(leg.shift(-2))
        ok = train_mask & lab.notna() & fwd.notna().all(axis=1)
        mp = {}
        for s in lab.dropna().unique():
            mk = ok & (lab == s)
            mp[s] = fwd[mk].mean().idxmax() if mk.sum() >= 30 else prior(s)
        return mp

    def build_modes(lab, prior, leg, how, brk=None):
        mode = pd.Series("XA", index=idx, dtype=object)
        maps = {}
        for y in range(2020, 2027):
            if how == "PRIOR":
                mp = {s: prior(s) for s in lab.dropna().unique()}
            elif how == "WF":
                mp = {s: prior(s) for s in lab.dropna().unique()} if y == 2020 else learn(lab, leg, yrs < y, prior)
            else:  # LOYO
                mp = learn(lab, leg, (yrs - y).abs() > 1, prior)
            maps[y] = mp
            m = yrs == y
            mode[m] = [mp.get(s, prior(s)) if isinstance(s, str) else "XA" for s in lab[m]]
        if brk is not None:
            mode[brk.values] = "BOND"
        return mode, maps

    def stitched(mode, leg):
        m2 = mode.shift(2)
        r = pd.Series([leg.at[d, m] if isinstance(m, str) else 0.0 for d, m in zip(idx, m2)], index=idx).fillna(0.0)
        return r

    def qev(r, lo="2020"):
        r = r[r.index >= lo]
        nav = (1 + r).cumprod(); n = len(r) / 242
        return {"ann": (nav.iloc[-1] ** (1 / n) - 1) * 100, "dd": -(nav / nav.cummax() - 1).min() * 100,
                "sh": r.mean() / r.std() * np.sqrt(242) if r.std() > 0 else 0.0}

    # ---- 3) 快速拼接筛查（含刹车高原、S5 参数高原）----
    qrows = []
    for sp in SPECS:
        leg = legs[sp.spec_id]
        for c in ("OFF", "XA", "BOND"):
            q = qev(leg[c].fillna(0)); qrows.append({"spec": sp.spec_id, "engine": f"CONST_{c}", "how": "-", "brake": "none", **q})
        for en, (lab, prior) in engines.items():
            for how in ("PRIOR", "WF", "LOYO"):
                for x in (None, 0.05, 0.06, 0.08):
                    brk = None if x is None else brake_series(idx, x)
                    mode, _ = build_modes(lab, prior, leg, how, brk)
                    r = stitched(mode, leg)
                    q = qev(r); q21 = qev(r, "2021")
                    qrows.append({"spec": sp.spec_id, "engine": en, "how": how, "brake": "none" if x is None else f"{int(x*100)}%",
                                  **q, "sh21_26": q21["sh"], "off%": (mode == "OFF").mean() * 100, "bond%": (mode == "BOND").mean() * 100,
                                  "sw/yr": (mode != mode.shift()).sum() / (len(mode) / 242)})
    Q = pd.DataFrame(qrows)
    print("\n== 拼接筛查（相位0、1x；仅用于观察，最终以物理仿真为准）==")
    print(Q.set_index(["spec", "engine", "how", "brake"]).round(3).to_string(), flush=True)
    Q.to_parquet(OUT / "wp0_stepi_quick.parquet")

    prow = []
    for sp in SPECS:
        leg = legs[sp.spec_id]
        for er in (0.20, 0.25, 0.30):
            for vp in (0.6, 0.7, 0.8):
                for ma in (40, 60, 90):
                    for cf in (1, 2, 3):
                        lab = s5_labels(DAY, er, vp, ma, cf).reindex(idx)
                        for how in ("WF", "LOYO"):
                            mode, _ = build_modes(lab, s5p, leg, how)
                            q = qev(stitched(mode, leg))
                            prow.append({"spec": sp.spec_id, "er": er, "vp": vp, "ma": ma, "cf": cf, "how": how, **q})
        # R0 阈值扰动在 env 外无法复刻精确五态，用 regime_lib 长历史 R0 复刻版的扰动作对照
        import itertools
        for ob, db, nd, no in itertools.product([47, 52, 57], [27, 30, 33], [1, 2, 3], [2, 3, 4]):
            close = DAY["idx_000001"]; ma20 = close.rolling(20, min_periods=10).mean(); mom = close.pct_change(20) * 100; b = DAY["breadth20"]
            d2 = (((b < db) | ((close < ma20) & (mom < -2))).astype(int).rolling(nd).sum() == nd)
            o3 = (((b >= ob) & (close > ma20) & (mom > 1)).astype(int).rolling(no).sum() == no)
            lab = pd.Series(np.where(d2 & (b <= 18), "P", np.where(d2 | (b < db - 5), "D", np.where(o3, "O", "B"))), index=DAY.index).reindex(idx)
            for how in ("WF", "LOYO"):
                mode, _ = build_modes(lab, lambda s: "OFF" if s == "O" else "XA", leg, how)
                q = qev(stitched(mode, leg))
                prow.append({"spec": sp.spec_id, "fam": "R0perturb", "how": how, **q})
    P = pd.DataFrame(prow); P["fam"] = P["fam"].fillna("S5")
    print("\n== 参数高原（拼接）：S5 81 组(含cf) vs R0 扰动 81 组 ==")
    print(P.groupby(["spec", "how", "fam"])[["ann", "dd", "sh"]].describe(percentiles=[0.1, 0.5, 0.9]).round(3).T.to_string())
    print(P[P.fam == "S5"].groupby(["spec", "how", "cf"])["sh"].median().round(3).to_string(), flush=True)
    P.to_parquet(OUT / "wp0_stepi_plateau.parquet")

    # ---- 4) 物理仿真全套门禁 ----
    def full_block(mode, sp):
        reg = {d: MODE2REG[m] for d, m in zip(idx, mode)}
        res = {k: [] for k in ("ann", "dd", "sh", "cal", "sh3", "anc", "l1", "v17", "r26")}
        for ph in range(5):
            nav, meta = sim1(reg, sp, ph)
            e = _eval_nav(nav)
            res["ann"].append(e["ann_ret_pct"]); res["dd"].append(e["max_dd_pct"]); res["sh"].append(e["sharpe"]); res["cal"].append(e["calmar"])
            for k, seg in (("anc", jfe.SEG_ANCIENT), ("l1", jfe.SEG_MODERN_L1), ("v17", jfe.SEG_VAULT_L2), ("r26", jfe.SEG_2026)):
                res[k].append(etf3.slice_metrics(nav, dates, *seg)["cum_ret_pct"])
            if ph == 0:
                meta0, yrs0, tail0, nav0 = meta, jfe._yearly_rets(nav), jm.compute_monthly_tail_and_ex2025(nav), nav
            nav3, _ = sim1(reg, sp, ph, cost=3.0, sl=sl3)
            res["sh3"].append(_eval_nav(nav3)["sharpe"])
        nav_lot, _ = sim1(reg, sp, 0, sl=slv, start=jfe.SEG_VAULT_L2[0], lot=True)
        row = {k: round(float(np.mean(v)), 3) for k, v in res.items()}
        row.update({"ex25_ann": tail0.get("ex25_ann_pct"), "ex25_sh": tail0.get("ex25_sharpe"), "worst_m": tail0.get("worst_month_pct"),
                    "lot_v17": _eval_nav(nav_lot)["cum_ret_pct"], "trades": meta0.get("stock_trades"),
                    "off%": round((mode == "OFF").mean() * 100, 1), **yrs0})
        return row, nav0

    frows = []
    for sp in SPECS:
        leg = legs[sp.spec_id]
        cands = [("R0", "PRIOR", None), ("R0", "WF", None), ("R0", "LOYO", None), ("R0", "WF", 0.06),
                 ("S5_cf2", "PRIOR", None), ("S5_cf2", "WF", None), ("S5_cf2", "LOYO", None), ("S5_cf2", "WF", 0.06),
                 ("S5T4_cf2", "WF", None), ("MA60", "WF", None)]
        for en, how, x in cands:
            lab, prior = engines[en]
            mode, maps = build_modes(lab, prior, leg, how, None if x is None else brake_series(idx, x))
            row, nav0 = full_block(mode, sp)
            fid = np.corrcoef(nav0.reindex(idx).pct_change().fillna(0), stitched(mode, leg))[0, 1]
            row.update({"spec": sp.spec_id, "engine": en, "how": how, "brake": "none" if x is None else f"{int(x*100)}%", "fid_corr": round(fid, 3)})
            frows.append(row)
            print(f"  {sp.spec_id[:6]} {en:9s} {how:5s} brk={row['brake']:4s} ann={row['ann']:+.2f} dd={row['dd']:.2f} sh={row['sh']:.3f} "
                  f"sh3={row['sh3']:.3f} cal={row['cal']:.2f} ex25={row['ex25_sh']} lot={row['lot_v17']:.1f} off%={row['off%']} fid={fid:.3f} | "
                  + " ".join(f"{y}:{row.get('y'+str(y))}" for y in range(2020, 2027)), flush=True)
            if sp is SPECS[0] and how in ("WF", "LOYO") and x is None:
                print("     maps:", {y: dict(sorted(m.items())) for y, m in maps.items() if y in (2021, 2023, 2026)}, flush=True)
        print(f"  [{sp.spec_id} done {time.time()-t0:.0f}s]", flush=True)
    F = pd.DataFrame(frows)
    F.to_parquet(OUT / "wp0_stepi_full.parquet")
    print("\n== 物理仿真全套门禁（5相位均值）==")
    print(F.set_index(["spec", "engine", "how", "brake"]).round(3).to_string())
    print(f"[DONE {time.time()-t0:.0f}s]")


if __name__ == "__main__":
    part_a()
    part_b()
