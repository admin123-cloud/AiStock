# -*- coding: utf-8 -*-
"""WP0 周期重构研究公共库（只读研究，零写库）。"""
from __future__ import annotations
from pathlib import Path
import numpy as np
import pandas as pd

CACHE = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_research")
ORDER5 = ["extreme_panic", "defensive", "balanced", "offensive", "extreme_offensive"]
FACTORS = {
    "rev5": lambda d: -d["ret5"],
    "rev20": lambda d: -d["ret20"],
    "mom60": lambda d: d["ret60"],
    "lowvol": lambda d: -d["vol20"],
    "small": lambda d: -np.log1p(d["amt20"]),
    "near_hi60": lambda d: d["dist_hi60"],
    "neg_bias20": lambda d: -d["bias20"],
}


def load_market() -> pd.DataFrame:
    day = pd.read_parquet(CACHE / "market_day_2010_2026.parquet").sort_index()
    day["ew_ma20"] = day["ew_close"].rolling(20).mean()
    day["ew_ma60"] = day["ew_close"].rolling(60).mean()
    day["ew_mom20"] = day["ew_close"].pct_change(20) * 100
    day["ew_mom60"] = day["ew_close"].pct_change(60) * 100
    d = day["ew_close"].diff().abs()
    day["er20"] = (day["ew_close"] - day["ew_close"].shift(20)).abs() / d.rolling(20).sum()
    day["er60"] = (day["ew_close"] - day["ew_close"].shift(60)).abs() / d.rolling(60).sum()
    day["rv20"] = day["ew_r1"].rolling(20).std() * np.sqrt(242) * 100
    # 因果滚动分位（过去 500 日，含当日）
    day["rv20_pct"] = day["rv20"].rolling(500, min_periods=250).rank(pct=True)
    day["amt_r5"] = day["amt"] / (day["amt"].rolling(5, min_periods=3).mean() + 1.0)
    # 前瞻（仅用于评估，不参与判态）：未来20日 EW 实现波动 / 收益（T+1 起）
    day["fwd_rv20"] = day["ew_r1"][::-1].rolling(20).std()[::-1].shift(-1) * np.sqrt(242) * 100
    day["fwd_ew20"] = (day["ew_close"].shift(-20) / day["ew_close"] - 1) * 100
    day["fwd_ew5"] = (day["ew_close"].shift(-5) / day["ew_close"] - 1) * 100
    return day


def ar1_regime(day: pd.DataFrame, anchor: str = "idx_000001") -> pd.Series:
    close = day[anchor]
    ma20 = close.rolling(20, min_periods=10).mean()
    mom20 = close.pct_change(20) * 100
    b = day["breadth20"]
    vr = day["amt_r5"]
    raw_def = (b < 30) | ((close < ma20) & (mom20 < -2))
    def2 = raw_def.astype(int).rolling(2, min_periods=2).sum() == 2
    raw_off = (b >= 52) & (close > ma20) & (mom20 > 1)
    off3 = raw_off.astype(int).rolling(3, min_periods=3).sum() == 3
    out = np.where(def2 & (b <= 18), "extreme_panic",
          np.where(def2 | (b < 25), "defensive",
          np.where(off3 & (b >= 75) & (mom20 >= 6) & (vr >= 1.05), "extreme_offensive",
          np.where(off3, "offensive", "balanced"))))
    return pd.Series(out, index=day.index)


def s5_labels(day: pd.DataFrame, er_th=0.25, vol_pct=0.7, ma=60, confirm=2) -> pd.Series:
    """S5：EW 趋势三态（UP/DOWN/RANGE，RANGE 再按 MA 上下分 hi/lo）× 压力（calm/hot），带最短确认期。T 收盘可知。"""
    c = day["ew_close"]
    d = c.diff().abs()
    m = c.rolling(ma).mean()
    mom = c.pct_change(ma)
    er = (c - c.shift(ma)).abs() / d.rolling(ma).sum()
    up = (c > m) & (mom > 0)
    dn = (c < m) & (mom < 0)
    rng = er < er_th
    t = np.where(rng, np.where(c >= m, "RANGE_hi", "RANGE_lo"),
                 np.where(up, "UP", np.where(dn, "DOWN", np.where(c >= m, "RANGE_hi", "RANGE_lo"))))
    s = np.where((day["rv20_pct"] >= vol_pct) | (day["breadth20"] <= 18), "hot", "calm")
    ok = (day["rv20_pct"].notna() & er.notna() & m.notna()).values
    raw = [a + "|" + b if k else None for a, b, k in zip(t, s, ok)]
    out, cur, cand, cnt = [], None, None, 0
    for v in raw:
        if v is None:
            out.append(None); continue
        if cur is None or confirm <= 1:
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


