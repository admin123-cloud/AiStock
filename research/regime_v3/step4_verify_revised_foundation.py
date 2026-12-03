# -*- coding: utf-8 -*-
"""Regime V3 · Step 4：基于 Step 2/3 证伪与发现，构造并严审修正版 4 态物理地基（V3_PHYS4 & C_HMM4_V2）。

核心修正（直击 Step 2/3 暴露的逻辑与数据矛盾）：
1. 把「弱势阴跌 (BEAR_GRIND)」与「高压恐慌出清 (STRESS_PANIC)」彻底拆开（修复 A1/A2 把 -15% 阴跌和 +65% 出清混在一起、导致 eta2_rv20 坍塌的缺陷）；
2. 给「推力主升 (THRUST_BULL)」加上真实的动量/广度推力门槛（修复 A1/A2 把高位强弩之末混进扩张、导致 2022~26 扩张期负收益的缺陷）；
3. 保留「高位滞涨 (CALM_CHOP)」作为独立无趋势低波磨盘态，并检验其与 BEAR_GRIND 在跨资产与因子上的真实差异；
4. 引入“零拟合语义先验配置检验”（不靠学习器猜映射，直接按物理语义配资产）+ 完整参数高原（含 confirm=1..4 防断崖）。
"""
from __future__ import annotations

import itertools
import sys
from pathlib import Path
import numpy as np
import pandas as pd

CACHE_V3 = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3")
OUT_DIR = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3")
OUT_DIR.mkdir(parents=True, exist_ok=True)

sys.path.insert(0, r"F:\Aistock\code\research\regime_v3")
from step2_macro_regime_audit import (  # noqa: E402
    apply_confirm,
    regime_health,
    state_profile,
    cross_asset_portrait,
    neutral_multi_asset_wf,
    factor_portrait,
    historical_mirror,
    _fit_diag_hmm,
    _hmm_forward_filter,
)


def v3_phys4(
    day: pd.DataFrame,
    dvol_q: float = 0.75,
    panic_b: float = 20.0,
    bull_b: float = 52.0,
    bull_mom: float = 1.0,
    ma_long: int = 60,
    confirm: int = 3,
    fast_panic: int = 1,
) -> pd.Series:
    """V3_PHYS4：A 股四态物理地基（全部 T 日收盘可知，零未来函数，无效率比饿死、无垃圾桶）。

    优先级（严格互斥完备）：
    1. STRESS_PANIC（高压恐慌/出清）：下行半方差处于高位 (dvol20_pct >= dvol_q 且 ew < MA20 或 vol_asym > 0.1) 或 极低宽度 (breadth20 <= panic_b)
       -> 物理含义：剧烈杀跌/流动性压力/情绪极值洗盘（非对称快切 confirm=fast_panic）。
    2. THRUST_BULL（推力主升/扩张）：宽度 >= bull_b 且 价格 > MA20 且 20日动量 > bull_mom（赚钱效应扩散 + 右侧动量推力）。
    3. CALM_CHOP（高位滞涨/温和震荡）：价格 >= MA_long（或 breadth60 >= 50），但推力已消失（不满足 THRUST_BULL 且无高压恐慌）。
    4. BEAR_GRIND（弱势阴跌/存量失血）：价格 < MA_long 且 breadth60 < 50，且未达恐慌极值（中低波缓慢阴跌）。
    """
    c = day["ew_close"].to_numpy()
    m20 = day["ew_ma20"].to_numpy()
    ml = day["ew_close"].rolling(ma_long).mean().to_numpy()
    mom20 = day["ew_mom20"].to_numpy()
    b20 = day["breadth20"].to_numpy()
    b60 = day["breadth60"].to_numpy()
    dvp = day["dvol20_pct"].to_numpy()
    vas = day["vol_asym"].to_numpy()

    ok = np.isfinite(m20) & np.isfinite(ml) & np.isfinite(mom20) & np.isfinite(b20) & np.isfinite(dvp)
    raw = []
    for k, cv, m20v, mlv, mv, b20v, b60v, dvpv, vasv in zip(ok, c, m20, ml, mom20, b20, b60, dvp, vas):
        if not k:
            raw.append(None)
            continue
        is_panic = (b20v <= panic_b) or ((dvpv >= dvol_q) and ((cv < m20v) or (vasv > 0.15)))
        if is_panic:
            raw.append("STRESS_PANIC")
        elif (b20v >= bull_b) and (cv > m20v) and (mv > bull_mom):
            raw.append("THRUST_BULL")
        elif (cv >= mlv) or (b60v >= 50.0):
            raw.append("CALM_CHOP")
        else:
            raw.append("BEAR_GRIND")
    return pd.Series(
        apply_confirm(raw, confirm=confirm, fast_states={"STRESS_PANIC"}, fast_confirm=fast_panic),
        index=day.index,
    )


