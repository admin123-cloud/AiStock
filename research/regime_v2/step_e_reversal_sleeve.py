# -*- coding: utf-8 -*-
"""WP0 Step E：S5 状态条件「超跌反转」独立卫星仿真（2011~2026，只读）。

事先登记（不优化）规则：
- 激活单元：RANGE_lo|hot、DOWN|hot（Step D 中 81 组网格两时代同号为正的单元）
- 选股：上市满60日、当日 20 日均额前 70%、收盘价>=2元、非疑似ST（近60日最大|涨跌|<5.5%且≥2次触及±4.8%判为疑似ST）、
  按 ret20 升序取最超跌 N=10 只；T 收盘决策 -> T+1 开盘买（开盘涨停价附近跳过）
- 持有 H=5 个交易日，到期日开盘卖（开盘跌停顺延）；分 H 批滚动建仓（每个激活日投入 1/H 卫星资金）
- 闲置资金年化 2% 计息；成本 买 0.105% / 卖 0.155%（1x），另报 3x
对照组：
- C_EW：同一时点同一资金计划买入全体可选股等权（剥离选股 Alpha）
- ALWAYS：不看周期、每日都执行超跌反转（剥离周期价值）
- NEG：只在 RANGE_hi|calm 执行超跌反转（负对照）
"""
import sys
import itertools
import numpy as np
import pandas as pd
sys.path.insert(0, r"F:\Aistock\code\research\regime_v2")
from regime_lib import CACHE, load_market, s5_labels  # noqa

pd.set_option("display.width", 250); pd.set_option("display.max_columns", 40)
BUY, SELL, CASH_Y = 0.00105, 0.00155, 0.02
N, H = 10, 5

day = load_market()
day = day[day.index >= "2010-01-01"].copy()
st = pd.read_parquet(CACHE / "stock_feat_2010_2026.parquet",
                     columns=["code", "trade_date", "r1", "ret20", "amt20", "seasoned", "adj_close", "adj_open", "close_raw"])
st = st[st["trade_date"] >= "2010-01-01"]
st = st.sort_values(["code", "trade_date"])
g = st.groupby("code", sort=False)
a = st["r1"].abs()
st["st_like"] = (g["r1"].transform(lambda s: s.abs().rolling(60, min_periods=20).max()) < 0.055) & \
                (a.ge(0.048).groupby(st["code"]).transform(lambda s: s.rolling(60, min_periods=20).sum()) >= 2)
st["lim"] = np.where(st["code"].str.startswith("68") | (st["code"].str.startswith("30") & (st["trade_date"] >= "2020-08-24")), 0.20, 0.10)
st["liq_rk"] = st.groupby("trade_date")["amt20"].rank(pct=True)
elig = st[st["seasoned"] & (st["liq_rk"] >= 0.30) & (st["close_raw"] >= 2.0) & (~st["st_like"]) & st["ret20"].notna()]
dates = sorted(day.index[day.index >= "2011-01-01"])
di = {d: i for i, d in enumerate(dates)}
AO = st.pivot(index="trade_date", columns="code", values="adj_open").reindex(dates)
AC = st.pivot(index="trade_date", columns="code", values="adj_close").reindex(dates)
LIM = st.pivot(index="trade_date", columns="code", values="lim").reindex(dates).ffill()
codes = {c: j for j, c in enumerate(AO.columns)}
AOv, ACv, LIMv = AO.values, AC.values, LIM.values
pick_rev = {d: grp.nsmallest(N, "ret20")["code"].tolist() for d, grp in elig.groupby("trade_date")}
_rng = np.random.default_rng(20261202)
pick_all = {d: list(_rng.choice(grp["code"].values, size=min(N, len(grp)), replace=False)) for d, grp in elig.groupby("trade_date")}  # 同集中度随机10只对照


def simulate(active: pd.Series, picks: dict, cost_mult=1.0):
    """active: 日期->bool（T 收盘判定）。返回日度 NAV（收盘口径）。"""
    cash, nav = 1.0, []
    pos = []  # dict(j, sh, exit_i)
    bc, sc = BUY * cost_mult, SELL * cost_mult
    rf = (1 + CASH_Y) ** (1 / 242) - 1
    expo = []
    for i, d in enumerate(dates):
        cash *= (1 + rf)
        # 1) 到期卖出（开盘），跌停开盘顺延
        keep = []
        for p in pos:
            if i >= p["exit_i"]:
                o = AOv[i, p["j"]]; pc = ACv[i - 1, p["j"]]
                if np.isnan(o):
                    keep.append(p); continue
                if pc > 0 and o / pc - 1 <= -(LIMv[i, p["j"]] - 0.005):
                    keep.append(p); continue
                cash += p["sh"] * o * (1 - sc)
            else:
                keep.append(p)
        pos = keep
        # 2) 新批次买入（昨日收盘激活）
        if i > 0 and bool(active.get(dates[i - 1], False)):
            cand = picks.get(dates[i - 1], [])
            eq_open = cash + sum(p["sh"] * (AOv[i, p["j"]] if not np.isnan(AOv[i, p["j"]]) else ACv[i - 1, p["j"]]) for p in pos)
            budget = min(cash, eq_open / H)
            buys = []
            for c in cand:
                j = codes.get(c)
                if j is None:
                    continue
                o = AOv[i, j]; pc = ACv[i - 1, j]
                if np.isnan(o) or np.isnan(pc) or o / pc - 1 >= LIMv[i, j] - 0.005:
                    continue
                buys.append((j, o))
            if buys and budget > 1e-9:
                per = budget / len(buys)
                for j, o in buys:
                    pos.append({"j": j, "sh": per * (1 - bc) / o, "exit_i": i + H})
                cash -= budget
        mv = 0.0
        for p in pos:
            c = ACv[i, p["j"]]
            if np.isnan(c):
                c = np.nan_to_num(ACv[max(0, i - 1), p["j"]])
            mv += p["sh"] * c
        nav.append(cash + mv)
        expo.append(mv / (cash + mv))
    return pd.Series(nav, index=dates), float(np.mean(expo))


