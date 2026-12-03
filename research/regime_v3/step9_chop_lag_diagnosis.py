# -*- coding: utf-8 -*-
"""Regime V3.1 · Step 9：针对 Owner 2026 K线图精准指出的「震荡期滞后追高打脸」问题，实测 3 套修正方案。

3 套方案（全部严格 T 日收盘可知 -> T+2 结算，零未来函数）：
- 方案 1（提速观测量）：HMM 输入将慢速 ew_mom20 改为 ew_mom10（及 + b20_chg5 广度加速度），检验能否提前 3~5 天切入起涨段而不破坏 13 年防线；
- 方案 2（早点火 / 不追透支）：
    2A：在非主升态出现 BREADTH_THRUST（b20 10日+20pp & >=50%）时提前点火；
    2B：进场透支抑制（刚切入 THRUST_BULL 时若 20日已涨超 +10% 且 b20>=80%，降半仓/等待回踩）；
- 方案 3（双尺度嵌套：大背景 × 小节奏）：
    用慢速结构（如 ew_close > MA120 或 MA60 斜率 > 0）区分「趋势多头大背景」vs「震荡/弱势大背景」，
    审计 THRUST_BULL 在两类大背景下的 13 年与 2022~2026 / 2026 真实收益差异！
"""
from __future__ import annotations

import sys
from pathlib import Path
import numpy as np
import pandas as pd

CACHE_V3 = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3")
OUT_DIR = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3")

sys.path.insert(0, r"F:\Aistock\code\research\regime_v3")
from step2_macro_regime_audit import apply_confirm, regime_health  # noqa: E402
from step8_regime31_upgrades_audit import fit_diag_hmm_warm, eval_weight_curve  # noqa: E402
from export_timeline_data import STATE_ORDER, _hmm_forward_probs  # noqa: E402


def run_monthly_hmm_custom(day: pd.DataFrame, feat_cols: list[str], window_days: int = 1210) -> pd.DataFrame:
    """通用月度热启动 4 态因果 HMM（feat_cols 顺序约定：[速度, 下行波, 短广度, 中广度]）。"""
    df = day[feat_cols].copy()
    valid_mask = df.notna().all(axis=1) & (day.index >= "2010-01-01")
    all_dates = day.index[valid_mask]
    X_all_raw = df.loc[all_dates].to_numpy(dtype=np.float64)
    date_to_pos = {dt: i for i, dt in enumerate(all_dates)}

    test_dates = [dt for dt in all_dates if dt >= "2013-01-01"]
    keys = [dt[:7] for dt in test_dates]
    blocks = []
    cur_k, start_i = keys[0], 0
    for i, k in enumerate(keys):
        if k != cur_k:
            blocks.append((cur_k, test_dates[start_i], test_dates[i - 1]))
            cur_k, start_i = k, i
    blocks.append((cur_k, test_dates[start_i], test_dates[-1]))

    prob_df = pd.DataFrame(np.nan, index=day.index, columns=[f"p_{s}" for s in STATE_ORDER])
    raw_state = pd.Series(None, index=day.index, dtype=object)
    prev_params = None
    last_prob_vec = None

    for bk, d_start, d_end in blocks:
        pos_s, pos_e = date_to_pos[d_start], date_to_pos[d_end]
        tr_lo = max(0, pos_s - window_days)
        if pos_s - tr_lo < 400:
            continue
        Xtr_raw = X_all_raw[tr_lo:pos_s]
        mu = Xtr_raw.mean(axis=0)
        sd = np.maximum(Xtr_raw.std(axis=0), 1e-6)
        Xtr = np.clip((Xtr_raw - mu) / sd, -4.0, 4.0)

        init_p = None
        if prev_params is not None:
            p_pi, p_A, p_rm, p_rv = prev_params
            init_p = (p_pi, p_A, np.clip((p_rm - mu) / sd, -4.0, 4.0), np.maximum(p_rv / (sd ** 2), 0.12))

        pi, A, means, vars_ = fit_diag_hmm_warm(Xtr, K=4, n_iter=(12 if init_p is not None else 35), init_params=init_p)
        # 语义对齐：0=速度, 1=下行波, 2=短广度, 3=中广度
        p_idx = int(np.argmax(means[:, 1] - means[:, 0]))
        rem = [k for k in range(4) if k != p_idx]
        b_idx = max(rem, key=lambda k: means[k, 0] + means[k, 2])
        rem = [k for k in rem if k != b_idx]
        rem_sorted = sorted(rem, key=lambda k: means[k, 3])
        g_idx, c_idx = rem_sorted[0], rem_sorted[1]
        nmap = {b_idx: "THRUST_BULL", c_idx: "CALM_CHOP", g_idx: "BEAR_GRIND", p_idx: "STRESS_PANIC"}

        inv_map = {nm: k_id for k_id, nm in nmap.items()}
        perm = [inv_map[nm] for nm in STATE_ORDER]
        pi_ord, A_ord, m_ord, v_ord = pi[perm], A[np.ix_(perm, perm)], means[perm], vars_[perm]
        prev_params = (pi_ord.copy(), A_ord.copy(), m_ord * sd + mu, v_ord * (sd ** 2))

        Xte = np.clip((X_all_raw[pos_s : pos_e + 1] - mu) / sd, -4.0, 4.0)
        if last_prob_vec is not None:
            prior0 = last_prob_vec @ A_ord
            prior0 = np.maximum(prior0, 1e-6); prior0 /= prior0.sum()
            probs_te = _hmm_forward_probs(Xte, prior0, A_ord, m_ord, v_ord)
        else:
            warm_lo = max(tr_lo, pos_s - 242)
            Xev = np.clip((X_all_raw[warm_lo : pos_e + 1] - mu) / sd, -4.0, 4.0)
            probs_te = _hmm_forward_probs(Xev, pi_ord, A_ord, m_ord, v_ord)[pos_s - warm_lo :]
        last_prob_vec = probs_te[-1].copy()
        te_idx = all_dates[pos_s : pos_e + 1]
        for j, nm in enumerate(STATE_ORDER):
            prob_df.loc[te_idx, f"p_{nm}"] = probs_te[:, j]
        raw_state.loc[te_idx] = [STATE_ORDER[int(k)] for k in np.argmax(probs_te, axis=1)]

    prob_df["conf2"] = pd.Series(apply_confirm(raw_state.tolist(), confirm=2), index=day.index)
    return prob_df


