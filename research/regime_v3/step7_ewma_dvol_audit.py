# -*- coding: utf-8 -*-
"""Regime V3 · Step 7：检验 EWMA 指数加权下行半方差能否修复 STRESS_PANIC 的 20 日等权拖尾问题。

对比对象（均用严格因果 5 年滑动窗口 4 态高斯 HMM + confirm=2，零未来函数）：
- BASE_SMA20   : 原版 20 日等权下行半方差 dvol20
- EWMA_HL4     : 半衰期 4 交易日（约 1 周）指数加权下行半方差
- EWMA_HL6     : 半衰期 6 交易日
- EWMA_HL8     : 半衰期 8 交易日
- EWMA_HL10    : 半衰期 10 交易日（约 2 周）

重点审计：
1. 2026-11 暴跌后企稳（11-26 冰点 -> 12-02 宽度弹回 40%）的恐慌退出速度；
2. 2024.1 微盘股灾 -> 2024.2 企稳反弹的切换速度；
3. 2015 股灾三波暴跌的防线是否被削弱（是否误判死猫跳为 THRUST_BULL）；
4. 13 年（2014~2026）零拟合语义先验、波动区分度、换手率、分时代夏普。
"""
from __future__ import annotations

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
    historical_mirror,
    _fit_diag_hmm,
    _hmm_forward_filter,
)
from step4_verify_revised_foundation import semantic_prior_backtest  # noqa: E402


def run_roll5y_with_dvol(day: pd.DataFrame, dvol_col: str, confirm: int = 2) -> pd.Series:
    feat_cols = ["ew_mom20", dvol_col, "breadth20", "breadth60"]
    df = day[feat_cols].copy()
    valid_mask = df.notna().all(axis=1) & (day.index >= "2010-01-01")
    out = pd.Series(None, index=day.index, dtype=object)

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

        warm_start_y = max(tr_start_y, y - 1)
        eval_mask = valid_mask & (day.index >= f"{warm_start_y}-01-01") & (day.index < f"{y+1}-01-01")
        Xev = np.clip((df.loc[eval_mask].to_numpy(dtype=np.float64) - mu) / sd, -4.0, 4.0)
        st_ev = _hmm_forward_filter(Xev, pi, A, means, vars_)
        idx_ev = day.index[eval_mask]
        te_pos = (idx_ev >= f"{y}-01-01") & (idx_ev < f"{y+1}-01-01")
        out.loc[idx_ev[te_pos]] = [name_map[int(k)] for k in st_ev[te_pos]]

    if confirm > 1:
        out = pd.Series(apply_confirm(out.tolist(), confirm=confirm), index=day.index)
    return out


