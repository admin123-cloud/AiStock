# -*- coding: utf-8 -*-
"""WP0 Step J：B 分层组合 + R0 是否过拟合（只读研究）。

事先登记（运行前固定）：
J1 长历史样本外（R0 阈值诞生前的 2011~2019，与 2020~2026 分开报告），策略无关的个股动量腿代理：
   - 代理腿 P1「近高突破」：流动性前 70%，dist_hi60 最高且 ret20>0 的 50 只等权；P2「60 日动量」：ret60 最高 50 只。
     T 收盘选股，赚 T+1→T+2 收益（保守跳一日），5 组错期持有 5 日；开关关闭时持现金(2%/年)；成本：在场时每日 1/5 换手×0.3% 双边，开关切换 0.15%。
   - 开关：R0 复刻（AR1 五态：off_b52/def_b30/hard25/panic18/n_def2/n_off3，进攻+极端进攻=开）及 81 组阈值扰动
     （off_b{47,52,57}×def_b{27,30,33}×n_def{1,2,3}×n_off{2,3,4}），对照 S5 UP、MA60、常开。固定语义映射，不学习。
   - 过拟合判据：中心参数在 81 组中的分位、扰动组夏普分布，2011~2019 与 2020~2026 是否同向。
J2 AR4.6 物理仿真 2020~2026：用 env 宽度 + 上证复刻 R0，固定语义映射（开->OFF，其余->XA），81 组扰动全套门禁（CD）。
J3 B 分层：R0（env 原值）负责 OFF；非 OFF 日按 S5 单元在 XA/BOND 间分配：
   B1 RANGE_hi|calm->BOND（主假设：长历史稳定负单元）；B2 DOWN|*->BOND；B3 *|hot->BOND；
   B4 OFF 仅当 R0 进攻且 S5 非 DOWN；B1_CTRL：B1 的 BOND 日掩码整体平移 242 日（同数量同聚集、打乱时点）。
"""
from __future__ import annotations

import inspect
import itertools
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(r"F:\Aistock\code")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "research" / "regime_v2"))
from regime_lib import load_market, s5_labels, CACHE  # noqa: E402

OUT = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports")
pd.set_option("display.width", 260); pd.set_option("display.max_columns", 50); pd.set_option("display.max_rows", 300)
DAY = load_market(); DAY = DAY[DAY.index >= "2010-01-01"].copy()
RF = (1.02) ** (1 / 242) - 1


def r0_custom(close: pd.Series, b: pd.Series, off_b=52, def_b=30, def_hard=25, panic_b=18, n_def=2, n_off=3) -> pd.Series:
    ma20 = close.rolling(20, min_periods=10).mean(); mom20 = close.pct_change(20) * 100
    d2 = ((b < def_b) | ((close < ma20) & (mom20 < -2))).astype(int).rolling(n_def, min_periods=n_def).sum() == n_def
    o3 = ((b >= off_b) & (close > ma20) & (mom20 > 1)).astype(int).rolling(n_off, min_periods=n_off).sum() == n_off
    return pd.Series(np.where(d2 & (b <= panic_b), "P", np.where(d2 | (b < def_hard), "D", np.where(o3, "O", "B"))), index=close.index)


GRID = list(itertools.product([47, 52, 57], [27, 30, 33], [1, 2, 3], [2, 3, 4]))


def ev(r):
    nav = (1 + r).cumprod(); n = len(r) / 242
    return {"ann": (nav.iloc[-1] ** (1 / n) - 1) * 100, "dd": -(nav / nav.cummax() - 1).min() * 100,
            "sh": r.mean() / r.std() * np.sqrt(242) if r.std() > 0 else 0.0}


