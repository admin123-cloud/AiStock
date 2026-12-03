# -*- coding: utf-8 -*-
"""Regime V3 · Step 5：解剖 C_HMM4 质心漂移 + 检验滚动分位因果 HMM (C_HMM4_v3_PCT) 与透明白盒蒸馏版 (V3_WHITEBOX4) 的双向三角验证。"""
from __future__ import annotations

import itertools
import sys
from pathlib import Path
import numpy as np
import pandas as pd

CACHE_V3 = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3")
OUT_DIR = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3")

sys.path.insert(0, r"F:\Aistock\code\research\regime_v3")
from step2_macro_regime_audit import (  # noqa: E402
    apply_confirm,
    regime_health,
    state_profile,
    cross_asset_portrait,
    factor_portrait,
    historical_mirror,
    _fit_diag_hmm,
    _hmm_forward_filter,
)
from step4_verify_revised_foundation import semantic_prior_backtest  # noqa: E402


def hmm4_rolling_pct_causal(day: pd.DataFrame, confirm: int = 2) -> tuple[pd.Series, list[str]]:
    """C_HMM4_v3_PCT：对速度/波动特征先做因果 500 日滚动分位（消除 2015 超级泡沫对 2020~2026 的尺度拉伸），再做严格因果扩展 HMM。"""
    df = pd.DataFrame(index=day.index)
    df["mom20_pct"] = day["ew_mom20"].rolling(500, min_periods=250).rank(pct=True)
    df["dvol20_pct"] = day["dvol20_pct"]
    df["b20"] = day["breadth20"] / 100.0
    df["b60"] = day["breadth60"] / 100.0
    valid_mask = df.notna().all(axis=1) & (day.index >= "2010-06-01")
    out = pd.Series(None, index=day.index, dtype=object)
    logs = []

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

        # 语义对齐（0=mom20_pct, 1=dvol20_pct, 2=b20, 3=b60）
        p_idx = int(np.argmax(means[:, 1] - means[:, 0]))
        rem = [k for k in range(4) if k != p_idx]
        b_idx = max(rem, key=lambda k: means[k, 0] + means[k, 2])
        rem = [k for k in rem if k != b_idx]
        rem_sorted = sorted(rem, key=lambda k: means[k, 3])
        g_idx, c_idx = rem_sorted[0], rem_sorted[1]
        name_map = {b_idx: "THRUST_BULL", c_idx: "CALM_CHOP", g_idx: "BEAR_GRIND", p_idx: "STRESS_PANIC"}

        if y in (2014, 2018, 2022, 2026):
            raw_m = means * sd + mu
            s_log = [f"Year {y} centroids (mom20_pct, dvol20_pct, b20, b60):"]
            for k_id, nm in sorted(name_map.items(), key=lambda x: x[1]):
                vals = ", ".join(f"{v:.2f}" for v in raw_m[k_id])
                s_log.append(f"  {nm:13s}: [{vals}]  self_trans={A[k_id, k_id]:.2f}")
            logs.append("\n".join(s_log))

        up_to_y = valid_mask & (day.index < f"{y+1}-01-01")
        Xall = np.clip((df.loc[up_to_y].to_numpy(dtype=np.float64) - mu) / sd, -4.0, 4.0)
        states_all = _hmm_forward_filter(Xall, pi, A, means, vars_)
        idx_all = day.index[up_to_y]
        te_pos = (idx_all >= f"{y}-01-01") & (idx_all < f"{y+1}-01-01")
        out.loc[idx_all[te_pos]] = [name_map[int(k)] for k in states_all[te_pos]]

    if confirm > 1:
        out = pd.Series(apply_confirm(out.tolist(), confirm=confirm), index=day.index)
    return out, logs


