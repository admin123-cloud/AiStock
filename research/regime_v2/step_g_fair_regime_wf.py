# -*- coding: utf-8 -*-
"""WP0 Step G：策略无关的公平周期对比（walk-forward 状态→仓位学习器），只读研究。

动机：AR4.8/4.9 交易腿是在现役五态（R0）上共同进化、且在 2020~2026 上调过的，直接把它套在新周期上不公平。
做法：所有周期方案使用「完全相同」的极简学习器，不带任何 AR 交易腿：
- 资产：A 股权益（三选：全A等权 EW / 沪深300 / 中证1000）与现金（年化 2%）
- 学习器（逐年扩展窗口 walk-forward）：对 Y 年，只用 Y 年之前数据计算每个状态下「次日权益超额收益」均值，
  均值>0 的状态在 Y 年持有权益（100%），否则持现金；样本 <30 天的状态默认现金
- 执行：T 日收盘状态 -> 作用于 T+2 日收益（保守跳过一日，覆盖 T+1 开盘成交的隔夜缺口）
- 成本：每次切换单边 0.1%（1x）/ 0.3%（3x）
- 样本外：2014-01 ~ 2026-11（训练起点 2011-01）
同时对 R0 阈值做 ±扰动（宽度 52/30/25/18 各 ±10%、确认天数 2/3 ±1）检查现役五态自身是否过拟合。
"""
import sys
import itertools
import numpy as np
import pandas as pd
sys.path.insert(0, r"F:\Aistock\code\research\regime_v2")
from regime_lib import load_market, ar1_regime, s5_labels  # noqa

pd.set_option("display.width", 250); pd.set_option("display.max_columns", 40); pd.set_option("display.max_rows", 200)
day = load_market()
day = day[day.index >= "2010-01-01"].copy()
RF = (1.02) ** (1 / 242) - 1
ASSETS = {"EW": day["ew_r1"], "HS300": day["idx_000300"].pct_change(), "CSI1000": day["idx_000852"].pct_change()}


def ar1_custom(day, off_b=52, def_b=30, def_hard=25, panic_b=18, n_def=2, n_off=3, anchor="idx_000001"):
    close = day[anchor]; ma20 = close.rolling(20, min_periods=10).mean(); mom20 = close.pct_change(20) * 100
    b = day["breadth20"]
    raw_def = (b < def_b) | ((close < ma20) & (mom20 < -2))
    d2 = raw_def.astype(int).rolling(n_def, min_periods=n_def).sum() == n_def
    raw_off = (b >= off_b) & (close > ma20) & (mom20 > 1)
    o3 = raw_off.astype(int).rolling(n_off, min_periods=n_off).sum() == n_off
    return pd.Series(np.where(d2 & (b <= panic_b), "P", np.where(d2 | (b < def_hard), "D", np.where(o3, "O", "B"))), index=day.index)


def ma_trend(day, n=60):
    c = day["ew_close"]
    return pd.Series(np.where(c > c.rolling(n).mean(), "up", "dn"), index=day.index)


def wf(label: pd.Series, r_eq: pd.Series, cost=0.001, start_test=2014):
    lab = label.reindex(day.index)
    fwd = r_eq.shift(-2)  # T 状态 -> T+2 收益
    ex = fwd - RF
    expo = pd.Series(np.nan, index=day.index)
    for y in range(start_test, 2027):
        tr = (day.index >= "2011-01-01") & (day.index < f"{y}-01-01") & lab.notna() & ex.notna()
        st = ex[tr].groupby(lab[tr]).agg(["mean", "size"])
        on = set(st[(st["mean"] > 0) & (st["size"] >= 30)].index)
        m = (day.index >= f"{y}-01-01") & (day.index < f"{y+1}-01-01")
        expo[m] = lab[m].isin(on).astype(float)
    expo = expo.dropna()
    r = (expo * fwd.reindex(expo.index) + (1 - expo) * RF).fillna(RF)
    turn = expo.diff().abs().fillna(0)
    r = r - turn * cost
    return r, expo


