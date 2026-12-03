# -*- coding: utf-8 -*-
"""WP2-B：回测股票池幸存者偏差量化（只读研究）。

背景：services/mining/feature_store.build_or_load_feature_panel 用「当前」stocks 快照（st=0、quit=0、在市、名称无 ST/退）
筛股票池，AR4.9 的 7 年 env（ar46_7yr_sim_env.pkl）沿用此池 → 后来被 ST/退市的股票整体缺席回测。
做法（事先登记）：
 1. 普查：2020~2026 在 kline_daily 有交易、20 日均额≥5000 万的沪深 A 股中，不在回测池的「缺口股」数量、
    按现状分类（当前 ST / 退市 / stocks 表无记录），以及缺口占「流动性达标股票-日」的比例；ML 预测缓存是否覆盖缺口股。
 2. 白盒代理选股（只用 PIT 信息，对缺口股与回测池股完全同口径）：进攻日（env 现役 reg_map 进攻/极端进攻）当日
    - 代理 A「F2A 近似」：MA5>MA10>MA20、ret20∈[3%,35%]、20 日均额≥2 亿、PIT 最新已披露财报 NP 同比≥30%、营收同比≥15%、ROE≥6%
    - 代理 B「DA 突破腿近似」：close≥0.985×60 日最高、5/20 日量比≥1.2、ret5≤20%、20 日均额≥2 亿、PIT 净利润>0
 3. 交易模拟：T+1 开盘买（一字涨停跳过），−10% 硬止损 / 峰值回撤 −10% / 最长 60 日（T 收盘触发→T+1 开盘卖，跌停顺延），
    比较缺口股与回测池股的单笔收益分布与尾部（≤−20%、≤−30% 占比），并给出候选占比 × 收益差 的偏差估计。
"""
from __future__ import annotations

import pickle
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, r"F:\Aistock\code")
from scripts.ar1_alpha_experiment import _ch_query_df as q  # noqa: E402

CACHE = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache")
OUT = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports")
t0 = time.time()

# ---------- 数据 ----------
with open(CACHE / "ar46_7yr_sim_env.pkl", "rb") as fh:
    env = pickle.load(fh)
pit_codes = set(env["pit_df"]["code"].astype(str).unique())
reg_map = {str(k): v for k, v in env["reg_map"].items()}
off_days = {d for d, v in reg_map.items() if v in ("offensive", "extreme_offensive")}
wf_codes = set(pd.read_parquet(CACHE / "phase2_wf_preds_7yr.parquet", columns=["code"])["code"].astype(str).unique())
del env
print(f"pit 池代码={len(pit_codes)} ML预测覆盖代码={len(wf_codes)} 进攻日={len(off_days)}  {time.time()-t0:.0f}s", flush=True)

stk = q("SELECT code, any(name) AS name, max(st) AS st, max(quit) AS quit, any(listing_status) AS ls, toString(any(delist_date)) AS dd FROM stock.stocks WHERE type = 'stock' GROUP BY code")
parts = []
for y in range(2019, 2027):
    lo = "2019-09-01" if y == 2019 else f"{y}-01-01"
    df = q(f"""SELECT code, toString(trade_date) AS trade_date, toFloat64(open) AS open, toFloat64(high) AS high, toFloat64(low) AS low,
               toFloat64(close) AS close, toFloat64(amount) AS amount
        FROM stock.kline_daily WHERE trade_date >= '{lo}' AND trade_date <= '{y}-12-31' AND trade_date <= '2026-11-26'
          AND match(code, '^(60|68|00|30)[0-9]{{4}}\\\\.(SH|SZ)$') AND close > 0 AND open > 0 AND amount > 0""")
    parts.append(df)
k = pd.concat(parts, ignore_index=True).drop_duplicates(["code", "trade_date"], keep="last").sort_values(["code", "trade_date"]).reset_index(drop=True)
print(f"kline rows={len(k)} codes={k.code.nunique()}  {time.time()-t0:.0f}s", flush=True)

g = k.groupby("code", sort=False)
k["prev_close"] = g["close"].shift(1)
k["bar"] = g.cumcount()
for n in (5, 10, 20):
    k[f"ma{n}"] = g["close"].transform(lambda s, n=n: s.rolling(n, min_periods=n).mean())
k["ret5"] = g["close"].pct_change(5) * 100
k["ret20"] = g["close"].pct_change(20) * 100
k["amt20"] = g["amount"].transform(lambda s: s.rolling(20, min_periods=15).mean())
k["amt5"] = g["amount"].transform(lambda s: s.rolling(5, min_periods=4).mean())
k["hi60"] = g["close"].transform(lambda s: s.rolling(60, min_periods=60).max())
k["one_word"] = (k["high"] == k["low"]) & (k["close"] > k["prev_close"] * 1.09)

# ---------- 1. 普查 ----------
m = (k["trade_date"] >= "2020-01-02") & (k["amt20"] >= 5e7) & (k["bar"] >= 120)
liq = k[m]
liq_codes = set(liq["code"].unique())
gap = liq_codes - pit_codes
s_idx = stk.set_index("code")
def status(c):
    if c not in s_idx.index:
        return "stocks无记录"
    r = s_idx.loc[c]
    if int(r["quit"]) == 1 or str(r["ls"]) != "active":
        return "已退市/非在市"
    if int(r["st"]) == 1 or "ST" in str(r["name"]).upper():
        return "当前ST"
    if "退" in str(r["name"]):
        return "退市整理"
    return "其他(池外)"
