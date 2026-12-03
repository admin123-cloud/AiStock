# -*- coding: utf-8 -*-
"""Regime V3 · Step 1：构建策略无关的统一长历史研究缓存（纯只读既有缓存，零改生产，零写库）。

输入（全部复用已有只读缓存）：
- F:\Aistock\storage\artifacts\factor_mining\cache\regime_research\market_day_2010_2026.parquet
- F:\Aistock\storage\artifacts\factor_mining\cache\regime_research\stock_feat_2010_2026.parquet
- F:\Aistock\storage\artifacts\ar50_research\data\etf_daily_2013_2026.parquet
- F:\Aistock\storage\artifacts\ar50_research\cache\ar50_stock_panel_2013_2026_FULL.parquet

输出（研究缓存，位于 F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3\）：
- market_unified_2010_2026.parquet : 日级市场结构/非对称波动/跌停同向度/跨资产收益/前瞻风险收益
- neutral_factors_price_2010_2026.parquet : 剔除尾部50%低流动微盘后的中性价格因子 2010~2026
- neutral_factors_fund_2013_2026.parquet  : 含 PIT 质量/估值/成长/大小盘的中性因子 2013~2026
"""
from __future__ import annotations

import time
from pathlib import Path
import numpy as np
import pandas as pd

CACHE_V2 = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_research")
AR50_DATA = Path(r"F:\Aistock\storage\artifacts\ar50_research\data")
AR50_CACHE = Path(r"F:\Aistock\storage\artifacts\ar50_research\cache")
OUT = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3")
OUT.mkdir(parents=True, exist_ok=True)


def _fwd_mdd(close: pd.Series, horizon: int = 20) -> pd.Series:
    """严格前瞻：从 T+1 收盘（或 T 收盘基准）到 T+horizon 内最大回撤（负值，%）。仅用于事后评估，严禁入特征。"""
    vals = close.to_numpy(dtype=np.float64)
    n = len(vals)
    out = np.full(n, np.nan)
    for i in range(n - horizon):
        base = vals[i]
        if not np.isfinite(base) or base <= 0:
            continue
        win = vals[i + 1 : i + horizon + 1]
        if not np.all(np.isfinite(win)):
            continue
        out[i] = (win.min() / base - 1.0) * 100.0
    return pd.Series(out, index=close.index)