def v3_phys4_strict_panic(
    day: pd.DataFrame,
    dvol_q: float = 0.80,
    panic_b: float = 18.0,
    bull_b: float = 52.0,
    bull_mom: float = 1.0,
    ma_long: int = 60,
    confirm: int = 3,
    fast_panic: int = 1,
) -> pd.Series:
    """V3_PHYS4B：更严谨区分“高压恐慌”与“正常高位回调”的变体（收紧 panic 门槛至 dvol>=80% & ew<MA20 或 b20<=18%）。"""
    return v3_phys4(day, dvol_q=dvol_q, panic_b=panic_b, bull_b=bull_b, bull_mom=bull_mom,
                    ma_long=ma_long, confirm=confirm, fast_panic=fast_panic)


def v3_hmm4_v2_causal(day: pd.DataFrame, confirm: int = 2) -> pd.Series:
    """C_HMM4_V2：补入中期广度 breadth60 后的纯统计因果 4 态 HMM（零人工阈值对照）。"""
    feat_cols = ["ew_mom20", "dvol20", "breadth20", "breadth60"]
    df = day[feat_cols].copy()
    valid_mask = df.notna().all(axis=1) & (day.index >= "2010-01-01")
    out = pd.Series(None, index=day.index, dtype=object)

    for y in range(2013, 2027):
        tr_mask = valid_mask & (day.index < f"{y}-01-01")
        te_mask = valid_mask & (day.index >= f"{y}-01-01") & (day.index < f"{y+1}-01-01")
        if tr_mask.sum() < 400 or te_mask.sum() == 0:
            continue
        Xtr_raw = df.loc[tr_mask].to_numpy(dtype=np.float64)
        mu = Xtr_raw.mean(axis=0)
        sd = np.maximum(Xtr_raw.std(axis=0), 1e-6)
        Xtr = np.clip((Xtr_raw - mu) / sd, -4.0, 4.0)
        pi, A, means, vars_ = _fit_diag_hmm(Xtr, K=4, n_iter=35)

        # 语义对齐：
        # 1) dvol20 最高且 ew_mom20 最低 -> STRESS_PANIC
        p_idx = int(np.argmax(means[:, 1] - means[:, 0]))
        rem = [k for k in range(4) if k != p_idx]
        # 2) 余下中 ew_mom20 + breadth20 最高 -> THRUST_BULL
        b_idx = max(rem, key=lambda k: means[k, 0] + means[k, 2])
        rem = [k for k in rem if k != b_idx]
        # 3) 余下两个按中期广度 breadth60 高低分：高 -> CALM_CHOP，低 -> BEAR_GRIND
        rem_sorted = sorted(rem, key=lambda k: means[k, 3])
        g_idx, c_idx = rem_sorted[0], rem_sorted[1]
        name_map = {b_idx: "THRUST_BULL", c_idx: "CALM_CHOP", g_idx: "BEAR_GRIND", p_idx: "STRESS_PANIC"}

        up_to_y = valid_mask & (day.index < f"{y+1}-01-01")
        Xall = np.clip((df.loc[up_to_y].to_numpy(dtype=np.float64) - mu) / sd, -4.0, 4.0)
        states_all = _hmm_forward_filter(Xall, pi, A, means, vars_)
        idx_all = day.index[up_to_y]
        te_pos = (idx_all >= f"{y}-01-01") & (idx_all < f"{y+1}-01-01")
        out.loc[idx_all[te_pos]] = [name_map[int(k)] for k in states_all[te_pos]]

    if confirm > 1:
        out = pd.Series(apply_confirm(out.tolist(), confirm=confirm), index=day.index)
    return out