def build_factor_daily(force: bool = False) -> pd.DataFrame:
    """逐日横截面：各因子 5日 RankIC、Q5 多头 20日绝对收益、Q5-全体 超额。按日 amt20 前 70% 流动性过滤。"""
    fp = CACHE / "factor_daily_2010_2026.parquet"
    if fp.exists() and not force:
        return pd.read_parquet(fp)
    st = pd.read_parquet(CACHE / "stock_feat_2010_2026.parquet")
    st = st[st["seasoned"] & st["f5"].notna()]
    st["liq_rk"] = st.groupby("trade_date")["amt20"].rank(pct=True)
    st = st[st["liq_rk"] >= 0.30].copy()
    gd = st.groupby("trade_date")
    res = pd.DataFrame({"univ_f5": gd["f5"].mean(), "univ_f20": gd["f20"].mean(), "n": gd.size()})
    st["ry5"] = gd["f5"].rank(pct=True)
    for name, fn in FACTORS.items():
        st["x"] = fn(st).astype("float64")
        st["rx"] = st.groupby("trade_date")["x"].rank(pct=True)
        ok = st["rx"].notna() & st["ry5"].notna()
        t = st.loc[ok, ["trade_date", "rx", "ry5"]]
        t = t.assign(xy=t["rx"] * t["ry5"], xx=t["rx"] ** 2, yy=t["ry5"] ** 2)
        a = t.groupby("trade_date").mean()
        cov = a["xy"] - a["rx"] * a["ry5"]
        ic = cov / np.sqrt((a["xx"] - a["rx"] ** 2) * (a["yy"] - a["ry5"] ** 2))
        res[f"ic_{name}"] = ic
        q5 = st[st["rx"] >= 0.8].groupby("trade_date")["f20"].mean()
        res[f"q5_{name}"] = q5
        res[f"ex_{name}"] = q5 - res["univ_f20"]
    res.to_parquet(fp)
    return res


def profile(day: pd.DataFrame, fac: pd.DataFrame, label: pd.Series, horizon_overlap: int = 20) -> pd.DataFrame:
    """按状态标签汇总：天数、段数、平均持续、未来20日市场收益/胜率、未来20日波动、各因子 IC 与 Q5 绝对/超额收益。"""
    lab = label.dropna()
    spell = (lab != lab.shift()).cumsum()
    sp = pd.DataFrame({"lab": lab, "sp": spell}).groupby("sp")["lab"].agg(["first", "size"])
    j = day.join(fac.drop(columns=["n"], errors="ignore"), how="inner").loc[lambda x: x.index.isin(lab.index)]
    j["lab"] = lab
    rows = []
    for k, g in j.groupby("lab"):
        r = {"state": k, "days": len(g), "pct_days": 100 * len(g) / len(j),
             "spells": int((sp["first"] == k).sum()),
             "avg_len": float(sp.loc[sp["first"] == k, "size"].mean()),
             "mkt_f20": 100 * g["univ_f20"].mean(), "mkt_hit20": (g["univ_f20"] > 0).mean(),
             "fwd_rv20": g["fwd_rv20"].mean()}
        for f in FACTORS:
            ic = g[f"ic_{f}"].dropna()
            r[f"IC_{f}"] = ic.mean()
            r[f"t_{f}"] = ic.mean() / ic.std() * np.sqrt(max(1, len(ic) / 5)) if ic.std() > 0 else np.nan
            r[f"Q5_{f}"] = 100 * g[f"q5_{f}"].mean()
            r[f"EX_{f}"] = 100 * g[f"ex_{f}"].mean()
        rows.append(r)
    return pd.DataFrame(rows).set_index("state")


def info_score(day: pd.DataFrame, fac: pd.DataFrame, label: pd.Series) -> dict:
    """方案级信息价值：波动区分度（eta²）、市场收益区分度、因子最优选择增益、碎段率、年切换次数。"""
    j = day.join(fac.drop(columns=["n"], errors="ignore"), how="inner")
    j["lab"] = label
    j = j.dropna(subset=["lab", "fwd_rv20", "univ_f20"])

    def eta2(y):
        m = y.mean()
        sst = ((y - m) ** 2).sum()
        ssb = sum(len(g) * (g.mean() - m) ** 2 for _, g in y.groupby(j["lab"]))
        return ssb / sst if sst > 0 else np.nan
    lab = j["lab"]
    sp = (lab != lab.shift()).cumsum()
    lens = lab.groupby(sp).size()
    # 状态条件因子选择：每个状态挑样本内 EX 最高的因子 vs 全样本单一最佳因子
    ex_cols = [f"ex_{f}" for f in FACTORS]
    best_global = j[ex_cols].mean().max()
    cond = sum(len(g) * g[ex_cols].mean().max() for _, g in j.groupby("lab")) / len(j)
    return {"eta2_fwd_vol": eta2(j["fwd_rv20"]), "eta2_fwd_ret": eta2(j["univ_f20"]),
            "factor_gain_pp": 100 * (cond - best_global), "frag_le2_pct": 100 * (lens <= 2).mean(),
            "switch_per_yr": (len(lens) - 1) / (len(j) / 242), "n_states": lab.nunique()}
