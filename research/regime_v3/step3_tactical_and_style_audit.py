# -*- coding: utf-8 -*-
"""Regime V3 · Step 3：Layer 2 战术极端事件层 & Layer 3 风格/量能罗盘 正交性与逻辑验真。

重点验证（带主动证伪视角）：
1. 急跌刹车（Crash Brake）到底能不能解决“卖在地板错过反弹”的魔咒？对比 4 种不同机理；
2. 冰点出清（Panic Washout）与宽度推力（Breadth Thrust）在主周期之上是否提供真正的正交增量；
3. 风格罗盘（大盘 vs 中小盘）在 20d/60d 尺度上是“延续（顺用）”还是“反转（反用）”；
4. 量能水位（增量市 vs 存量缩量市）对收益、波动及中性因子有效性的跨时代区分度。
"""
from __future__ import annotations

from pathlib import Path
import numpy as np
import pandas as pd

CACHE_V3 = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3")
OUT_DIR = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3")
OUT_DIR.mkdir(parents=True, exist_ok=True)


def _eval_signal(day: pd.DataFrame, sig: pd.Series, name: str, lo: str, hi: str) -> dict:
    m = (day.index >= lo) & (day.index < hi)
    d = day.loc[m]
    s = sig.reindex(d.index).fillna(False).astype(bool)
    on = d[s]
    off = d[~s]
    r5_on, r20_on = on["fwd_ew_5"].dropna(), on["fwd_ew_20"].dropna()
    r20_off = off["fwd_ew_20"].dropna()
    mdd_on = on["fwd_mdd20_ew"].dropna()
    mdd_off = off["fwd_mdd20_ew"].dropna()
    q05 = r20_on.quantile(0.05) if len(r20_on) >= 15 else np.nan
    cvar05 = r20_on[r20_on <= q05].mean() if np.isfinite(q05) else np.nan
    return {
        "signal": name,
        "days": int(s.sum()),
        "pct%": 100.0 * s.mean(),
        "f5_on%": r5_on.mean() if len(r5_on) else np.nan,
        "f20_on%": r20_on.mean() if len(r20_on) else np.nan,
        "f20_off%": r20_off.mean() if len(r20_off) else np.nan,
        "hit20_on%": (r20_on > 0).mean() * 100.0 if len(r20_on) else np.nan,
        "mdd20_on%": mdd_on.mean() if len(mdd_on) else np.nan,
        "mdd20_off%": mdd_off.mean() if len(mdd_off) else np.nan,
        "cvar05_on%": cvar05,
        "rv20_on": on["fwd_rv20"].mean() if len(on) else np.nan,
        "bond_f20_on%": on["etf_bond_f20"].mean() if "etf_bond_f20" in on else np.nan,
    }