cen = pd.Series({c: status(c) for c in gap}).value_counts()
gap_days = liq["code"].isin(gap).sum()
print(f"\n== 普查 ==\n流动性达标代码={len(liq_codes)}；缺口代码={len(gap)}（{100*len(gap)/len(liq_codes):.1f}%）；缺口股票-日占比={100*gap_days/len(liq):.2f}%")
print(cen.to_string())
print(f"缺口股被 ML 预测缓存覆盖={len(gap & wf_codes)}/{len(gap)}", flush=True)
by_y = liq.assign(y=liq.trade_date.str[:4], gp=liq.code.isin(gap)).groupby("y")["gp"].mean() * 100
print("缺口股票-日占比(按年,%):", by_y.round(2).to_dict(), flush=True)

# ---------- 2. PIT 财报 ----------
fin = q("""SELECT code, toString(notice_date) AS nd, toString(report_date) AS rd, net_profit, net_profit_yoy_pct AS npy, revenue_yoy_pct AS rvy, roe_pct AS roe
           FROM stock.stock_financial_disclosure WHERE notice_date >= '2018-06-01' AND notice_date <= '2026-11-26'""")
fin = fin.sort_values(["nd", "rd"]).drop_duplicates(["code", "nd"], keep="last")
k2 = k[(k["trade_date"] >= "2020-01-02")].copy()
k2["td"] = pd.to_datetime(k2["trade_date"]); fin["ndt"] = pd.to_datetime(fin["nd"])
k2 = pd.merge_asof(k2.sort_values("td"), fin.sort_values("ndt")[["code", "ndt", "net_profit", "npy", "rvy", "roe"]],
                   left_on="td", right_on="ndt", by="code", direction="backward", allow_exact_matches=True)
k2 = k2[(k2["td"] - k2["ndt"]).dt.days <= 185]  # 185 天内财报
print(f"PIT 财报对齐行={len(k2)}  {time.time()-t0:.0f}s", flush=True)

# ---------- 3. 代理信号 ----------
base = k2["trade_date"].isin(off_days) & (k2["amt20"] >= 2e8) & (k2["bar"] >= 120) & ~k2["one_word"]
sigA = base & (k2["ma5"] > k2["ma10"]) & (k2["ma10"] > k2["ma20"]) & k2["ret20"].between(3, 35) & (k2["npy"] >= 30) & (k2["rvy"] >= 15) & (k2["roe"] >= 6)
sigB = base & (k2["close"] >= 0.985 * k2["hi60"]) & (k2["amt5"] / k2["amt20"] >= 1.2) & (k2["ret5"] <= 20) & (k2["net_profit"] > 0)

# 交易模拟（逐信号独立）
arr = {c: d for c, d in k.groupby("code", sort=False)}
pos_map = {c: {t: i for i, t in enumerate(d["trade_date"].values)} for c, d in arr.items()}
def sim_trade(code, sig_dt):
    d = arr[code]; i = pos_map[code].get(sig_dt)
    if i is None or i + 1 >= len(d):
        return np.nan
    o, h, l, c, pc = (d[x].values for x in ("open", "high", "low", "close", "prev_close"))
    j = i + 1
    if o[j] >= pc[j] * 1.095:
        return np.nan
    entry = o[j]; peak = entry
    for t in range(j, min(len(d), j + 61)):
        peak = max(peak, c[t])
        trig = (c[t] / entry - 1 <= -0.10) or (c[t] / peak - 1 <= -0.10) or (t - j + 1 >= 60)
        if trig:
            for u in range(t + 1, len(d)):
                if o[u] > pc[u] * 0.905:  # 非一字跌停才能卖
                    return o[u] / entry - 1
            return c[-1] / entry - 1
    return c[min(len(d) - 1, j + 60)] / entry - 1

rows = []
for nm, sg in (("A_F2A近似", sigA), ("B_DA突破近似", sigB)):
    S = k2.loc[sg, ["code", "trade_date"]].copy()
    S["gap"] = S["code"].isin(gap)
    S["ret"] = [sim_trade(c, d) for c, d in zip(S["code"], S["trade_date"])]
    S = S.dropna(subset=["ret"])
    S.to_parquet(OUT / f"wp2b_signals_{nm[:1]}.parquet")
    for gp, sub in S.groupby("gap"):
        rows.append({"proxy": nm, "group": "缺口股" if gp else "回测池", "n_sig": len(sub), "mean%": 100 * sub.ret.mean(), "median%": 100 * sub.ret.median(),
                     "win%": 100 * (sub.ret > 0).mean(), "le-20%": 100 * (sub.ret <= -0.20).mean(), "le-30%": 100 * (sub.ret <= -0.30).mean(), "min%": 100 * sub.ret.min()})
    sh = S["gap"].mean()
    rows.append({"proxy": nm, "group": "缺口占信号比", "n_sig": int(S["gap"].sum()), "mean%": 100 * sh})
R = pd.DataFrame(rows)
pd.set_option("display.width", 220)
print("\n== 代理选股：缺口股 vs 回测池（进攻日、同口径）==")
print(R.round(2).to_string())
for nm in ("A_F2A近似", "B_DA突破近似"):
    a = R[(R.proxy == nm) & (R.group == "缺口股")]; b = R[(R.proxy == nm) & (R.group == "回测池")]; s = R[(R.proxy == nm) & (R.group == "缺口占信号比")]
    if len(a) and len(b):
        d = float(a["mean%"].iloc[0] - b["mean%"].iloc[0]); share = float(s["mean%"].iloc[0])
        print(f"[{nm}] 单笔收益差(缺口-池)={d:+.2f}pp；缺口占信号={share:.2f}% → 按比例混入后单笔均值偏差≈{d*share/100:+.3f}pp/笔", flush=True)
R.to_parquet(OUT / "wp2b_survivorship.parquet")
print(f"[DONE {time.time()-t0:.0f}s]")
