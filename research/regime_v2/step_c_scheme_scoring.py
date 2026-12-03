# -*- coding: utf-8 -*-
"""WP0 Step C：候选周期方案构建 + 信息价值评分（含样本外因子选择检验）。只读研究。

方案（全部 T 日收盘可知）：
- S0_AR1      ：现役五态（上证锚）
- S1_AR1_EW   ：现役五态，趋势锚换成全A等权指数
- S2_AR1_EW_H ：S1 + 进攻滞回带（宽度≥52进、<45才退）
- S3_CLOCK    ：宽度时钟 4 相（宽度高低 × 宽度20日变化方向）+ 冰点覆盖
- S4_TREND3xSTRESS：EW 趋势三态（上/震荡/下，效率比定义震荡）× 压力二态
"""
import sys
import numpy as np
import pandas as pd
sys.path.insert(0, r"F:\Aistock\code\research\regime_v2")
from regime_lib import load_market, ar1_regime, build_factor_daily, profile, info_score, FACTORS  # noqa

pd.set_option("display.width", 250); pd.set_option("display.max_columns", 40); pd.set_option("display.max_rows", 200)
day = load_market()
day = day[day.index >= "2010-01-01"].copy()
fac = build_factor_daily()


def ar1_ew_hyst(day, enter=52.0, exit_=45.0, anchor="ew_close"):
    base = ar1_regime(day, anchor=anchor)
    close = day[anchor]; ma20 = close.rolling(20, min_periods=10).mean(); mom20 = close.pct_change(20) * 100
    out, in_off = [], False
    for dt, r in base.items():
        if r in ("extreme_panic", "defensive"):
            in_off = False; out.append(r); continue
        if r in ("offensive", "extreme_offensive"):
            in_off = True; out.append(r); continue
        # base 判 balanced：若已在进攻且未跌破退出线、趋势未坏，则维持进攻
        if in_off and day.at[dt, "breadth20"] >= exit_ and close[dt] > ma20[dt]:
            out.append("offensive")
        else:
            in_off = False; out.append("balanced")
    return pd.Series(out, index=day.index)


def clock(day):
    b = day["breadth20"].rolling(5).mean()
    db = b - b.shift(10)
    hi = b >= 50
    up = db > 0
    lab = np.where(hi & up, "C2_expand", np.where(hi & ~up, "C3_distrib", np.where(~hi & ~up, "C4_contract", "C1_recover")))
    lab = np.where(day["breadth20"] <= 18, "C0_panic", lab)
    return pd.Series(lab, index=day.index).where(b.notna() & db.notna())


def trend_stress(day, er_th=0.25):
    up = (day["ew_close"] > day["ew_ma60"]) & (day["ew_mom60"] > 0)
    dn = (day["ew_close"] < day["ew_ma60"]) & (day["ew_mom60"] < 0)
    rng = day["er60"] < er_th
    t = np.where(rng, "RANGE", np.where(up, "UP", np.where(dn, "DOWN", "RANGE")))
    s = np.where((day["rv20_pct"] >= 0.70) | (day["breadth20"] <= 18), "hot", "calm")
    lab = pd.Series([a + "|" + b for a, b in zip(t, s)], index=day.index)
    return lab.where(day["rv20_pct"].notna() & day["er60"].notna())


SCHEMES = {
    "S0_AR1": ar1_regime(day, "idx_000001"),
    "S1_AR1_EW": ar1_regime(day, "ew_close"),
    "S2_AR1_EW_H": ar1_ew_hyst(day),
    "S3_CLOCK": clock(day),
    "S4_TREND3xSTRESS": trend_stress(day),
}
valid = day.index[(day["rv20_pct"].notna()) & (day.index >= "2011-01-01")]


def oos_factor_gain(label, split="2018-01-01"):
    j = day.join(fac.drop(columns=["n"], errors="ignore"), how="inner"); j["lab"] = label; j = j.loc[j.index.isin(valid)].dropna(subset=["lab"])
    ex = [f"ex_{f}" for f in FACTORS]
    tr, te = j[j.index < split], j[j.index >= split]
    g_best = tr[ex].mean().idxmax()
    choice = tr.groupby("lab")[ex].mean().idxmax(axis=1)
    te_cond = te.apply(lambda r: r[choice.get(r["lab"], g_best)], axis=1).mean()
    te_glob = te[g_best].mean()
    # 状态方向稳定性：训练/测试期各状态未来20日市场收益符号一致率（按天数加权）
    a = tr.groupby("lab")["univ_f20"].mean(); b = te.groupby("lab")["univ_f20"].mean(); n = te.groupby("lab").size()
    com = a.index.intersection(b.index)
    sign_ok = float((np.sign(a[com]) == np.sign(b[com])).mul(n[com]).sum() / n[com].sum())
    vr_a = tr.groupby("lab")["fwd_rv20"].mean(); vr_b = te.groupby("lab")["fwd_rv20"].mean()
    vol_rank_corr = float(vr_a[com].rank().corr(vr_b[com].rank()))
    return {"oos_factor_gain_pp": 100 * (te_cond - te_glob), "global_best": g_best,
            "ret_sign_stable": sign_ok, "vol_rank_stable": vol_rank_corr,
            "choices": dict(choice)}


rows = []
for name, lab in SCHEMES.items():
    lab = lab.loc[valid]
    s = info_score(day.loc[valid], fac, lab)
    s.update({k: v for k, v in oos_factor_gain(lab).items() if k != "choices"})
    s["scheme"] = name
    rows.append(s)
print("== 方案级信息价值（2011~2026；OOS 训练2011-2017 / 测试2018-2026）==")
print(pd.DataFrame(rows).set_index("scheme").round(3))

cols = ["days", "pct_days", "spells", "avg_len", "mkt_f20", "mkt_hit20", "fwd_rv20",
        "EX_rev5", "EX_rev20", "EX_mom60", "EX_lowvol", "EX_small", "EX_near_hi60", "Q5_lowvol", "Q5_rev20"]
for name in ["S2_AR1_EW_H", "S3_CLOCK", "S4_TREND3xSTRESS"]:
    lab = SCHEMES[name].loc[valid]
    for era, lo, hi in [("2011-2017", "2011", "2018"), ("2018-2026", "2018", "2027")]:
        m = (lab.index >= lo) & (lab.index < hi)
        print(f"\n-- {name} {era}")
        print(profile(day.loc[lab.index[m]], fac, lab[m])[cols].round(2))
    print("OOS choices:", oos_factor_gain(lab)["choices"])
pd.DataFrame(SCHEMES).to_parquet(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_research\stepc_labels.parquet")