def semantic_prior_backtest(day: pd.DataFrame, lab: pd.Series, mapping: dict[str, str], lo: str = "2014-01-01", hi: str = "2026-11-27", cost: float = 0.001) -> dict:
    """零拟合语义先验检验：直接按人类预设物理含义配资产（无任何参数/映射学习），T 收盘 -> T+2 收益。"""
    pool = {
        "EW": day["ew_r1"],
        "HS300": day["hs300_r1"],
        "BOND": day["etf_bond"],
        "GOLD": day["etf_gold"],
        "NDX": day["etf_ndx"],
        "DEF_MIX": (day["etf_bond"].fillna(0) + day["etf_gold"].fillna(0) + day["etf_ndx"].fillna(0)) / 3.0,
    }
    m = (day.index >= lo) & (day.index < hi) & lab.notna()
    s = lab.loc[m]
    chosen = s.map(lambda z: mapping.get(z, "BOND"))
    fwd = {k: v.shift(-2) for k, v in pool.items()}
    rets = pd.Series([fwd[a].loc[dt] for dt, a in chosen.items()], index=chosen.index).fillna(0.0)
    sw = (chosen != chosen.shift()).astype(float); sw.iloc[0] = 0.0

    def _calc(c_rate: float, sub_mask: pd.Series | None = None) -> tuple[float, float, float]:
        r = rets - sw * c_rate * 2.0
        if sub_mask is not None:
            r = r[sub_mask]
        nav = (1.0 + r).cumprod()
        yrs = len(r) / 242.0
        ann = (nav.iloc[-1] ** (1.0 / yrs) - 1.0) * 100.0
        dd = -(nav / nav.cummax() - 1.0).min() * 100.0
        sh = r.mean() / r.std() * np.sqrt(242) if r.std() > 0 else 0.0
        return ann, dd, sh

    a1, d1, s1 = _calc(cost)
    a3, d3, s3 = _calc(cost * 3)
    _, _, s14_19 = _calc(cost, rets.index < "2020-01-01")
    _, _, s20_26 = _calc(cost, rets.index >= "2020-01-01")
    _, _, s22_26 = _calc(cost, rets.index >= "2022-01-01")
    _, _, sex25 = _calc(cost, ~rets.index.str.startswith("2025"))
    return {
        "ann%": a1, "dd%": d1, "sh": s1, "sh3x": s3,
        "sh14-19": s14_19, "sh20-26": s20_26, "sh22-26": s22_26, "sh_ex25": sex25,
        "sw/yr": sw.sum() / (len(rets) / 242.0),
    }