def v3_whitebox4(
    day: pd.DataFrame,
    panic_b: float = 18.0,
    panic_dvol: float = 0.85,
    panic_mom: float = -5.0,
    bull_b20: float = 55.0,
    bull_b60: float = 45.0,
    bull_mom: float = 2.0,
    bull_dvol_cap: float = 0.80,
    bear_b60: float = 45.0,
    confirm: int = 3,
    fast_panic: int = 1,
) -> pd.Series:
    """V3_WHITEBOX4：严格吸收 HMM 4D 联合几何教训后的透明白盒 4 态规则（零黑箱、零未来函数）。

    1. STRESS_PANIC（~10~15%）：b20 <= 18 或 (dvol20_pct >= 0.85 且 ew_mom20 <= -5%) -> 真正高压恐慌/极值出清
    2. THRUST_BULL（~18~24%）：b20 >= 55 且 ew > MA20 且 ew_mom20 >= 2% 且 b60 >= 45 且 dvol20_pct < 0.80
       -> 同时要求“短线推力 + 中期结构未被摧毁 + 非高压下行波动”（堵死 2015 股灾死猫跳误判！）
    3. BEAR_GRIND（~25~30%）：b60 < 45 且 ew < MA60（且非恐慌/非推力）-> 弱势阴跌/存量失血
    4. CALM_CHOP（~32~40%）：其余 -> 高位滞涨/低波温和震荡
    """
    c = day["ew_close"].to_numpy()
    m20 = day["ew_ma20"].to_numpy()
    m60 = day["ew_ma60"].to_numpy()
    mom20 = day["ew_mom20"].to_numpy()
    b20 = day["breadth20"].to_numpy()
    b60 = day["breadth60"].to_numpy()
    dvp = day["dvol20_pct"].to_numpy()

    ok = np.isfinite(m60) & np.isfinite(mom20) & np.isfinite(b20) & np.isfinite(b60) & np.isfinite(dvp)
    raw = []
    for k, cv, m20v, m60v, mv, b20v, b60v, dvpv in zip(ok, c, m20, m60, mom20, b20, b60, dvp):
        if not k:
            raw.append(None)
            continue
        is_panic = (b20v <= panic_b) or ((dvpv >= panic_dvol) and (mv <= panic_mom))
        is_bull = (b20v >= bull_b20) and (cv > m20v) and (mv >= bull_mom) and (b60v >= bull_b60) and (dvpv < bull_dvol_cap)
        if is_panic:
            raw.append("STRESS_PANIC")
        elif is_bull:
            raw.append("THRUST_BULL")
        elif (b60v < bear_b60) and (cv < m60v):
            raw.append("BEAR_GRIND")
        else:
            raw.append("CALM_CHOP")
    return pd.Series(
        apply_confirm(raw, confirm=confirm, fast_states={"STRESS_PANIC"}, fast_confirm=fast_panic),
        index=day.index,
    )