def main() -> None:
    day = pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet")
    fund_fac = pd.read_parquet(CACHE_V3 / "neutral_factors_fund_2013_2026.parquet")
    price_fac = pd.read_parquet(CACHE_V3 / "neutral_factors_price_2010_2026.parquet")
    labs = pd.read_parquet(CACHE_V3 / "macro_regime_labels_2010_2026.parquet")

    out = []

    # ===================== PART A: Layer 2 战术极端事件层 =====================
    out.append("=== PART A: Layer 2 战术信号独立验真（分时代 2010-2018 vs 2019-2026） ===")

    # 1) 4 种不同机理的急跌刹车（Crash Brake）
    cb1 = day["ew_mom5"] <= -6.0
    cb2 = ((day["ld_pct"] >= 2.0) | (day["drop5_pct"] >= 25.0)) & (day["comove20_pct"] >= 0.70) & (day["breadth20"] > 15.0)
    cb3 = (day["dvol20_pct"] >= 0.80) & (day["vol_asym"] > 0.20) & (day["ew_close"] < day["ew_ma20"]) & (day["ew_dd60"] <= -8.0)
    cb4 = (day["breadth20"] > 20.0) & (day["ew_r1"] <= -0.025) & (day["drop5_pct"] >= 25.0)

    # 2) 冰点出清（Panic Washout）
    pw_raw = day["breadth20"] <= 18.0
    pw_calm = (day["breadth20"] <= 18.0) & (day["ld_pct"] < 2.0) & (day["ew_r1"] > -0.01)
    pw_deep = (day["breadth20"] <= 12.0)

    # 3) 宽度推力（Breadth Thrust）
    bt1 = (day["b20_chg10"] >= 20.0) & (day["breadth20"] >= 50.0)
    bt2 = ((day["breadth20"] >= 52.0) & (day["ew_close"] > day["ew_ma20"]) & (day["ew_mom20"] > 1.0)).rolling(3).sum() == 3
    bt3 = (day["breadth20"] >= 50.0) & (day["breadth20"].shift(5) < 35.0) & (day["ew_close"] > day["ew_ma20"])

    signals = {
        "CB1_ew5d<=-6%": cb1,
        "CB2_ld_comove_mid": cb2,
        "CB3_asym_dvol_brk": cb3,
        "CB4_high_shock": cb4,
        "PW1_b20<=18_all": pw_raw,
        "PW2_b20<=18_stab": pw_calm,
        "PW3_b20<=12_deep": pw_deep,
        "BT1_chg10>=20": bt1,
        "BT2_r0_off_ew3d": bt2,
        "BT3_rebound_thrust": bt3,
    }
    for tag, lo, hi in [("EraA(2010-2018)", "2010-01-01", "2019-01-01"),
                        ("EraB(2019-2026)", "2019-01-01", "2026-11-27"),
                        ("Modern(2022-2026)", "2022-01-01", "2026-11-27")]:
        rows = [_eval_signal(day, sig, name, lo, hi) for name, sig in signals.items()]
        out.append(f"\n-- {tag}")
        out.append(pd.DataFrame(rows).set_index("signal").round(2).to_string())

    # 检验“宽度推力”在各主周期下对突破/动量因子的正交增益（2010-2018 vs 2019-2026）
    out.append("\n=== PART A2: 宽度推力 (BT2) × 主周期 (A2_ASYM4) 交叉验真（看近60日新高/动量多头20日绝对与超额） ===")
    j_bt = day[["fwd_ew_20", "fwd_mdd20_ew"]].join(price_fac[["liq50_f20", "q5_near_hi60", "ex_near_hi60", "q5_mom60", "ex_mom60", "q5_rev20", "ex_rev20"]], how="inner")
    j_bt["macro"] = labs["A2_ASYM4"]
    j_bt["bt"] = bt2.reindex(j_bt.index).fillna(False).map({True: "BT_ON", False: "BT_OFF"})
    for tag, lo, hi in [("EraA(2010-2018)", "2010-01-01", "2019-01-01"), ("EraB(2019-2026)", "2019-01-01", "2026-11-27")]:
        sub = j_bt[(j_bt.index >= lo) & (j_bt.index < hi) & j_bt["macro"].notna()]
        g = sub.groupby(["macro", "bt"]).agg(
            days=("fwd_ew_20", "size"),
            ew20=("fwd_ew_20", "mean"),
            mdd20=("fwd_mdd20_ew", "mean"),
            q5_hi60=("q5_near_hi60", "mean"),
            ex_hi60=("ex_near_hi60", "mean"),
            q5_mom60=("q5_mom60", "mean"),
            ex_rev20=("ex_rev20", "mean"),
        )
        out.append(f"\n-- {tag}")
        out.append(g.round(2).to_string())

    # 检验急跌刹车在三大股灾中的触发覆盖率 vs 平时误报
    out.append("\n=== PART A3: 4 种急跌刹车在标志性暴跌窗口的覆盖率(%) ===")
    crashes = [
        ("15股灾", "2015-06-15", "2016-01-28"),
        ("18单边熊", "2018-01-01", "2018-12-31"),
        ("22熊", "2022-01-01", "2022-10-31"),
        ("24.1微盘股灾", "2024-01-01", "2024-02-05"),
        ("26回调熊", "2026-01-01", "2026-11-27"),
        ("平时非崩盘(17/19/20/21/25)", None, None),
    ]
    c_rows = []
    for cname, lo, hi in crashes:
        if lo is not None:
            m = (day.index >= lo) & (day.index <= hi)
        else:
            m = day.index.str[:4].isin(["2017", "2019", "2020", "2021", "2025"])
        r = {"window": cname, "days": int(m.sum())}
        for sn in ["CB1_ew5d<=-6%", "CB2_ld_comove_mid", "CB3_asym_dvol_brk", "CB4_high_shock"]:
            r[sn] = round(100.0 * signals[sn][m].mean(), 1)
        c_rows.append(r)
    out.append(pd.DataFrame(c_rows).set_index("window").to_string())

    # ===================== PART B: Layer 3 风格罗盘（大盘 vs 中小盘） =====================
    out.append("\n=== PART B: Layer 3 风格罗盘验真（顺用延续 vs 反用均值回归？） ===")
    # 未来 20 日 HS300 相对 EW 超额（正=未来大盘跑赢，负=未来中小盘跑赢）
    day["fwd_lvs_20"] = day["fwd_hs300_20"] - day["fwd_ew_20"]
    day["fwd_div_vs_ew_20"] = day["etf_div_f20"] - day["fwd_ew_20"]
    for col, th in [("style_lvs20", 3.0), ("style_lvs60", 5.0)]:
        bucket = pd.Series(np.where(day[col] >= th, "LARGE_LEAD",
                           np.where(day[col] <= -th, "SMALL_LEAD", "NEUTRAL")), index=day.index)
        bucket = bucket.where(day[col].notna())
        for tag, lo, hi in [("EraA(2010-2018)", "2010-01-01", "2019-01-01"),
                            ("EraB(2019-2026)", "2019-01-01", "2026-11-27"),
                            ("Modern(2022-2026)", "2022-01-01", "2026-11-27")]:
            m = (day.index >= lo) & (day.index < hi) & bucket.notna()
            d = day[m].copy(); d["st"] = bucket[m]
            g = d.groupby("st").agg(
                days=("fwd_ew_20", "size"),
                ew20=("fwd_ew_20", "mean"),
                hs300_20=("fwd_hs300_20", "mean"),
                div20=("etf_div_f20", "mean"),
                fwd_HS_minus_EW=("fwd_lvs_20", "mean"),
                hit_HS_win=("fwd_lvs_20", lambda x: (x > 0).mean() * 100.0),
            )
            out.append(f"\n-- 风格轴 {col} (±{th}%) | {tag}")
            out.append(g.round(2).to_string())

    # 风格轴与主周期 A2_ASYM4 交叉分布（检查正交性）
    st60 = pd.Series(np.where(day["style_lvs60"] >= 5.0, "LARGE_LEAD",
                     np.where(day["style_lvs60"] <= -5.0, "SMALL_LEAD", "NEUTRAL")), index=day.index)
    ct = pd.crosstab(labs["A2_ASYM4"], st60, normalize="index") * 100.0
    out.append("\n-- 风格轴 (style_lvs60) 在主周期 A2_ASYM4 各态中的占比分布(%)（检验正交性）")
    out.append(ct.round(1).to_string())

    # ===================== PART C: Layer 3 量能水位罗盘（增量市 vs 缩量存量市） =====================
    out.append("\n=== PART C: Layer 3 量能水位罗盘验真（amt_z120 = 10日均量/120日中位） ===")
    vol_b = pd.Series(np.where(day["amt_z120"] >= 1.15, "HIGH_VOL(>=1.15)",
                      np.where(day["amt_z120"] <= 0.85, "LOW_VOL(<=0.85)", "MID_VOL")), index=day.index)
    vol_b = vol_b.where(day["amt_z120"].notna())
    j_v = day[["fwd_ew_20", "fwd_hs300_20", "fwd_mdd20_ew", "fwd_rv20", "etf_bond_f20"]].join(
        fund_fac[["ex_quality_roe", "ex_value_ep", "ex_large_cap", "ex_small_cap", "ex_lowvol", "ex_mom60", "ex_rev20"]],
        how="left",
    )
    j_v["vb"] = vol_b
    for tag, lo, hi in [("EraA(2013-2018)", "2013-01-01", "2019-01-01"),
                        ("EraB(2019-2026)", "2019-01-01", "2026-11-27"),
                        ("Modern(2022-2026)", "2022-01-01", "2026-11-27")]:
        sub = j_v[(j_v.index >= lo) & (j_v.index < hi) & j_v["vb"].notna()]
        g = sub.groupby("vb").agg(
            days=("fwd_ew_20", "size"),
            ew20=("fwd_ew_20", "mean"),
            hs300_20=("fwd_hs300_20", "mean"),
            mdd20=("fwd_mdd20_ew", "mean"),
            rv20=("fwd_rv20", "mean"),
            ex_roe=("ex_quality_roe", "mean"),
            ex_val=("ex_value_ep", "mean"),
            ex_lv=("ex_lowvol", "mean"),
            ex_mom=("ex_mom60", "mean"),
            ex_rev=("ex_rev20", "mean"),
            ex_sm=("ex_small_cap", "mean"),
        )
        out.append(f"\n-- 量能水位 | {tag}")
        out.append(g.round(2).to_string())

    ct_v = pd.crosstab(labs["A2_ASYM4"], vol_b, normalize="index") * 100.0
    out.append("\n-- 量能水位在主周期 A2_ASYM4 各态中的占比分布(%)")
    out.append(ct_v.round(1).to_string())

    txt = "\n".join(out)
    fp = OUT_DIR / "step3_tactical_and_style_audit.txt"
    fp.write_text(txt, encoding="utf-8")
    print(f"SAVED {fp} ({len(txt)} chars)")


if __name__ == "__main__":
    main()
