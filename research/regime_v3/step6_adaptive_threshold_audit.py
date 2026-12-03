# -*- coding: utf-8 -*-
"""Regime V3 · Step 6：动态自适应阈值专项验真（有界自适应白盒 V3_ADAPT_WB4 + 滑动窗口因果 HMM C_HMM4_ROLL5Y）。

核心验证目标：
1. 检验「波动率归一化推力 z_mom20 + 有界物理地板/天花板 dvol_th(t) + 非对称滞回带」能否同时解决：
   - 2015 股灾高波假反抽误判（提高高波期门槛）；
   - 2025 慢牛低波偏保守（降低低波期门槛）；
   - 纯相对分位导致的低波年误判恐慌（用 20% 物理地板兜底）；
   - 持续熊市“温水煮青蛙”（用 32% 物理天花板 + breadth<=18% 硬极值兜底）。
2. 检验 4~5 年滑动窗口因果 HMM 相比无限扩展窗口 C_HMM4_v2 是否补齐 2020~2026 慢牛短板且保持高区分度与低换手。
3. 零未来函数、零收益拟合选阈值（纯无监督尺度自适应）、零接入老 AR 交易腿。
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
    factor_portrait,
    historical_mirror,
    _fit_diag_hmm,
    _hmm_forward_filter,
)
from step4_verify_revised_foundation import semantic_prior_backtest  # noqa: E402


def add_adaptive_features(day: pd.DataFrame) -> pd.DataFrame:
    d = day.copy()
    # 60 日年化实现波动率（慢速尺度，防 20 日短窗被单日噪音打歪）
    d["rv60"] = d["ew_r1"].rolling(60, min_periods=30).std() * np.sqrt(242) * 100.0
    # 20 日 1-sigma 波动幅度（%）：rv60 * sqrt(20/242)
    sig20 = (d["rv60"] * np.sqrt(20.0 / 242.0)).clip(lower=2.0)
    # 波动率归一化 20 日动量推力（信噪比 SNR，严格 T 日收盘可知）
    d["z_mom20"] = d["ew_mom20"] / sig20
    # 4 年（968 交易日）滑动下行半方差 85% 分位，严格因果
    d["dvol_q85_4y"] = d["dvol20"].rolling(968, min_periods=250).quantile(0.85)
    return d


def v3_adapt_wb4(
    day: pd.DataFrame,
    z_bull: float = 0.45,
    z_panic: float = -0.50,
    dvol_floor: float = 20.0,
    dvol_cap: float = 32.0,
    panic_b: float = 18.0,
    bull_b20: float = 55.0,
    bull_b60: float = 48.0,
    bear_b60: float = 45.0,
    confirm: int = 3,
    use_hyst: bool = True,
) -> pd.Series:
    """有界自适应白盒 4 态（支持关闭滞回带做干净消融）。"""
    c = day["ew_close"].to_numpy()
    m20 = day["ew_ma20"].to_numpy()
    m60 = day["ew_ma60"].to_numpy()
    zm = day["z_mom20"].to_numpy()
    b20 = day["breadth20"].to_numpy()
    b60 = day["breadth60"].to_numpy()
    dv = day["dvol20"].to_numpy()
    dth = np.clip(day["dvol_q85_4y"].to_numpy(), dvol_floor, dvol_cap)

    ok = np.isfinite(m60) & np.isfinite(zm) & np.isfinite(b20) & np.isfinite(b60) & np.isfinite(dv) & np.isfinite(dth)

    if not use_hyst:
        raw = []
        for k, cv, m20v, m60v, zmv, b20v, b60v, dvv, dthv in zip(ok, c, m20, m60, zm, b20, b60, dv, dth):
            if not k:
                raw.append(None)
                continue
            is_panic = (b20v <= panic_b) or ((dvv >= dthv) and (zmv <= z_panic))
            is_bull = (b20v >= bull_b20) and (b60v >= bull_b60) and (cv > m20v) and (zmv >= z_bull) and (dvv < dthv * 0.90)
            if is_panic:
                raw.append("STRESS_PANIC")
            elif is_bull:
                raw.append("THRUST_BULL")
            elif (b60v < bear_b60) and (cv < m60v):
                raw.append("BEAR_GRIND")
            else:
                raw.append("CALM_CHOP")
        return pd.Series(
            apply_confirm(raw, confirm=confirm, fast_states={"STRESS_PANIC"}, fast_confirm=1),
            index=day.index,
        )

    # 非对称滞回状态机（全部严格因果逐日推进）
    out: list[str | None] = []
    cur: str | None = None
    cand: str | None = None
    cnt = 0
    for k, cv, m20v, m60v, zmv, b20v, b60v, dvv, dthv in zip(ok, c, m20, m60, zm, b20, b60, dv, dth):
        if not k:
            out.append(None)
            continue

        enter_panic = (b20v <= panic_b) or ((dvv >= dthv) and (zmv <= z_panic))
        stay_panic = (cur == "STRESS_PANIC") and not ((b20v > panic_b + 6.0) and ((dvv < dthv * 0.90) or (zmv > 0.0)))

        enter_bull = (b20v >= bull_b20) and (b60v >= bull_b60) and (cv > m20v) and (zmv >= z_bull) and (dvv < dthv * 0.90)
        stay_bull = (cur == "THRUST_BULL") and (not enter_panic) and (b20v >= bull_b20 - 10.0) and (zmv >= 0.0) and (cv > m20v) and (dvv < dthv)

        if enter_panic or stay_panic:
            prop = "STRESS_PANIC"
        elif enter_bull or stay_bull:
            prop = "THRUST_BULL"
        elif (b60v < bear_b60) and (cv < m60v):
            prop = "BEAR_GRIND"
        else:
            prop = "CALM_CHOP"

        if cur is None:
            cur = prop
            out.append(cur)
            continue
        if prop == cur:
            cand, cnt = None, 0
            out.append(cur)
            continue

        # 确认期：进 STRESS_PANIC=1（快速识别危机），出 STRESS_PANIC=2，其余=confirm
        if prop == "STRESS_PANIC":
            req = 1
        elif cur == "STRESS_PANIC":
            req = min(2, confirm)
        else:
            req = confirm

        if req <= 1:
            cur, cand, cnt = prop, None, 0
        else:
            if prop == cand:
                cnt += 1
            else:
                cand, cnt = prop, 1
            if cnt >= req:
                cur, cand, cnt = prop, None, 0
        out.append(cur)
    return pd.Series(out, index=day.index)


def hmm4_rolling_causal(
    day: pd.DataFrame,
    window_years: int = 5,
    use_snr_mom: bool = False,
    confirm: int = 2,
) -> tuple[pd.Series, list[str]]:
    """滑动 W 年窗口因果 4 态高斯 HMM（自然淡忘远古极端生态，保留 W 年跨牛熊物理尺度）。"""
    mom_col = "z_mom20" if use_snr_mom else "ew_mom20"
    feat_cols = [mom_col, "dvol20", "breadth20", "breadth60"]
    df = day[feat_cols].copy()
    valid_mask = df.notna().all(axis=1) & (day.index >= "2010-01-01")
    out = pd.Series(None, index=day.index, dtype=object)
    logs: list[str] = []

    for y in range(2013, 2027):
        tr_start_y = max(2010, y - window_years)
        tr_mask = valid_mask & (day.index >= f"{tr_start_y}-01-01") & (day.index < f"{y}-01-01")
        te_mask = valid_mask & (day.index >= f"{y}-01-01") & (day.index < f"{y+1}-01-01")
        if tr_mask.sum() < 400 or te_mask.sum() == 0:
            continue
        Xtr_raw = df.loc[tr_mask].to_numpy(dtype=np.float64)
        mu = Xtr_raw.mean(axis=0)
        sd = np.maximum(Xtr_raw.std(axis=0), 1e-6)
        Xtr = np.clip((Xtr_raw - mu) / sd, -4.0, 4.0)
        pi, A, means, vars_ = _fit_diag_hmm(Xtr, K=4, n_iter=35)

        # 语义对齐：0=mom, 1=dvol20, 2=b20, 3=b60
        p_idx = int(np.argmax(means[:, 1] - means[:, 0]))
        rem = [k for k in range(4) if k != p_idx]
        b_idx = max(rem, key=lambda k: means[k, 0] + means[k, 2])
        rem = [k for k in rem if k != b_idx]
        rem_sorted = sorted(rem, key=lambda k: means[k, 3])
        g_idx, c_idx = rem_sorted[0], rem_sorted[1]
        name_map = {b_idx: "THRUST_BULL", c_idx: "CALM_CHOP", g_idx: "BEAR_GRIND", p_idx: "STRESS_PANIC"}

        if y in (2015, 2019, 2022, 2025, 2026):
            raw_m = means * sd + mu
            s_log = [f"Year {y} (train {tr_start_y}-{y-1}) centroids [{mom_col}, dvol20, b20, b60]:"]
            for k_id, nm in sorted(name_map.items(), key=lambda x: x[1]):
                vals = ", ".join(f"{v:5.2f}" for v in raw_m[k_id])
                s_log.append(f"  {nm:13s}: [{vals}]  self={A[k_id, k_id]:.2f}")
            logs.append("\n".join(s_log))

        # 用最近 1 年热身 + 当年跑严格纯前向滤波（零未来平滑）
        warm_start_y = max(tr_start_y, y - 1)
        eval_mask = valid_mask & (day.index >= f"{warm_start_y}-01-01") & (day.index < f"{y+1}-01-01")
        Xev = np.clip((df.loc[eval_mask].to_numpy(dtype=np.float64) - mu) / sd, -4.0, 4.0)
        st_ev = _hmm_forward_filter(Xev, pi, A, means, vars_)
        idx_ev = day.index[eval_mask]
        te_pos = (idx_ev >= f"{y}-01-01") & (idx_ev < f"{y+1}-01-01")
        out.loc[idx_ev[te_pos]] = [name_map[int(k)] for k in st_ev[te_pos]]

    if confirm > 1:
        out = pd.Series(apply_confirm(out.tolist(), confirm=confirm), index=day.index)
    return out, logs


def main() -> None:
    day = add_adaptive_features(pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet"))
    fund_fac = pd.read_parquet(CACHE_V3 / "neutral_factors_fund_2013_2026.parquet")
    prev = pd.read_parquet(CACHE_V3 / "v3_final_candidates_2010_2026.parquet")

    adapt_wb = v3_adapt_wb4(day, use_hyst=True, confirm=3)
    adapt_wb_nh = v3_adapt_wb4(day, use_hyst=False, confirm=3)
    hmm_r5, logs_r5 = hmm4_rolling_causal(day, window_years=5, use_snr_mom=False, confirm=2)
    hmm_r4, _ = hmm4_rolling_causal(day, window_years=4, use_snr_mom=False, confirm=2)
    hmm_snr5, logs_snr5 = hmm4_rolling_causal(day, window_years=5, use_snr_mom=True, confirm=2)

    schemes = {
        "R0_AR1": prev["R0_AR1"],
        "S5_v2": prev["S5_v2"],
        "C_HMM4_v2_EXP": prev["C_HMM4_v2"],
        "V3_WB4_STATIC": prev["V3_WHITEBOX4"],
        "V3_ADAPT_WB4": adapt_wb,
        "V3_ADAPT_NOHYST": adapt_wb_nh,
        "C_HMM4_ROLL5Y": hmm_r5,
        "C_HMM4_ROLL4Y": hmm_r4,
        "C_HMM4_SNR_R5Y": hmm_snr5,
    }
    pd.DataFrame(schemes).to_parquet(CACHE_V3 / "v3_step6_adaptive_labels.parquet")

    rep = []
    # 0. 动态阈值逐年轨迹可视化（验证是否真正跟随环境且无温水煮青蛙）
    rep.append("=== 0. 动态阈值逐年轨迹（2011~2026 年度中位数，检查环境自适应物理合理性） ===")
    d11 = day[day.index >= "2011-01-01"].copy()
    d11["yr"] = d11.index.str[:4]
    d11["dvol_th"] = d11["dvol_q85_4y"].clip(20.0, 32.0)
    d11["implied_bull_mom20%"] = 0.45 * (d11["rv60"] * np.sqrt(20.0 / 242.0)).clip(lower=2.0)
    tr_yr = d11.groupby("yr")[["rv60", "dvol20", "dvol_q85_4y", "dvol_th", "implied_bull_mom20%"]].median()
    rep.append(tr_yr.round(2).to_string())

    rep.append("\n=== 0B. C_HMM4_ROLL5Y 滑动窗口质心演进（确认 2015 泡沫自然淡忘） ===")
    rep.extend(logs_r5)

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
    r0_m1 = {"offensive": "EW", "extreme_offensive": "EW", "balanced": "BOND", "defensive": "BOND", "extreme_panic": "BOND"}
    r0_m3 = {"offensive": "EW", "extreme_offensive": "EW", "balanced": "DEF_MIX", "defensive": "DEF_MIX", "extreme_panic": "DEF_MIX"}

    sem_rows = [
        {"tag": "BENCH_EW_B&H", **semantic_prior_backtest(day, pd.Series("A", index=day.index), {"A": "EW"})},
        {"tag": "BENCH_DEF_MIX", **semantic_prior_backtest(day, pd.Series("A", index=day.index), {"A": "DEF_MIX"})},
        {"tag": "R0_BullOnly_Bond", **semantic_prior_backtest(day, schemes["R0_AR1"], r0_m1)},
        {"tag": "R0_BullOnly_DefMix", **semantic_prior_backtest(day, schemes["R0_AR1"], r0_m3)},
    ]
    for sn in ["C_HMM4_v2_EXP", "V3_WB4_STATIC", "V3_ADAPT_WB4", "V3_ADAPT_NOHYST", "C_HMM4_ROLL5Y", "C_HMM4_ROLL4Y", "C_HMM4_SNR_R5Y"]:
        sem_rows.append({"tag": f"{sn}_BullOnly_Bond", **semantic_prior_backtest(day, schemes[sn], p_m1)})
        sem_rows.append({"tag": f"{sn}_Bull+Panic_Bond", **semantic_prior_backtest(day, schemes[sn], p_m2)})
        sem_rows.append({"tag": f"{sn}_BullOnly_DefMix", **semantic_prior_backtest(day, schemes[sn], p_m3)})
    SEM = pd.DataFrame(sem_rows).set_index("tag")
    rep.append(SEM.round(3).to_string())

    rep.append("\n=== 3. 三角验证：V3_ADAPT_WB4 vs C_HMM4_ROLL5Y 混淆矩阵（2013~2026 行归一化%） ===")
    m = (day.index >= "2013-01-01") & adapt_wb.notna() & hmm_r5.notna()
    ct = pd.crosstab(adapt_wb[m], hmm_r5[m], normalize="index") * 100.0
    rep.append(f"总体严格四态一致率 = {(adapt_wb[m] == hmm_r5[m]).mean() * 100.0:.1f}%")
    rep.append(ct.round(1).to_string())

    rep.append("\n=== 4. 分时代三维画像（EraA vs EraB vs Modern 22-26） ===")
    for k in ["V3_ADAPT_WB4", "C_HMM4_ROLL5Y", "C_HMM4_SNR_R5Y"]:
        rep.append(f"\n>>> {k} <<<")
        lo_a = "2013-01-01" if k.startswith("C_HMM") else "2010-01-01"
        for tag, lo, hi in [(f"EraA({lo_a[:4]}-18)", lo_a, "2019-01-01"),
                            ("EraB(19-26)", "2019-01-01", "2026-11-27"),
                            ("Modern(22-26)", "2022-01-01", "2026-11-27")]:
            rep.append(f"  -- {tag}")
            rep.append(state_profile(day, schemes[k], lo, hi).round(2).to_string())

    rep.append("\n=== 5. 跨资产地皮画像（2014~2026，T 收盘 -> T+2） ===")
    for k in ["V3_ADAPT_WB4", "C_HMM4_ROLL5Y", "C_HMM4_SNR_R5Y"]:
        rep.append(f"\n-- {k}")
        rep.append(cross_asset_portrait(day, schemes[k]).round(2).to_string())

    rep.append("\n=== 6. 中性基本面+价量横截面因子画像（剔除后50%微盘，2013-18 vs 2019-26） ===")
    for k in ["V3_ADAPT_WB4", "C_HMM4_ROLL5Y"]:
        rep.append(f"\n-- {k} [2013-2018]")
        rep.append(factor_portrait(day, fund_fac, schemes[k], "2013-01-01", "2019-01-01").round(2).to_string())
        rep.append(f"-- {k} [2019-2026]")
        rep.append(factor_portrait(day, fund_fac, schemes[k], "2019-01-01", "2026-11-27").round(2).to_string())

    rep.append("\n" + historical_mirror(day, {
        "R0_AR1": schemes["R0_AR1"],
        "C_HMM4_v2_EXP": schemes["C_HMM4_v2_EXP"],
        "V3_WB4_STATIC": schemes["V3_WB4_STATIC"],
        "V3_ADAPT_WB4": adapt_wb,
        "C_HMM4_ROLL5Y": hmm_r5,
        "C_HMM4_SNR_R5Y": hmm_snr5,
    }))

    # 7. V3_ADAPT_WB4 参数高原与确认期抗脆弱检验（108 组）
    rep.append("\n=== 7. V3_ADAPT_WB4 参数高原与确认期抗脆弱检验（108 组网格） ===")
    pr = []
    for zb, df_, bb, cf in itertools.product([0.30, 0.45, 0.60], [18.0, 20.0, 22.0], [50.0, 55.0, 60.0], [1, 2, 3, 4]):
        lab = v3_adapt_wb4(day, z_bull=zb, dvol_floor=df_, bull_b20=bb, confirm=cf, use_hyst=True)
        h = regime_health(day, lab, "2013-01-01", "2026-11-27")
        s_bo = semantic_prior_backtest(day, lab, p_m1)
        s_dm = semantic_prior_backtest(day, lab, p_m3)
        pr.append({
            "cf": cf, "zb": zb, "df": df_, "bb": bb,
            "sw_yr": h["sw_yr"], "frag": h["frag_le2%"], "min_pct": h["min_pct"],
            "eta_rv": h["eta2_rv20"], "eta_dvol": h["eta2_dvol20"], "eta_ret": h["eta2_ret20"],
            "bo_sh": s_bo["sh"], "bo_sh3x": s_bo["sh3x"], "bo_dd": s_bo["dd%"],
            "bo_1419": s_bo["sh14-19"], "bo_2026": s_bo["sh20-26"], "bo_2226": s_bo["sh22-26"],
            "dm_sh": s_dm["sh"], "dm_sh3x": s_dm["sh3x"],
        })
    P = pd.DataFrame(pr)
    P.to_parquet(OUT_DIR / "step6_v3_adapt_wb4_plateau.parquet")
    rep.append("按确认期 confirm=1..4 分组中位数：")
    rep.append(P.groupby("cf")[["sw_yr", "frag", "min_pct", "eta_rv", "eta_dvol", "bo_sh", "bo_sh3x", "bo_dd", "bo_1419", "bo_2026", "bo_2226", "dm_sh", "dm_sh3x"]].median().round(3).to_string())
    rep.append("\n108 组全网格分位（10% / 50% / 90%）：")
    rep.append(P[["sw_yr", "eta_rv", "eta_dvol", "bo_sh", "bo_sh3x", "bo_dd", "bo_1419", "bo_2026", "bo_2226", "dm_sh", "dm_sh3x"]].quantile([0.1, 0.5, 0.9]).round(3).to_string())

    txt = "\n".join(rep)
    fp = OUT_DIR / "step6_adaptive_threshold_audit.txt"
    fp.write_text(txt, encoding="utf-8")
    print(f"SAVED {fp} ({len(txt)} chars)")
    print(H.round(3).to_string())
    print("\nSEMANTIC PRIOR:")
    print(SEM.round(3).to_string())


if __name__ == "__main__":
    main()