def ev(r):
    nav = (1 + r).cumprod()
    yrs = len(r) / 242
    ann = nav.iloc[-1] ** (1 / yrs) - 1
    dd = (nav / nav.cummax() - 1).min()
    sh = r.mean() / r.std() * np.sqrt(242) if r.std() > 0 else 0
    return ann * 100, -dd * 100, sh


def summarize(name, label):
    out = {"scheme": name}
    for an, req in ASSETS.items():
        for cm, tag in ((0.001, "1x"), (0.003, "3x")):
            r, e = wf(label, req, cm)
            a, d, s = ev(r)
            if tag == "1x":
                out[f"{an}_ann"], out[f"{an}_dd"], out[f"{an}_sh"] = a, d, s
                out[f"{an}_expo"] = e.mean()
                out[f"{an}_sw/yr"] = e.diff().abs().sum() / (len(e) / 242)
                for seg, lo, hi in (("14-19", "2014", "2020"), ("20-26", "2020", "2027")):
                    rr = r[(r.index >= lo) & (r.index < hi)]
                    out[f"{an}_sh{seg}"] = ev(rr)[2]
                rr = r[~r.index.str.startswith("2025")]
                out[f"{an}_sh_ex25"] = ev(rr)[2]
            else:
                out[f"{an}_sh3x"] = s
    return out


schemes = {
    "BUY&HOLD": pd.Series("all", index=day.index),
    "MA60_trend": ma_trend(day, 60),
    "R0_AR1_5state": ar1_regime(day, "idx_000001"),
    "R0_EWanchor": ar1_regime(day, "ew_close"),
    "S5_cf2": s5_labels(day, 0.25, 0.7, 60, 2),
    "S5_cf3": s5_labels(day, 0.25, 0.7, 60, 3),
}
rows = [summarize(k, v) for k, v in schemes.items()]
R = pd.DataFrame(rows).set_index("scheme")
print("== 策略无关 walk-forward 公平对比（样本外 2014~2026，状态→仓位由过去数据学习）==")
for an in ASSETS:
    cols = [c for c in R.columns if c.startswith(an + "_")]
    print(f"\n-- 权益资产 {an}"); print(R[cols].round(3).to_string())

# 平台：S5 27 组 vs R0 扰动 81 组（EW 与 CSI1000 资产）
print("\n== 参数高原：S5（27组）vs R0 阈值扰动（3^4=81组）==")
pr = []
for er, vp, ma in itertools.product([0.20, 0.25, 0.30], [0.6, 0.7, 0.8], [40, 60, 90]):
    lab = s5_labels(day, er, vp, ma, 2)
    for an in ("EW", "CSI1000", "HS300"):
        r, e = wf(lab, ASSETS[an]); a, d, s = ev(r)
        pr.append({"fam": "S5", "asset": an, "ann": a, "dd": d, "sh": s})
for ob, db, nd, no in itertools.product([47, 52, 57], [27, 30, 33], [1, 2, 3], [2, 3, 4]):
    lab = ar1_custom(day, off_b=ob, def_b=db, def_hard=db - 5, panic_b=18, n_def=nd, n_off=no)
    for an in ("EW", "CSI1000", "HS300"):
        r, e = wf(lab, ASSETS[an]); a, d, s = ev(r)
        pr.append({"fam": "R0perturb", "asset": an, "ann": a, "dd": d, "sh": s})
P = pd.DataFrame(pr)
print(P.groupby(["asset", "fam"])[["ann", "dd", "sh"]].describe(percentiles=[0.1, 0.5, 0.9]).round(3).T.to_string())
P.to_parquet(r"F:\Aistock\storage\artifacts\factor_mining\reports\wp0_stepg_plateau.parquet")
R.to_parquet(r"F:\Aistock\storage\artifacts\factor_mining\reports\wp0_stepg_fair.parquet")