def ev(nav):
    r = nav.pct_change().dropna()
    yrs = len(nav) / 242
    ann = (nav.iloc[-1] / nav.iloc[0]) ** (1 / yrs) - 1
    dd = (nav / nav.cummax() - 1).min()
    sh = r.mean() / r.std() * np.sqrt(242) if r.std() > 0 else 0
    return ann * 100, -dd * 100, sh


def seg(nav, lo, hi):
    s = nav[(nav.index >= lo) & (nav.index < hi)]
    return ev(s / s.iloc[0]) if len(s) > 30 else (np.nan,) * 3


def ex2025(nav):
    r = nav.pct_change().dropna()
    r = r[~r.index.str.startswith("2025")]
    return ev((1 + r).cumprod())


ACTIVE_CELLS = ("RANGE_lo|hot", "DOWN|hot")
rows, yearly = [], {}
grid = list(itertools.product([0.20, 0.25, 0.30], [0.6, 0.7, 0.8], [40, 60, 90]))
for er, vp, ma in grid:
    lab = s5_labels(day, er, vp, ma, 2)
    act = lab.isin(ACTIVE_CELLS)
    for name, a_, pk in [("REV@S5", act, pick_rev), ("EW@S5", act, pick_all)]:
        for cm in (1.0, 3.0):
            nav, ex = simulate(a_, pk, cm)
            A, D, S = ev(nav)
            r = {"er": er, "vp": vp, "ma": ma, "arm": name, "cost": cm, "ann": A, "mdd": D, "sharpe": S, "expo": ex,
                 "act_days%": 100 * act.loc[dates].mean()}
            for nm_, lo, hi in [("A11_17", "2011", "2018"), ("B18_26", "2018", "2027"), ("V2507", "2025-07", "2027")]:
                r[nm_ + "_ann"], _, r[nm_ + "_sh"] = seg(nav, lo, hi)
            r["ex25_ann"], _, r["ex25_sh"] = ex2025(nav)
            rows.append(r)
            if (er, vp, ma) == (0.25, 0.7, 60) and cm == 1.0:
                yearly[name] = nav.groupby(nav.index.str[:4]).last().pct_change() * 100
                yearly[name].iloc[0] = (nav.groupby(nav.index.str[:4]).last().iloc[0] - 1) * 100
    print("grid", er, vp, ma, "done", flush=True)

# 不看周期 / 负对照（仅中心参数）
lab_c = s5_labels(day, 0.25, 0.7, 60, 2)
for name, a_ in [("REV@ALWAYS", pd.Series(True, index=day.index)), ("REV@NEG_RANGEhi_calm", lab_c.eq("RANGE_hi|calm"))]:
    for cm in (1.0, 3.0):
        nav, ex = simulate(a_, pick_rev, cm)
        A, D, S = ev(nav)
        r = {"er": 0.25, "vp": 0.7, "ma": 60, "arm": name, "cost": cm, "ann": A, "mdd": D, "sharpe": S, "expo": ex,
             "act_days%": 100 * a_.reindex(dates).fillna(False).mean()}
        for nm_, lo, hi in [("A11_17", "2011", "2018"), ("B18_26", "2018", "2027"), ("V2507", "2025-07", "2027")]:
            r[nm_ + "_ann"], _, r[nm_ + "_sh"] = seg(nav, lo, hi)
        r["ex25_ann"], _, r["ex25_sh"] = ex2025(nav)
        rows.append(r)
        if cm == 1.0:
            yearly[name] = nav.groupby(nav.index.str[:4]).last().pct_change() * 100
            yearly[name].iloc[0] = (nav.groupby(nav.index.str[:4]).last().iloc[0] - 1) * 100

R = pd.DataFrame(rows)
R.to_parquet(r"F:\Aistock\storage\artifacts\factor_mining\reports\wp0_stepe_sleeve.parquet")
cols = ["ann", "mdd", "sharpe", "expo", "act_days%", "A11_17_ann", "A11_17_sh", "B18_26_ann", "B18_26_sh", "V2507_ann", "ex25_ann", "ex25_sh"]
print("\n== 中心点 er=0.25 vp=0.7 ma=60 cf=2 ==")
print(R[(R.er == 0.25) & (R.vp == 0.7) & (R.ma == 60)].set_index(["arm", "cost"])[cols].round(2))
print("\n== 27 组网格分布（REV@S5 vs EW@S5）==")
for cm in (1.0, 3.0):
    t = R[(R.cost == cm) & R.arm.isin(["REV@S5", "EW@S5"])]
    print(f"-- cost {cm}x"); print(t.groupby("arm")[["ann", "sharpe", "mdd", "A11_17_sh", "B18_26_sh", "ex25_sh"]].describe().T.round(2).to_string())
    p = t.pivot_table(index=["er", "vp", "ma"], columns="arm", values="sharpe")
    print("REV 夏普 > EW 夏普 的网格比例:", round((p["REV@S5"] > p["EW@S5"]).mean(), 3),
          " REV 3段夏普均>0 比例:", round(((t[t.arm == "REV@S5"][["A11_17_sh", "B18_26_sh", "ex25_sh"]] > 0).all(axis=1)).mean(), 3))
print("\n== 逐年收益 %（中心点，1x）==")
print(pd.DataFrame(yearly).round(1).T.to_string())