def yr_ret(day: pd.DataFrame, w_eq: pd.Series, def_ret: pd.Series, years: list[str], cost: float = 0.001) -> dict:
    w = w_eq.clip(0.0, 1.0)
    r_eq = day["ew_r1"].shift(-2).reindex(w.index).fillna(0.0)
    r_def = def_ret.shift(-2).reindex(w.index).fillna(0.0)
    turn = w.diff().abs().fillna(0.0)
    net = w * r_eq + (1.0 - w) * r_def - turn * cost * 2.0
    out = {}
    for y in years:
        ry = net[net.index.str.startswith(y)]
        out[y] = round(float(((1 + ry).prod() - 1) * 100.0), 1) if len(ry) else np.nan
    return out


def spell_audit_2026(day: pd.DataFrame, lab: pd.Series, title: str) -> str:
    d26 = day.loc["2026-01-01":"2026-12-02"].copy()
    d26["st"] = lab.reindex(d26.index)
    sp = (d26["st"] != d26["st"].shift()).cumsum()
    lines = [f"-- {title} 2026年 THRUST_BULL 逐段审计 --"]
    for _, g in d26.groupby(sp):
        if g["st"].iloc[0] != "THRUST_BULL":
            continue
        i0 = day.index.get_loc(g.index[0])
        pre10 = (day["ew_close"].iloc[i0] / day["ew_close"].iloc[max(0, i0 - 10)] - 1) * 100
        pre20 = (day["ew_close"].iloc[i0] / day["ew_close"].iloc[max(0, i0 - 20)] - 1) * 100
        in_ew = (g["ew_close"].iloc[-1] / g["ew_close"].iloc[0] - 1) * 100
        lines.append(f"  {g.index[0]} ~ {g.index[-1]} ({len(g):2d}d) | pre10={pre10:+5.1f}% pre20={pre20:+5.1f}% b20_s={g['breadth20'].iloc[0]:4.0f}% | in_EW={in_ew:+5.1f}%")
    return "\n".join(lines)


