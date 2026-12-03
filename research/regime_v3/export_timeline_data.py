# -*- coding: utf-8 -*-
"""导出 Regime 3.0 (C_HMM4_ROLL5Y) 逐日状态、后验概率、战术信号、双罗盘与周期段表，供可视化与 Phase 2 复用。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
import numpy as np
import pandas as pd

CACHE_V3 = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3")
OUT_DIR = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3")
SCRATCH = Path(r"C:\Users\Administrator\.gemini\antigravity\brain\eeb987be-be2e-4842-b974-a8d46672f393\scratch")
SCRATCH.mkdir(parents=True, exist_ok=True)

sys.path.insert(0, r"F:\Aistock\code\research\regime_v3")
from step2_macro_regime_audit import apply_confirm, _fit_diag_hmm  # noqa: E402
from step6_adaptive_threshold_audit import add_adaptive_features  # noqa: E402

STATE_ORDER = ["THRUST_BULL", "CALM_CHOP", "BEAR_GRIND", "STRESS_PANIC"]
STATE_ID = {k: i for i, k in enumerate(STATE_ORDER)}
R0_ORDER = ["extreme_offensive", "offensive", "balanced", "defensive", "extreme_panic"]
R0_ID = {k: i for i, k in enumerate(R0_ORDER)}


def _hmm_forward_probs(X: np.ndarray, pi: np.ndarray, A: np.ndarray, means: np.ndarray, vars_: np.ndarray) -> np.ndarray:
    """严格纯前向滤波，返回每日 4 态后验概率 (T, K)。"""
    T, K = len(X), len(pi)
    diff = X[:, None, :] - means[None, :, :]
    logB = -0.5 * np.sum(np.log(2.0 * np.pi * vars_[None, :, :]) + (diff ** 2) / vars_[None, :, :], axis=2)
    logA = np.log(A + 1e-12)
    probs = np.zeros((T, K))
    log_a = np.log(pi + 1e-12) + logB[0]
    log_a -= log_a.max()
    p = np.exp(log_a); p /= p.sum()
    probs[0] = p
    for t in range(1, T):
        m = np.log(probs[t - 1] + 1e-15)[:, None] + logA
        mx = m.max(axis=0)
        v = mx + np.log(np.sum(np.exp(m - mx), axis=0)) + logB[t]
        v -= v.max()
        p = np.exp(v); p /= p.sum()
        probs[t] = p
    return probs


def run_hmm_roll5y_full(day: pd.DataFrame) -> pd.DataFrame:
    feat_cols = ["ew_mom20", "dvol_ewma_8", "breadth20", "breadth60"]
    df = day[feat_cols].copy()
    valid_mask = df.notna().all(axis=1) & (day.index >= "2010-01-01")
    raw_state = pd.Series(None, index=day.index, dtype=object)
    prob_df = pd.DataFrame(np.nan, index=day.index, columns=[f"p_{s}" for s in STATE_ORDER])
    sanity_fails = 0

    for y in range(2013, 2027):
        tr_start_y = max(2010, y - 5)
        tr_mask = valid_mask & (day.index >= f"{tr_start_y}-01-01") & (day.index < f"{y}-01-01")
        te_mask = valid_mask & (day.index >= f"{y}-01-01") & (day.index < f"{y+1}-01-01")
        if tr_mask.sum() < 400 or te_mask.sum() == 0:
            continue
        Xtr_raw = df.loc[tr_mask].to_numpy(dtype=np.float64)
        mu = Xtr_raw.mean(axis=0)
        sd = np.maximum(Xtr_raw.std(axis=0), 1e-6)
        Xtr = np.clip((Xtr_raw - mu) / sd, -4.0, 4.0)
        pi, A, means, vars_ = _fit_diag_hmm(Xtr, K=4, n_iter=35)

        p_idx = int(np.argmax(means[:, 1] - means[:, 0]))
        rem = [k for k in range(4) if k != p_idx]
        b_idx = max(rem, key=lambda k: means[k, 0] + means[k, 2])
        rem = [k for k in rem if k != b_idx]
        rem_sorted = sorted(rem, key=lambda k: means[k, 3])
        g_idx, c_idx = rem_sorted[0], rem_sorted[1]
        name_map = {b_idx: "THRUST_BULL", c_idx: "CALM_CHOP", g_idx: "BEAR_GRIND", p_idx: "STRESS_PANIC"}

        # 质心物理健全性门禁审计（防极端单边窗标签漂移）
        raw_m = means * sd + mu
        bull_ok = (raw_m[b_idx, 0] > 0.0) and (raw_m[b_idx, 2] > 55.0)
        panic_ok = (raw_m[p_idx, 0] < 0.0) and (raw_m[p_idx, 1] > 18.0)
        if not (bull_ok and panic_ok):
            sanity_fails += 1
            print(f"[WARN] Year {y} centroid sanity failed: bull={raw_m[b_idx].round(2)} panic={raw_m[p_idx].round(2)}")

        warm_start_y = max(tr_start_y, y - 1)
        eval_mask = valid_mask & (day.index >= f"{warm_start_y}-01-01") & (day.index < f"{y+1}-01-01")
        Xev = np.clip((df.loc[eval_mask].to_numpy(dtype=np.float64) - mu) / sd, -4.0, 4.0)
        probs_ev = _hmm_forward_probs(Xev, pi, A, means, vars_)
        idx_ev = day.index[eval_mask]
        te_pos = (idx_ev >= f"{y}-01-01") & (idx_ev < f"{y+1}-01-01")
        te_idx = idx_ev[te_pos]
        te_probs = probs_ev[te_pos]
        raw_state.loc[te_idx] = [name_map[int(k)] for k in np.argmax(te_probs, axis=1)]
        for k_id, nm in name_map.items():
            prob_df.loc[te_idx, f"p_{nm}"] = te_probs[:, k_id]

    print(f"Centroid Sanity Gate: 14/14 years checked, violations={sanity_fails}")
    conf_state = pd.Series(apply_confirm(raw_state.tolist(), confirm=2), index=day.index)
    prob_df["regime_v3"] = conf_state
    return prob_df


def main() -> None:
    day = add_adaptive_features(pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet"))
    neg_r2 = np.minimum(day["ew_r1"], 0.0) ** 2
    day["dvol_ewma_8"] = np.sqrt(neg_r2.ewm(halflife=8, min_periods=10, adjust=False).mean()) * np.sqrt(242) * 100.0
    labs = pd.read_parquet(CACHE_V3 / "v3_step6_adaptive_labels.parquet")
    prob_df = run_hmm_roll5y_full(day)

    # 与 Step 7 EWMA_HL8 核对一致性（验证独立函数复现误差为 0）
    from step7_ewma_dvol_audit import run_roll5y_with_dvol
    ref_ewma8 = run_roll5y_with_dvol(day, "dvol_ewma_8", confirm=2)
    m = prob_df["regime_v3"].notna() & ref_ewma8.notna()
    agree = (prob_df.loc[m, "regime_v3"] == ref_ewma8.loc[m]).mean() * 100.0
    print(f"Parity with Step 7 EWMA_HL8: {agree:.3f}% (n={m.sum()})")

    d = day.join(prob_df, how="inner")
    d["r0"] = labs["R0_AR1"]
    d = d[(d.index >= "2013-01-01") & d["regime_v3"].notna()].copy()

    # Layer 2 战术标志 & Layer 3 双罗盘
    d["flag_panic"] = (d["breadth20"] <= 18.0).astype(int)
    d["flag_thrust"] = ((d["b20_chg10"] >= 20.0) & (d["breadth20"] >= 50.0)).astype(int)

    # 归一化净值（2013-01-04 = 100）
    d["ew_norm"] = d["ew_close"] / d["ew_close"].iloc[0] * 100.0
    d["hs300_norm"] = d["idx_000300"] / d["idx_000300"].iloc[0] * 100.0
    d["csi1000_norm"] = d["idx_000852"] / d["idx_000852"].iloc[0] * 100.0

    d.to_parquet(OUT_DIR / "regime_v3_daily_2013_2026.parquet")

    # 构建完整周期段表（精确到每一天起止）
    sp_id = (d["regime_v3"] != d["regime_v3"].shift()).cumsum()
    spells = []
    for _, g in d.groupby(sp_id):
        st = g["regime_v3"].iloc[0]
        ew_ret = (g["ew_close"].iloc[-1] / g["ew_close"].iloc[0] - 1.0) * 100.0
        hs_ret = (g["idx_000300"].iloc[-1] / g["idx_000300"].iloc[0] - 1.0) * 100.0
        spells.append([
            g.index[0], g.index[-1], STATE_ID[st], int(len(g)),
            round(float(ew_ret), 1), round(float(hs_ret), 1),
        ])

    # R0 周期段表（仅用于下方对比条带）
    r0_sp_id = (d["r0"] != d["r0"].shift()).cumsum()
    r0_spells = []
    for _, g in d.groupby(r0_sp_id):
        r0_spells.append([g.index[0], g.index[-1], R0_ID.get(g["r0"].iloc[0], 2)])

    # 采样点：2013~2023 每 3 个交易日（保留全部周期切换首尾日 + 战术触发点） + 2024~2026 保留全部逐日！
    # 这样 2013~2026 全景丝滑无失真，近 3 年（2024~2026）100% 逐日精确可悬停！
    is_trans = (d["regime_v3"] != d["regime_v3"].shift()) | (d["regime_v3"] != d["regime_v3"].shift(-1))
    is_recent = d.index >= "2024-01-01"
    is_stride = (np.arange(len(d)) % 3 == 0)
    keep = is_recent | is_trans | is_stride | (d["flag_panic"] == 1) | (d["flag_thrust"] == 1)
    ds = d.loc[keep]

    # 极简紧凑数组：[dt, ew, hs, csi, reg, r0, pb, pc, bg, sp, m20, dv, b20, b60, flg, sty, vt]
    pts = []
    for dt, r in ds.iterrows():
        flg = int(r["flag_panic"]) + 2 * int(r["flag_thrust"])
        pts.append([
            dt,
            round(float(r["ew_norm"]), 1),
            round(float(r["hs300_norm"]), 1),
            round(float(r["csi1000_norm"]), 1),
            STATE_ID[r["regime_v3"]],
            R0_ID.get(r["r0"], 2),
            int(round(float(r["p_THRUST_BULL"]) * 100)),
            int(round(float(r["p_CALM_CHOP"]) * 100)),
            int(round(float(r["p_BEAR_GRIND"]) * 100)),
            int(round(float(r["p_STRESS_PANIC"]) * 100)),
            round(float(r["ew_mom20"]), 1),
            round(float(r["dvol_ewma_8"]), 1),
            round(float(r["breadth20"]), 0),
            round(float(r["breadth60"]), 0),
            flg,
            round(float(r["style_lvs20"]), 1) if pd.notna(r["style_lvs20"]) else 0.0,
            round(float(r["amt_z120"]), 2) if pd.notna(r["amt_z120"]) else 1.0,
        ])

    payload = {"pts": pts, "spells": spells, "r0_spells": r0_spells}
    j_str = json.dumps(payload, separators=(",", ":"))
    (SCRATCH / "timeline_payload.json").write_text(j_str, encoding="utf-8")
    print(f"Total trading days: {len(d)} ({d.index[0]} ~ {d.index[-1]})")
    print(f"Sampled points: {len(pts)}, V3 spells: {len(spells)}, R0 spells: {len(r0_spells)}, JSON bytes: {len(j_str)}")
    print("\nLatest 12 Regime 3.0 spells (2025~2026):")
    for sp in spells[-15:]:
        print(f"  {sp[0]} ~ {sp[1]} | {STATE_ORDER[sp[2]]:12s} | {sp[3]:3d}d | EW={sp[4]:+5.1f}% | HS300={sp[5]:+5.1f}%")
    print("\nLatest 5 trading days:")
    print(d[["regime_v3", "p_THRUST_BULL", "p_CALM_CHOP", "p_BEAR_GRIND", "p_STRESS_PANIC", "ew_mom20", "dvol_ewma_8", "breadth20", "breadth60", "style_lvs20", "amt_z120"]].tail(5).round(2).to_string())


if __name__ == "__main__":
    main()
