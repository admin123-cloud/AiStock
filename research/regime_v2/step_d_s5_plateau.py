# -*- coding: utf-8 -*-
"""WP0 Step D：S5 = S4 趋势×压力主干 + 震荡区位置标签 + 最短确认期，参数高原网格（只读）。

单元：UP / DOWN / RANGE_hi（震荡且EW在MA上方）/ RANGE_lo（震荡且在MA下方） × calm / hot
网格：er_th∈{0.20,0.25,0.30} × vol_pct∈{0.6,0.7,0.8} × ma∈{40,60,90} × confirm∈{1,2,3} = 81 组
"""
import sys
import itertools
import numpy as np
import pandas as pd
sys.path.insert(0, r"F:\Aistock\code\research\regime_v2")
from regime_lib import load_market, build_factor_daily, info_score  # noqa

pd.set_option("display.width", 250); pd.set_option("display.max_columns", 40); pd.set_option("display.max_rows", 300)
day = load_market()
day = day[day.index >= "2010-01-01"].copy()
fac = build_factor_daily().drop(columns=["n"], errors="ignore")
d = day["ew_close"].diff().abs()


def s5_labels(er_th, vol_pct, ma, confirm):
    c = day["ew_close"]
    m = c.rolling(ma).mean()
    mom = c.pct_change(ma)
    er = (c - c.shift(ma)).abs() / d.rolling(ma).sum()
    up = (c > m) & (mom > 0)
    dn = (c < m) & (mom < 0)
    rng = er < er_th
    t = np.where(rng, np.where(c >= m, "RANGE_hi", "RANGE_lo"),
                 np.where(up, "UP", np.where(dn, "DOWN", np.where(c >= m, "RANGE_hi", "RANGE_lo"))))
    s = np.where((day["rv20_pct"] >= vol_pct) | (day["breadth20"] <= 18), "hot", "calm")
    raw = pd.Series([a + "|" + b for a, b in zip(t, s)], index=day.index)
    raw = raw.where(day["rv20_pct"].notna() & er.notna() & m.notna())
    if confirm <= 1:
        return raw
    # 最短确认：新标签需连续 confirm 天出现才切换（因果）
    out, cur, cand, cnt = [], None, None, 0
    for v in raw.values:
        if v is None or (isinstance(v, float) and np.isnan(v)):
            out.append(None); continue
        if cur is None:
            cur = v
        elif v != cur:
            if v == cand:
                cnt += 1
            else:
                cand, cnt = v, 1
            if cnt >= confirm:
                cur, cand, cnt = v, None, 0
        else:
            cand, cnt = None, 0
        out.append(cur)
    return pd.Series(out, index=day.index)


valid = day.index[(day["rv20_pct"].notna()) & (day.index >= "2011-01-01")]
J = day.loc[valid].join(fac, how="inner")
ERAS = {"A": ("2011", "2018"), "B": ("2018", "2027")}


def cell_stats(lab):
    j = J.copy(); j["lab"] = lab.reindex(j.index)
    out = {}
    for e, (lo, hi) in ERAS.items():
        g = j[(j.index >= lo) & (j.index < hi)].groupby("lab")
        out[e] = pd.DataFrame({"days": g.size(), "mkt": g["univ_f20"].mean() * 100,
                               "rev20_q5": g["q5_rev20"].mean() * 100, "small_q5": g["q5_small"].mean() * 100,
                               "lowvol_q5": g["q5_lowvol"].mean() * 100})
    return out


rows = []
for er_th, vp, ma, cf in itertools.product([0.20, 0.25, 0.30], [0.6, 0.7, 0.8], [40, 60, 90], [1, 2, 3]):
    lab = s5_labels(er_th, vp, ma, cf).loc[valid]
    sc = info_score(day.loc[valid], fac, lab)
    cs = cell_stats(lab)
    r = {"er": er_th, "vp": vp, "ma": ma, "cf": cf, "eta2_vol": sc["eta2_fwd_vol"], "eta2_ret": sc["eta2_fwd_ret"],
         "sw_yr": sc["switch_per_yr"], "frag": sc["frag_le2_pct"]}
    for e in ERAS:
        t = cs[e]
        for cell in ["RANGE_hi|calm", "RANGE_lo|calm", "RANGE_hi|hot", "RANGE_lo|hot", "UP|calm", "UP|hot", "DOWN|hot"]:
            if cell in t.index:
                r[f"{e}_{cell}_mkt"] = t.at[cell, "mkt"]
                r[f"{e}_{cell}_rev"] = t.at[cell, "rev20_q5"]
                r[f"{e}_{cell}_days"] = t.at[cell, "days"]
    rows.append(r)
G = pd.DataFrame(rows)
G.to_parquet(r"F:\Aistock\storage\artifacts\factor_mining\reports\wp0_stepd_grid.parquet", index=False)  # 本机 pandas.to_csv 因 zstandard 版本探测异常不可用

print("== 网格 81 组：方案级指标分布 ==")
print(G[["eta2_vol", "eta2_ret", "sw_yr", "frag"]].describe().round(3))
print("\n按确认期：")
print(G.groupby("cf")[["eta2_vol", "eta2_ret", "sw_yr", "frag"]].mean().round(3))

print("\n== 关键单元 跨网格稳健性（两时代均值的网格分布：min / median / max；以及两时代同号比例）==")
for cell in ["RANGE_hi|calm", "RANGE_lo|calm", "RANGE_hi|hot", "RANGE_lo|hot", "UP|calm", "UP|hot", "DOWN|hot"]:
    for k in ["mkt", "rev"]:
        a, b = G.get(f"A_{cell}_{k}"), G.get(f"B_{cell}_{k}")
        if a is None or b is None:
            continue
        both_pos = ((a > 0) & (b > 0)).mean(); both_neg = ((a < 0) & (b < 0)).mean()
        print(f"{cell:15s} {k:4s} A[min/med/max]={a.min():6.2f}/{a.median():6.2f}/{a.max():6.2f}  "
              f"B={b.min():6.2f}/{b.median():6.2f}/{b.max():6.2f}  both+={both_pos:.2f} both-={both_neg:.2f}  "
              f"daysA~{G[f'A_{cell}_days'].median():.0f} daysB~{G[f'B_{cell}_days'].median():.0f}")

# 中心点详表
lab = s5_labels(0.25, 0.7, 60, 2).loc[valid]
cs = cell_stats(lab)
print("\n== 中心点 er=0.25 vp=0.7 ma=60 cf=2 ==")
print(info_score(day.loc[valid], fac, lab))
for e in ERAS:
    print("-- era", e); print(cs[e].round(2))
lab.rename("s5").to_frame().to_parquet(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_research\s5_center_labels.parquet")