def main() -> None:
    day = pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet")
    neg_r2 = np.minimum(day["ew_r1"], 0.0) ** 2
    day["dvol_ewma_8"] = np.sqrt(neg_r2.ewm(halflife=8, min_periods=10, adjust=False).mean()) * np.sqrt(242) * 100.0
    day["ew_mom10"] = day["ew_close"].pct_change(10) * 100.0
    day["b20_chg5"] = day["breadth20"] - day["breadth20"].shift(5)
    day["ew_ma60_slp"] = day["ew_ma60"] - day["ew_ma60"].shift(10)
    def_mix = (day["etf_bond"].fillna(0) + day["etf_gold"].fillna(0) + day["etf_ndx"].fillna(0)) / 3.0

    rep = []
    # ===================== 方案 1：提速观测量 =====================
    p_base = run_monthly_hmm_custom(day, ["ew_mom20", "dvol_ewma_8", "breadth20", "breadth60"])
    p_m10 = run_monthly_hmm_custom(day, ["ew_mom10", "dvol_ewma_8", "breadth20", "breadth60"])
    p_m10_b20 = run_monthly_hmm_custom(day, ["ew_mom10", "dvol_ewma_8", "b20_chg5", "breadth60"])
    p_m5 = run_monthly_hmm_custom(day, ["ew_mom5", "dvol_ewma_8", "breadth20", "breadth60"])

    # ===================== 方案 2 & 3 权重构建（均在 p_base 上消融） =====================
    w_base = (p_base["conf2"] == "THRUST_BULL").astype(float)
    w_m10 = (p_m10["conf2"] == "THRUST_BULL").astype(float)
    w_m10_acc = (p_m10_b20["conf2"] == "THRUST_BULL").astype(float)
    w_m5 = (p_m5["conf2"] == "THRUST_BULL").astype(float)

    # 方案 2A：早点火（非主升期若触发 BREADTH_THRUST: b20_chg10>=20 & b20>=50 -> 提前开 50% 或 100% 仓，持续至进入主升或跌破 MA20）
    bt_raw = (day["b20_chg10"] >= 20.0) & (day["breadth20"] >= 50.0) & (day["ew_close"] > day["ew_ma20"])
    w_2a_early50 = np.where((w_base == 0) & bt_raw, 0.5, w_base)
    w_2a_early100 = np.where((w_base == 0) & bt_raw, 1.0, w_base)
    w_2a_early50 = pd.Series(w_2a_early50, index=day.index)
    w_2a_early100 = pd.Series(w_2a_early100, index=day.index)

    # 方案 2B：拒绝透支追高（若刚进入 THRUST_BULL 时 pre20_EW > +10% 或 b20 >= 80%，半仓介入而非满仓追顶）
    # 精确记录每个 THRUST_BULL 段的进场首日是否过热
    st_b = p_base["conf2"]
    w_2b_no_chase = w_base.copy()
    sp = (st_b != st_b.shift()).cumsum()
    for _, g in day.groupby(sp):
        if st_b.loc[g.index[0]] != "THRUST_BULL":
            continue
        if (g["ew_mom20"].iloc[0] >= 10.0) or (g["breadth20"].iloc[0] >= 80.0):
            w_2b_no_chase.loc[g.index] = 0.5

    # 方案 3：大背景 × 小节奏（慢速大背景：TREND_BG = ew > MA120 或 MA60 向上）
    bg_ma120 = day["ew_close"] >= day["ew_ma120"]
    bg_ma60up = day["ew_ma60_slp"] >= 0
    bg_trend = bg_ma120 | bg_ma60up
    w_3a_bg120_half = np.where((w_base == 1.0) & (~bg_ma120), 0.5, w_base)
    w_3b_bg120_off = np.where((w_base == 1.0) & (~bg_ma120), 0.0, w_base)
    w_3c_bgtrend_half = np.where((w_base == 1.0) & (~bg_trend), 0.5, w_base)
    w_3a_bg120_half = pd.Series(w_3a_bg120_half, index=day.index)
    w_3b_bg120_off = pd.Series(w_3b_bg120_off, index=day.index)
    w_3c_bgtrend_half = pd.Series(w_3c_bgtrend_half, index=day.index)

    # 汇总评估（Bond & DefMix 双口径 + 重点年份 2022/2023/2026 震荡期表现！）
    cands = [
        ("BASE_M20", w_base),
        ("S1a_HMM_M10", w_m10),
        ("S1b_HMM_M10_ACC", w_m10_acc),
        ("S1c_HMM_M5", w_m5),
        ("S2a_EarlyBT50", w_2a_early50),
        ("S2b_EarlyBT100", w_2a_early100),
        ("S2c_NoChase50", w_2b_no_chase),
        ("S3a_BG120_Half", w_3a_bg120_half),
        ("S3b_BG120_Off", w_3b_bg120_off),
        ("S3c_BGTrend_Half", w_3c_bgtrend_half),
    ]
    rows_b, rows_d, yrs_b = [], [], {}
    focus_yrs = ["2015", "2018", "2022", "2023", "2024", "2025", "2026"]
    for nm, w in cands:
        rows_b.append({"scheme": nm, **eval_weight_curve(day, w, day["etf_bond"])})
        rows_d.append({"scheme": nm, **eval_weight_curve(day, w, def_mix)})
        yrs_b[nm] = yr_ret(day, w, day["etf_bond"], focus_yrs)

    rep.append("=== 1. 三大思路总对比（Bond 口径，2014~2026，零拟合 T->T+2） ===")
    rep.append(pd.DataFrame(rows_b).set_index("scheme").round(3).to_string())
    rep.append("\n=== 2. 三大思路总对比（DefMix 口径，2014~2026） ===")
    rep.append(pd.DataFrame(rows_d).set_index("scheme").round(3).to_string())
    rep.append("\n=== 3. 重点年份（含 22/23/26 震荡熊）逐年收益对比（Bond 口径 %） ===")
    rep.append(pd.DataFrame(yrs_b).T.to_string())

    # 重点解剖方案 3：在 THRUST_BULL 内部，按「大背景向上 vs 向下」和「进场是否透支」拆解 13 年和 2019~2026 真实收益！
    rep.append("\n=== 4. THRUST_BULL 内部结构解剖：大背景（MA120）× 进场透支（pre20>=10% 或 b20>=80%） ===")
    d_tb = day.loc[(day.index >= "2014-01-01") & (day.index < "2026-11-27") & (p_base["conf2"] == "THRUST_BULL")].copy()
    d_tb["bg"] = np.where(d_tb["ew_close"] >= d_tb["ew_ma120"], "BG_UP(>=MA120)", "BG_DN(<MA120)")
    d_tb["ov"] = np.where((d_tb["ew_mom20"] >= 10.0) | (d_tb["breadth20"] >= 80.0), "OVEREXTENDED", "FRESH")
    d_tb["r_next2"] = day["ew_r1"].shift(-2).reindex(d_tb.index)
    for tag, m_era in [("ALL(14-26)", d_tb.index >= "2014"), ("Modern(20-26)", d_tb.index >= "2020"), ("BearChop(22-23+26)", d_tb.index.str[:4].isin(["2022", "2023", "2026"]))]:
        sub = d_tb[m_era]
        g = sub.groupby(["bg", "ov"]).agg(
            days=("r_next2", "size"),
            ew_ann=("r_next2", lambda x: x.mean() * 242 * 100),
            ew_sh=("r_next2", lambda x: x.mean() / x.std() * np.sqrt(242) if x.std() > 0 else 0),
            f20=("fwd_ew_20", "mean"),
            mdd20=("fwd_mdd20_ew", "mean"),
        )
        rep.append(f"\n-- {tag}")
        rep.append(g.round(2).to_string())

    rep.append("\n=== 5. 2026 年逐段对比：BASE_M20 vs S1a_HMM_M10 ===")
    rep.append(spell_audit_2026(day, p_base["conf2"], "BASE_M20"))
    rep.append(spell_audit_2026(day, p_m10["conf2"], "S1a_HMM_M10"))
    rep.append(spell_audit_2026(day, p_m5["conf2"], "S1c_HMM_M5"))

    # 健康度对比
    h_rows = []
    for nm, pdf in [("BASE_M20", p_base), ("S1a_HMM_M10", p_m10), ("S1b_HMM_M10_ACC", p_m10_b20), ("S1c_HMM_M5", p_m5)]:
        h = regime_health(day, pdf["conf2"], "2013-01-01", "2026-11-27")
        h["scheme"] = nm
        h_rows.append(h)
    rep.append("\n=== 6. 提速版健康度对比 ===")
    rep.append(pd.DataFrame(h_rows).set_index("scheme").round(3).to_string())

    txt = "\n".join(rep)
    fp = OUT_DIR / "step9_chop_lag_diagnosis.txt"
    fp.write_text(txt, encoding="utf-8")
    print(f"SAVED {fp}")
    print("\n--- BOND ---")
    print(pd.DataFrame(rows_b).set_index("scheme").round(3).to_string())
    print("\n--- FOCUS YEARS (BOND %) ---")
    print(pd.DataFrame(yrs_b).T.to_string())
    print("\n" + spell_audit_2026(day, p_m10["conf2"], "S1a_HMM_M10"))


if __name__ == "__main__":
    main()
