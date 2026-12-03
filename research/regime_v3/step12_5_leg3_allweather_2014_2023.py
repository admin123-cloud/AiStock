# -*- coding: utf-8 -*-
"""Regime V3.2 · Step 12.5：完整腿 3（全天候跨资产收息底仓）定型实验（严锁 2014–2023，绝对封存 2024–2026）。

架构原则：
1. 读取市场缓存后第一行物理截断 <= '2023-12-31'，2024–2026 严密封存、零触碰。
2. 已封版主地基 w_beta = B3_B1_LIN1.5_E10 + Rev20 彻底冻结不动（30bp 股票成本）。
3. 全部剩余闲置资金 w_idle = 1 - w_beta 交给腿 3（国债 / 黄金 / 红利 / 纳指诊断行），
   统一采用 5% 仓位变动死区防日频微调磨损，并确保任意交易日总仓位 w_beta + sum(w_L3) <= 1.0（零杠杆）。
4. 费率口径（全部真实 3x 严苛成本）：
   - 主地基股票端 w_beta：单边 30bp（0.0030）
   - 国内免印花税 ETF（国债 / 黄金 / 红利）：单边 15bp（0.0015）
   - 纳指 QDII ETF（模拟溢价与限购摩擦）：单边 30bp（0.0030）
5. 晋级 Step 13（终极开箱 2024–2026）硬门槛：
   - 14–15 / 16–18 / 19–21 / 22–23 四个时代 4/4 全正夏普；
   - 10 年 3x 成本最大回撤 <= 15.0%；
   - 参数平原稳健（±30% 波动 < 15%），若 MA200 开关未显著胜出静态 RP3，则按奥卡姆剃刀选静态版。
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
    VAULT_CUTOFF,
    EVAL_START,
    EVAL_END,
    ERAS,
)
from step12_idle_alpha_dual_track_2014_2023 import (  # noqa: E402
    build_sealed_foundation,
    calc_metrics,
)

ASSETS_3 = ("bond", "gold", "div")
ASSETS_4 = ("bond", "gold", "div", "ndx")
COL_MAP = {"bond": "etf_bond", "gold": "etf_gold", "div": "etf_div", "ndx": "etf_ndx"}
COST_3X = {"bond": 0.0015, "gold": 0.0015, "div": 0.0015, "ndx": 0.0030}
COST_1X = {"bond": 0.0005, "gold": 0.0005, "div": 0.0005, "ndx": 0.0010}


def prepare_leg3_data() -> pd.DataFrame:
    day = build_sealed_foundation()
    assert day.index.max() <= VAULT_CUTOFF, "黑箱违规！"

    for k, col in COL_MAP.items():
        r = day[col]
        nav = (1.0 + r.fillna(0.0)).cumprod().where(r.notna())
        day[f"nav_{k}"] = nav
        day[f"r_{k}_t2"] = r.shift(-2)
        for vw in (60, 90, 120):
            # 严格因果年化波动率（%），设极小下限防除零
            vol = (r.rolling(vw, min_periods=max(30, vw // 2)).std() * np.sqrt(242.0) * 100.0).clip(lower=1.0)
            day[f"vol{vw}_{k}"] = vol
        for mw in (140, 200, 260):
            # 2013年中上市的黄金/纳指在 2014H1 自动用 min_periods=100 过渡到精确 mw 日均线
            ma = nav.rolling(mw, min_periods=min(100, mw)).mean()
            day[f"above_ma{mw}_{k}"] = (nav > ma).astype(float).where(ma.notna(), 0.0)
    return day


def build_internal_leg3_weights(
    day: pd.DataFrame,
    scheme: str,
    vol_win: int = 90,
    ma_win: int = 200,
    ndx_cap: float = 0.15,
) -> pd.DataFrame:
    """计算腿 3 内部各品种的目标占比 u_k(t)（sum_k u_k <= 1.0，未分配部分退回零息现金）。"""
    dates = day.index
    ym = pd.Series([d[:7] for d in dates], index=dates)
    is_month_start = (ym != ym.shift(1))

    if scheme in ("STATIC_RP3", "TREND_RP3"):
        assets = ASSETS_3
    elif scheme in ("STATIC_SLOT3", "TREND_SLOT3"):
        assets = ASSETS_3
    elif scheme in ("TREND_RP4_NAS", "TREND_SLOT4_NAS"):
        assets = ASSETS_4
    else:
        raise ValueError(scheme)

    # 1) 基础配权（仅在月初按上月末已知波动率更新，消除日频波动率噪声）
    base_u = pd.DataFrame(0.0, index=dates, columns=list(ASSETS_4))
    if "SLOT3" in scheme:
        base_u["bond"] = 0.40
        base_u["gold"] = 0.30
        base_u["div"] = 0.30
    elif "SLOT4" in scheme:
        base_u["bond"] = 0.35
        base_u["gold"] = 0.25
        base_u["div"] = 0.25
        base_u["ndx"] = 0.15
    else:
        # 波动率倒数 Risk Parity，月频再平衡
        inv_df = pd.DataFrame(index=dates, columns=list(assets), dtype=float)
        for k in assets:
            v = day[f"vol{vol_win}_{k}"]
            inv_df[k] = np.where(v.notna() & day[COL_MAP[k]].notna(), 1.0 / v, 0.0)
        # 仅在每月首个交易日采样配权，其余日 ffill（完全严格因果，使用的是当日收盘可知的历史波动率）
        w_m = inv_df.div(inv_df.sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
        if "RP4_NAS" in scheme:
            # 纳指名义占比硬封顶 <= ndx_cap (15%)，溢出份额按比例还给债/金/红利
            over = (w_m["ndx"] - ndx_cap).clip(lower=0.0)
            w_m["ndx"] = w_m["ndx"].clip(upper=ndx_cap)
            rem_sum = w_m[["bond", "gold", "div"]].sum(axis=1).replace(0.0, np.nan)
            for k in ("bond", "gold", "div"):
                w_m[k] = (w_m[k] + over * (w_m[k] / rem_sum)).fillna(0.0)
        w_m = w_m.where(is_month_start, np.nan).ffill().fillna(0.0)
        for k in assets:
            base_u[k] = w_m[k]

    # 2) 单品种慢趋势风控开关（MA200 破位退现金 + 红利额外受 CalmGate 保护）
    u = base_u.copy()
    if scheme.startswith("TREND"):
        for k in assets:
            u[k] = u[k] * day[f"above_ma{ma_win}_{k}"].fillna(0.0)
        # 红利额外受 CalmGate 保护（vol_scale * (x2_exp < 1.0)）
        u["div"] = u["div"] * day["calm_gate"].fillna(0.0)

    # 品种未上市前强制为 0
    for k in ASSETS_4:
        u[k] = u[k].where(day[COL_MAP[k]].notna(), 0.0)
    return u


def apply_deadband_and_cap(
    w_beta: pd.Series,
    u_leg3: pd.DataFrame,
    deadband: float = 0.05,
    monthly_force: bool = True,
) -> pd.DataFrame:
    """将目标仓位 W_target = (1 - w_beta) * u_leg3 经过 5% 死区过滤，并强制 sum(W) + w_beta <= 1.0（零杠杆）。"""
    dates = w_beta.index
    wb_arr = w_beta.fillna(0.0).clip(0.0, 1.0).to_numpy(dtype=np.float64)
    u_arr = u_leg3[list(ASSETS_4)].fillna(0.0).to_numpy(dtype=np.float64)
    n = len(dates)
    out = np.zeros((n, 4), dtype=np.float64)
    cur = np.zeros(4, dtype=np.float64)
    prev_ym = ""

    for i in range(n):
        ym = dates[i][:7]
        m_start = monthly_force and (ym != prev_ym)
        prev_ym = ym

        cap = max(0.0, 1.0 - wb_arr[i])
        tgt = cap * u_arr[i]

        # 逐品种应用 5% 死区：变动 >= deadband、目标归零（风控触发）、或月初再平衡时执行
        nxt = cur.copy()
        for j in range(4):
            if m_start or (tgt[j] <= 1e-6 and cur[j] > 1e-6) or (abs(tgt[j] - cur[j]) >= deadband):
                nxt[j] = tgt[j]

        # 硬预算封顶：若 w_beta 突然拉升导致 cur 之和超出 1 - w_beta，则等比例压缩腿 3 仓位（绝不加杠杆）
        s_nxt = nxt.sum()
        if s_nxt > cap + 1e-9:
            nxt = nxt * (cap / s_nxt) if s_nxt > 0 else np.zeros(4)

        cur = nxt
        out[i] = cur

    return pd.DataFrame(out, index=dates, columns=list(ASSETS_4))


def eval_system(
    day: pd.DataFrame,
    w_beta: pd.Series,
    w_l3: pd.DataFrame,
    eval_idx: pd.Index,
    include_base: bool = True,
) -> dict:
    """精确评估 1x & 3x 组合表现（主地基 30bp，国债/黄金/红利 15bp，纳指 30bp）。"""
    wb = w_beta.fillna(0.0).clip(0.0, 1.0)
    wb_turn = wb.diff().abs().fillna(0.0)
    r_base_g = wb * day["r_eq_t2"].fillna(0.0)

    r_l3_g = pd.Series(0.0, index=day.index)
    cost_l3_1x = pd.Series(0.0, index=day.index)
    cost_l3_3x = pd.Series(0.0, index=day.index)
    turn_l3 = pd.Series(0.0, index=day.index)
    for k in ASSETS_4:
        wk = w_l3[k].fillna(0.0)
        tk = wk.diff().abs().fillna(0.0)
        r_l3_g += wk * day[f"r_{k}_t2"].fillna(0.0)
        cost_l3_1x += tk * COST_1X[k]
        cost_l3_3x += tk * COST_3X[k]
        turn_l3 += tk

    if include_base:
        r1 = r_base_g - wb_turn * 0.001 + r_l3_g - cost_l3_1x
        r3 = r_base_g - wb_turn * 0.003 + r_l3_g - cost_l3_3x
        tot_turn = wb_turn + turn_l3
        tot_w = wb + w_l3.sum(axis=1)
    else:
        r1 = r_l3_g - cost_l3_1x
        r3 = r_l3_g - cost_l3_3x
        tot_turn = turn_l3
        tot_w = w_l3.sum(axis=1)

    m1 = calc_metrics(r1.reindex(eval_idx), tot_turn.reindex(eval_idx), tot_w.reindex(eval_idx))
    m3 = calc_metrics(r3.reindex(eval_idx), tot_turn.reindex(eval_idx), tot_w.reindex(eval_idx))
    w_means = {k: float(w_l3[k].reindex(eval_idx).mean() * 100.0) for k in ASSETS_4}
    return {
        "sh1x": m1["sh"],
        "sh3x": m3["sh"],
        "decay": m1["sh"] - m3["sh"],
        "ann3%": m3["ann%"],
        "dd3%": m3["dd%"],
        "calmar": m3["calmar"],
        "turn_yr": m3["turn_yr"],
        "avg_w%": m3["avg_w%"],
        "w_means": w_means,
        "era_sh": m3["era_sh"],
        "era_ann": m3["era_ann"],
        "r3_series": r3,
    }


def main() -> None:
    t0 = time.time()
    day = prepare_leg3_data()
    lines: list[str] = []

    def log(s: str = "") -> None:
        print(s, flush=True)
        lines.append(s)

    eval_mask = (day.index >= EVAL_START) & (day.index <= EVAL_END) & day["w_beta"].notna() & day["r_eq_t2"].notna()
    eval_idx = day.index[eval_mask]
    idle_idx = eval_idx[day.loc[eval_idx, "w_beta"] < 0.20]
    assert eval_idx.max() <= VAULT_CUTOFF

    log("=" * 128)
    log("Regime V3.2 · Step 12.5：完整腿 3（全天候跨资产收息底仓）定型对决（严锁 2014–2023，2024–2026 物理封存）")
    log("=" * 128)
    f_str = ", ".join(f"{k}:{day[COL_MAP[k]].first_valid_index()}" for k in ASSETS_4)
    log(f"评估区间: {eval_idx[0]} ~ {eval_idx[-1]} (N={len(eval_idx)}日) | 空窗日(w_beta<20%): {len(idle_idx)}日 | ETF起点: {f_str}")
    log("成本口径(3x): 股票地基30bp / 国债·黄金·红利ETF 15bp / 纳指QDII 30bp | 5%仓位死区 + 零杠杆硬封顶")
    log("")

    wb = day["w_beta"].clip(0.0, 1.0)
    zero_l3 = pd.DataFrame(0.0, index=day.index, columns=list(ASSETS_4))

    schemes = [
        ("BASE_ONLY", "主地基单跑(零腿3)", None),
        ("L3_STATIC_RP3", "静态风险平价3(傻瓜标尺)", "STATIC_RP3"),
        ("L3_TREND_RP3", "趋势风控风险平价3", "TREND_RP3"),
        ("L3_STATIC_SLOT3", "静态槽位40/30/30(参照)", "STATIC_SLOT3"),
        ("L3_TREND_SLOT3", "趋势风控槽位40/30/30", "TREND_SLOT3"),
        ("L3_TREND_RP4_NAS", "趋势RP4(含纳指<=15%)", "TREND_RP4_NAS"),
        ("L3_TREND_SLOT4_NAS", "趋势槽位35/25/25/15纳", "TREND_SLOT4_NAS"),
    ]

    w_l3_map: dict[str, pd.DataFrame] = {}
    full_res: dict[str, dict] = {}
    idle_res: dict[str, dict] = {}
    for key, _, sc in schemes:
        if sc is None:
            wl = zero_l3
        else:
            u = build_internal_leg3_weights(day, sc, vol_win=90, ma_win=200, ndx_cap=0.15)
            wl = apply_deadband_and_cap(wb, u, deadband=0.05, monthly_force=True)
        w_l3_map[key] = wl
        full_res[key] = eval_system(day, wb, wl, eval_idx, include_base=True)
        if sc is not None:
            # 独立空窗日体检（仅看腿 3 自身在空窗日赚多少钱）
            u_only = build_internal_leg3_weights(day, sc, vol_win=90, ma_win=200, ndx_cap=0.15)
            wl_only = apply_deadband_and_cap(pd.Series(0.0, index=day.index), u_only, deadband=0.05, monthly_force=True)
            idle_res[key] = eval_system(day, pd.Series(0.0, index=day.index), wl_only, idle_idx, include_base=False)

    # ------------------------------------------------------------------
    # 表 1：真·空窗日（w_beta < 20%）腿 3 独立体检
    # ------------------------------------------------------------------
    log("【表 1 · 真·空窗日（w_beta < 20%，N=1243日）腿 3 独立体检（满额配置腿 3，3x 成本）】")
    hdr1 = f"{'方案编号':<20s} | {'空窗Sh':>6s} | {'空窗年化':>7s} | {'空窗DD':>6s} | {'换手':>5s} | {'均仓':>5s} | {'债/金/红/纳 均权%':<20s} | {'14-15':>5s} {'16-18':>5s} {'19-21':>5s} {'22-23':>5s} (4时代)"
    sep1 = "-" * len(hdr1)
    log(sep1); log(hdr1); log(sep1)
    for key, _, sc in schemes:
        if sc is None:
            continue
        r = idle_res[key]
        wm = r["w_means"]
        wstr = f"{wm['bond']:4.1f}/{wm['gold']:4.1f}/{wm['div']:4.1f}/{wm['ndx']:4.1f}"
        pos4 = sum(1 for e, _, _ in ERAS if r["era_sh"][e] > 0.0)
        log(
            f"{key:<20s} | {r['sh3x']:6.3f} | {r['ann3%']:6.2f}% | {r['dd3%']:5.2f}% | "
            f"{r['turn_yr']:4.1f}x | {r['avg_w%']:4.1f}% | {wstr:<20s} | "
            f"{r['era_sh']['14-15']:5.2f} {r['era_sh']['16-18']:5.2f} {r['era_sh']['19-21']:5.2f} {r['era_sh']['22-23']:5.2f} ({pos4}/4)"
        )
    log(sep1)
    log("")

    # ------------------------------------------------------------------
    # 表 2：全系统总组合（BASE + Leg 3）2014–2023 对决表
    # ------------------------------------------------------------------
    log("【表 2 · 全系统总组合（BASE + 腿 3）2014–2023 对决总表（3x 成本为核心裁判）】")
    log("晋级硬门槛：① 14-15 / 16-18 / 19-21 / 22-23 全部正夏普 (4/4)；② 10年最大回撤 DD3x <= 15.0%")
    hdr2 = (
        f"{'方案编号':<20s} | {'Sh1x':>5s} | {'Sh3x':>5s} | {'Decay':>5s} | {'年化3x':>6s} | {'DD3x':>6s} | {'Calm':>4s} | "
        f"{'换手':>5s} | {'总均仓':>5s} | {'债/金/红/纳 占总%':<18s} | {'14-15':>5s} {'16-18':>5s} {'19-21':>5s} {'22-23':>5s} | 门禁"
    )
    sep2 = "-" * len(hdr2)
    log(sep2); log(hdr2); log(sep2)
    for key, _, _ in schemes:
        r = full_res[key]
        wm = r["w_means"]
        wstr = f"{wm['bond']:4.1f}/{wm['gold']:4.1f}/{wm['div']:4.1f}/{wm['ndx']:3.1f}"
        pos4 = sum(1 for e, _, _ in ERAS if r["era_sh"][e] > 0.0)
        ok = "PASS" if (pos4 == 4 and r["dd3%"] <= 15.0) else f"FAIL({pos4}/4)"
        log(
            f"{key:<20s} | {r['sh1x']:5.3f} | {r['sh3x']:5.3f} | {r['decay']:5.3f} | "
            f"{r['ann3%']:5.2f}% | {r['dd3%']:5.2f}% | {r['calmar']:4.2f} | "
            f"{r['turn_yr']:4.1f}x | {r['avg_w%']:4.1f}% | {wstr:<18s} | "
            f"{r['era_sh']['14-15']:5.2f} {r['era_sh']['16-18']:5.2f} {r['era_sh']['19-21']:5.2f} {r['era_sh']['22-23']:5.2f} | {ok}"
        )
    log(sep2)
    log("")

    # ------------------------------------------------------------------
    # 表 3：参数平原检验（总组合 Sh3x，±30%：MA140/200/260 & vol60/90/120）
    # ------------------------------------------------------------------
    log("【表 3 · 参数平原检验（全系统总组合 2014–2023 Sh3x，±30% 波动 < 15% 为 PASS）】")
    log("-" * 108)
    for sc in ("L3_STATIC_RP3", "L3_TREND_RP3", "L3_TREND_SLOT3", "L3_TREND_RP4_NAS"):
        sc_code = sc.replace("L3_", "")
        # MA 平原（仅 TREND）
        if sc_code.startswith("TREND"):
            ma_vals = []
            for mw in (140, 200, 260):
                u = build_internal_leg3_weights(day, sc_code, vol_win=90, ma_win=mw)
                wl = apply_deadband_and_cap(wb, u, deadband=0.05)
                rr = eval_system(day, wb, wl, eval_idx, include_base=True)
                ma_vals.append((f"MA{mw}", rr["sh3x"], rr["dd3%"], rr["ann3%"]))
            mid = ma_vals[1][1]
            mx = max(abs(x[1] - mid) / max(abs(mid), 1e-6) * 100.0 for x in ma_vals)
            s_ma = " | ".join(f"{lb}: Sh={sh:.3f} (Ann={an:.1f}%, DD={dd:.1f}%)" for lb, sh, dd, an in ma_vals)
            log(f"  {sc:<18s} [MA平原 ] | {s_ma} -> 最大偏离 {mx:4.1f}% ({'PASS' if mx<15 else 'FAIL'})")
        # Vol 窗口平原（仅 RP）
        if "RP" in sc_code:
            v_vals = []
            for vw in (60, 90, 120):
                u = build_internal_leg3_weights(day, sc_code, vol_win=vw, ma_win=200)
                wl = apply_deadband_and_cap(wb, u, deadband=0.05)
                rr = eval_system(day, wb, wl, eval_idx, include_base=True)
                v_vals.append((f"V{vw}", rr["sh3x"], rr["dd3%"], rr["ann3%"]))
            mid = v_vals[1][1]
            mx = max(abs(x[1] - mid) / max(abs(mid), 1e-6) * 100.0 for x in v_vals)
            s_v = " | ".join(f"{lb}: Sh={sh:.3f} (Ann={an:.1f}%, DD={dd:.1f}%)" for lb, sh, dd, an in v_vals)
            log(f"  {sc:<18s} [Vol平原] | {s_v} -> 最大偏离 {mx:4.1f}% ({'PASS' if mx<15 else 'FAIL'})")
    log("")

    # ------------------------------------------------------------------
    # 表 4：三大极端跨资产压力窗口专项体检（2016Q4~17债熊 / 2020Q2债熊 / 2022~23股熊）
    # ------------------------------------------------------------------
    stress_wins = [
        ("16Q4-17债熊", "2016-10-01", "2017-12-31"),
        ("20Q2债熊", "2020-04-20", "2020-11-30"),
        ("22美股+A股双熊", "2022-01-01", "2022-12-31"),
        ("22-23震荡熊全段", "2022-01-01", "2023-12-27"),
    ]
    log("【表 4 · 跨资产极端压力窗口专项体检（总组合累计收益% / 窗口最大回撤%）】")
    hdr4 = f"{'方案编号':<20s} | " + " | ".join(f"{lb:>16s}" for lb, _, _ in stress_wins)
    log("-" * len(hdr4)); log(hdr4); log("-" * len(hdr4))
    for key, _, _ in schemes:
        r3 = full_res[key]["r3_series"]
        cells = []
        for _, slo, shi in stress_wins:
            sub = r3.loc[(r3.index >= slo) & (r3.index <= shi)]
            nv = (1.0 + sub).cumprod()
            ret = (float(nv.iloc[-1]) - 1.0) * 100.0
            dd = -float((nv / nv.cummax() - 1.0).min()) * 100.0
            cells.append(f"{ret:+6.2f}% / {dd:4.1f}%")
        log(f"{key:<20s} | " + " | ".join(f"{c:>16s}" for c in cells))
    log("-" * len(hdr4))
    log("")
    log(f"总耗时: {time.time() - t0:.2f}s | 2024–2026 黑箱状态: 严密封存（0 触碰）")

    rep_path = OUT_DIR / "step12_5_leg3_allweather_2014_2023.txt"
    rep_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[SAVED] {rep_path}")


if __name__ == "__main__":
    main()