def main() -> None:
    day = pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet")
    fund_fac = pd.read_parquet(CACHE_V3 / "neutral_factors_fund_2013_2026.parquet")
    prev_labs = pd.read_parquet(CACHE_V3 / "macro_regime_labels_2010_2026.parquet")

    schemes = {
        "R0_AR1": prev_labs["R0_AR1"],
        "S5_v2": prev_labs["S5_v2"],
        "C_HMM4_v1": prev_labs["C_HMM4"],
        "C_HMM4_v2": v3_hmm4_v2_causal(day, confirm=2),
        "V3_PHYS4": v3_phys4(day, dvol_q=0.75, panic_b=20.0, bull_b=52.0, bull_mom=1.0, ma_long=60, confirm=3, fast_panic=1),
        "V3_PHYS4B": v3_phys4_strict_panic(day, dvol_q=0.80, panic_b=18.0, bull_b=52.0, bull_mom=1.0, ma_long=60, confirm=3, fast_panic=1),
    }
    pd.DataFrame(schemes).to_parquet(CACHE_V3 / "v3_candidate_labels_2010_2026.parquet")

    rep = []
    rep.append("=== 1. 修正版四态地基健康度与三维区分度对比（2013-01 ~ 2026-11 同窗） ===")
    h_rows = []
    for k, lab in schemes.items():
        r = regime_health(day, lab, "2013-01-01", "2026-11-27")
        r["scheme"] = k
        h_rows.append(r)
    H = pd.DataFrame(h_rows).set_index("scheme")
    rep.append(H.round(3).to_string())

    rep.append("\n=== 2. 策略无关多资产 Walk-Forward 对比（2016~2026 OOS） ===")
    wf_rows = []
    for k, lab in schemes.items():
        r = neutral_multi_asset_wf(day, lab, cost=0.001, start_year=2016)
        r["scheme"] = k
        wf_rows.append(r)
    WF = pd.DataFrame(wf_rows).set_index("scheme")
    rep.append(WF.round(3).to_string())

    rep.append("\n=== 3. 零拟合语义先验配置检验（2014~2026，零学习器、纯按物理语义映射） ===")
    # 对比两种语义策略：
    # (1) 纯趋势语义：仅 THRUST_BULL 持 EW，其余 3 态持 BOND（或 DEF_MIX=股债金纳均分防守）
    # (2) 趋势+恐慌出清语义：THRUST_BULL 持 EW，STRESS_PANIC 持 EW，CALM_CHOP/BEAR_GRIND 持 BOND
    sem_rows = []
    # 基准
    sem_rows.append({"tag": "BENCH_EW_B&H", **semantic_prior_backtest(day, pd.Series("A", index=day.index), {"A": "EW"})})
    sem_rows.append({"tag": "BENCH_BOND_B&H", **semantic_prior_backtest(day, pd.Series("A", index=day.index), {"A": "BOND"})})
    sem_rows.append({"tag": "BENCH_DEF_MIX", **semantic_prior_backtest(day, pd.Series("A", index=day.index), {"A": "DEF_MIX"})})
    # R0 语义
    r0_m1 = {"offensive": "EW", "extreme_offensive": "EW", "balanced": "BOND", "defensive": "BOND", "extreme_panic": "BOND"}
    r0_m2 = {"offensive": "EW", "extreme_offensive": "EW", "balanced": "BOND", "defensive": "BOND", "extreme_panic": "EW"}
    r0_m3 = {"offensive": "EW", "extreme_offensive": "EW", "balanced": "DEF_MIX", "defensive": "DEF_MIX", "extreme_panic": "DEF_MIX"}
    sem_rows.append({"tag": "R0_BullOnly_Bond", **semantic_prior_backtest(day, schemes["R0_AR1"], r0_m1)})
    sem_rows.append({"tag": "R0_Bull+Panic_Bond", **semantic_prior_backtest(day, schemes["R0_AR1"], r0_m2)})
    sem_rows.append({"tag": "R0_BullOnly_DefMix", **semantic_prior_backtest(day, schemes["R0_AR1"], r0_m3)})
    # V3_PHYS4 / V3_PHYS4B / C_HMM4_v2 语义
    p_m1 = {"THRUST_BULL": "EW", "CALM_CHOP": "BOND", "BEAR_GRIND": "BOND", "STRESS_PANIC": "BOND"}
    p_m2 = {"THRUST_BULL": "EW", "CALM_CHOP": "BOND", "BEAR_GRIND": "BOND", "STRESS_PANIC": "EW"}
    p_m3 = {"THRUST_BULL": "EW", "CALM_CHOP": "DEF_MIX", "BEAR_GRIND": "DEF_MIX", "STRESS_PANIC": "DEF_MIX"}
    for sn in ["V3_PHYS4", "V3_PHYS4B", "C_HMM4_v2"]:
        sem_rows.append({"tag": f"{sn}_BullOnly_Bond", **semantic_prior_backtest(day, schemes[sn], p_m1)})
        sem_rows.append({"tag": f"{sn}_Bull+Panic_Bond", **semantic_prior_backtest(day, schemes[sn], p_m2)})
        sem_rows.append({"tag": f"{sn}_BullOnly_DefMix", **semantic_prior_backtest(day, schemes[sn], p_m3)})
    SEM = pd.DataFrame(sem_rows).set_index("tag")
    rep.append(SEM.round(3).to_string())

    rep.append("\n=== 4. 逐方案各状态三维画像（分时代：EraA vs EraB vs Modern 22-26） ===")
    for k in ["V3_PHYS4", "V3_PHYS4B", "C_HMM4_v2"]:
        rep.append(f"\n>>> {k} <<<")
        lo_a = "2013-01-01" if k.startswith("C_HMM") else "2010-01-01"
        for tag, lo, hi in [(f"EraA({lo_a[:4]}-18)", lo_a, "2019-01-01"),
                            ("EraB(19-26)", "2019-01-01", "2026-11-27"),
                            ("Modern(22-26)", "2022-01-01", "2026-11-27")]:
            rep.append(f"  -- {tag}")
            rep.append(state_profile(day, schemes[k], lo, hi).round(2).to_string())

    rep.append("\n=== 5. 跨资产地皮画像（2014~2026，T 收盘 -> T+2 日年化% / 夏普） ===")
    for k in ["V3_PHYS4", "V3_PHYS4B", "C_HMM4_v2"]:
        rep.append(f"\n-- {k}")
        rep.append(cross_asset_portrait(day, schemes[k]).round(2).to_string())

    rep.append("\n=== 6. 中性基本面+价量横截面因子画像（剔除后50%微盘，2013-18 vs 2019-26） ===")
    for k in ["V3_PHYS4", "V3_PHYS4B", "C_HMM4_v2"]:
        rep.append(f"\n-- {k} [2013-2018]")
        rep.append(factor_portrait(day, fund_fac, schemes[k], "2013-01-01", "2019-01-01").round(2).to_string())
        rep.append(f"-- {k} [2019-2026]")
        rep.append(factor_portrait(day, fund_fac, schemes[k], "2019-01-01", "2026-11-27").round(2).to_string())

    rep.append("\n" + historical_mirror(day, schemes))

    # 重点：V3_PHYS4 参数高原与确认期抗脆弱检验（测试 108 组，确认无 cf 断崖！）
    rep.append("\n=== 7. V3_PHYS4 参数高原与确认期抗脆弱检验（108 组网格，零拟合语义配置） ===")
    pr = []
    for dvq, pb, bb, cf in itertools.product([0.70, 0.75, 0.80], [16.0, 20.0, 24.0], [48.0, 52.0, 56.0], [1, 2, 3, 4]):
        lab = v3_phys4(day, dvol_q=dvq, panic_b=pb, bull_b=bb, bull_mom=1.0, ma_long=60, confirm=cf, fast_panic=1)
        h = regime_health(day, lab, "2013-01-01", "2026-11-27")
        s_bo = semantic_prior_backtest(day, lab, p_m1)
        s_bp = semantic_prior_backtest(day, lab, p_m2)
        s_dm = semantic_prior_backtest(day, lab, p_m3)
        pr.append({
            "cf": cf, "dvq": dvq, "pb": pb, "bb": bb,
            "sw_yr": h["sw_yr"], "frag": h["frag_le2%"], "min_pct": h["min_pct"],
            "eta_rv": h["eta2_rv20"], "eta_dvol": h["eta2_dvol20"], "eta_ret": h["eta2_ret20"],
            "bo_sh": s_bo["sh"], "bo_sh3x": s_bo["sh3x"], "bo_1419": s_bo["sh14-19"], "bo_2026": s_bo["sh20-26"],
            "bp_sh": s_bp["sh"], "bp_sh3x": s_bp["sh3x"], "bp_1419": s_bp["sh14-19"], "bp_2026": s_bp["sh20-26"],
            "dm_sh": s_dm["sh"], "dm_sh3x": s_dm["sh3x"],
        })
    P = pd.DataFrame(pr)
    P.to_parquet(OUT_DIR / "step4_v3_phys4_plateau.parquet")
    rep.append("按确认期 confirm=1..4 分组中位数（检查有无断崖）：")
    rep.append(P.groupby("cf")[["sw_yr", "frag", "min_pct", "eta_rv", "eta_dvol", "bo_sh", "bo_sh3x", "bp_sh", "bp_sh3x", "dm_sh"]].median().round(3).to_string())
    rep.append("\n108 组全网格分位（10% / 50% / 90%）：")
    rep.append(P[["sw_yr", "eta_rv", "eta_dvol", "bo_sh", "bo_sh3x", "bo_1419", "bo_2026", "bp_sh", "bp_sh3x", "bp_1419", "bp_2026", "dm_sh", "dm_sh3x"]].quantile([0.1, 0.5, 0.9]).round(3).to_string())

    txt = "\n".join(rep)
    fp = OUT_DIR / "step4_verify_revised_foundation.txt"
    fp.write_text(txt, encoding="utf-8")
    print(f"SAVED {fp} ({len(txt)} chars)")
    print(H.round(3).to_string())
    print("\nSEMANTIC PRIOR:")
    print(SEM.round(3).to_string())


if __name__ == "__main__":
    main()