# ======================= J1 =======================
def j1():
    t0 = time.time()
    st = pd.read_parquet(CACHE / "stock_feat_2010_2026.parquet", columns=["code", "trade_date", "r1", "ret20", "ret60", "amt20", "dist_hi60", "seasoned"])
    st = st[st["trade_date"] >= "2009-12-01"]
    pos = {d: i for i, d in enumerate(DAY.index)}
    # r1 = 已清洗的当日复权 close-close 收益（含隔夜）。注意勿用 f1（次日 open->close）：A 股 T+1 制度下隔夜收益系统性为负，
    # 只算日内会把动量组合从约 -18%/年虚增到 +58%/年（已诊断，见 scratch/mom_leg_diag.py）。
    rr = st[["code", "trade_date", "r1"]].copy(); rr["p"] = rr["trade_date"].map(pos); rr = rr.dropna(subset=["p"])
    sel = st[st["seasoned"] & st["trade_date"].isin(pos)].copy()
    sel["liq"] = sel.groupby("trade_date")["amt20"].rank(pct=True)
    sel = sel[sel["liq"] >= 0.30]
    legs = {}
    for nm, key, cond in (("P1_nearhi", "dist_hi60", lambda d: d["ret20"] > 0), ("P2_mom60", "ret60", lambda d: d["ret60"].notna())):
        s = sel[cond(sel)].copy()
        s["rk"] = s.groupby("trade_date")[key].rank(ascending=False, method="first")
        top = s[s["rk"] <= 50][["code", "trade_date"]].copy(); top["p"] = top["trade_date"].map(pos)
        # T 收盘选股，跳过 T+1，持有期为 T+2..T+6 共 5 日（5 组错期，每日组合 = k=2..6 五个队列等权）
        parts = []
        for k in range(2, 7):
            t = top.assign(p=top["p"] + k).merge(rr[["code", "p", "r1"]], on=["code", "p"], how="left")
            t["r1"] = t["r1"].fillna(0.0)  # 停牌按 0
            parts.append(t.groupby("p")["r1"].mean())
        leg = pd.concat(parts, axis=1).mean(axis=1)
        leg = leg[(leg.index >= 0) & (leg.index < len(DAY))]
        legs[nm] = pd.Series(leg.values, index=DAY.index[leg.index.astype(int)]).reindex(DAY.index)
    print(f"legs built {time.time()-t0:.0f}s", flush=True)
    b = DAY["breadth20"]; close = DAY["idx_000001"]
    sw = {f"R0g_{ob}_{db}_{nd}_{no}": r0_custom(close, b, ob, db, db - 5, 18, nd, no).isin(["O"]) for ob, db, nd, no in GRID}
    center = "R0g_52_30_2_3"
    s5 = s5_labels(DAY, 0.25, 0.7, 60, 2)
    others = {"S5_UP": s5.fillna("").str.startswith("UP"), "MA60": DAY["ew_close"] > DAY["ew_close"].rolling(60).mean(),
              "ALWAYS": pd.Series(True, index=DAY.index)}
    rows = []
    for leg_nm, leg in legs.items():
        for nm, on in {**sw, **others}.items():
            e = on.astype(float).shift(2)  # T 收盘开关 -> T+2 日收益（与腿的跳一日一致）
            r = e * leg + (1 - e) * RF - e * (0.2 * 0.003) - e.diff().abs() * 0.0015
            r = r.dropna()
            row = {"leg": leg_nm, "sw": nm, "on%": on.mean() * 100}
            for tag, lo, hi in (("11_19", "2011", "2020"), ("20_26", "2020", "2027"), ("14_19", "2014", "2020")):
                q = ev(r[(r.index >= lo) & (r.index < hi)])
                row.update({f"sh{tag}": q["sh"], f"ann{tag}": q["ann"], f"dd{tag}": q["dd"]})
            # 条件超额：开 vs 关 日的腿日均收益（年化 %）
            for tag, lo, hi in (("11_19", "2011", "2020"), ("20_26", "2020", "2027")):
                m = (leg.index >= lo) & (leg.index < hi) & leg.notna()
                o = on.shift(2).astype("boolean").fillna(False).astype(bool)
                row[f"onR{tag}"] = leg[m & o].mean() * 242 * 100
                row[f"offR{tag}"] = leg[m & ~o].mean() * 242 * 100
            rows.append(row)
    R = pd.DataFrame(rows)
    R.to_parquet(OUT / "wp0_stepj1.parquet")
    print("\n== J1 长历史：个股动量腿代理 × 开关（固定语义映射）==")
    show = R[R["sw"].isin([center] + list(others))]
    print(show.set_index(["leg", "sw"]).round(2).to_string())
    g = R[R["sw"].str.startswith("R0g")]
    print("\n-- R0 81 组扰动分布 --")
    print(g.groupby("leg")[["sh11_19", "sh14_19", "sh20_26", "onR11_19", "offR11_19", "onR20_26", "offR20_26"]].describe(percentiles=[0.1, 0.5, 0.9]).round(2).T.to_string())
    for leg_nm in legs:
        gg = g[g.leg == leg_nm]
        c = gg[gg.sw == center].iloc[0]
        print(f"[{leg_nm}] 中心参数分位：sh11_19={(gg.sh11_19 < c.sh11_19).mean():.2f} sh20_26={(gg.sh20_26 < c.sh20_26).mean():.2f}；"
              f"扰动组 sh11_19 与 sh20_26 秩相关={gg[['sh11_19','sh20_26']].corr(method='spearman').iloc[0,1]:.2f}", flush=True)
    for k in ("off_b", "def_b", "n_def", "n_off"):
        pos = ["off_b", "def_b", "n_def", "n_off"].index(k)
        gg = g.assign(v=g.sw.str.split("_").str[pos + 1].astype(int))
        print(f"  按 {k}:", gg.groupby(["leg", "v"])[["sh11_19", "sh20_26"]].median().round(2).to_dict("index"), flush=True)