def _compute_daily_microstructure() -> tuple[pd.DataFrame, pd.DataFrame]:
    t0 = time.time()
    st = pd.read_parquet(
        CACHE_V2 / "stock_feat_2010_2026.parquet",
        columns=["code", "trade_date", "r1", "ret5", "ret20", "ret60", "vol20", "amt20",
                 "dist_hi60", "bias20", "f5", "f20", "seasoned", "amount"],
    )
    st["trade_date"] = st["trade_date"].astype(str)
    s = st[st["seasoned"]].copy()

    # 涨跌停与大涨大跌占比（严格 T 日收盘可知）
    s["is_ld"] = (s["r1"] <= -0.095).astype(np.float32)
    s["is_lu"] = (s["r1"] >= 0.095).astype(np.float32)
    s["is_d5"] = (s["r1"] <= -0.05).astype(np.float32)
    s["is_u5"] = (s["r1"] >= 0.05).astype(np.float32)
    s["var20_i"] = (s["vol20"].astype(np.float64) ** 2)

    micro = s.groupby("trade_date").agg(
        ld_pct=("is_ld", "mean"),
        lu_pct=("is_lu", "mean"),
        drop5_pct=("is_d5", "mean"),
        up5_pct=("is_u5", "mean"),
        mean_var20_i=("var20_i", "mean"),
    )
    micro[["ld_pct", "lu_pct", "drop5_pct", "up5_pct"]] *= 100.0
    print(f"[micro] built {micro.shape} in {time.time()-t0:.1f}s", flush=True)

    # 中性价格因子（严格过滤：每日 20 日成交额前 50%，避免微盘流动性失真）
    t1 = time.time()
    sf = s[s["f5"].notna() & s["f20"].notna() & s["amt20"].notna()].copy()
    sf["liq_rk"] = sf.groupby("trade_date")["amt20"].rank(pct=True)
    sf = sf[sf["liq_rk"] >= 0.50].copy()
    gd = sf.groupby("trade_date")
    fres = pd.DataFrame({
        "liq50_f5": gd["f5"].mean() * 100.0,
        "liq50_f20": gd["f20"].mean() * 100.0,
        "liq50_n": gd.size(),
    })
    sf["ry5"] = gd["f5"].rank(pct=True)
    sf["ry20"] = gd["f20"].rank(pct=True)

    price_factors = {
        "mom60": lambda d: d["ret60"],
        "near_hi60": lambda d: d["dist_hi60"],
        "rev5": lambda d: -d["ret5"],
        "rev20": lambda d: -d["ret20"],
        "lowvol": lambda d: -d["vol20"],
        "large_amt": lambda d: np.log1p(d["amt20"].clip(lower=0)),
    }
    for name, fn in price_factors.items():
        sf["x"] = fn(sf).astype(np.float64)
        sf["rx"] = sf.groupby("trade_date")["x"].rank(pct=True)
        ok = sf["rx"].notna() & sf["ry20"].notna()
        t = sf.loc[ok, ["trade_date", "rx", "ry20"]]
        t = t.assign(xy=t["rx"] * t["ry20"], xx=t["rx"] ** 2, yy=t["ry20"] ** 2)
        a = t.groupby("trade_date").mean()
        den = np.sqrt((a["xx"] - a["rx"] ** 2) * (a["yy"] - a["ry20"] ** 2)).replace(0, np.nan)
        fres[f"ic20_{name}"] = (a["xy"] - a["rx"] * a["ry20"]) / den
        q5 = sf[sf["rx"] >= 0.80].groupby("trade_date")["f20"].mean() * 100.0
        q1 = sf[sf["rx"] <= 0.20].groupby("trade_date")["f20"].mean() * 100.0
        fres[f"q5_{name}"] = q5
        fres[f"ex_{name}"] = q5 - fres["liq50_f20"]
        fres[f"ls_{name}"] = q5 - q1
    print(f"[price_factors] built {fres.shape} in {time.time()-t1:.1f}s", flush=True)
    return micro, fres


