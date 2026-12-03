# -*- coding: utf-8 -*-
"""Regime V3.2 · Step 10.5：最后一轮样本内定型公平对决（严格锁死 2010–2023，2024–2026 严密封存）。

四项精确补测（零看 2024–2026）：
1. 统一切换为严格因果扩展窗标准化 expZ（min_periods=500，缩尾 [-3, 3]），覆盖 B1 / CJM-2 / CJM-3；
2. 给 B1 补上同换手平滑（EMA(10)），对比缓饱和 c=2.5、主先验 c=1.5、以及无高位衰减的纯正动量线性截断；
3. 同口径加入老 Regime 3.1（C_HMM4_ROLL5Y_EWMA8_M，不带 HIGH_OVEREXTENDED 补丁）作历史参照；
4. 增补“同均仓静态 B&H（w_bar × ew_r1）”超额年化（Alpha_Ann3x%）与回撤差值（ΔDD_sameW%）列。

预注册晋级铁律（跑完即定稿，绝不再调参）：
- 最多只挑 2 名决赛选手进入 Step 11 一次性黑箱解封：
  1) 极简连续公式派代表（B1_expZ_EMA10 + Rev20 最稳健档）
  2) 状态机派代表（CJM2_expZ_WF + Rev20 与 CJM3_expZ_WF + Rev20 中 3x 夏普与回撤综合更优者）
  外加老 Regime 3.1 作为历史参照。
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
    VAULT_CUTOFF,
    EVAL_START,
    EVAL_END,
    ERAS,
    run_causal_jump_model,
    build_left_panic_leg,
    build_wf_auto_lambda,
)
from step8_regime31_upgrades_audit import run_hmm_refit  # noqa: E402


# ==============================================================================
# 1. 严格黑箱封存数据加载（expZ 至少满 500 日起算）
# ==============================================================================
def load_locked_expz_data() -> pd.DataFrame:
    raw = pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet")
    raw.index = raw.index.astype(str)
    # 物理封存 2024–2026：第一行即截断
    day = raw.loc[raw.index <= VAULT_CUTOFF].copy()
    assert day.index.max() <= VAULT_CUTOFF, "黑箱违规！"
    assert not any(d >= "2024-01-01" for d in day.index), "黑箱违规！"

    # 因果 EWMA(halflife=8) 下行年化波动率（%）
    neg_r = np.minimum(day["ew_r1"].fillna(0.0), 0.0)
    dvol = np.sqrt((neg_r ** 2).ewm(halflife=8, min_periods=10, adjust=False).mean()) * np.sqrt(242.0) * 100.0
    day["dvol_ewma_8"] = dvol.clip(lower=1.0)

    # 因果扩展窗中位数目标波动率（满 500 日起算）
    day["sigma_target_causal"] = day["dvol_ewma_8"].expanding(min_periods=500).median()
    day["vol_scale"] = (day["sigma_target_causal"] / day["dvol_ewma_8"]).clip(0.0, 1.0)

    # 3 维正交特征：统一改用严格因果扩展窗 Z-score（min_periods=500，缩尾 [-3, 3]）
    raw_x1 = day["ew_mom20"] / day["dvol_ewma_8"]
    raw_x2 = np.log(day["dvol_ewma_8"])
    raw_x3 = day["breadth20"]

    for name, s in [("x1_exp", raw_x1), ("x2_exp", raw_x2), ("x3_exp", raw_x3)]:
        mu = s.expanding(min_periods=500).mean()
        sd = s.expanding(min_periods=500).std().clip(lower=1e-6)
        day[name] = ((s - mu) / sd).clip(-3.0, 3.0)

    # 严格截断后计算 T -> T+2 收益
    day["r_eq_t2"] = day["ew_r1"].shift(-2)
    return day


# ==============================================================================
# 2. 基线 1（expZ 缓饱和 / 线性截断 + EMA 平滑）
# ==============================================================================
def build_b1_expz(day: pd.DataFrame, mode: str = "sat", param: float = 2.5, ema_span: int = 10) -> pd.Series:
    z = 0.5 * (day["x1_exp"] + day["x3_exp"])
    if mode == "sat":
        peak = param * np.exp(-0.5)
        raw_w = (z * np.exp(-(z ** 2) / (2.0 * (param ** 2)))) / peak
        w = raw_w.clip(0.0, 1.0) * day["vol_scale"]
    elif mode == "lin":
        # 无高位衰减的纯正动量线性截断：z / scale 截断至 [0, 1]，乘以波动率目标缩放
        w = (z / param).clip(0.0, 1.0) * day["vol_scale"]
    else:
        raise ValueError(mode)
    if ema_span > 1:
        w = w.ewm(span=ema_span, adjust=False).mean()
    return w


# ==============================================================================
# 3. 含“同均仓静态 B&H 超额”的纯现金评估器
# ==============================================================================
def eval_pure_cash_with_samew(
    day: pd.DataFrame,
    w_raw: pd.Series,
    lo: str = EVAL_START,
    hi: str = EVAL_END,
    cost_1x: float = 0.001,
) -> dict:
    m = (day.index >= lo) & (day.index <= hi) & w_raw.notna() & day["r_eq_t2"].notna()
    w = w_raw.loc[m].clip(0.0, 1.0)
    r_eq = day.loc[w.index, "r_eq_t2"]
    turn = w.diff().abs().fillna(0.0)
    gross = w * r_eq
    w_bar = float(w.mean())

    def _stats(r: pd.Series) -> dict:
        if len(r) < 10:
            return {"ann": 0.0, "dd": 0.0, "sh": 0.0, "calmar": 0.0}
        nav = (1.0 + r).cumprod()
        yrs = len(r) / 242.0
        ann = (float(nav.iloc[-1]) ** (1.0 / yrs) - 1.0) * 100.0
        dd = -float((nav / nav.cummax() - 1.0).min()) * 100.0
        sd = float(r.std())
        sh = float(r.mean()) / sd * np.sqrt(242.0) if sd > 1e-12 else 0.0
        calmar = ann / dd if dd > 1e-6 else 0.0
        return {"ann": ann, "dd": dd, "sh": sh, "calmar": calmar}

    r1 = gross - turn * cost_1x
    r3 = gross - turn * (cost_1x * 3.0)
    r_samew = w_bar * r_eq  # 静态同均仓基准（零换手、零成本、其余配零息现金）

    s1 = _stats(r1)
    s3 = _stats(r3)
    ssw = _stats(r_samew)

    era_sh3 = {}
    for ename, elo, ehi in ERAS:
        em = (w.index >= elo) & (w.index <= ehi)
        era_sh3[ename] = _stats(r3.loc[em])["sh"]

    yrs_tot = len(w) / 242.0
    nav3 = (1.0 + r3).cumprod()
    return {
        "n_days": int(len(w)),
        "ann1%": s1["ann"],
        "sh1x": s1["sh"],
        "ann3%": s3["ann"],
        "dd3%": s3["dd"],
        "sh3x": s3["sh"],
        "calmar3x": s3["calmar"],
        "decay": s1["sh"] - s3["sh"],
        "turn_yr": float(turn.sum() / yrs_tot),
        "avg_w%": w_bar * 100.0,
        "samew_ann%": ssw["ann"],
        "samew_dd%": ssw["dd"],
        "alpha_ann3%": s3["ann"] - ssw["ann"],
        "alpha_ann1%": s1["ann"] - ssw["ann"],
        "dd_diff_samew%": s3["dd"] - ssw["dd"],  # 负数=回撤比静态同均仓更小（更好）
        "era_sh3": era_sh3,
        "nav3_series": nav3,
    }


def main() -> None:
    t0 = time.time()
    day = load_locked_expz_data()
    lines: list[str] = []

    def log(s: str = "") -> None:
        print(s, flush=True)
        lines.append(s)

    first_valid_expz = day.index[day[["x1_exp", "x2_exp", "x3_exp"]].notna().all(axis=1)].min()
    log("=" * 124)
    log("Regime V3.2 · Step 10.5：expZ 统一尺度 + B1 同换手平滑 + 老 HMM3.1 对照 + 同均仓超额（严锁 <= 2023-12-31）")
    log("=" * 124)
    log(f"数据区间: {day.index.min()} ~ {day.index.max()} (共 {len(day)} 日) | expZ(>=500d) 有效起点: {first_valid_expz} | 黑箱锁死: PASS")
    log("口径: 全A等权 ew_r1 + 零收益现金 | T收盘 -> T+2 结算 | 1x=单边10bp / 3x=单边30bp | 评估区间: 2014-01-01 ~ 2023-12-31")
    log("")

    weights: dict[str, pd.Series] = {}
    res: dict[str, dict] = {}

    # ------------------------------------------------------------------
    # 0. 傻瓜对照组 B0
    # ------------------------------------------------------------------
    weights["B0_BH_EW"] = pd.Series(1.0, index=day.index)
    weights["B0_VOLTGT"] = day["vol_scale"]
    weights["B0_MA60_VOLTGT"] = (day["ew_close"] > day["ew_ma60"]).astype(float) * day["vol_scale"]

    # ------------------------------------------------------------------
    # 1. 老 Regime 3.1（C_HMM4_ROLL5Y_EWMA8_M，严格不含 HIGH_OVEREXTENDED 补丁）
    # ------------------------------------------------------------------
    t_h = time.time()
    prob_hmm, meta_hmm = run_hmm_refit(day, freq="M", window_days=1210, warm=True)
    log(f"[progress] 老 Regime 3.1 (C_HMM4_ROLL5Y_EWMA8_M, 无补丁) 拟合完成 in {time.time()-t_h:.1f}s | refits={meta_hmm['n_refits']}, sanity_fails={meta_hmm['sanity_fails']}")
    w_hmm_bin = (prob_hmm["conf2"] == "THRUST_BULL").astype(float)
    w_hmm_bin[prob_hmm["conf2"].isna()] = np.nan
    w_hmm_cont = prob_hmm["p_THRUST_BULL"].astype(float)
    weights["OLD_HMM31_BULL_CONF2"] = w_hmm_bin
    weights["OLD_HMM31_CONT_PBULL"] = w_hmm_cont

    # ------------------------------------------------------------------
    # 2. 基线 1（expZ：缓饱和 c=2.5 / 主先验 c=1.5 / 纯线性截断 + EMA(10) 平滑）
    # ------------------------------------------------------------------
    weights["B1_SAT_c1.5_expZ_raw"] = build_b1_expz(day, "sat", 1.5, ema_span=1)
    weights["B1_SAT_c1.5_expZ_E10"] = build_b1_expz(day, "sat", 1.5, ema_span=10)
    weights["B1_SAT_c2.5_expZ_raw"] = build_b1_expz(day, "sat", 2.5, ema_span=1)
    weights["B1_SAT_c2.5_expZ_E10"] = build_b1_expz(day, "sat", 2.5, ema_span=10)
    weights["B1_LIN_s1.5_expZ_E10"] = build_b1_expz(day, "lin", 1.5, ema_span=10)
    weights["B1_LIN_s2.0_expZ_E10"] = build_b1_expz(day, "lin", 2.0, ema_span=10)

    # B1_expZ + EMA10 参数平原（c ∈ {1.0, 1.5, 2.0, 2.5, 3.0} + EMA span 平原 {5, 10, 15}）
    c_grid = [1.0, 1.5, 2.0, 2.5, 3.0]
    b1_c_plateau = {c: eval_pure_cash_with_samew(day, build_b1_expz(day, "sat", c, ema_span=10)) for c in c_grid}
    ema_grid = [1, 5, 10, 15, 20]
    b1_ema_plateau = {sp: eval_pure_cash_with_samew(day, build_b1_expz(day, "sat", 2.5, ema_span=sp)) for sp in ema_grid}
    b1_lin_ema_plateau = {sp: eval_pure_cash_with_samew(day, build_b1_expz(day, "lin", 2.0, ema_span=sp)) for sp in ema_grid}

    # ------------------------------------------------------------------
    # 3. 基线 2：CJM-2 / CJM-3 全部改用 expZ（min_train=250 使 2012-09 起即有 OOS 供 2014H1 选 λ）
    # ------------------------------------------------------------------
    # 注意：run_causal_jump_model 内置 min_train=360，在 expZ(min_periods=500 -> 2011-08) 后 360 日约为 2013-02，
    # 到 2014-01-01 有约 220 个交易日（> 200 日门槛），可直接严格运行半年扩展窗 Walk-Forward 选 λ！
    lam_grid = [5.0, 10.0, 20.0, 50.0, 100.0]
    cjm2_w, cjm2_res, cjm2_meta = {}, {}, {}
    cjm3_w, cjm3_res, cjm3_meta = {}, {}, {}
    for lam in lam_grid:
        t_l = time.time()
        w2, m2 = run_causal_jump_model(day, K=2, lam=lam, mode="cjm", refit_freq="M", feat_cols=("x1_exp", "x2_exp", "x3_exp"), min_train=250)
        cjm2_w[lam], cjm2_res[lam], cjm2_meta[lam] = w2, eval_pure_cash_with_samew(day, w2), m2

        w3, m3 = run_causal_jump_model(day, K=3, lam=lam, mode="cjm", refit_freq="M", feat_cols=("x1_exp", "x2_exp", "x3_exp"), min_train=250)
        cjm3_w[lam], cjm3_res[lam], cjm3_meta[lam] = w3, eval_pure_cash_with_samew(day, w3), m3
        log(f"[progress] expZ lam={lam:5.1f} done in {time.time()-t_l:.1f}s (CJM2 sh3={cjm2_res[lam]['sh3x']:.3f}, CJM3 sh3={cjm3_res[lam]['sh3x']:.3f})")

    w_cjm2_wf, log_cjm2_wf = build_wf_auto_lambda(day, cjm2_w)
    w_cjm3_wf, log_cjm3_wf = build_wf_auto_lambda(day, cjm3_w)
    weights["B2_CJM2_expZ_WF"] = w_cjm2_wf
    weights["B2_CJM3_expZ_WF"] = w_cjm3_wf

    # ------------------------------------------------------------------
    # 4. 基线 3：固定先验 0.7 × 主趋势腿 + 0.3 × 独立左侧深冰点 20 日腿
    # ------------------------------------------------------------------
    w_rev20 = build_left_panic_leg(day, thresh=15.0, hold_days=20, mode="non_extend")
    weights["REV_ONLY_b15_H20"] = w_rev20

    dual_specs = [
        ("B3_B1_SAT2.5_E10+Rev20", weights["B1_SAT_c2.5_expZ_E10"]),
        ("B3_B1_SAT1.5_E10+Rev20", weights["B1_SAT_c1.5_expZ_E10"]),
        ("B3_B1_LIN2.0_E10+Rev20", weights["B1_LIN_s2.0_expZ_E10"]),
        ("B3_B1_LIN1.5_E10+Rev20", weights["B1_LIN_s1.5_expZ_E10"]),
        ("B3_CJM2_expZ_WF+Rev20", weights["B2_CJM2_expZ_WF"]),
        ("B3_CJM3_expZ_WF+Rev20", weights["B2_CJM3_expZ_WF"]),
        ("OLD_HMM31_CONT+Rev20", weights["OLD_HMM31_CONT_PBULL"]),
    ]
    for nm, wt in dual_specs:
        weights[nm] = (0.7 * wt + 0.3 * w_rev20).clip(0.0, 1.0)

    for nm, w in weights.items():
        res[nm] = eval_pure_cash_with_samew(day, w)

    # ------------------------------------------------------------------
    # 5. 输出完整主对照表（含同均仓静态 B&H 超额列）
    # ------------------------------------------------------------------
    bh_eras = res["B0_BH_EW"]["era_sh3"]

    def _row(nm: str, r: dict) -> str:
        wins = sum(1 for e, _, _ in ERAS if r["era_sh3"][e] > bh_eras[e])
        return (
            f"{nm:<24s} | {r['sh1x']:5.3f} | {r['sh3x']:5.3f} | {r['decay']:5.3f} | "
            f"{r['ann3%']:5.2f}% | {r['dd3%']:5.2f}% | {r['calmar3x']:4.2f} | "
            f"{r['turn_yr']:5.1f}x | {r['avg_w%']:4.1f}% | "
            f"{r['alpha_ann3%']:+6.2f}% | {r['dd_diff_samew%']:+6.2f}% | "
            f"{r['era_sh3']['14-15']:5.2f} {r['era_sh3']['16-18']:5.2f} "
            f"{r['era_sh3']['19-21']:5.2f} {r['era_sh3']['22-23']:5.2f} ({wins}/4)"
        )

    hdr = (
        f"{'模型名称':<24s} | {'Sh1x':>5s} | {'Sh3x':>5s} | {'Decay':>5s} | "
        f"{'Ann3x':>6s} | {'DD3x':>6s} | {'Calm':>4s} | "
        f"{'Turn':>6s} | {'AvgW':>5s} | {'同仓α3x':>7s} | {'同仓ΔDD':>7s} | "
        f"{'14-15':>5s} {'16-18':>5s} {'19-21':>5s} {'22-23':>5s} (胜BH)"
    )
    sep = "-" * len(hdr)

    log("")
    log("【表 1】Step 10.5 · 2014–2023 纯现金公平对决总表（统一 expZ，含老 HMM3.1 与同均仓静态超额）")
    log("说明：同仓α3x = 策略3x年化 - (均仓×全A)静态年化；同仓ΔDD = 策略3x回撤 - (均仓×全A)静态回撤（负值越大保护越强）")
    log(sep)
    log(hdr)
    log(sep)
    order_all = [
        "B0_BH_EW",
        "B0_VOLTGT",
        "B0_MA60_VOLTGT",
        "OLD_HMM31_BULL_CONF2",
        "OLD_HMM31_CONT_PBULL",
        "OLD_HMM31_CONT+Rev20",
        "B1_SAT_c1.5_expZ_raw",
        "B1_SAT_c1.5_expZ_E10",
        "B1_SAT_c2.5_expZ_raw",
        "B1_SAT_c2.5_expZ_E10",
        "B1_LIN_s1.5_expZ_E10",
        "B1_LIN_s2.0_expZ_E10",
        "B2_CJM2_expZ_WF",
        "B2_CJM3_expZ_WF",
        "REV_ONLY_b15_H20",
        "B3_B1_SAT1.5_E10+Rev20",
        "B3_B1_SAT2.5_E10+Rev20",
        "B3_B1_LIN1.5_E10+Rev20",
        "B3_B1_LIN2.0_E10+Rev20",
        "B3_CJM2_expZ_WF+Rev20",
        "B3_CJM3_expZ_WF+Rev20",
    ]
    for nm in order_all:
        log(_row(nm, res[nm]))
    log(sep)
    log("")

    # ------------------------------------------------------------------
    # 6. 参数平原对照（expZ 下的 B1 c/EMA 平原 与 CJM2/3 λ 平原）
    # ------------------------------------------------------------------
    def _print_plateau(title: str, grid_vals: list, rmap: dict, mmap: dict | None = None) -> None:
        log(f"【{title}】")
        log(f"{'参数':>8s} | {'Sh1x':>5s} | {'Sh3x':>5s} | {'Decay':>5s} | {'Ann3x':>6s} | {'DD3x':>6s} | {'Turn':>6s} | {'AvgW':>5s} | {'同仓α3x':>7s} | {'14-15':>5s} {'16-18':>5s} {'19-21':>5s} {'22-23':>5s} | 单调率")
        log("-" * 116)
        for v in grid_vals:
            r = rmap[v]
            mono = f"{mmap[v]['semantic_monotone_rate%']:5.1f}%" if mmap else "  N/A"
            log(
                f"{str(v):>8s} | {r['sh1x']:5.3f} | {r['sh3x']:5.3f} | {r['decay']:5.3f} | "
                f"{r['ann3%']:5.2f}% | {r['dd3%']:5.2f}% | {r['turn_yr']:5.1f}x | {r['avg_w%']:4.1f}% | "
                f"{r['alpha_ann3%']:+6.2f}% | "
                f"{r['era_sh3']['14-15']:5.2f} {r['era_sh3']['16-18']:5.2f} "
                f"{r['era_sh3']['19-21']:5.2f} {r['era_sh3']['22-23']:5.2f} | {mono}"
            )
        log("")

    _print_plateau("表 2A · B1_SAT_expZ + EMA(10) 饱和尺度 c 平原", c_grid, b1_c_plateau)
    _print_plateau("表 2B · B1_SAT(c=2.5)_expZ 平滑窗口 EMA span 平原", ema_grid, b1_ema_plateau)
    _print_plateau("表 2C · B1_LIN(s=2.0)_expZ 平滑窗口 EMA span 平原", ema_grid, b1_lin_ema_plateau)
    _print_plateau("表 2D · CJM-2 态 (expZ) 跳跃惩罚 λ 平原", lam_grid, cjm2_res, cjm2_meta)
    _print_plateau("表 2E · CJM-3 态 (expZ) 跳跃惩罚 λ 平原", lam_grid, cjm3_res, cjm3_meta)

    log("【表 3】expZ 下半年扩展窗 Walk-Forward 自动选择 λ 轨迹")
    log("  CJM-2(expZ): " + ", ".join(f"{lb}:{int(lm)}" for lb, lm, _ in log_cjm2_wf))
    log("  CJM-3(expZ): " + ", ".join(f"{lb}:{int(lm)}" for lb, lm, _ in log_cjm3_wf))
    log("")

    # ------------------------------------------------------------------
    # 7. 预注册决赛选手自动对比（两派代表 vs 老 HMM 3.1）
    # ------------------------------------------------------------------
    log("【表 4】预注册规则自动推荐决赛名单（待您与顾问确认后直接开箱 2024–2026）")
    log("-" * 100)
    b1_cands = ["B3_B1_SAT1.5_E10+Rev20", "B3_B1_SAT2.5_E10+Rev20", "B3_B1_LIN1.5_E10+Rev20", "B3_B1_LIN2.0_E10+Rev20"]
    cjm_cands = ["B3_CJM2_expZ_WF+Rev20", "B3_CJM3_expZ_WF+Rev20"]
    best_b1 = max(b1_cands, key=lambda k: res[k]["sh3x"])
    best_cjm = max(cjm_cands, key=lambda k: res[k]["sh3x"])
    for tag, nm in [
        ("极简连续公式派代表", best_b1),
        ("状态机派代表      ", best_cjm),
        ("老体系参照(无补丁)", "OLD_HMM31_CONT_PBULL"),
        ("老体系参照(+冰点) ", "OLD_HMM31_CONT+Rev20"),
    ]:
        r = res[nm]
        log(
            f"  {tag}: {nm:<24s} | Sh3x={r['sh3x']:.3f} | Decay={r['decay']:.3f} | "
            f"Ann3x={r['ann3%']:.2f}% (同仓α={r['alpha_ann3%']:+.2f}%) | DD3x={r['dd3%']:.2f}% (同仓ΔDD={r['dd_diff_samew%']:+.2f}%) | "
            f"Calmar={r['calmar3x']:.2f} | Turn={r['turn_yr']:.1f}x"
        )
    log(f"总耗时: {time.time() - t0:.1f}s | 2024–2026 黑箱状态: 严密封存（0 触碰）")

    rep_path = OUT_DIR / "step10_5_expz_fair_showdown_2014_2023.txt"
    rep_path.write_text("\n".join(lines), encoding="utf-8")

    # 保存摘要 JSON（严格不含 nav 以外的 2024+ 数据）
    def _strip(d: dict) -> dict:
        return {k: v for k, v in d.items() if k != "nav3_series"}

    json_path = OUT_DIR / "step10_5_expz_fair_showdown_2014_2023.json"
    json_path.write_text(
        json.dumps(
            {
                "vault_cutoff": VAULT_CUTOFF,
                "eval_range": [EVAL_START, EVAL_END],
                "main_table": {k: _strip(res[k]) for k in order_all},
                "wf_lambda_log": {"cjm2_expz": log_cjm2_wf, "cjm3_expz": log_cjm3_wf},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n[SAVED] {rep_path}")
    print(f"[SAVED] {json_path}")


if __name__ == "__main__":
    main()
