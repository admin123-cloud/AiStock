# -*- coding: utf-8 -*-
"""WP0 Step H2：消除学习器冷启动后的公平对比（只读）。
A) 留一年交叉验证（LOYO）：测试年 Y 的状态->仓位映射用「除 Y 及其前后各 1 年隔离带外的全部年份」学习（对称地用于所有方案；非实时，仅检验单元语义跨期稳定性）
B) 晚启动 walk-forward：样本外 2017~2026（训练 2011~2016 已覆盖牛/灾/熊各一轮）
"""
import sys
import numpy as np
import pandas as pd
sys.path.insert(0, r"F:\Aistock\code\research\regime_v2")
from regime_lib import load_market, ar1_regime, s5_labels  # noqa

day = load_market(); day = day[day.index >= "2010-01-01"].copy()
RF = (1.02) ** (1 / 242) - 1
yr = pd.Series(day.index.str[:4].astype(int), index=day.index)
ASSETS = {"EW": day["ew_r1"], "CSI1000": day["idx_000852"].pct_change(), "HS300": day["idx_000300"].pct_change()}
LABS = {"S5": s5_labels(day, 0.25, 0.7, 60, 2), "S5_cf3": s5_labels(day, 0.25, 0.7, 60, 3), "R0": ar1_regime(day, "idx_000001"),
        "MA60": pd.Series(np.where(day["ew_close"] > day["ew_close"].rolling(60).mean(), "up", "dn"), index=day.index)}


def run(lab, r_eq, mode, cost=0.001):
    fwd = r_eq.shift(-2); ex = fwd - RF
    expo = pd.Series(np.nan, index=day.index)
    years = range(2014, 2027) if mode == "loyo" else range(2017, 2027)
    for y in years:
        if mode == "loyo":
            tr = (yr >= 2011) & (abs(yr - y) > 1)
        else:
            tr = (yr >= 2011) & (yr < y)
        tr = tr & lab.notna() & ex.notna()
        st = ex[tr].groupby(lab[tr]).agg(["mean", "size"])
        on = set(st[(st["mean"] > 0) & (st["size"] >= 30)].index)
        m = yr == y
        expo[m] = lab[m].isin(on).astype(float)
    expo = expo.dropna()
    r = (expo * fwd.reindex(expo.index) + (1 - expo) * RF - expo.diff().abs().fillna(0) * cost).fillna(RF)
    return r, expo


def ev(r):
    nav = (1 + r).cumprod(); yrs = len(r) / 242
    return (nav.iloc[-1] ** (1 / yrs) - 1) * 100, -(nav / nav.cummax() - 1).min() * 100, r.mean() / r.std() * np.sqrt(242)


rows = []
for mode in ("loyo", "wf2017"):
    for an, req in ASSETS.items():
        bh = req.shift(-2)
        bh = bh[(bh.index >= ("2014" if mode == "loyo" else "2017"))].dropna()
        a, d, s = ev(bh)
        rows.append({"mode": mode, "asset": an, "scheme": "B&H", "ann": a, "dd": d, "sh": s})
        for nm, lab in LABS.items():
            for cm in (0.001, 0.003):
                r, e = run(lab, req, mode, cm)
                a, d, s = ev(r)
                row = {"mode": mode, "asset": an, "scheme": nm + ("" if cm == 0.001 else "_3x"), "ann": a, "dd": d, "sh": s, "expo": e.mean()}
                if cm == 0.001:
                    for lo, hi, tag in ((2014, 2019, "sh14_19"), (2017, 2019, "sh17_19"), (2020, 2026, "sh20_26")):
                        rr = r[(r.index.str[:4].astype(int) >= lo) & (r.index.str[:4].astype(int) <= hi)]
                        row[tag] = ev(rr)[2] if len(rr) > 100 else np.nan
                rows.append(row)
R = pd.DataFrame(rows)
pd.set_option("display.width", 250); pd.set_option("display.max_rows", 200)
for mode in ("loyo", "wf2017"):
    print(f"\n== {mode} ==")
    print(R[R["mode"] == mode].drop(columns="mode").set_index(["asset", "scheme"]).round(3).to_string())