# ======================= J2 / J3 =======================
def j23():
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
    ns = dict(jfe.__dict__); exec(compile(src, "<sim_stepj>", "exec"), ns)
    SIM = ns["simulate_uncapped_jfe"]

    t0 = time.time()
    env = etf3.load_isolated_modern_env(FULL_START, FULL_END, include_commodity=True, use_layer1_cache=False)
    dates = env["dates"]; idx = pd.Index(dates)
    rv60 = jm.build_whitebox_and_unscaled_vol_signals(env)["ar_rvol"][60]
    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])
    with etf3.scale_costs(1.0, "full"):
        sl1 = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
        slv = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if d >= jfe.SEG_VAULT_L2[0]], env["breadth_map"], env["by_date_pit"], sel_pan)
    with etf3.scale_costs(3.0, "full"):
        sl3 = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
    env_all = dict(env); env_all["reg_map"] = {d: "offensive" for d in dates}
    pools_all = ob3.build_offensive_pools_and_early_flags(env_all, FULL_START, FULL_END)["pools"]
    print("env/sleeves/pools", f"{time.time()-t0:.0f}s", flush=True)
    specs = {s.spec_id: s for s in jfe.make_specs()}
    CD, DA = specs["JFE_CD_100_vt28_g13_bond"], specs["JFE_DA_100_vt28_g13_bond"]

    def sim1(reg, sp, ph=0, cost=1.0, sl=None, start=FULL_START, lot=False):
        e2 = dict(env); e2["reg_map"] = reg
        with etf3.scale_costs(cost, "full"):
            return SIM(e2, pools_all, rv60, start_date=start, end_date=FULL_END, sl_wb=sl if sl is not None else sl1, spec=sp, anchor_phase=ph, lot_mode=lot)

    def full_block(reg, sp, lite=False):
        res = {k: [] for k in ("ann", "dd", "sh", "cal", "sh3")}
        for ph in range(5):
            nav, meta = sim1(reg, sp, ph)
            e = _eval_nav(nav)
            res["ann"].append(e["ann_ret_pct"]); res["dd"].append(e["max_dd_pct"]); res["sh"].append(e["sharpe"]); res["cal"].append(e["calmar"])
            if ph == 0:
                yrs0, tail0 = jfe._yearly_rets(nav), jm.compute_monthly_tail_and_ex2025(nav)
            res["sh3"].append(_eval_nav(sim1(reg, sp, ph, cost=3.0, sl=sl3)[0])["sharpe"])
        row = {k: round(float(np.mean(v)), 3) for k, v in res.items()}
        row.update({"ex25_sh": tail0.get("ex25_sharpe"), "ex25_ann": tail0.get("ex25_ann_pct")})
        if not lite:
            row["lot_v17"] = round(_eval_nav(sim1(reg, sp, 0, sl=slv, start=jfe.SEG_VAULT_L2[0], lot=True)[0])["cum_ret_pct"], 1)
            row.update(yrs0)
        return row

    r0env = {d: env["reg_map"].get(d, "balanced") for d in dates}
    # ---- J2：R0 复刻与扰动 ----
    b_env = pd.Series({d: float(env["breadth_map"].get(d, np.nan)) for d in dates})
    b_full = DAY["breadth20"].copy(); b_full.loc[b_env.index] = b_env.values  # 2020 前用自建宽度做预热
    close = DAY["idx_000001"]
    def rep(ob, db, nd, no):
        lab = r0_custom(close, b_full, ob, db, db - 5, 18, nd, no).reindex(idx)
        return {d: ("offensive" if v == "O" else "balanced") for d, v in lab.items()}
    rc = rep(52, 30, 2, 3)
    off_env = np.array([r0env[d] in ("offensive", "extreme_offensive") for d in dates]); off_rep = np.array([rc[d] == "offensive" for d in dates])
    print(f"[J2] 复刻进攻日一致率={np.mean(off_env == off_rep)*100:.1f}%  env进攻日={off_env.mean()*100:.1f}% 复刻={off_rep.mean()*100:.1f}%", flush=True)
    rows2 = []
    base_fix = {d: ("offensive" if r0env[d] in ("offensive", "extreme_offensive") else "balanced") for d in dates}
    for nm, reg in (("R0env_raw", r0env), ("R0env_2state", base_fix)):
        row = full_block(reg, CD, lite=True); row.update({"cfg": nm}); rows2.append(row)
        print(f"  {nm:22s} sh={row['sh']:.3f} sh3={row['sh3']:.3f} ann={row['ann']:.1f} dd={row['dd']:.1f} ex25={row['ex25_sh']}", flush=True)
    for ob, db, nd, no in GRID:
        reg = rep(ob, db, nd, no)
        row = full_block(reg, CD, lite=True)
        row.update({"cfg": f"R0g_{ob}_{db}_{nd}_{no}", "off%": round(np.mean([reg[d] == "offensive" for d in dates]) * 100, 1)})
        rows2.append(row)
    R2 = pd.DataFrame(rows2); R2.to_parquet(OUT / "wp0_stepj2.parquet")
    g = R2[R2.cfg.str.startswith("R0g")]
    c = g[g.cfg == "R0g_52_30_2_3"].iloc[0]
    print(f"[J2 {time.time()-t0:.0f}s] 复刻中心 sh={c.sh:.3f} sh3={c.sh3:.3f}；中心在 81 组中分位={(g.sh < c.sh).mean():.2f}")
    print(g[["sh", "sh3", "ann", "dd", "ex25_sh", "off%"]].describe(percentiles=[0.1, 0.25, 0.5, 0.75, 0.9]).round(3).to_string())
    for pos, k in enumerate(["off_b", "def_b", "n_def", "n_off"]):
        gg = g.assign(v=g.cfg.str.split("_").str[pos + 1].astype(int))
        print(f"  按 {k}:", gg.groupby("v")["sh"].median().round(3).to_dict(), flush=True)

    # ---- J3：B 分层 ----
    s5 = s5_labels(DAY, 0.25, 0.7, 60, 2).reindex(idx)
    is_off = pd.Series(off_env, index=idx)
    def mk(bond_mask=None, off_mask=None):
        om = is_off if off_mask is None else off_mask
        bm = pd.Series(False, index=idx) if bond_mask is None else bond_mask
        return {d: ("offensive" if om[d] else ("bond" if bm[d] else "balanced")) for d in dates}
    s5s = s5.fillna("")
    m1 = (~is_off) & (s5s == "RANGE_hi|calm")
    variants = {
        "B0_R0env_2state": mk(),
        "B1_RANGEhi_calm_BOND": mk(m1),
        "B2_DOWN_BOND": mk((~is_off) & s5s.str.startswith("DOWN")),
        "B3_hot_BOND": mk((~is_off) & s5s.str.endswith("hot")),
        "B4_OFF_noS5DOWN": mk(off_mask=is_off & ~s5s.str.startswith("DOWN")),
        "B1_CTRL_shift242": mk(pd.Series(np.roll(m1.values, 242), index=idx) & ~is_off),
    }
    rows3 = []
    for sp in (CD, DA):
        for nm, reg in variants.items():
            row = full_block(reg, sp)
            row.update({"spec": sp.spec_id[:6], "variant": nm, "bond%": round(np.mean([reg[d] == "bond" for d in dates]) * 100, 1)})
            rows3.append(row)
            print(f"  {sp.spec_id[:6]} {nm:22s} sh={row['sh']:.3f} sh3={row['sh3']:.3f} ann={row['ann']:.1f} dd={row['dd']:.1f} cal={row['cal']:.2f} "
                  f"ex25={row['ex25_sh']} lot={row['lot_v17']} bond%={row['bond%']} | " + " ".join(f"{y}:{row.get('y'+str(y))}" for y in range(2020, 2027)), flush=True)
    R3 = pd.DataFrame(rows3); R3.to_parquet(OUT / "wp0_stepj3.parquet")
    print(f"[DONE {time.time()-t0:.0f}s]")


if __name__ == "__main__":
    j1()
    j23()
