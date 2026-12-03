# -*- coding: utf-8 -*-
"""WP0 Step H：诊断 S5 在 2014~2019 偏弱的原因（只读）。

1) 逐年：walk-forward 学习器每年开启的单元、敞口、策略/买入持有/R0 年收益
2) 逐单元×逐年：T+2 超额收益均值与累计贡献，单元符号跨年稳定性
3) 学习器伪影检验：
   a. 每年训练样本不足（<30 天）而被默认现金的单元数
   b. 反向样本外：用 2020~2026 学到的映射回测 2014~2019（R0 同样处理）
   c. 样本内上限：用 2014~2019 自身学到的映射（看“理论可达”）
   d. 去掉 30 天门槛（min_n=1）与放宽为“均值>0 且 t>0.5”的敏感性
4) 关键行情窗口：2014H2~2015H1 牛市、2015H2~2016Q1 股灾、2018 熊市、2019Q1 反弹中的单元分布与敞口
"""
import sys
import numpy as np
import pandas as pd
sys.path.insert(0, r"F:\Aistock\code\research\regime_v2")
from regime_lib import load_market, ar1_regime, s5_labels  # noqa

pd.set_option("display.width", 260); pd.set_option("display.max_columns", 40); pd.set_option("display.max_rows", 300)
day = load_market()
day = day[day.index >= "2010-01-01"].copy()
RF = (1.02) ** (1 / 242) - 1
r_eq = day["ew_r1"]
fwd = r_eq.shift(-2)
ex = fwd - RF
yr = pd.Series(day.index.str[:4], index=day.index)

LABS = {"S5": s5_labels(day, 0.25, 0.7, 60, 2), "R0": ar1_regime(day, "idx_000001")}


def learn(lab, lo, hi, min_n=30, t_min=None):
    m = (day.index >= lo) & (day.index < hi) & lab.notna() & ex.notna()
    g = ex[m].groupby(lab[m])
    st = pd.DataFrame({"mean": g.mean(), "n": g.size(), "sd": g.std()})
    st["t"] = st["mean"] / st["sd"] * np.sqrt(st["n"] / 2)
    ok = (st["mean"] > 0) & (st["n"] >= min_n)
    if t_min is not None:
        ok &= st["t"] > t_min
    return set(st[ok].index), st


def run_map(lab, on_by_year: dict, cost=0.001):
    expo = pd.Series(np.nan, index=day.index)
    for y, on in on_by_year.items():
        m = yr == str(y)
        expo[m] = lab[m].isin(on).astype(float)
    expo = expo.dropna()
    r = expo * fwd.reindex(expo.index) + (1 - expo) * RF
    r = (r - expo.diff().abs().fillna(0) * cost).fillna(RF)
    return r, expo


def ann_by_year(r):
    return ((1 + r).groupby(r.index.str[:4]).prod() - 1) * 100


def sh(r):
    return r.mean() / r.std() * np.sqrt(242) if r.std() > 0 else np.nan


print("== 1. 逐年 walk-forward：开启单元 / 敞口 / 年收益 ==")
wf_res = {}
for name, lab in LABS.items():
    on_by, info = {}, []
    for y in range(2014, 2027):
        on, st = learn(lab, "2011-01-01", f"{y}-01-01")
        on_by[y] = on
        n_short = int((st["n"] < 30).sum()) + len(set(lab.dropna().unique()) - set(st.index))
        info.append((y, sorted(on), n_short))
    r, e = run_map(lab, on_by)
    wf_res[name] = (r, e, on_by)
    print(f"\n-- {name}")
    for (y, on, ns), a in zip(info, ann_by_year(r).values):
        print(f"  {y}: on={on}  缺样本单元={ns}  年收益={a:+.1f}%  敞口={e[e.index.str[:4] == str(y)].mean():.2f}")
bh = ann_by_year(fwd.dropna()[fwd.dropna().index >= "2014"])
tbl = pd.DataFrame({"B&H_EW": bh, "S5_wf": ann_by_year(wf_res["S5"][0]), "R0_wf": ann_by_year(wf_res["R0"][0])})
print("\n年收益对比 %："); print(tbl.round(1).T.to_string())