def _compute_fundamental_factors() -> pd.DataFrame:
    """2013~2026 含 PIT 财务/市值/波动的中性因子（流动性前 50%，T+1 开盘 -> T+20 收盘）。"""
    t0 = time.time()
    cols = [
        "code", "trade_date", "open", "close", "listed_days", "amt_20d_pctile",
        "circ_mv_pctile", "vol_20d", "ret_20d", "ret_60d", "dist_hi20_pct",
        "pit_roe_pctile", "pit_ep_pctile", "net_profit_yoy_pct", "has_earnings_mine",
    ]
    df = pd.read_parquet(AR50_CACHE / "ar50_stock_panel_2013_2026_FULL.parquet", columns=cols)
    df["trade_date"] = df["trade_date"].astype(str)
    df = df.sort_values(["code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("code", sort=False)
    # 用后复权 close? 先检查 panel 里的 open/close 是否复权：利用与 stock_feat 对齐的 f20 或直接检验跳空
    # 为绝对避免未复权除权跳空，直接 join stock_feat_2010_2026.parquet 的 f20 与 r1！
    st_f = pd.read_parquet(
        CACHE_V2 / "stock_feat_2010_2026.parquet",
        columns=["code", "trade_date", "f5", "f20"],
    )
    st_f["trade_date"] = st_f["trade_date"].astype(str)
    df = df.merge(st_f, on=["code", "trade_date"], how="inner")
    df = df[(df["listed_days"] >= 60) & (df["amt_20d_pctile"] >= 0.50) & df["f20"].notna()].copy()

    gd = df.groupby("trade_date")
    out = pd.DataFrame({"univ20": gd["f20"].mean() * 100.0, "n": gd.size()})
    df["ry20"] = gd["f20"].rank(pct=True)

    fund_factors = {
        "quality_roe": lambda d: d["pit_roe_pctile"],
        "value_ep": lambda d: d["pit_ep_pctile"],
        "growth_np": lambda d: d["net_profit_yoy_pct"].clip(-200, 500),
        "large_cap": lambda d: d["circ_mv_pctile"],
        "small_cap": lambda d: -d["circ_mv_pctile"],
        "lowvol": lambda d: -d["vol_20d"],
        "mom60": lambda d: d["ret_60d"],
        "rev20": lambda d: -d["ret_20d"],
    }
    for name, fn in fund_factors.items():
        df["x"] = fn(df).astype(np.float64)
        df["rx"] = df.groupby("trade_date")["x"].rank(pct=True)
        ok = df["rx"].notna() & df["ry20"].notna()
        t = df.loc[ok, ["trade_date", "rx", "ry20"]]
        t = t.assign(xy=t["rx"] * t["ry20"], xx=t["rx"] ** 2, yy=t["ry20"] ** 2)
        a = t.groupby("trade_date").mean()
        den = np.sqrt((a["xx"] - a["rx"] ** 2) * (a["yy"] - a["ry20"] ** 2)).replace(0, np.nan)
        out[f"ic20_{name}"] = (a["xy"] - a["rx"] * a["ry20"]) / den
        q5 = df[df["rx"] >= 0.80].groupby("trade_date")["f20"].mean() * 100.0
        q1 = df[df["rx"] <= 0.20].groupby("trade_date")["f20"].mean() * 100.0
        out[f"q5_{name}"] = q5
        out[f"ex_{name}"] = q5 - out["univ20"]
        out[f"ls_{name}"] = q5 - q1
    print(f"[fund_factors] built {out.shape} ({out.index.min()}~{out.index.max()}) in {time.time()-t0:.1f}s", flush=True)
    return out


def _load_cross_asset_etfs(index_dates: pd.Index) -> pd.DataFrame:
    etf = pd.read_parquet(AR50_DATA / "etf_daily_2013_2026.parquet")
    etf["trade_date"] = etf["trade_date"].astype(str)
    piv_c = etf.drop_duplicates(["code", "trade_date"], keep="last").pivot(
        index="trade_date", columns="code", values="close"
    ).sort_index()
    piv_r = piv_c.pct_change()

    # 511010 (2013-03起) -> 511260 (2017-12起) 无缝拼接国债收益序列
    bond_r = piv_r["511010.SH"].copy()
    mask_10y = piv_r.index >= "2017-12-01"
    bond_r.loc[mask_10y] = piv_r.loc[mask_10y, "511260.SH"].combine_first(bond_r.loc[mask_10y])

    assets = pd.DataFrame(index=piv_r.index)
    assets["etf_bond"] = bond_r
    assets["etf_gold"] = piv_r["518880.SH"]
    assets["etf_ndx"] = piv_r["513100.SH"]
    assets["etf_spx"] = piv_r["513500.SH"]
    assets["etf_div"] = piv_r["510880.SH"]
    assets["etf_hs300"] = piv_r["510300.SH"]
    assets["etf_zz500"] = piv_r["510500.SH"]
    assets["etf_cyb"] = piv_r["159915.SZ"]
    assets["etf_hk"] = piv_r["159920.SZ"]

    # 同时保存净值用于前瞻 20 日收益计算
    for col in list(assets.columns):
        nav = (1.0 + assets[col].fillna(0.0)).cumprod()
        valid = assets[col].notna()
        nav = nav.where(valid)
        # T 收盘信号 -> T+1 收盘到 T+21 收盘 (跳过 T->T+1 隔夜，保守与股票 T+1开->T+20收对齐)
        # 更精确：T+1 收益率从 T+2 开始计（或者 T+1 开盘到 T+20 收盘），用 etf open 更精准：
        assets[f"{col}_f20"] = (nav.shift(-21) / nav.shift(-1) - 1.0) * 100.0
        assets[f"{col}_f5"] = (nav.shift(-6) / nav.shift(-1) - 1.0) * 100.0

    return assets.reindex(index_dates)


def main() -> None:
    day = pd.read_parquet(CACHE_V2 / "market_day_2010_2026.parquet").sort_index()
    micro, price_fac = _compute_daily_microstructure()
    day = day.join(micro, how="left")

    # ---- 严格因果市场特征（全部 T 收盘可知）----
    ew = day["ew_close"]
    r1 = day["ew_r1"]

    # 均线与趋势斜率
    day["ew_ma10"] = ew.rolling(10).mean()
    day["ew_ma20"] = ew.rolling(20).mean()
    day["ew_ma60"] = ew.rolling(60).mean()
    day["ew_ma120"] = ew.rolling(120).mean()
    day["ew_mom5"] = ew.pct_change(5) * 100.0
    day["ew_mom20"] = ew.pct_change(20) * 100.0
    day["ew_mom60"] = ew.pct_change(60) * 100.0
    day["ew_dd60"] = (ew / ew.rolling(60).max() - 1.0) * 100.0
    day["ew_dd120"] = (ew / ew.rolling(120).max() - 1.0) * 100.0

    # 效率比
    d_abs = ew.diff().abs()
    day["er20"] = (ew - ew.shift(20)).abs() / d_abs.rolling(20).sum()
    day["er60"] = (ew - ew.shift(60)).abs() / d_abs.rolling(60).sum()

    # 对称波动率 + 非对称下行/上行半方差（关键新特征！）
    day["rv20"] = r1.rolling(20).std() * np.sqrt(242) * 100.0
    day["rv20_pct"] = day["rv20"].rolling(500, min_periods=250).rank(pct=True)

    neg_r = np.minimum(r1, 0.0)
    pos_r = np.maximum(r1, 0.0)
    day["dvol20"] = np.sqrt((neg_r ** 2).rolling(20).mean()) * np.sqrt(242) * 100.0
    day["uvol20"] = np.sqrt((pos_r ** 2).rolling(20).mean()) * np.sqrt(242) * 100.0
    day["dvol20_pct"] = day["dvol20"].rolling(500, min_periods=250).rank(pct=True)
    day["vol_asym"] = (day["dvol20"] - day["uvol20"]) / (day["dvol20"] + day["uvol20"] + 1e-6)

    # 系统性同涨同跌度（Co-movement / Absorption ratio）：大盘方差 / 个股平均方差
    mkt_var20 = r1.rolling(20).var()
    day["comove20"] = (mkt_var20 / day["mean_var20_i"].replace(0, np.nan)).clip(0, 1.0)
    day["comove20_pct"] = day["comove20"].rolling(500, min_periods=250).rank(pct=True)

    # 广度平滑与动量
    day["b20_ema5"] = day["breadth20"].ewm(span=5, adjust=False).mean()
    day["b20_ema10"] = day["breadth20"].ewm(span=10, adjust=False).mean()
    day["b20_chg10"] = day["breadth20"] - day["breadth20"].shift(10)
    day["b20_ema_chg20"] = day["b20_ema10"] - day["b20_ema10"].shift(20)
    day["nh_nl_net"] = day["nh60"] - day["nl60"]

    # 量能水位（相对过去 120 日中位数，严格因果）
    day["amt_r5"] = day["amt"] / (day["amt"].rolling(5, min_periods=3).mean() + 1.0)
    day["amt_z120"] = day["amt"].rolling(10).mean() / (day["amt"].rolling(120, min_periods=60).median() + 1.0)
    day["amt_pct500"] = day["amt"].rolling(10).mean().rolling(500, min_periods=250).rank(pct=True)

    # 风格罗盘（大盘 HS300 vs 中小盘 EW 相对强弱，严格因果）
    day["hs300_r1"] = day["idx_000300"].pct_change()
    day["csi1000_r1"] = day["idx_000852"].pct_change()
    day["sh_r1"] = day["idx_000001"].pct_change()
    day["hs300_ma60"] = day["idx_000300"].rolling(60).mean()
    day["hs300_ma20"] = day["idx_000300"].rolling(20).mean()
    day["hs300_mom20"] = day["idx_000300"].pct_change(20) * 100.0
    day["hs300_mom60"] = day["idx_000300"].pct_change(60) * 100.0
    day["style_lvs20"] = day["hs300_mom20"] - day["ew_mom20"]  # >0 大盘强，<0 中小盘强
    day["style_lvs60"] = day["hs300_mom60"] - day["ew_mom60"]

    # 双锚复合指数（50% EW + 50% HS300 等权再平衡净值）
    day["mix_r1"] = 0.5 * day["ew_r1"] + 0.5 * day["hs300_r1"].fillna(day["ew_r1"])
    day["mix_close"] = (1.0 + day["mix_r1"]).cumprod()
    day["mix_ma20"] = day["mix_close"].rolling(20).mean()
    day["mix_ma60"] = day["mix_close"].rolling(60).mean()

    # ---- 前瞻评估列（严格仅用于评估，严禁任何周期定义读取！）----
    # 保守跳过 T->T+1 隔夜（T 收盘判态，评估 T+1 收盘到 T+1+N 收盘），同时保留 T+1 开->T+N 收的 liq50_f20
    day["fwd_ew_5"] = (ew.shift(-6) / ew.shift(-1) - 1.0) * 100.0
    day["fwd_ew_20"] = (ew.shift(-21) / ew.shift(-1) - 1.0) * 100.0
    day["fwd_hs300_20"] = (day["idx_000300"].shift(-21) / day["idx_000300"].shift(-1) - 1.0) * 100.0
    day["fwd_csi1000_20"] = (day["idx_000852"].shift(-21) / day["idx_000852"].shift(-1) - 1.0) * 100.0
    day["fwd_rv20"] = r1[::-1].rolling(20).std()[::-1].shift(-2) * np.sqrt(242) * 100.0
    day["fwd_dvol20"] = np.sqrt((neg_r ** 2)[::-1].rolling(20).mean()[::-1].shift(-2)) * np.sqrt(242) * 100.0
    day["fwd_mdd20_ew"] = _fwd_mdd(ew.shift(-1), 20)
    day["fwd_mdd20_hs300"] = _fwd_mdd(day["idx_000300"].shift(-1), 20)

    # 跨资产 ETF
    etf_df = _load_cross_asset_etfs(day.index)
    day = day.join(etf_df, how="left")

    day.to_parquet(OUT / "market_unified_2010_2026.parquet")
    price_fac.to_parquet(OUT / "neutral_factors_price_2010_2026.parquet")

    fund_fac = _compute_fundamental_factors()
    fund_fac.to_parquet(OUT / "neutral_factors_fund_2013_2026.parquet")

    print(f"\nALL DONE: market_unified={day.shape} ({day.index.min()}~{day.index.max()})")
    print("Key non-null coverage (since 2010-01-01):")
    d10 = day[day.index >= "2010-01-01"]
    for c in ["dvol20_pct", "comove20", "ld_pct", "style_lvs60", "etf_bond", "etf_gold", "etf_ndx", "fwd_mdd20_ew"]:
        print(f"  {c:16s}: non-null={d10[c].notna().sum():4d}/{len(d10)}  min={d10[c].min():.3f}  med={d10[c].median():.3f}  max={d10[c].max():.3f}")


if __name__ == "__main__":
    main()
