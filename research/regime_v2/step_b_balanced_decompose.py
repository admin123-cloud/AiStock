# -*- coding: utf-8 -*-
"""WP0 Step B：现役五态长历史复现 + 平衡期子态拆解诊断（只读）。"""
import sys
import numpy as np
import pandas as pd
sys.path.insert(0, r"F:\Aistock\code\research\regime_v2")
from regime_lib import load_market, ar1_regime, build_factor_daily, profile, info_score, ORDER5, FACTORS  # noqa

pd.set_option("display.width", 250); pd.set_option("display.max_columns", 40); pd.set_option("display.max_rows", 200)
day = load_market()
day = day[day.index >= "2010-01-01"]
day["reg"] = ar1_regime(day)

# 1) 与 7 年面板 ar1_regime 一致性校验
pan = pd.read_parquet(r"F:\Aistock\storage\artifacts\factor_mining\cache\research_panel_7yr_2020-01-02_2026-11-26.parquet",
                      columns=["trade_date", "ar1_regime", "market_above_ma20_pct"]).drop_duplicates("trade_date")
pan["trade_date"] = pan["trade_date"].astype(str)
pan = pan.set_index("trade_date")
ov = day.join(pan, how="inner")
print("== 1. 复现一致性 == overlap", len(ov), "regime agree %.1f%%" % (100 * (ov["reg"] == ov["ar1_regime"]).mean()),
      "breadth corr %.3f, mean diff %.2f" % (ov["breadth20"].corr(ov["market_above_ma20_pct"]),
                                            (ov["breadth20"] - ov["market_above_ma20_pct"]).mean()))

fac = build_factor_daily()
print("\n== 2. 现役五态 2010~2026 画像 ==")
cols = ["days", "pct_days", "spells", "avg_len", "mkt_f20", "mkt_hit20", "fwd_rv20"]
for era, lo, hi in [("ALL", "2010", "2027"), ("2010-2019", "2010", "2020"), ("2020-2026", "2020", "2027")]:
    m = (day.index >= lo) & (day.index < hi)
    p = profile(day[m], fac, day.loc[m, "reg"])
    print(f"-- {era}"); print(p[cols].reindex(ORDER5).round(2))
print(info_score(day, fac, day["reg"]))

# 2) 平衡期子态
b = day["reg"] == "balanced"
prev = day["reg"].where(day["reg"] != "balanced").ffill().shift()
origin = np.where(prev.isin(["offensive", "extreme_offensive"]), "fromOFF", "fromDEF")
sub = pd.Series(np.where(b, origin, None), index=day.index)
day["sub_origin"] = sub
day["sub_trend"] = np.where(b, np.where(day["ew_close"] > day["ew_ma60"], "upMA60", "dnMA60"), None)
day["sub_er"] = np.where(b, np.where(day["er20"] < 0.25, "range", "trend"), None)
day["sub_br"] = np.where(b, pd.cut(day["breadth20"], [0, 40, 52, 65, 101], labels=["b<40", "b40-52", "b52-65", "b>65"]).astype(str), None)

print("\n== 3. 平衡期单维拆解（2010~2026） ==")
pc = cols + ["IC_rev5", "IC_rev20", "IC_mom60", "IC_lowvol", "IC_small", "IC_near_hi60"]
for c in ["sub_origin", "sub_trend", "sub_er", "sub_br"]:
    print(f"-- {c}"); print(profile(day, fac, day[c]).loc[:, pc].round(3))

print("\n== 4. 平衡期 来源×EW趋势 交叉（含分时代稳定性） ==")
day["sub_x"] = np.where(b, day["sub_origin"].astype(str) + "|" + day["sub_trend"].astype(str), None)
for era, lo, hi in [("ALL", "2010", "2027"), ("2010-2019", "2010", "2020"), ("2020-2026", "2020", "2027")]:
    m = (day.index >= lo) & (day.index < hi)
    p = profile(day[m], fac, day.loc[m, "sub_x"])
    print(f"-- {era}"); print(p[pc].round(3))

print("\n== 5. 平衡期各子态：Q5多头绝对20日收益(%) / 超额(%) ==")
q = profile(day, fac, day["sub_x"])
print(q[[f"Q5_{f}" for f in FACTORS]].round(2))
print(q[[f"EX_{f}" for f in FACTORS]].round(2))
day[["reg", "sub_origin", "sub_trend", "sub_er", "sub_br", "breadth20", "er20", "rv20", "ew_close"]].to_parquet(
    r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_research\stepb_labels.parquet")