print("\n== 2. 单元×年：T+2 日均超额(bp) [括号=天数] 及年度累计贡献(%) ==")
for name, lab in LABS.items():
    m = (day.index >= "2011") & lab.notna() & ex.notna()
    df = pd.DataFrame({"lab": lab[m], "ex": ex[m], "y": yr[m]})
    mean_bp = df.pivot_table(index="lab", columns="y", values="ex", aggfunc="mean") * 1e4
    cnt = df.pivot_table(index="lab", columns="y", values="ex", aggfunc="size")
    contrib = df.pivot_table(index="lab", columns="y", values="ex", aggfunc="sum") * 100
    print(f"\n-- {name} 日均超额 bp"); print(mean_bp.round(1).to_string())
    print(f"-- {name} 天数"); print(cnt.fillna(0).astype(int).to_string())
    print(f"-- {name} 年度累计超额 %"); print(contrib.round(1).to_string())
    pos = (mean_bp > 0).where(cnt >= 15)
    print(f"-- {name} 单元正收益年份占比（天数>=15 的年份）:")
    print(pd.DataFrame({"pos_rate_11_19": pos.loc[:, [c for c in pos.columns if c <= "2019"]].mean(axis=1),
                        "pos_rate_20_26": pos.loc[:, [c for c in pos.columns if c >= "2020"]].mean(axis=1)}).round(2).to_string())

print("\n== 3. 学习器伪影检验（2014~2019 段夏普 / 年化）==")
rows = []
for name, lab in LABS.items():
    seg = lambda r: r[(r.index >= "2014") & (r.index < "2020")]
    r_wf = seg(wf_res[name][0])
    on_rev, _ = learn(lab, "2020-01-01", "2027-01-01")
    r_rev, _ = run_map(lab, {y: on_rev for y in range(2014, 2020)})
    on_ins, _ = learn(lab, "2014-01-01", "2020-01-01")
    r_ins, _ = run_map(lab, {y: on_ins for y in range(2014, 2020)})
    on_n1 = {y: learn(lab, "2011-01-01", f"{y}-01-01", min_n=1)[0] for y in range(2014, 2020)}
    r_n1, _ = run_map(lab, on_n1)
    on_t = {y: learn(lab, "2011-01-01", f"{y}-01-01", t_min=0.5)[0] for y in range(2014, 2020)}
    r_t, _ = run_map(lab, on_t)
    for k, rr, on in [("wf_base", r_wf, None), ("reverse_2020-26_map", seg(r_rev), on_rev), ("insample_14-19_map", seg(r_ins), on_ins),
                      ("wf_min_n=1", seg(r_n1), None), ("wf_t>0.5", seg(r_t), None)]:
        a = ((1 + rr).prod() ** (242 / len(rr)) - 1) * 100
        rows.append({"scheme": name, "learner": k, "ann": a, "sharpe": sh(rr), "expo": None, "map": sorted(on) if on else ""})
bhr = fwd[(fwd.index >= "2014") & (fwd.index < "2020")].dropna()
rows.append({"scheme": "B&H", "learner": "-", "ann": ((1 + bhr).prod() ** (242 / len(bhr)) - 1) * 100, "sharpe": sh(bhr), "map": ""})
print(pd.DataFrame(rows).round(3).to_string())

print("\n== 4. 关键行情窗口：单元分布 / 敞口（walk-forward）/ 窗口内 EW 累计 ==")
WIN = {"14H2-15H1牛": ("2014-07-01", "2015-06-12"), "15股灾": ("2015-06-15", "2016-01-29"), "16-17慢牛(大盘)": ("2016-02-01", "2017-12-29"),
       "18熊": ("2018-01-02", "2018-12-28"), "19Q1反弹": ("2019-01-02", "2019-04-19"), "19Q2-Q4": ("2019-04-22", "2019-12-31")}
for w, (lo, hi) in WIN.items():
    m = (day.index >= lo) & (day.index <= hi)
    ew_cum = ((1 + r_eq[m]).prod() - 1) * 100
    line = f"{w:14s} EW累计={ew_cum:+6.1f}% |"
    for name, lab in LABS.items():
        e = wf_res[name][1]
        em = e[(e.index >= lo) & (e.index <= hi)].mean()
        rr = wf_res[name][0]; rr = rr[(rr.index >= lo) & (rr.index <= hi)]
        dist = lab[m].value_counts(normalize=True).round(2).head(4).to_dict()
        line += f" {name}: 敞口={em:.2f} 收益={((1+rr).prod()-1)*100:+6.1f}% 分布={dist} |"
    print(line)