def main() -> None:
    day = pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet")
    fund_fac = pd.read_parquet(CACHE_V3 / "neutral_factors_fund_2013_2026.parquet")
    prev = pd.read_parquet(CACHE_V3 / "v3_candidate_labels_2010_2026.parquet")

    hmm_pct, centroid_logs = hmm4_rolling_pct_causal(day, confirm=2)
    wb4 = v3_whitebox4(day, confirm=3, fast_panic=1)
    wb4_cf2 = v3_whitebox4(day, confirm=2, fast_panic=1)

    schemes = {
        "R0_AR1": prev["R0_AR1"],
        "S5_v2": prev["S5_v2"],
        "C_HMM4_v2": prev["C_HMM4_v2"],
        "C_HMM4_v3_PCT": hmm_pct,
        "V3_WHITEBOX4": wb4,
        "V3_WHITEBOX4_cf2": wb4_cf2,
    }
    pd.DataFrame(schemes).to_parquet(CACHE_V3 / "v3_final_candidates_2010_2026.parquet")

    rep = []
    rep.append("=== 0. C_HMM4_v3_PCT 跨年代质心审计（验证零人工阈值下的物理结构稳定性） ===")
    rep.extend(centroid_logs)

    rep.append("\n=== 1. 健康度与三维区分度总对比（2013-01 ~ 2026-11 同窗） ===")
    h_rows = []
    for k, lab in schemes.items():
        r = regime_health(day, lab, "2013-01-01", "2026-11-27")
        r["scheme"] = k
        h_rows.append(r)
    H = pd.DataFrame(h_rows).set_index("scheme")
    rep.append(H.round(3).to_string())

    rep.append("\n=== 2. 零拟合语义先验配置对比（2014~2026，无学习器、纯按物理语义） ===")
    p_m1 = {"THRUST_BULL": "EW", "CALM_CHOP": "BOND", "BEAR_GRIND": "BOND", "STRESS_PANIC": "BOND"}
    p_m2 = {"THRUST_BULL": "EW", "CALM_CHOP": "BOND", "BEAR_GRIND": "BOND", "STRESS_PANIC": "EW"}
    p_m3 = {"THRUST_BULL": "EW", "CALM_CHOP": "DEF_MIX", "BEAR_GRIND": "DEF_MIX", "STRESS_PANIC": "DEF_MIX"}
    # 多资产纯语义先验：THRUST_BULL->EW, CALM_CHOP->DEF_MIX, BEAR_GRIND->DEF_MIX, STRESS_PANIC->GOLD+BOND (用 BOND/GOLD 等权近似：此处先看 BullOnly_DefMix)
    r0_m1 = {"offensive": "EW", "extreme_offensive": "EW", "balanced": "BOND", "defensive": "BOND", "extreme_panic": "BOND"}
    r0_m3 = {"offensive": "EW", "extreme_offensive": "EW", "balanced": "DEF_MIX", "defensive": "DEF_MIX", "extreme_panic": "DEF_MIX"}

    sem_rows = [
        {"tag": "BENCH_EW_B&H", **semantic_prior_backtest(day, pd.Series("A", index=day.index), {"A": "EW"})},
        {"tag": "BENCH_DEF_MIX", **semantic_prior_backtest(day, pd.Series("A", index=day.index), {"A": "DEF_MIX"})},
        {"tag": "R0_BullOnly_Bond", **semantic_prior_backtest(day, schemes["R0_AR1"], r0_m1)},
        {"tag": "R0_BullOnly_DefMix", **semantic_prior_backtest(day, schemes["R0_AR1"], r0_m3)},
    ]
    for sn in ["C_HMM4_v2", "C_HMM4_v3_PCT", "V3_WHITEBOX4", "V3_WHITEBOX4_cf2"]:
        sem_rows.append({"tag": f"{sn}_BullOnly_Bond", **semantic_prior_backtest(day, schemes[sn], p_m1)})
        sem_rows.append({"tag": f"{sn}_Bull+Panic_Bond", **semantic_prior_backtest(day, schemes[sn], p_m2)})
        sem_rows.append({"tag": f"{sn}_BullOnly_DefMix", **semantic_prior_backtest(day, schemes[sn], p_m3)})
    SEM = pd.DataFrame(sem_rows).set_index("tag")
    rep.append(SEM.round(3).to_string())

    rep.append("\n=== 3. 三角验证：V3_WHITEBOX4 vs C_HMM4_v3_PCT 混淆矩阵（2013~2026 行归一化%） ===")
    m = (day.index >= "2013-01-01") & wb4.notna() & hmm_pct.notna()
    ct = pd.crosstab(wb4[m], hmm_pct[m], normalize="index") * 100.0
    agree = (wb4[m] == hmm_pct[m]).mean() * 100.0
    rep.append(f"总体严格四态一致率 = {agree:.1f}%")
    rep.append(ct.round(1).to_string())

    rep.append("\n=== 4. 分时代三维画像（EraA vs EraB vs Modern 22-26） ===")
    for k in ["C_HMM4_v3_PCT", "V3_WHITEBOX4"]:
        rep.append(f"\n>>> {k} <<<")
        lo_a = "2013-01-01" if k.startswith("C_HMM") else "2010-01-01"
        for tag, lo, hi in [(f"EraA({lo_a[:4]}-18)", lo_a, "2019-01-01"),
                            ("EraB(19-26)", "2019-01-01", "2026-11-27"),
                            ("Modern(22-26)", "2022-01-01", "2026-11-27")]:
            rep.append(f"  -- {tag}")
            rep.append(state_profile(day, schemes[k], lo, hi).round(2).to_string())

    rep.append("\n=== 5. 跨资产地皮画像（2014~2026，T 收盘 -> T+2） ===")
    for k in ["C_HMM4_v3_PCT", "V3_WHITEBOX4"]:
        rep.append(f"\n-- {k}")
        rep.append(cross_asset_portrait(day, schemes[k]).round(2).to_string())

    rep.append("\n=== 6. 中性基本面+价量横截面因子画像（剔除后50%微盘，2013-18 vs 2019-26） ===")
    for k in ["C_HMM4_v3_PCT", "V3_WHITEBOX4"]:
        rep.append(f"\n-- {k} [2013-2018]")
        rep.append(factor_portrait(day, fund_fac, schemes[k], "2013-01-01", "2019-01-01").round(2).to_string())
        rep.append(f"-- {k} [2019-2026]")
        rep.append(factor_portrait(day, fund_fac, schemes[k], "2019-01-01", "2026-11-27").round(2).to_string())

    rep.append("\n" + historical_mirror(day, {"R0_AR1": schemes["R0_AR1"], "S5_v2": schemes["S5_v2"],
                                              "C_HMM4_v2": schemes["C_HMM4_v2"], "C_HMM4_v3_PCT": hmm_pct,
                                              "V3_WHITEBOX4": wb4}))

    rep.append("\n=== 7. V3_WHITEBOX4 参数高原与确认期抗脆弱检验（108 组网格） ===")
    pr = []
    for pb, bb20, bb60, cf in itertools.product([15.0, 18.0, 22.0], [50.0, 55.0, 60.0], [40.0, 45.0, 50.0], [1, 2, 3, 4]):
        lab = v3_whitebox4(day, panic_b=pb, bull_b20=bb20, bull_b60=bb60, bear_b60=bb60, confirm=cf, fast_panic=1)
        h = regime_health(day, lab, "2013-01-01", "2026-11-27")
        s_bo = semantic_prior_backtest(day, lab, p_m1)
        s_bp = semantic_prior_backtest(day, lab, p_m2)
        s_dm = semantic_prior_backtest(day, lab, p_m3)
        pr.append({
            "cf": cf, "pb": pb, "bb20": bb20, "bb60": bb60,
            "sw_yr": h["sw_yr"], "frag": h["frag_le2%"], "min_pct": h["min_pct"],
            "eta_rv": h["eta2_rv20"], "eta_dvol": h["eta2_dvol20"], "eta_ret": h["eta2_ret20"],
            "bo_sh": s_bo["sh"], "bo_sh3x": s_bo["sh3x"], "bo_1419": s_bo["sh14-19"], "bo_2026": s_bo["sh20-26"],
            "bo_2226": s_bo["sh22-26"], "bo_dd": s_bo["dd%"],
            "bp_sh": s_bp["sh"], "bp_sh3x": s_bp["sh3x"],
            "dm_sh": s_dm["sh"], "dm_sh3x": s_dm["sh3x"],
        })
    P = pd.DataFrame(pr)
    P.to_parquet(OUT_DIR / "step5_v3_whitebox4_plateau.parquet")
    rep.append("按确认期 confirm=1..4 分组中位数（确认有无断崖）：")
    rep.append(P.groupby("cf")[["sw_yr", "frag", "min_pct", "eta_rv", "bo_sh", "bo_sh3x", "bo_dd", "bo_1419", "bo_2026", "dm_sh", "dm_sh3x"]].median().round(3).to_string())
    rep.append("\n108 组全网格分位（10% / 50% / 90%）：")
    rep.append(P[["sw_yr", "eta_rv", "bo_sh", "bo_sh3x", "bo_dd", "bo_1419", "bo_2026", "bo_2226", "bp_sh", "dm_sh", "dm_sh3x"]].quantile([0.1, 0.5, 0.9]).round(3).to_string())

    txt = "\n".join(rep)
    fp = OUT_DIR / "step5_hmm_anatomy_and_whitebox.txt"
    fp.write_text(txt, encoding="utf-8")
    print(f"SAVED {fp} ({len(txt)} chars)")
    print(H.round(3).to_string())
    print("\nSEMANTIC PRIOR:")
    print(SEM.round(3).to_string())


if __name__ == "__main__":
    main()
