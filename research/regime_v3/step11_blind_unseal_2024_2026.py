# -*- coding: utf-8 -*-
"""Regime V3.2 · Step 11：一次性黑箱解封终考（2024–2026 纯盲测 + 2014–2026 13年全景 + 2026 实战仓位复核）。

铁律：
1. 所有公式、特征、先验权重、超参数全部冻结自 Step 10 / 10.5，零微调、零新增补丁。
2. 因果标准化 expZ(>=500d)、roll252 Z、HMM 月度热启动、CJM 半年扩展窗选 λ 均按真实交易日严格前向滚动进入 2024–2026，零未来函数。
3. 纯现金验真口径不变：全A等权 ew_r1 + 零收益现金，T收盘 -> T+2 结算，1x=单边10bp / 3x=单边30bp。
4. 锁定参赛名单：
   - 主力盲测选手 1：B3_B1_LIN1.5_E10+Rev20（同步输出单趋势腿 B1_LIN_s1.5_expZ_E10）
   - 主力盲测选手 2：B3_B1_SAT2.5_E10+Rev20（同步输出单趋势腿 B1_SAT_c2.5_expZ_E10）
   - 淘汰组核验注脚：B3_CJM3_roll252_WF+Rev20（Step 10 最佳 CJM）
   - 有偏历史参照组（无 Step 9 补丁）：OLD_HMM31_BULL_CONF2 / OLD_HMM31_CONT_PBULL / OLD_HMM31_CONT+Rev20
   - 傻瓜对照组：B0_BH_EW / B0_VOLTGT / B0_MA60_VOLTGT / REV_ONLY_b15_H20
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
import numpy as np
import pandas as pd

sys.path.insert(0, r"F:\Aistock\code\research\regime_v3")
from step10_anti_overfit_benchmark_2014_2023 import (  # noqa: E402
    CACHE_V3,
    OUT_DIR,
    run_causal_jump_model,
    build_left_panic_leg,
)
from step10_5_expz_fair_showdown_2014_2023 import (  # noqa: E402
    build_b1_expz,
    eval_pure_cash_with_samew,
)
from step8_regime31_upgrades_audit import run_hmm_refit  # noqa: E402


def load_full_causal_data() -> pd.DataFrame:
    """加载 2009–2026 全量数据，全部特征严格因果前向计算（零未来函数）。"""
    day = pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet").copy()
    day.index = day.index.astype(str)
    day = day.sort_index()

    # 因果 EWMA(halflife=8) 下行年化波动率（%）
    neg_r = np.minimum(day["ew_r1"].fillna(0.0), 0.0)
    dvol = np.sqrt((neg_r ** 2).ewm(halflife=8, min_periods=10, adjust=False).mean()) * np.sqrt(242.0) * 100.0
    day["dvol_ewma_8"] = dvol.clip(lower=1.0)

    # 因果扩展窗中位数目标波动率（min_periods=500，与 Step 10.5 严格一致）
    day["sigma_target_causal"] = day["dvol_ewma_8"].expanding(min_periods=500).median()
    day["vol_scale"] = (day["sigma_target_causal"] / day["dvol_ewma_8"]).clip(0.0, 1.0)

    # 3 维正交特征：同时构造 expZ(>=500d) 与 roll252(>=120d，仅给淘汰组注脚 CJM3_roll252 用)
    raw_x1 = day["ew_mom20"] / day["dvol_ewma_8"]
    raw_x2 = np.log(day["dvol_ewma_8"])
    raw_x3 = day["breadth20"]

    for name, s in [("x1", raw_x1), ("x2", raw_x2), ("x3", raw_x3)]:
        mu_e = s.expanding(min_periods=500).mean()
        sd_e = s.expanding(min_periods=500).std().clip(lower=1e-6)
        day[f"{name}_exp"] = ((s - mu_e) / sd_e).clip(-3.0, 3.0)

        mu_r = s.rolling(252, min_periods=120).mean()
        sd_r = s.rolling(252, min_periods=120).std().clip(lower=1e-6)
        day[name] = ((s - mu_r) / sd_r).clip(-3.0, 3.0)

    # T -> T+2 结算收益
    day["r_eq_t2"] = day["ew_r1"].shift(-2)
    return day


def build_wf_auto_lambda_full(
    day: pd.DataFrame,
    cand_weights: dict[float, pd.Series],
    start_yr: int = 2014,
    end_yr: int = 2026,
    cost_eval: float = 0.003,
) -> tuple[pd.Series, list[tuple[str, float, float]]]:
    """严格半年扩展窗 Walk-Forward 自动选 λ（2014H1 ~ 2026H2，每半年初仅用此前历史）。"""
    idx = day.index
    w_wf = pd.Series(np.nan, index=idx, dtype=np.float64)
    chosen_log = []
    half_bounds = []
    for yr in range(start_yr, end_yr + 1):
        half_bounds.append((f"{yr}H1", f"{yr}-01-01", f"{yr}-06-30"))
        half_bounds.append((f"{yr}H2", f"{yr}-07-01", f"{yr}-12-31"))

    for label, h_lo, h_hi in half_bounds:
        te_m = (idx >= h_lo) & (idx <= h_hi)
        if not te_m.any():
            continue
        best_lam, best_sh = None, -1e9
        for lam, ws in cand_weights.items():
            hist_mask = (idx < h_lo) & ws.notna() & day["r_eq_t2"].notna()
            hist_idx = idx[hist_mask]
            if len(hist_idx) < 200:
                continue
            hist_idx = hist_idx[:-3]
            w_h = ws.loc[hist_idx].clip(0.0, 1.0)
            r_h = w_h * day.loc[hist_idx, "r_eq_t2"] - w_h.diff().abs().fillna(0.0) * cost_eval
            sd = float(r_h.std())
            sh = float(r_h.mean()) / sd * np.sqrt(242.0) if sd > 1e-12 else -1e9
            if sh > best_sh:
                best_sh = sh
                best_lam = lam
        chosen_log.append((label, float(best_lam), float(best_sh)))
        w_wf.loc[te_m] = cand_weights[best_lam].loc[te_m]
    return w_wf, chosen_log


def eval_window(day: pd.DataFrame, w_raw: pd.Series, lo: str, hi: str, cost_1x: float = 0.001) -> dict:
    """单窗口纯现金评估（含同均仓静态 B&H 超额）。"""
    return eval_pure_cash_with_samew(day, w_raw, lo=lo, hi=hi, cost_1x=cost_1x)


def main() -> None:
    t0 = time.time()
    day = load_full_causal_data()
    valid_eval_max = str(day.index[day["r_eq_t2"].notna()].max())
    lines: list[str] = []

    def log(s: str = "") -> None:
        print(s, flush=True)
        lines.append(s)

    log("=" * 126)
    log("Regime V3.2 · Step 11：一次性黑箱解封终考（2024–2026 纯盲测 + 逐年拆分 + 13年全景）")
    log("=" * 126)
    log(f"全量数据区间: {day.index.min()} ~ {day.index.max()} (共 {len(day)} 日) | 有效 T+2 结算末日: {valid_eval_max}")
    log("口径: 全A等权 ew_r1 + 零收益现金 | T收盘 -> T+2 结算 | 1x=单边10bp / 3x=单边30bp | 所有参数冻结自 Step 10/10.5")
    log("")

    # ------------------------------------------------------------------
    # 1. 构建全部锁定参赛选手 + 注脚 + 有偏历史参照组
    # ------------------------------------------------------------------
    w_bh = pd.Series(1.0, index=day.index)
    w_vt = day["vol_scale"]
    w_ma60_vt = (day["ew_close"] > day["ew_ma60"]).astype(float) * day["vol_scale"]
    w_rev20 = build_left_panic_leg(day, thresh=15.0, hold_days=20, mode="non_extend")

    # 主力盲测选手 1 & 2
    w_b1_lin = build_b1_expz(day, mode="lin", param=1.5, ema_span=10)
    w_b1_sat = build_b1_expz(day, mode="sat", param=2.5, ema_span=10)
    w_b3_lin = (0.7 * w_b1_lin + 0.3 * w_rev20).clip(0.0, 1.0)
    w_b3_sat = (0.7 * w_b1_sat + 0.3 * w_rev20).clip(0.0, 1.0)

    # 有偏历史参照组：老 Regime 3.1（无 HIGH_OVEREXTENDED 补丁）
    t_h = time.time()
    prob_hmm, meta_hmm = run_hmm_refit(day, freq="M", window_days=1210, warm=True)
    log(f"[progress] OLD_HMM31 (月度热启动, 无补丁) 2013–2026 拟合完成 in {time.time()-t_h:.1f}s | refits={meta_hmm['n_refits']}, sanity_fails={meta_hmm['sanity_fails']}")
    w_hmm_bin = (prob_hmm["conf2"] == "THRUST_BULL").astype(float)
    w_hmm_bin[prob_hmm["conf2"].isna()] = np.nan
    w_hmm_cont = prob_hmm["p_THRUST_BULL"].astype(float)
    w_hmm_cont_rev = (0.7 * w_hmm_cont + 0.3 * w_rev20).clip(0.0, 1.0)

    # 淘汰组核验注脚：Step 10 最佳 CJM（CJM3_roll252_WF + Rev20）
    t_c = time.time()
    lam_grid = [5.0, 10.0, 20.0, 50.0, 100.0]
    cjm3_cands = {}
    for lam in lam_grid:
        w3, _ = run_causal_jump_model(day, K=3, lam=lam, mode="cjm", refit_freq="M", feat_cols=("x1", "x2", "x3"), min_train=360)
        cjm3_cands[lam] = w3
    w_cjm3_wf, log_cjm3_wf = build_wf_auto_lambda_full(day, cjm3_cands, start_yr=2014, end_yr=2026)
    w_b3_cjm3 = (0.7 * w_cjm3_wf + 0.3 * w_rev20).clip(0.0, 1.0)
    log(f"[progress] 淘汰注脚 B3_CJM3_roll252_WF+Rev20 (2014–2026) 完成 in {time.time()-t_c:.1f}s")
    log("  CJM3(roll252) 2024–2026 WF λ: " + ", ".join(f"{lb}:{int(lm)}" for lb, lm, _ in log_cjm3_wf if lb >= "2024"))
    log("")

    roster = [
        ("B0_BH_EW", "傻瓜对照", w_bh),
        ("B0_VOLTGT", "傻瓜对照", w_vt),
        ("B0_MA60_VOLTGT", "傻瓜对照", w_ma60_vt),
        ("REV_ONLY_b15_H20", "纯冰点腿", w_rev20),
        ("B1_LIN_s1.5_expZ_E10", "选手1·单趋势", w_b1_lin),
        ("B3_B1_LIN1.5_E10+Rev20", "★盲测选手1", w_b3_lin),
        ("B1_SAT_c2.5_expZ_E10", "选手2·单趋势", w_b1_sat),
        ("B3_B1_SAT2.5_E10+Rev20", "★盲测选手2", w_b3_sat),
        ("B3_CJM3_roll252_WF+Rev20", "淘汰组注脚", w_b3_cjm3),
        ("OLD_HMM31_BULL_CONF2", "有偏参照·硬切", w_hmm_bin),
        ("OLD_HMM31_CONT_PBULL", "有偏参照·连续", w_hmm_cont),
        ("OLD_HMM31_CONT+Rev20", "有偏参照·双腿", w_hmm_cont_rev),
    ]

    # ------------------------------------------------------------------
    # 2. 计算全部时间段指标
    # ------------------------------------------------------------------
    periods = {
        "IS_14_23": ("2014-01-01", "2023-12-31"),
        "OOS_24_26": ("2024-01-01", valid_eval_max),
        "Y2024": ("2024-01-01", "2024-12-31"),
        "Y2025": ("2025-01-01", "2025-12-31"),
        "Y2026": ("2026-01-01", valid_eval_max),
        "FULL_14_26": ("2014-01-01", valid_eval_max),
    }
    stats: dict[str, dict[str, dict]] = {pk: {} for pk in periods}
    for pk, (lo, hi) in periods.items():
        for nm, _, ws in roster:
            stats[pk][nm] = eval_window(day, ws, lo, hi)

    def _print_table(title: str, pk: str) -> None:
        log(f"【{title}】({periods[pk][0]} ~ {periods[pk][1]}, N={stats[pk]['B0_BH_EW']['n_days']}日)")
        hdr = (
            f"{'定位':<10s} | {'模型名称':<25s} | {'Sh1x':>5s} | {'Sh3x':>5s} | {'Decay':>5s} | "
            f"{'Ann3x':>6s} | {'DD3x':>6s} | {'Calm':>4s} | {'Turn':>6s} | {'AvgW':>5s} | {'同仓α3x':>7s} | {'同仓ΔDD':>7s}"
        )
        sep = "-" * len(hdr)
        log(sep)
        log(hdr)
        log(sep)
        for nm, role, _ in roster:
            r = stats[pk][nm]
            log(
                f"{role:<10s} | {nm:<25s} | {r['sh1x']:5.3f} | {r['sh3x']:5.3f} | {r['decay']:5.3f} | "
                f"{r['ann3%']:5.2f}% | {r['dd3%']:5.2f}% | {r['calmar3x']:4.2f} | "
                f"{r['turn_yr']:5.1f}x | {r['avg_w%']:4.1f}% | {r['alpha_ann3%']:+6.2f}% | {r['dd_diff_samew%']:+6.2f}%"
            )
        log(sep)
        log("")

    # 表 1：2024–2026 纯盲测终考总表
    _print_table("表 1 · 2024–2026 黑箱盲测终考总表（纯现金 3x 成本）", "OOS_24_26")

    # 表 2：2024 / 2025 / 2026 逐年拆分（重点 2026 震荡年）
    log("【表 2 · 2024 / 2025 / 2026 逐年盲测拆分（3x 成本）】")
    hdr2 = (
        f"{'定位':<10s} | {'模型名称':<25s} | "
        f"{'24_Sh':>5s} {'24_Ann':>6s} {'24_DD':>5s} | "
        f"{'25_Sh':>5s} {'25_Ann':>6s} {'25_DD':>5s} | "
        f"{'26_Sh':>5s} {'26_Ann':>6s} {'26_DD':>5s} {'26_Trn':>6s} {'26_AvgW':>6s} {'26_α3x':>7s}"
    )
    sep2 = "-" * len(hdr2)
    log(sep2)
    log(hdr2)
    log(sep2)
    for nm, role, _ in roster:
        r24, r25, r26 = stats["Y2024"][nm], stats["Y2025"][nm], stats["Y2026"][nm]
        log(
            f"{role:<10s} | {nm:<25s} | "
            f"{r24['sh3x']:5.2f} {r24['ann3%']:5.1f}% {r24['dd3%']:4.1f}% | "
            f"{r25['sh3x']:5.2f} {r25['ann3%']:5.1f}% {r25['dd3%']:4.1f}% | "
            f"{r26['sh3x']:5.2f} {r26['ann3%']:5.1f}% {r26['dd3%']:4.1f}% {r26['turn_yr']:5.1f}x {r26['avg_w%']:5.1f}% {r26['alpha_ann3%']:+6.2f}%"
        )
    log(sep2)
    log("")

    # 表 3：2014–2026 13 年全周期总表 + 样本外保持率
    _print_table("表 3 · 2014–2026 13年全周期纯现金汇总", "FULL_14_26")

    log("【表 4 · 样本内 (2014–2023) vs 纯盲测 (2024–2026) 夏普与同仓 Alpha 保持度】")
    log(f"{'模型名称':<25s} | {'IS_Sh3x':>7s} | {'OOS_Sh3x':>8s} | {'保持率':>7s} | {'IS_α3x':>7s} | {'OOS_α3x':>8s} | {'2026_Sh3x':>9s} | {'2026_DD3x':>9s}")
    log("-" * 102)
    for nm, _, _ in roster:
        ris, roos, r26 = stats["IS_14_23"][nm], stats["OOS_24_26"][nm], stats["Y2026"][nm]
        ratio = (roos["sh3x"] / ris["sh3x"] * 100.0) if abs(ris["sh3x"]) > 1e-4 else 0.0
        log(
            f"{nm:<25s} | {ris['sh3x']:7.3f} | {roos['sh3x']:8.3f} | {ratio:6.1f}% | "
            f"{ris['alpha_ann3%']:+6.2f}% | {roos['alpha_ann3%']:+7.2f}% | {r26['sh3x']:9.3f} | {r26['dd3%']:8.2f}%"
        )
    log("")

    # ------------------------------------------------------------------
    # 3. 2026 关键震荡/急跌月份逐月拆解（直观核对红框追涨打脸 vs 底部冰点）
    # ------------------------------------------------------------------
    log("【表 5 · 2026 逐月仓位与 3x 收益拆解（肉眼核对高位追涨打脸与冰点对冲）】")
    log(f"{'月份':<7s} | {'全A月涨':>7s} | {'上证月涨':>7s} | {'HMM硬切(仓/收)':>15s} | {'选手1_LIN双腿(仓/收/冰)':>23s} | {'选手2_SAT双腿(仓/收/冰)':>23s} | {'HMM连续+冰(仓/收)':>17s}")
    log("-" * 116)
    m26 = day.loc[(day.index >= "2026-01-01") & (day.index <= valid_eval_max)].copy()
    m26["ym"] = m26.index.str.slice(0, 7)
    idx_col = "idx_000001" if "idx_000001" in day.columns else ("sh_close" if "sh_close" in day.columns else None)

    def _m_ret(ws: pd.Series, sub_idx: pd.Index) -> tuple[float, float]:
        w_sub = ws.reindex(sub_idx).clip(0.0, 1.0).fillna(0.0)
        # 保留跨月首日换手
        w_full = ws.clip(0.0, 1.0).fillna(0.0)
        t_sub = w_full.diff().abs().reindex(sub_idx).fillna(0.0)
        r = w_sub * day.loc[sub_idx, "r_eq_t2"] - t_sub * 0.003
        tot = (float((1.0 + r).prod()) - 1.0) * 100.0
        return float(w_sub.mean() * 100.0), tot

    for ym, grp in m26.groupby("ym"):
        si = grp.index
        ew_m = (float((1.0 + grp["r_eq_t2"]).prod()) - 1.0) * 100.0
        if idx_col:
            s_idx = day[idx_col].pct_change().shift(-2).reindex(si).fillna(0.0)
            sh_m = (float((1.0 + s_idx).prod()) - 1.0) * 100.0
        else:
            sh_m = 0.0
        h_w, h_r = _m_ret(w_hmm_bin, si)
        l_w, l_r = _m_ret(w_b3_lin, si)
        s_w, s_r = _m_ret(w_b3_sat, si)
        hc_w, hc_r = _m_ret(w_hmm_cont_rev, si)
        rev_avg = float(w_rev20.reindex(si).fillna(0.0).mean() * 30.0)
        log(
            f"{ym:<7s} | {ew_m:+6.2f}% | {sh_m:+6.2f}% | "
            f"{h_w:4.0f}%/{h_r:+6.2f}%   | "
            f"{l_w:4.0f}%/{l_r:+6.2f}% (冰{rev_avg:2.0f}%)   | "
            f"{s_w:4.0f}%/{s_r:+6.2f}% (冰{rev_avg:2.0f}%)   | "
            f"{hc_w:4.0f}%/{hc_r:+6.2f}%"
        )
    log("")
    log(f"总耗时: {time.time() - t0:.1f}s")

    # 保存纯文本终考报告
    rep_path = OUT_DIR / "step11_blind_unseal_2024_2026.txt"
    rep_path.write_text("\n".join(lines), encoding="utf-8")

    # ------------------------------------------------------------------
    # 4. 导出 JSON（含 2024–2026 净值曲线 + 2025-11~2026-12 逐日 K线/价格与三轨拆解仓位）
    # ------------------------------------------------------------------
    def _strip(d: dict) -> dict:
        return {k: v for k, v in d.items() if k != "nav3_series"}

    oos_idx = stats["OOS_24_26"]["B0_BH_EW"]["nav3_series"].index
    oos_dates = [str(d) for d in oos_idx]
    oos_nav = {}
    for nm, _, _ in roster:
        s = stats["OOS_24_26"][nm]["nav3_series"].reindex(oos_idx).ffill().bfill()
        oos_nav[nm] = [round(float(v), 4) for v in s.to_numpy()]

    # 2025-11-01 ~ 最新（用于 2026 实战复核图，逐日完整不抽稀）
    k_df = day.loc[day.index >= "2025-11-01"].copy()
    k_dates = [str(d) for d in k_df.index]
    sh_series = k_df[idx_col] if idx_col else k_df["ew_close"]

    k_payload = {
        "dates": k_dates,
        "ew_close": [round(float(v), 2) for v in k_df["ew_close"].to_numpy()],
        "ew_ma20": [round(float(v), 2) if np.isfinite(v) else None for v in k_df["ew_ma20"].to_numpy()],
        "ew_ma60": [round(float(v), 2) if np.isfinite(v) else None for v in k_df["ew_ma60"].to_numpy()],
        "sh_close": [round(float(v), 2) if np.isfinite(v) else None for v in sh_series.to_numpy()],
        "breadth20": [round(float(v), 1) if np.isfinite(v) else None for v in k_df["breadth20"].to_numpy()],
        "dvol_ewma_8": [round(float(v), 1) if np.isfinite(v) else None for v in k_df["dvol_ewma_8"].to_numpy()],
        "hmm_bin": [round(float(v), 3) if np.isfinite(v) else 0.0 for v in w_hmm_bin.reindex(k_df.index).to_numpy()],
        "hmm_cont": [round(float(v), 3) if np.isfinite(v) else 0.0 for v in w_hmm_cont.reindex(k_df.index).to_numpy()],
        "lin_trend": [round(float(v * 0.7), 3) if np.isfinite(v) else 0.0 for v in w_b1_lin.reindex(k_df.index).to_numpy()],
        "sat_trend": [round(float(v * 0.7), 3) if np.isfinite(v) else 0.0 for v in w_b1_sat.reindex(k_df.index).to_numpy()],
        "rev_leg": [round(float(v * 0.3), 3) if np.isfinite(v) else 0.0 for v in w_rev20.reindex(k_df.index).to_numpy()],
        "lin_tot": [round(float(v), 3) if np.isfinite(v) else 0.0 for v in w_b3_lin.reindex(k_df.index).to_numpy()],
        "sat_tot": [round(float(v), 3) if np.isfinite(v) else 0.0 for v in w_b3_sat.reindex(k_df.index).to_numpy()],
        "cjm3_tot": [round(float(v), 3) if np.isfinite(v) else 0.0 for v in w_b3_cjm3.reindex(k_df.index).to_numpy()],
    }

    summary_json = {
        "eval_max": valid_eval_max,
        "roster": [{"name": nm, "role": role} for nm, role, _ in roster],
        "stats": {pk: {nm: _strip(stats[pk][nm]) for nm, _, _ in roster} for pk in periods},
        "oos_dates": oos_dates,
        "oos_nav": oos_nav,
        "k2026": k_payload,
    }
    json_path = OUT_DIR / "step11_blind_unseal_2024_2026.json"
    json_path.write_text(json.dumps(summary_json, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[SAVED] {rep_path}")
    print(f"[SAVED] {json_path}")


if __name__ == "__main__":
    main()
