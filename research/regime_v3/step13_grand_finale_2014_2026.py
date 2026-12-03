# -*- coding: utf-8 -*-
"""Regime V3.2 · Step 13：全系统终极大结局一次性开箱（2024–2026 纯盲测 + 2014–2026 13年全景 + 三腿归因）。

严守封板铁律：
1. 唯一冠军架构 100% 冻结自 Step 11 & Step 12.5，零改动、零调参、零事后补丁：
   - 腿 1（全A慢趋势）：w_trend = EMA10(clip(0.5*(x1_exp + x3_exp)/1.5, 0, 1) * vol_scale)
   - 腿 2（全A深冰点）：w_rev20 = (breadth20 <= 15%) 固定持有 20 日无条件退出
   - 主地基合并：w_beta = clip(0.7 * w_trend + 0.3 * w_rev20, 0, 1)
   - 腿 3（L3_STATIC_RP3）：1 - w_beta 按月度 90日波动率倒数分配给【国债 / 黄金 / 红利】+ 5%死区 + 零杠杆封顶（零均线开关）
2. 所有因果特征与波动率从 2009–2026 逐日严格前向滚动，绝无未来函数。
3. 真实 3x 费率口径：主地基股票单边 30bp / 境内 ETF（国债·黄金·红利）单边 15bp；1x 为 10bp / 5bp。
4. 同步保留对照行：B0_BH_EW / L3_ONLY_STATIC_RP3 / BASE_ONLY / BASE+L3_TREND_RP3(淘汰注脚) / OLD_HMM31_BULL_BOND(有偏历史参照)。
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
    OUT_DIR,
    build_left_panic_leg,
)
from step10_5_expz_fair_showdown_2014_2023 import build_b1_expz  # noqa: E402
from step11_blind_unseal_2024_2026 import load_full_causal_data  # noqa: E402
from step12_idle_alpha_dual_track_2014_2023 import calc_metrics  # noqa: E402
from step12_5_leg3_allweather_2014_2023 import (  # noqa: E402
    ASSETS_4,
    COL_MAP,
    COST_1X,
    COST_3X,
    build_internal_leg3_weights,
    apply_deadband_and_cap,
    eval_system,
)
from step8_regime31_upgrades_audit import run_hmm_refit  # noqa: E402


def prepare_full_system_data() -> pd.DataFrame:
    day = load_full_causal_data()

    # 已封版主地基（完全冻结）
    w_trend = build_b1_expz(day, mode="lin", param=1.5, ema_span=10)
    w_rev20 = build_left_panic_leg(day, thresh=15.0, hold_days=20, mode="non_extend")
    day["w_leg1_trend"] = (0.7 * w_trend).clip(0.0, 1.0)
    day["w_leg2_rev"] = (0.3 * w_rev20).clip(0.0, 1.0)
    day["w_beta"] = (day["w_leg1_trend"] + day["w_leg2_rev"]).clip(0.0, 1.0)
    day["calm_gate"] = day["vol_scale"] * (day["x2_exp"] < 1.0).astype(float)

    # 跨资产 ETF 因果特征（严格前向，无未来函数）
    for k, col in COL_MAP.items():
        r = day[col]
        nav = (1.0 + r.fillna(0.0)).cumprod().where(r.notna())
        day[f"nav_{k}"] = nav
        day[f"r_{k}_t2"] = r.shift(-2)
        vol90 = (r.rolling(90, min_periods=45).std() * np.sqrt(242.0) * 100.0).clip(lower=1.0)
        day[f"vol90_{k}"] = vol90
        ma200 = nav.rolling(200, min_periods=100).mean()
        day[f"above_ma200_{k}"] = (nav > ma200).astype(float).where(ma200.notna(), 0.0)

    return day


def calc_leg_attribution(
    day: pd.DataFrame,
    w_l1: pd.Series,
    w_l2: pd.Series,
    w_l3: pd.DataFrame,
    sub_idx: pd.Index,
) -> dict:
    """精确拆解三条腿（及腿 3 内部债/金/红）在给定区间 sub_idx 内的 3x 净收益贡献（单利累计%与几何年化贡献%）。"""
    yrs = len(sub_idx) / 242.0
    r_eq = day["r_eq_t2"].fillna(0.0)

    # 注意：腿 1 与腿 2 合并为 w_beta 后实际换手 <= 两者换手之和（有内部对冲），按精确组合换手扣费，
    # 同时单独给出每条腿的毛/净归因，保证各腿之和精确等于总组合算术净收益！
    wb = (w_l1 + w_l2).clip(0.0, 1.0)
    # 若两者之和偶发 >1（实际 0.7+0.3 <= 1.0 永不超 1），按比例归一
    wb_turn = wb.diff().abs().fillna(0.0)
    l1_turn = w_l1.diff().abs().fillna(0.0)
    l2_turn = w_l2.diff().abs().fillna(0.0)
    # 把主地基实际交易成本按两腿各自换手占比精确分摊（保证 net_l1 + net_l2 === net_beta！）
    t_sum = (l1_turn + l2_turn).replace(0.0, np.nan)
    c_beta = wb_turn * 0.003
    c_l1 = (c_beta * (l1_turn / t_sum)).fillna(0.0)
    c_l2 = (c_beta * (l2_turn / t_sum)).fillna(0.0)

    r_l1 = (w_l1 * r_eq - c_l1).reindex(sub_idx)
    r_l2 = (w_l2 * r_eq - c_l2).reindex(sub_idx)

    r_l3_parts = {}
    for k in ("bond", "gold", "div"):
        wk = w_l3[k].fillna(0.0)
        tk = wk.diff().abs().fillna(0.0)
        r_l3_parts[k] = (wk * day[f"r_{k}_t2"].fillna(0.0) - tk * COST_3X[k]).reindex(sub_idx)

    r_l3_tot = r_l3_parts["bond"] + r_l3_parts["gold"] + r_l3_parts["div"]
    r_tot = r_l1 + r_l2 + r_l3_tot

    def _pack(s: pd.Series, w_s: pd.Series) -> dict:
        # 归因同时给累计复利独立收益 & 加性算术年化贡献（各腿算术年化严格相加 = 总算术年化）
        cum_comp = (float((1.0 + s).prod()) - 1.0) * 100.0
        arith_sum = float(s.sum()) * 100.0
        arith_ann = arith_sum / yrs if yrs > 0 else 0.0
        avg_w = float(w_s.reindex(sub_idx).mean() * 100.0)
        return {"cum%": cum_comp, "arith_sum%": arith_sum, "ann_contrib%": arith_ann, "avg_w%": avg_w}

    return {
        "years": yrs,
        "leg1_trend": _pack(r_l1, w_l1),
        "leg2_rev20": _pack(r_l2, w_l2),
        "leg3_total": _pack(r_l3_tot, w_l3[["bond", "gold", "div"]].sum(axis=1)),
        "leg3_bond": _pack(r_l3_parts["bond"], w_l3["bond"]),
        "leg3_gold": _pack(r_l3_parts["gold"], w_l3["gold"]),
        "leg3_div": _pack(r_l3_parts["div"], w_l3["div"]),
        "total": _pack(r_tot, wb + w_l3[["bond", "gold", "div"]].sum(axis=1)),
    }


def main() -> None:
    t0 = time.time()
    day = prepare_full_system_data()
    valid_max = str(day.index[day["r_eq_t2"].notna()].max())
    lines: list[str] = []

    def log(s: str = "") -> None:
        print(s, flush=True)
        lines.append(s)

    log("=" * 128)
    log("Regime V3.2 · Step 13：全系统终极大结局一次性开箱（2024–2026 纯盲测 + 2014–2026 13年全景）")
    log("=" * 128)
    log(f"数据区间: {day.index.min()} ~ {day.index.max()} | 有效 T+2 结算末日: {valid_max}")
    log("唯一冠军: BASE (B3_B1_LIN1.5_E10 + Rev20) + L3_STATIC_RP3 (国债/黄金/红利 90日逆波月配 + 5%死区，零开关)")
    log("真实3x费率: 股票单边30bp / 境内ETF(债·金·红)单边15bp | 所有参数100%冻结自 Step 11 & Step 12.5")
    log("")

    wb = day["w_beta"].clip(0.0, 1.0)
    zero_l3 = pd.DataFrame(0.0, index=day.index, columns=list(ASSETS_4))

    # 1) 唯一冠军：BASE + L3_STATIC_RP3
    u_rp3_st = build_internal_leg3_weights(day, "STATIC_RP3", vol_win=90, ma_win=200)
    w_champ_l3 = apply_deadband_and_cap(wb, u_rp3_st, deadband=0.05, monthly_force=True)

    # 2) 纯腿 3 静态风险平价满仓对照（零全A择时）
    w_l3_only = apply_deadband_and_cap(pd.Series(0.0, index=day.index), u_rp3_st, deadband=0.05, monthly_force=True)

    # 3) 淘汰注脚：BASE + L3_TREND_RP3
    u_rp3_tr = build_internal_leg3_weights(day, "TREND_RP3", vol_win=90, ma_win=200)
    w_trend_l3 = apply_deadband_and_cap(wb, u_rp3_tr, deadband=0.05, monthly_force=True)

    # 4) 有偏历史参照：老 Regime 3.1 BullOnly_Bond（无 Step 9 补丁）
    t_h = time.time()
    prob_hmm, meta_hmm = run_hmm_refit(day, freq="M", window_days=1210, warm=True)
    log(f"[progress] 老 Regime 3.1 (BullOnly_Bond, 无补丁) 拟合完成 in {time.time()-t_h:.1f}s | refits={meta_hmm['n_refits']}, sanity_fails={meta_hmm['sanity_fails']}")
    w_hmm_eq = (prob_hmm["conf2"] == "THRUST_BULL").astype(float)
    w_hmm_eq[prob_hmm["conf2"].isna()] = np.nan
    w_hmm_l3 = zero_l3.copy()
    w_hmm_l3["bond"] = (1.0 - w_hmm_eq).where(w_hmm_eq.notna() & day["etf_bond"].notna(), 0.0)

    # 参赛与对照清单：(key, role, w_eq, w_l3, include_base)
    models = [
        ("B0_BH_EW", "全A买并持有", pd.Series(1.0, index=day.index), zero_l3, True),
        ("L3_ONLY_STATIC_RP3", "纯腿3全天候", pd.Series(0.0, index=day.index), w_l3_only, False),
        ("BASE_ONLY", "主地基纯现金", wb, zero_l3, True),
        ("CHAMPION_BASE+RP3", "★唯一冠军系统", wb, w_champ_l3, True),
        ("NOTE_BASE+TREND_RP3", "淘汰注脚MA200", wb, w_trend_l3, True),
        ("OLD_HMM31_BULL_BOND", "有偏老3.1配债", w_hmm_eq, w_hmm_l3, True),
    ]

    periods = {
        "IS_14_23": ("2014-01-01", "2023-12-31"),
        "OOS_24_26": ("2024-01-01", valid_max),
        "Y2024": ("2024-01-01", "2024-12-31"),
        "Y2025": ("2025-01-01", "2025-12-31"),
        "Y2026": ("2026-01-01", valid_max),
        "POST15_16_26": ("2016-01-01", valid_max),
        "FULL_14_26": ("2014-01-01", valid_max),
    }

    res: dict[str, dict[str, dict]] = {pk: {} for pk in periods}
    for pk, (lo, hi) in periods.items():
        m = (day.index >= lo) & (day.index <= hi) & wb.notna() & day["r_eq_t2"].notna()
        idx_p = day.index[m]
        for key, _, we, wl, inc in models:
            res[pk][key] = eval_system(day, we, wl, idx_p, include_base=inc)

    # ------------------------------------------------------------------
    # 表 1：2024–2026 纯盲测终考总表 + 保持率
    # ------------------------------------------------------------------
    def _print_period_table(title: str, pk: str, show_ret: bool = False) -> None:
        lo, hi = periods[pk]
        n_d = len(day.index[(day.index >= lo) & (day.index <= hi) & wb.notna() & day["r_eq_t2"].notna()])
        log(f"【{title}】({lo} ~ {hi}, N={n_d}日)")
        extra = f" | {'保持率':>6s}" if show_ret else ""
        hdr = (
            f"{'定位':<12s} | {'模型名称':<20s} | {'Sh1x':>5s} | {'Sh3x':>5s} | {'Decay':>5s} | "
            f"{'年化3x':>6s} | {'DD3x':>6s} | {'Calm':>4s} | {'换手':>5s} | {'总均仓':>5s}{extra}"
        )
        sep = "-" * len(hdr)
        log(sep); log(hdr); log(sep)
        for key, role, _, _, _ in models:
            r = res[pk][key]
            ret_s = ""
            if show_ret:
                ris = res["IS_14_23"][key]["sh3x"]
                ratio = (r["sh3x"] / ris * 100.0) if abs(ris) > 1e-4 else 0.0
                ret_s = f" | {ratio:5.1f}%"
            log(
                f"{role:<12s} | {key:<20s} | {r['sh1x']:5.3f} | {r['sh3x']:5.3f} | {r['decay']:5.3f} | "
                f"{r['ann3%']:5.2f}% | {r['dd3%']:5.2f}% | {r['calmar']:4.2f} | {r['turn_yr']:4.1f}x | {r['avg_w%']:4.1f}%{ret_s}"
            )
        log(sep)
        log("")

    _print_period_table("表 1 · 2024–2026 全系统纯盲测终考总表（3x 真实成本）", "OOS_24_26", show_ret=True)

    # ------------------------------------------------------------------
    # 表 2：2024 / 2025 / 2026 逐年盲测拆分
    # ------------------------------------------------------------------
    log("【表 2 · 2024 / 2025 / 2026 逐年盲测表现拆分（3x 真实成本）】")
    hdr2 = (
        f"{'定位':<12s} | {'模型名称':<20s} | "
        f"{'24_Sh':>5s} {'24_Ann':>6s} {'24_DD':>5s} | "
        f"{'25_Sh':>5s} {'25_Ann':>6s} {'25_DD':>5s} | "
        f"{'26_Sh':>5s} {'26_Ann':>6s} {'26_DD':>5s} {'26_Trn':>6s}"
    )
    sep2 = "-" * len(hdr2)
    log(sep2); log(hdr2); log(sep2)
    for key, role, _, _, _ in models:
        r24, r25, r26 = res["Y2024"][key], res["Y2025"][key], res["Y2026"][key]
        log(
            f"{role:<12s} | {key:<20s} | "
            f"{r24['sh3x']:5.2f} {r24['ann3%']:5.1f}% {r24['dd3%']:4.1f}% | "
            f"{r25['sh3x']:5.2f} {r25['ann3%']:5.1f}% {r25['dd3%']:4.1f}% | "
            f"{r26['sh3x']:5.2f} {r26['ann3%']:5.1f}% {r26['dd3%']:4.1f}% {r26['turn_yr']:5.1f}x"
        )
    log(sep2)
    log("")

    # ------------------------------------------------------------------
    # 表 3：2014–2026 13 年全周期 & 2016–2026 近 11 年全景
    # ------------------------------------------------------------------
    _print_period_table("表 3A · 2014–2026 13年全周期总账（3x 真实成本）", "FULL_14_26", show_ret=False)
    _print_period_table("表 3B · 2016–2026 近11年全景（剔除 2015 股灾 1.0，3x 真实成本）", "POST15_16_26", show_ret=False)

    # ------------------------------------------------------------------
    # 表 4：冠军系统三条腿收益与回撤缓冲归因拆解
    # ------------------------------------------------------------------
    log("【表 4 · 唯一冠军系统（CHAMPION_BASE+RP3）三条腿收益归因拆解（3x 真实成本）】")
    log("说明：年化贡献% 为严格加性算术年化（腿1 + 腿2 + 腿3 === 组合总计）；累计% 为各腿独立复利累计")
    attr_periods = [
        ("2024–2026 纯盲测", "2024-01-01", valid_max),
        ("2026 震荡熊单年", "2026-01-01", valid_max),
        ("2014–2026 13年全期", "2014-01-01", valid_max),
    ]
    attr_json = {}
    for label, alo, ahi in attr_periods:
        am = (day.index >= alo) & (day.index <= ahi) & wb.notna() & day["r_eq_t2"].notna()
        aidx = day.index[am]
        att = calc_leg_attribution(day, day["w_leg1_trend"], day["w_leg2_rev"], w_champ_l3, aidx)
        attr_json[label] = att
        log(f"  >> {label} ({alo} ~ {ahi}, {att['years']:.2f}年):")
        log(f"     {'组成模块':<18s} | {'平均仓位':>7s} | {'年化贡献(加性)':>13s} | {'累计贡献(复利)':>13s}")
        log("     " + "-" * 62)
        for k_nm, k_key in [
            ("腿1·全A慢趋势", "leg1_trend"),
            ("腿2·全A深冰点20d", "leg2_rev20"),
            ("腿3·全天候底仓合计", "leg3_total"),
            ("  ├ 国债 ETF", "leg3_bond"),
            ("  ├ 黄金 ETF", "leg3_gold"),
            ("  └ 红利 ETF", "leg3_div"),
            ("总计(全系统3x净)", "total"),
        ]:
            it = att[k_key]
            log(f"     {k_nm:<18s} | {it['avg_w%']:6.1f}% | {it['ann_contrib%']:+12.2f}% | {it['cum%']:+12.2f}%")
        log("")

    # ------------------------------------------------------------------
    # 表 5：2014–2026 逐年完整战绩表（冠军 vs 全A B&H vs BASE_ONLY）
    # ------------------------------------------------------------------
    log("【表 5 · 2014–2026 逐年 13 年完整日历年成绩表（3x 真实成本）】")
    hdr5 = f"{'年份':<6s} | {'全A_BH(收/DD)':>15s} | {'BASE纯现金(收/DD)':>17s} | {'★冠军系统(收/DD/Sh)':>23s} | {'纯腿3(收/DD)':>15s} | {'阶段':<6s}"
    log("-" * len(hdr5)); log(hdr5); log("-" * len(hdr5))
    yearly_rows = []
    r_bh_all = res["FULL_14_26"]["B0_BH_EW"]["r3_series"]
    r_bs_all = res["FULL_14_26"]["BASE_ONLY"]["r3_series"]
    r_ch_all = res["FULL_14_26"]["CHAMPION_BASE+RP3"]["r3_series"]
    r_l3_all = res["FULL_14_26"]["L3_ONLY_STATIC_RP3"]["r3_series"]
    full_idx = day.index[(day.index >= "2014-01-01") & (day.index <= valid_max) & wb.notna() & day["r_eq_t2"].notna()]

    for yr in range(2014, 2027):
        ys = str(yr)
        yi = full_idx[full_idx.str.startswith(ys)]
        if len(yi) < 10:
            continue
        def _yst(s: pd.Series):
            sub = s.reindex(yi).fillna(0.0)
            nv = (1.0 + sub).cumprod()
            ret = (float(nv.iloc[-1]) - 1.0) * 100.0
            dd = -float((nv / nv.cummax() - 1.0).min()) * 100.0
            sd = float(sub.std())
            sh = float(sub.mean()) / sd * np.sqrt(242.0) if sd > 1e-12 else 0.0
            return ret, dd, sh
        b_r, b_d, _ = _yst(r_bh_all)
        s_r, s_d, _ = _yst(r_bs_all)
        c_r, c_d, c_sh = _yst(r_ch_all)
        l_r, l_d, _ = _yst(r_l3_all)
        tag = "盲测OOS" if yr >= 2024 else "样本内"
        log(f"{ys:<6s} | {b_r:+6.1f}% / {b_d:4.1f}%  | {s_r:+6.1f}% / {s_d:4.1f}%    | {c_r:+6.1f}% / {c_d:4.1f}% / {c_sh:+5.2f}   | {l_r:+6.1f}% / {l_d:4.1f}%  | {tag}")
        yearly_rows.append({"year": yr, "tag": tag, "bh_ret": round(b_r, 2), "bh_dd": round(b_d, 2), "base_ret": round(s_r, 2), "champ_ret": round(c_r, 2), "champ_dd": round(c_d, 2), "champ_sh": round(c_sh, 2), "l3_ret": round(l_r, 2)})
    log("-" * len(hdr5))
    pos_yrs = sum(1 for x in yearly_rows if x["champ_ret"] > 0)
    log(f"冠军系统正收益年份: {pos_yrs}/{len(yearly_rows)} 年 | 2024–2026 纯盲测正收益年份: {sum(1 for x in yearly_rows if x['year']>=2024 and x['champ_ret']>0)}/3 年")
    log(f"总耗时: {time.time() - t0:.1f}s")

    rep_path = OUT_DIR / "step13_grand_finale_2014_2026.txt"
    rep_path.write_text("\n".join(lines), encoding="utf-8")

    # ------------------------------------------------------------------
    # 导出 JSON 供终版全景交互看板使用（全 13 年逐日完整净值 + 4 色堆叠仓位）
    # ------------------------------------------------------------------
    def _strip(d: dict) -> dict:
        return {k: v for k, v in d.items() if k != "r3_series"}

    # 全 13 年每 2 个交易日采样（保留 2024–2026 逐日不抽稀，约 1900 点，极流畅且精准）
    keep_dates = []
    for i, d in enumerate(full_idx):
        if d >= "2024-01-01" or (i % 2 == 0) or (i == len(full_idx) - 1):
            keep_dates.append(d)
    k_idx = pd.Index(keep_dates)

    def _nav_and_dd(r_s: pd.Series) -> tuple[list[float], list[float]]:
        s = r_s.reindex(full_idx).fillna(0.0)
        nv = (1.0 + s).cumprod()
        dd = (nv / nv.cummax() - 1.0) * 100.0
        return (
            [round(float(v), 4) for v in nv.reindex(k_idx).to_numpy()],
            [round(float(v), 2) for v in dd.reindex(k_idx).to_numpy()],
        )

    navs, dds = {}, {}
    for key, _, _, _, _ in models:
        navs[key], dds[key] = _nav_and_dd(res["FULL_14_26"][key]["r3_series"])

    pos_stack = {
        "dates": list(keep_dates),
        "leg1_trend": [round(float(v), 3) for v in day["w_leg1_trend"].reindex(k_idx).fillna(0.0).to_numpy()],
        "leg2_rev": [round(float(v), 3) for v in day["w_leg2_rev"].reindex(k_idx).fillna(0.0).to_numpy()],
        "leg3_bond": [round(float(v), 3) for v in w_champ_l3["bond"].reindex(k_idx).fillna(0.0).to_numpy()],
        "leg3_gold": [round(float(v), 3) for v in w_champ_l3["gold"].reindex(k_idx).fillna(0.0).to_numpy()],
        "leg3_div": [round(float(v), 3) for v in w_champ_l3["div"].reindex(k_idx).fillna(0.0).to_numpy()],
        "ew_close": [round(float(v), 1) for v in day["ew_close"].reindex(k_idx).to_numpy()],
    }

    out_json = {
        "valid_max": valid_max,
        "models": [{"key": k, "role": r} for k, r, _, _, _ in models],
        "stats": {pk: {k: _strip(res[pk][k]) for k, _, _, _, _ in models} for pk in periods},
        "attribution": attr_json,
        "yearly": yearly_rows,
        "navs": navs,
        "dds": dds,
        "pos_stack": pos_stack,
    }
    json_path = OUT_DIR / "step13_grand_finale_2014_2026.json"
    json_path.write_text(json.dumps(out_json, ensure_ascii=False), encoding="utf-8")
    print(f"\n[SAVED] {rep_path}")
    print(f"[SAVED] {json_path}")


if __name__ == "__main__":
    main()
