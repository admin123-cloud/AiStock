# -*- coding: utf-8 -*-
"""WP0 周期重构研究 · Step A：从 kline_daily 构建 2010~2026 长历史市场状态缓存（只读 ClickHouse，零写库）。

产物（研究缓存，非正式表）：
- regime_research/stock_feat_2010_2026.parquet ：个股级价格因子 + 前瞻收益
- regime_research/market_day_2010_2026.parquet ：日级市场状态指标
所有特征均为 T 日收盘可知；前瞻收益 = T+1 开盘 -> T+N 收盘。
"""
import sys
from pathlib import Path
import numpy as np
import pandas as pd

sys.path.insert(0, r"F:\Aistock\code\scripts")
from ar1_alpha_experiment import _ch_query_df as q  # noqa: E402

OUT = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_research")
OUT.mkdir(parents=True, exist_ok=True)

frames = []
for y in range(2009, 2027):
    sql = f"""
    SELECT code, toString(trade_date) AS trade_date, open, close, amount, change_pct
    FROM stock.kline_daily
    WHERE trade_date >= '{y}-01-01' AND trade_date <= '{y}-12-31'
      AND match(code, '^(60|68)[0-9]{{4}}\\\\.SH$|^(00|30)[0-9]{{4}}\\\\.SZ$')
    """
    d = q(sql)
    d = d.drop_duplicates(["code", "trade_date"], keep="last")
    frames.append(d)
    print(y, len(d), flush=True)
raw = pd.concat(frames, ignore_index=True).sort_values(["code", "trade_date"]).reset_index(drop=True)
raw = raw[(raw["close"] > 0) & (raw["open"] > 0)]

g = raw.groupby("code", sort=False)
# 日收益口径（2026-12-02 发现 kline_daily.change_pct 在 2025~2026 部分个股量纲错误，不能直接用）：
# 1) change_pct 与原始收盘比一致 -> 用之；2) 不一致且年份<=2024 且在涨跌停内 -> 信 change_pct（含除权参考价）；
# 3) 否则用原始收盘比；最后超出板块涨跌停的视为除权/坏点置 0。
raw["bar_no"] = g.cumcount()
ratio = g["close"].pct_change()
chg = raw["change_pct"] / 100.0
yr = raw["trade_date"].str[:4].astype(int)
agree = (chg - ratio).abs() < 5e-4
r1 = np.where(agree, chg, np.where((yr <= 2024) & chg.abs().le(0.205), chg, ratio))
gem = raw["code"].str.startswith("30") & (raw["trade_date"] >= "2020-08-24")
star = raw["code"].str.startswith("68")
lim = np.where(gem | star, 0.205, 0.105)
r1 = pd.Series(r1, index=raw.index)
r1 = r1.where(r1.abs() <= lim, 0.0)
raw["r1"] = r1.fillna(0.0)
raw.loc[raw["bar_no"] < 5, "r1"] = 0.0  # 上市前5日（无涨跌停）不计收益
raw["adj_close"] = g["r1"].transform(lambda s: (1 + s).cumprod())
raw["adj_open"] = raw["open"] * raw["adj_close"] / raw["close"]
g = raw.groupby("code", sort=False)
ac = raw["adj_close"]
raw["ma20"] = g["adj_close"].transform(lambda s: s.rolling(20, min_periods=20).mean())
raw["ma60"] = g["adj_close"].transform(lambda s: s.rolling(60, min_periods=60).mean())
raw["hi60"] = g["adj_close"].transform(lambda s: s.rolling(60, min_periods=60).max())
raw["lo60"] = g["adj_close"].transform(lambda s: s.rolling(60, min_periods=60).min())
for n in (5, 20, 60):
    raw[f"ret{n}"] = g["adj_close"].pct_change(n)
raw["vol20"] = g["r1"].transform(lambda s: s.rolling(20, min_periods=15).std())
raw["amt20"] = g["amount"].transform(lambda s: s.rolling(20, min_periods=15).mean())
nxt_open = g["adj_open"].shift(-1)
for n in (1, 5, 10, 20):
    raw[f"f{n}"] = (g["adj_close"].shift(-n) / nxt_open - 1).clip(-0.8, 3.0)
raw["seasoned"] = raw["bar_no"] >= 60  # 剔除次新股（上市满60个交易日）

# ---- 日级市场状态 ----
s = raw[raw["seasoned"]]
day = s.groupby("trade_date").agg(
    n=("code", "size"),
    breadth20=("adj_close", lambda x: np.nan),  # 占位，下面向量化计算
)
s = s.assign(a20=(s["adj_close"] > s["ma20"]).astype(float), a60=(s["adj_close"] > s["ma60"]).astype(float),
             nh=(s["adj_close"] >= s["hi60"]).astype(float), nl=(s["adj_close"] <= s["lo60"]).astype(float),
             r1w=s["r1"].clip(-0.21, 0.21))
day = s.groupby("trade_date").agg(
    n=("code", "size"), breadth20=("a20", "mean"), breadth60=("a60", "mean"),
    nh60=("nh", "mean"), nl60=("nl", "mean"), ew_r1=("r1w", "mean"), disp=("r1w", "std"),
    med_r1=("r1w", "median"), amt=("amount", "sum"))
day[["breadth20", "breadth60", "nh60", "nl60"]] *= 100
day["ew_close"] = (1 + day["ew_r1"]).cumprod()
idx = q("""SELECT code, toString(trade_date) AS trade_date, close FROM stock.kline_daily
WHERE trade_date >= '2009-01-01' AND trade_date <= '2026-12-31' AND code IN ('000001.SH','000985.SH','000300.SH','000852.SH','399006.SZ')""")
idx = idx.drop_duplicates(["code", "trade_date"], keep="last").pivot(index="trade_date", columns="code", values="close")
idx.columns = ["idx_" + c.split(".")[0] for c in idx.columns]
day = day.join(idx, how="left")
day = day[day.index >= "2009-06-01"]
day.to_parquet(OUT / "market_day_2010_2026.parquet")

keep = ["code", "trade_date", "r1", "ret5", "ret20", "ret60", "vol20", "amt20", "hi60", "adj_close",
        "ma20", "f1", "f5", "f10", "f20", "seasoned", "amount"]
st = raw.loc[raw["trade_date"] >= "2009-06-01", keep].copy()
st["dist_hi60"] = st["adj_close"] / st["hi60"] - 1
st["bias20"] = st["adj_close"] / st["ma20"] - 1
st = st.drop(columns=["hi60", "ma20"])
st["adj_open"] = raw.loc[st.index, "adj_open"].values
st["close_raw"] = raw.loc[st.index, "close"].values
for c in st.columns:
    if st[c].dtype == "float64":
        st[c] = st[c].astype("float32")
st.to_parquet(OUT / "stock_feat_2010_2026.parquet")
print("done", day.shape, st.shape, day.index.min(), day.index.max())
# 数据健康自检：EW 年收益 vs 中证全指年收益；|f20|>100% 比例
yr_ew = day["ew_close"].groupby(day.index.str[:4]).last().pct_change() * 100
yr_csi = day["idx_000985"].groupby(day.index.str[:4]).last().pct_change() * 100
print(pd.DataFrame({"ew_yr%": yr_ew, "csi_all_yr%": yr_csi}).round(1).T.to_string())
print("|f20|>100% share by year:", (st["f20"].abs() > 1).groupby(st["trade_date"].str[:4]).mean().mul(100).round(3).to_dict())