def main() -> None:
    day = pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet")
    neg_r2 = np.minimum(day["ew_r1"], 0.0) ** 2
    for hl in (4, 6, 8, 10):
        day[f"dvol_ewma_{hl}"] = np.sqrt(neg_r2.ewm(halflife=hl, min_periods=10, adjust=False).mean()) * np.sqrt(242) * 100.0

    schemes = {
        "BASE_SMA20": run_roll5y_with_dvol(day, "dvol20", confirm=2),
        "EWMA_HL4": run_roll5y_with_dvol(day, "dvol_ewma_4", confirm=2),
        "EWMA_HL6": run_roll5y_with_dvol(day, "dvol_ewma_6", confirm=2),
        "EWMA_HL8": run_roll5y_with_dvol(day, "dvol_ewma_8", confirm=2),
        "EWMA_HL10": run_roll5y_with_dvol(day, "dvol_ewma_10", confirm=2),
    }

    rep = []
    rep.append("=== 1. 健康度与三维区分度对比（2013-01 ~ 2026-11） ===")
    h_rows = []
    for k, lab in schemes.items():
        r = regime_health(day, lab, "2013-01-01", "2026-11-27")
        # 额外看 STRESS_PANIC 占比与平均段长
        s = lab[(day.index >= "2013-01-01") & (day.index < "2026-11-27") & lab.notna()]
        sp = (s != s.shift()).cumsum()
        sp_df = pd.DataFrame({"lab": s, "sp": sp}).groupby("sp")["lab"].agg(["first", "size"])
        r["panic_pct%"] = float((s == "STRESS_PANIC").mean() * 100.0)
        r["panic_avg_len"] = float(sp_df.loc[sp_df["first"] == "STRESS_PANIC", "size"].mean())
        r["scheme"] = k
        h_rows.append(r)
    H = pd.DataFrame(h_rows).set_index("scheme")
    rep.append(H.round(3).to_string())

    rep.append("\n=== 2. 零拟合语义先验配置对比（2014~2026） ===")
    p_m1 = {"THRUST_BULL": "EW", "CALM_CHOP": "BOND", "BEAR_GRIND": "BOND", "STRESS_PANIC": "BOND"}
    p_m2 = {"THRUST_BULL": "EW", "CALM_CHOP": "BOND", "BEAR_GRIND": "BOND", "STRESS_PANIC": "EW"}
    p_m3 = {"THRUST_BULL": "EW", "CALM_CHOP": "DEF_MIX", "BEAR_GRIND": "DEF_MIX", "STRESS_PANIC": "DEF_MIX"}
    sem_rows = []
    for sn, lab in schemes.items():
        sem_rows.append({"tag": f"{sn}_BullOnly_Bond", **semantic_prior_backtest(day, lab, p_m1)})
        sem_rows.append({"tag": f"{sn}_Bull+Panic_Bond", **semantic_prior_backtest(day, lab, p_m2)})
        sem_rows.append({"tag": f"{sn}_BullOnly_DefMix", **semantic_prior_backtest(day, lab, p_m3)})
    SEM = pd.DataFrame(sem_rows).set_index("tag")
    rep.append(SEM.round(3).to_string())

    rep.append("\n=== 3. 恐慌退出拖尾显微镜：2026-11-18 ~ 2026-12-02 逐日状态对照 ===")
    sub26 = pd.DataFrame({
        "b20": day["breadth20"].round(1),
        "ew_r1%": (day["ew_r1"] * 100).round(2),
        "dv20": day["dvol20"].round(1),
        "ewm6": day["dvol_ewma_6"].round(1),
        **{k: v.str.slice(0, 6) for k, v in schemes.items()},
    }).loc["2026-11-18":"2026-12-02"]
    rep.append(sub26.to_string())

    rep.append("\n=== 4. 2024.1 微盘股灾 -> 2024.2 反弹 逐日状态对照（2024-01-29 ~ 2024-02-29） ===")
    sub24 = pd.DataFrame({
        "b20": day["breadth20"].round(1),
        "ew_r1%": (day["ew_r1"] * 100).round(2),
        "dv20": day["dvol20"].round(1),
        "ewm6": day["dvol_ewma_6"].round(1),
        **{k: v.str.slice(0, 6) for k, v in schemes.items()},
    }).loc["2024-01-29":"2024-02-29"]
    rep.append(sub24.to_string())

    rep.append("\n=== 5. STRESS_PANIC 状态内画像对比（2013-18 vs 2019-26，看恐慌态纯度是否提升） ===")
    for k, lab in schemes.items():
        p_a = state_profile(day, lab, "2013-01-01", "2019-01-01").loc["STRESS_PANIC"]
        p_b = state_profile(day, lab, "2019-01-01", "2026-11-27").loc["STRESS_PANIC"]
        rep.append(
            f"{k:12s} | 13-18: pct={p_a['pct%']:4.1f}% len={p_a['avg_len']:4.1f}d f5={p_a['ew_f5%']:+5.2f}% f20={p_a['ew_f20%']:+5.2f}% rv20={p_a['fwd_rv20']:4.1f} | "
            f"19-26: pct={p_b['pct%']:4.1f}% len={p_b['avg_len']:4.1f}d f5={p_b['ew_f5%']:+5.2f}% f20={p_b['ew_f20%']:+5.2f}% rv20={p_b['fwd_rv20']:4.1f}"
        )

    rep.append("\n" + historical_mirror(day, schemes))

    txt = "\n".join(rep)
    fp = OUT_DIR / "step7_ewma_dvol_audit.txt"
    fp.write_text(txt, encoding="utf-8")
    print(f"SAVED {fp}")
    print(H.round(3).to_string())
    print("\nSEM:")
    print(SEM.round(3).to_string())
    print("\n2026-11-18 ~ 2026-12-02:")
    print(sub26.to_string())
    print("\n2024-01-29 ~ 2024-02-29:")
    print(sub24.to_string())


if __name__ == "__main__":
    main()
