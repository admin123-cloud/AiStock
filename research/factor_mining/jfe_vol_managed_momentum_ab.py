# -*- coding: utf-8 -*-
"""JFE 顶刊《Momentum Has Its Moments》(Barroso & Santa-Clara 2015) A 股物理落地：路线 A + B 同台对照研究。

核心设计（严格纯因果、零未来函数、A 股现货无杠杆 w_max = 1.0、零改动生产代码）：
1. 未缩放策略自身已实现波动率（杜绝递归自激偏差）：
   - 使用全天候运行的「未缩放强势股参考组合」每日真实复权收益率 r_strat(t)（严格 T-1 选股 -> T 日真实收益）
   - Barroso & Santa-Clara (2015) 原版二阶矩预测：sigma_hat(t) = sqrt(252/L * sum_{j=1..L} r_strat(t-j)^2)
   - 缩放权重：w_t = clip((sigma_target / sigma_hat(t))^gamma, w_min, 1.0)，减仓释放预算自动泊入 511260 十年国债（F3 破位转现金）
2. 同台对照两条路线（跨完整 7 年 2020-01 ~ 2026-11，严格拆段评估：2020~2021 远古 / 2022~2025H1 现代 / 2025-07~2026-11 金库 / 剔除2025单年稳健性）：
   - 基准组：AR48_B0（现役 AR4.8，启动即校验与 simulate_ar45_physical max_diff < 1e-12）+ B0_DEF_ETF_ONLY（纯跨资产防守底座）
   - 路线 A（10 组）：给现役 AR4.8 进攻腿（个股 + 进攻宽基）加装 JFE 策略自身波动率缩放器（覆盖线性 γ=1.0 与凸性 γ=1.3/1.5、L=40/60/126、vt=22%/25%/30% 整片参数高原）
   - 路线 B（10 组）：彻底做减法去过拟合——砍掉五态复杂状态机、国家队分位、南向600亿、冰点30m与ML黑盒，仅保留「极简白盒强势股 + JFE 策略自身波动率凸性缩放 + 跨资产防守泊车」（含 100% 裸跑 vs 波动率缩放直接对比 + 0 择时开关 vs 仅 1 条上证 MA20 极简趋势线）
3. 专项验收指标：Sharpe、Calmar、MaxDD、最差单月、>10% 暴跌月数、>5% 回撤月数、月胜率、剔除 2025 年后的真实年化与夏普、3x 成本与 10 万整手物理执行。
"""
from __future__ import annotations

import csv
import json
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import research.factor_mining.ar48_defensive_etf_timing_3layer as etf3  # noqa: E402
import scripts.ar1_alpha_experiment as ar1_mod  # noqa: E402
import scripts.ar3_cross_asset_experiment as ar3_mod  # noqa: E402
import services.mining.backtest_benchmark as bb_mod  # noqa: E402
from scripts.ar1_alpha_experiment import _eval_nav  # noqa: E402
from scripts.ar3_cross_asset_experiment import SAFE_BOND_CODE  # noqa: E402
from scripts.ar3f_fundamental_trend_experiment import StockPos  # noqa: E402
from scripts.ar45_calmar_deep_research import simulate_ar45_physical  # noqa: E402
from utils.common.paths import artifacts_root  # noqa: E402

CACHE_DIR = artifacts_root() / "factor_mining" / "cache"
REPORT_DIR = artifacts_root() / "factor_mining" / "reports"
BJ_TZ = timezone(timedelta(hours=8))

FULL_START = "2020-01-02"
FULL_END = "2026-11-26"
SEG_ANCIENT = ("2020-01-02", "2021-12-31")
SEG_MODERN_L1 = ("2022-01-04", "2025-06-30")
SEG_VAULT_L2 = ("2025-07-01", "2026-11-26")
SEG_2026 = ("2026-01-05", "2026-11-26")


@dataclass(frozen=True)
class JfeSpec:
    spec_id: str
    track: str          # "bench" | "route_a" | "route_b"
    param_count: int    # 粗略核心硬阈值/参数数（用于衡量过拟合复杂度）
    # JFE 波动率缩放参数
    vol_window: int = 60
    vol_target: float = 0.25
    convexity: float = 1.0      # γ=1.0 论文线性；γ=1.3 凸性加强
    w_min: float = 0.20
    scale_stocks: bool = False
    scale_off_etf: bool = False
    # Route B 极简底座参数
    b_mode: str = "none"        # "none" | "def_etf_only" | "pure_100stk" | "pure_50_50" | "ma20_50_50"
    b_stock_max_cap: float = 0.50
    b_use_f3_cash: bool = True


def make_ab_specs() -> list[JfeSpec]:
    return [
        # --- 基准组 ---
        JfeSpec("AR48_B0", "bench", param_count=18),
        JfeSpec("B0_DEF_ETF_ONLY", "bench", param_count=4, b_mode="def_etf_only", b_stock_max_cap=0.0),
        # --- 路线 A：给现役 AR4.8 进攻腿（个股+进攻宽基）加装 JFE 波动率缩放（10 组高原） ---
        JfeSpec("A_lin_L60_vt25", "route_a", param_count=20, vol_window=60, vol_target=0.25, convexity=1.0, scale_stocks=True, scale_off_etf=True),
        JfeSpec("A_lin_L60_vt30", "route_a", param_count=20, vol_window=60, vol_target=0.30, convexity=1.0, scale_stocks=True, scale_off_etf=True),
        JfeSpec("A_lin_L126_vt25", "route_a", param_count=20, vol_window=126, vol_target=0.25, convexity=1.0, scale_stocks=True, scale_off_etf=True),
        JfeSpec("A_cvx13_L60_vt22", "route_a", param_count=21, vol_window=60, vol_target=0.22, convexity=1.3, scale_stocks=True, scale_off_etf=True),
        JfeSpec("A_cvx13_L60_vt25", "route_a", param_count=21, vol_window=60, vol_target=0.25, convexity=1.3, scale_stocks=True, scale_off_etf=True),
        JfeSpec("A_cvx13_L60_vt30", "route_a", param_count=21, vol_window=60, vol_target=0.30, convexity=1.3, scale_stocks=True, scale_off_etf=True),
        JfeSpec("A_cvx13_L40_vt25", "route_a", param_count=21, vol_window=40, vol_target=0.25, convexity=1.3, scale_stocks=True, scale_off_etf=True),
        JfeSpec("A_cvx13_L126_vt25", "route_a", param_count=21, vol_window=126, vol_target=0.25, convexity=1.3, scale_stocks=True, scale_off_etf=True),
        JfeSpec("A_cvx15_L60_vt25", "route_a", param_count=21, vol_window=60, vol_target=0.25, convexity=1.5, scale_stocks=True, scale_off_etf=True),
        JfeSpec("A_cvx13_L60_vt25_stkonly", "route_a", param_count=21, vol_window=60, vol_target=0.25, convexity=1.3, scale_stocks=True, scale_off_etf=False),
        # --- 路线 B：极简去过拟合新架构（零五态/零国家队/零南向/零冰点/零ML黑盒，10 组） ---
        JfeSpec("B_100stk_unscaled", "route_b", param_count=3, b_mode="pure_100stk", b_stock_max_cap=1.0, scale_stocks=False),
        JfeSpec("B_100stk_lin_L60_vt25", "route_b", param_count=5, b_mode="pure_100stk", b_stock_max_cap=1.0, vol_window=60, vol_target=0.25, convexity=1.0, scale_stocks=True),
        JfeSpec("B_100stk_cvx13_L60_vt25", "route_b", param_count=6, b_mode="pure_100stk", b_stock_max_cap=1.0, vol_window=60, vol_target=0.25, convexity=1.3, scale_stocks=True),
        JfeSpec("B_100stk_cvx13_L60_vt20", "route_b", param_count=6, b_mode="pure_100stk", b_stock_max_cap=1.0, vol_window=60, vol_target=0.20, convexity=1.3, scale_stocks=True),
        JfeSpec("B_5050_unscaled", "route_b", param_count=4, b_mode="pure_50_50", b_stock_max_cap=0.50, scale_stocks=False),
        JfeSpec("B_5050_lin_L60_vt25", "route_b", param_count=6, b_mode="pure_50_50", b_stock_max_cap=0.50, vol_window=60, vol_target=0.25, convexity=1.0, scale_stocks=True),
        JfeSpec("B_5050_cvx13_L60_vt25", "route_b", param_count=7, b_mode="pure_50_50", b_stock_max_cap=0.50, vol_window=60, vol_target=0.25, convexity=1.3, scale_stocks=True),
        JfeSpec("B_ma20_unscaled", "route_b", param_count=5, b_mode="ma20_50_50", b_stock_max_cap=0.50, scale_stocks=False),
        JfeSpec("B_ma20_cvx13_L60_vt25", "route_b", param_count=7, b_mode="ma20_50_50", b_stock_max_cap=0.50, vol_window=60, vol_target=0.25, convexity=1.3, scale_stocks=True),
        JfeSpec("B_ma20_cvx13_L60_vt22", "route_b", param_count=7, b_mode="ma20_50_50", b_stock_max_cap=0.50, vol_window=60, vol_target=0.22, convexity=1.3, scale_stocks=True),
    ]


def _write_csv(rows: list[dict[str, Any]], path: Path) -> None:
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()), extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def build_whitebox_and_unscaled_vol_signals(env: dict[str, Any]) -> dict[str, Any]:
    """构建：
    1. 极简白盒强势股每日候选（零 ML，仅盈利>0 + 业绩正增 + 流动>=2亿 + 站上MA20 + 20日强势排序）；
    2. 全天候未缩放策略组合（Unscaled Momentum Reference Portfolio）的严格因果每日真实收益序列，
       并按 Barroso & Santa-Clara (2015) 公式计算 L ∈ {40, 60, 126} 日年化已实现波动率（零递归偏差！）；
    3. 极简上证指数 > MA20 开关（供路线 B 极简趋势对照）。
    """
    t0 = time.time()
    dates = env["dates"]
    by_date_pit = env["by_date_pit"]
    px_lookup = env["px_lookup"]
    div_lookup = env["div_lookup"]
    day_df = env["day_df"]

    # 1) 极简上证 > MA20 标志（纯因果）
    idx_s = pd.Series(
        pd.to_numeric(day_df["idx_close"], errors="coerce").values,
        index=day_df["trade_date"].astype(str).str[:10].values,
    ).sort_index()
    idx_ma20 = idx_s.rolling(20, min_periods=10).mean()
    idx_above_ma20: dict[str, bool] = {
        dt: bool(pd.notna(idx_s.get(dt)) and pd.notna(idx_ma20.get(dt)) and float(idx_s[dt]) > float(idx_ma20[dt]))
        for dt in dates
    }

    # 2) 构建每日极简白盒强势股候选（用于路线 B 选股 + 未缩放参考组合波动率计算）
    #    同时构建现役 F3A+F2A 未缩放参考组合（用于路线 A 策略自身波动率计算）
    wb_cands_by_dt: dict[str, list[dict[str, Any]]] = {}
    ar_ref_codes_prev: list[str] = []
    wb_ref_codes_prev: list[str] = []

    ar_unscaled_rets: list[float] = []
    wb_unscaled_rets: list[float] = []

    def _real_daily_ret(code: str, dt: str) -> float | None:
        px = px_lookup.get((code, dt))
        if px is None:
            return None
        _op, _hi, _lo, cl, prev_cl = px
        if cl <= 0 or prev_cl <= 0:
            return None
        ev = div_lookup.get((code, dt))
        if ev is not None:
            b10, c10 = ev
            adj_cl = cl * (1.0 + b10 / 10.0) + c10 / 10.0
            return float(np.clip(adj_cl / prev_cl - 1.0, -0.22, 0.22))
        return float(np.clip(cl / prev_cl - 1.0, -0.22, 0.22))

    for dt in dates:
        # A. 记账 T-1 选出的未缩放参考组合在 T 日的真实收益
        if ar_ref_codes_prev:
            rs = [r for c in ar_ref_codes_prev if (r := _real_daily_ret(c, dt)) is not None]
            ar_unscaled_rets.append(float(np.mean(rs)) if rs else 0.0)
        else:
            ar_unscaled_rets.append(0.0)

        if wb_ref_codes_prev:
            rs = [r for c in wb_ref_codes_prev if (r := _real_daily_ret(c, dt)) is not None]
            wb_unscaled_rets.append(float(np.mean(rs)) if rs else 0.0)
        else:
            wb_unscaled_rets.append(0.0)

        # B. T 日收盘生成极简白盒强势股候选（仅 4 条朴素常识，零精细参数）
        pit = by_date_pit.get(dt)
        if pit is None or pit.empty:
            continue

        # 极简白盒：盈利>0 + 净利增速>0 + 非业绩雷 + 成交>=2亿 + 站上MA20 + 20日涨跌幅 > 0（不追>40%极端暴涨）
        m_wb = (
            (~pit["has_earnings_mine"].fillna(False).astype(bool))
            & (pit["net_profit"].fillna(0.0) > 0.0)
            & (pit["net_profit_yoy_pct"].fillna(-999.0) > 0.0)
            & (pit["amt_20d_yi"].fillna(0.0) >= 2.0)
            & (pit["above_ma20"].fillna(0.0) > 0.0)
            & (pit["ret_20d_pct"].between(0.0, 40.0))
        )
        sub_wb = pit.loc[m_wb]
        if not sub_wb.empty:
            # 朴素双因子等权：50% 20日相对强度 + 50% ROE 质量
            sc_wb = 0.50 * sub_wb["ret_20d_pct"].rank(pct=True) + 0.50 * sub_wb["roe_pct"].rank(pct=True).fillna(0.5)
            tmp_wb = sub_wb.assign(_sc=sc_wb.values).sort_values("_sc", ascending=False).head(12)
            wb_cands_by_dt[dt] = [
                {
                    "code": str(r["code"]),
                    "name": str(r.get("name") or r["code"]),
                    "ind": str(r.get("industry") or ""),
                    "notice_date": str(r.get("notice_date") or ""),
                    "report_date": str(r.get("report_date") or ""),
                    "pit_np_yoy": float(r.get("net_profit_yoy_pct") or 0.0),
                }
                for _, r in tmp_wb.iterrows()
            ]
            wb_ref_codes_prev = [x["code"] for x in wb_cands_by_dt[dt][:10]]
        else:
            wb_ref_codes_prev = []

        # C. 路线 A 的全天候未缩放参考组合（F3A+F2A 交错 Top 10，若某日为空回退白盒 Top 10，保证波动率序列连续不断流）
        f3 = etf3._sel_f3a_raw(pit).head(8)
        f2 = etf3._sel_f2a_raw(pit).head(8)
        ab = etf3._interleave(f3, f2)
        if ab is not None and not ab.empty:
            ar_ref_codes_prev = ab["code"].astype(str).head(10).tolist()
        else:
            ar_ref_codes_prev = list(wb_ref_codes_prev)

    # 计算 Barroso & Santa-Clara (2015) 二阶矩年化已实现波动率：sqrt(252/L * sum r^2)
    s_ar = pd.Series(ar_unscaled_rets, index=dates, dtype=float)
    s_wb = pd.Series(wb_unscaled_rets, index=dates, dtype=float)

    ar_rvol: dict[int, dict[str, float]] = {}
    wb_rvol: dict[int, dict[str, float]] = {}
    for win in (40, 60, 126):
        rv_ar = np.sqrt((s_ar ** 2).rolling(win, min_periods=20).mean() * 252.0)
        rv_wb = np.sqrt((s_wb ** 2).rolling(win, min_periods=20).mean() * 252.0)
        ar_rvol[win] = {dt: float(v) for dt, v in rv_ar.items() if pd.notna(v) and v > 0}
        wb_rvol[win] = {dt: float(v) for dt, v in rv_wb.items() if pd.notna(v) and v > 0}

    # 打印未缩放参考组合的波动率跨度（对照论文 3%~128% 发现！）
    v60_vals = list(ar_rvol[60].values())
    print(
        f"[JFE Vol Signals] built in {time.time() - t0:.1f}s | AR-Ref 60d rvol: "
        f"min={min(v60_vals)*100:.1f}%, med={np.median(v60_vals)*100:.1f}%, p90={np.percentile(v60_vals, 90)*100:.1f}%, max={max(v60_vals)*100:.1f}%",
        flush=True,
    )
    return {
        "idx_above_ma20": idx_above_ma20,
        "wb_cands_by_dt": wb_cands_by_dt,
        "ar_rvol": ar_rvol,
        "wb_rvol": wb_rvol,
    }


def _vol_scale(rvol: float | None, spec: JfeSpec) -> float:
    if rvol is None or rvol <= 1e-4:
        return 1.0
    raw = (spec.vol_target / rvol) ** spec.convexity
    return float(np.clip(raw, spec.w_min, 1.0))


def simulate_jfe_strategy(
    env: dict[str, Any],
    jfe_sig: dict[str, Any],
    *,
    start_date: str,
    end_date: str,
    sl_wb: dict[str, Any],
    spec: JfeSpec,
    rebal_every: int = 5,
    anchor_phase: int = 0,
    lot_mode: bool = False,
    capital_yuan: float = 100_000.0,
    min_rebal_gap_yuan: float = 1800.0,
) -> tuple[pd.Series, dict[str, Any]]:
    """统一物理单账户引擎：同时支持 AR48_B0、路线 A（进攻腿 JFE 缩放）、路线 B（极简抗过拟合新底座）。"""
    all_dates = env["dates"]
    dates = [d for d in all_dates if start_date <= d <= end_date]
    reg_map = env["reg_map"]
    sig_map = env["sig_map"]
    off_cands_cache = env["off_cands_cache"]
    px_lookup = env["px_lookup"]
    div_lookup = env["div_lookup"]
    code_to_class = env["code_to_class"]

    piv_c_full = env["piv_c"]
    pos0 = int(piv_c_full.index.searchsorted(start_date))
    warm_dt = str(piv_c_full.index[max(0, pos0 - 140)])
    piv_o = env["piv_o"].loc[warm_dt:end_date]
    piv_c = piv_c_full.loc[warm_dt:end_date]
    sl_wb_w = {k: v for k, v in sl_wb.items() if start_date <= str(k) <= end_date}

    etf_cost = float(ar3_mod.ETF_ONE_WAY_COST)
    buy_cost = float(ar1_mod.BUY_COST)
    sell_cost = float(ar1_mod.SELL_COST)

    daily_etf_r = piv_c.pct_change(fill_method=None)
    ret20 = piv_c.pct_change(20, fill_method=None)
    ma20 = piv_c.rolling(20).mean()
    above_ma20 = piv_c > ma20
    vol20 = daily_etf_r.rolling(20).std() * np.sqrt(242.0)
    # JFE 二阶矩 L 日已实现波动率（供进攻宽基 ETF 缩放使用）
    etf_rvol_L = np.sqrt((daily_etf_r ** 2).rolling(spec.vol_window, min_periods=20).mean() * 252.0)
    risk_adj_mom = ret20 / (vol20 + 0.05)

    all_etfs = list(piv_c.columns)
    non_cn_broad = [c for c in all_etfs if code_to_class.get(c) != "cn_broad"]
    cn_broad_codes = [c for c in all_etfs if code_to_class.get(c) == "cn_broad"]
    hk_codes = {"513180.SH", "513050.SH"}
    bond_codes = {SAFE_BOND_CODE, "511090.SH"}

    idx_above_ma20 = jfe_sig["idx_above_ma20"]
    wb_cands_by_dt = jfe_sig["wb_cands_by_dt"]
    ar_rvol_map = jfe_sig["ar_rvol"].get(spec.vol_window, jfe_sig["ar_rvol"][60])
    wb_rvol_map = jfe_sig["wb_rvol"].get(spec.vol_window, jfe_sig["wb_rvol"][60])

    is_route_b = spec.b_mode != "none"

    def _pick_etf_weighted(prev_dt: str, reg_prev: str, sig_prev: dict[str, float]) -> dict[str, float]:
        if prev_dt not in ret20.index:
            return {SAFE_BOND_CODE: 1.0}
        r20_row = ret20.loc[prev_dt]
        ram_row = risk_adj_mom.loc[prev_dt]
        a_row = above_ma20.loc[prev_dt]
        v_row = vol20.loc[prev_dt]
        rvL_row = etf_rvol_L.loc[prev_dt]
        sb20 = float(sig_prev.get("sb_net_20d_yi", 0.0))

        # 路线 B 极简底座：纯非 A 股跨资产防守池（且不用南向 600 亿特例，纯通用 AllVol_18%！）
        if is_route_b:
            if spec.b_mode == "pure_100stk":
                # 100% 强势股减仓泊车仅用十年国债（纯正复现论文 T-bill/国债泊车）
                return {SAFE_BOND_CODE: 1.0}
            cands = []
            for c in non_cn_broad:
                if c not in r20_row.index or pd.isna(r20_row[c]) or pd.isna(ram_row.get(c)):
                    continue
                if not (bool(a_row.get(c, False)) and float(r20_row[c]) > 0.0):
                    continue
                vol = float(v_row.get(c, 0.20)) if pd.notna(v_row.get(c)) else 0.20
                cands.append((c, float(ram_row[c]), max(0.04, vol)))
            cands.sort(key=lambda x: x[1], reverse=True)
            cands = cands[:2]
            if not cands:
                return {SAFE_BOND_CODE: 1.0}
            if len(cands) >= 2:
                ivs = [1.0 / v for _, _, v in cands]
                s_iv = sum(ivs)
                weights = {c: iv / s_iv for (c, _, _), iv in zip(cands, ivs)}
            else:
                weights = {cands[0][0]: 1.0}
            scaled: dict[str, float] = {}
            bond_add = 0.0
            for c, w in weights.items():
                if c in bond_codes:
                    scaled[c] = scaled.get(c, 0.0) + w
                else:
                    v = float(v_row.get(c, 0.20)) if pd.notna(v_row.get(c)) else 0.20
                    mult = min(1.0, 0.18 / max(0.05, v))
                    scaled[c] = scaled.get(c, 0.0) + w * mult
                    bond_add += w * (1.0 - mult)
            if bond_add > 0.01:
                scaled[SAFE_BOND_CODE] = scaled.get(SAFE_BOND_CODE, 0.0) + bond_add
            return scaled

        # 现役 AR4.8 / 路线 A
        def _score_pool(pool: list[str], use_ram: bool) -> list[tuple[str, float, float]]:
            res = []
            for c in pool:
                if c not in r20_row.index or pd.isna(r20_row[c]) or pd.isna(ram_row.get(c)):
                    continue
                if not (bool(a_row.get(c, False)) and float(r20_row[c]) > 0.0):
                    continue
                if c in hk_codes and sb20 < 0.0:
                    continue
                sc = float(ram_row[c] if use_ram else r20_row[c])
                if c in hk_codes and sb20 >= 600.0:
                    sc *= 1.25
                vol = float(v_row.get(c, 0.20)) if pd.notna(v_row.get(c)) else 0.20
                res.append((c, sc, max(0.04, vol)))
            res.sort(key=lambda x: x[1], reverse=True)
            return res

        is_off = reg_prev in ("offensive", "extreme_offensive")
        if is_off:
            cands = _score_pool(cn_broad_codes, use_ram=False)[:2]
            if not cands:
                cands = _score_pool(non_cn_broad, use_ram=True)[:1]
        else:
            cands = _score_pool(non_cn_broad, use_ram=True)[:2]

        if not cands:
            return {SAFE_BOND_CODE: 1.0}

        if len(cands) >= 2:
            inv_vols = [1.0 / v for _, _, v in cands]
            s_iv = sum(inv_vols)
            weights = {c: iv / s_iv for (c, _, _), iv in zip(cands, inv_vols)}
        else:
            weights = {c: 1.0 / len(cands) for c, _, _ in cands}

        if not is_off:
            scaled = {}
            bond_add = 0.0
            for c, w in weights.items():
                if c in bond_codes:
                    scaled[c] = scaled.get(c, 0.0) + w
                else:
                    v = float(v_row.get(c, 0.20)) if pd.notna(v_row.get(c)) else 0.20
                    mult = min(1.0, 0.18 / max(0.05, v))
                    scaled[c] = scaled.get(c, 0.0) + w * mult
                    bond_add += w * (1.0 - mult)
            if bond_add > 0.01:
                scaled[SAFE_BOND_CODE] = scaled.get(SAFE_BOND_CODE, 0.0) + bond_add
            weights = scaled
        elif spec.scale_off_etf:
            # 路线 A：给进攻宽基 ETF 也装上 JFE 已实现波动率缩放（减仓泊入十年国债）
            scaled = {}
            bond_add = 0.0
            for c, w in weights.items():
                if c in bond_codes:
                    scaled[c] = scaled.get(c, 0.0) + w
                else:
                    rv = float(rvL_row.get(c, np.nan)) if pd.notna(rvL_row.get(c)) else None
                    mult = _vol_scale(rv, spec)
                    scaled[c] = scaled.get(c, 0.0) + w * mult
                    bond_add += w * (1.0 - mult)
            if bond_add > 0.01:
                scaled[SAFE_BOND_CODE] = scaled.get(SAFE_BOND_CODE, 0.0) + bond_add
            weights = scaled
        return weights

    def _etf_open(dt: str, c: str) -> float:
        if dt in piv_o.index and c in piv_o.columns and pd.notna(piv_o.loc[dt, c]) and float(piv_o.loc[dt, c]) > 0:
            return float(piv_o.loc[dt, c])
        if dt in piv_c.index and c in piv_c.columns and pd.notna(piv_c.loc[dt, c]) and float(piv_c.loc[dt, c]) > 0:
            return float(piv_c.loc[dt, c])
        return 0.0

    def _etf_close(dt: str, c: str) -> float:
        if dt in piv_c.index and c in piv_c.columns and pd.notna(piv_c.loc[dt, c]) and float(piv_c.loc[dt, c]) > 0:
            return float(piv_c.loc[dt, c])
        return _etf_open(dt, c)

    cash = 1.0
    stock_pos: dict[str, StockPos] = {}
    etf_shares: dict[str, float] = {}
    pending_stock_buys: list[dict[str, Any]] = []
    etf_target_norm: dict[str, float] = {}

    days_since_rebal = rebal_every
    panic_ab_val = 0.0
    panic_ab_triggers = 0
    stock_trades = 0
    vol_scales_used: list[float] = []
    nav_list: list[float] = [1.0]

    max_slots = 4
    hard_stop_pct = -0.10
    base_trail_pct = 0.10
    max_hold_days = 60

    def _sell_etfs_for_cash(dt: str, target_cash: float) -> None:
        nonlocal cash
        if cash >= target_cash or not etf_shares:
            return
        need = (target_cash - cash) / (1.0 - etf_cost)
        cur_e_val = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        if cur_e_val <= 1e-9:
            return
        frac = min(1.0, need / cur_e_val)
        for ec in list(etf_shares.keys()):
            e_op = _etf_open(dt, ec)
            if e_op <= 0 or etf_shares[ec] <= 1e-12:
                continue
            sell_sh = etf_shares[ec] * frac
            etf_shares[ec] -= sell_sh
            cash += sell_sh * e_op * (1.0 - etf_cost)
            if etf_shares[ec] <= 1e-12:
                del etf_shares[ec]

    for i in range(1, len(dates)):
        prev_dt = dates[i - 1]
        dt = dates[i]
        reg_prev = reg_map.get(prev_dt, "balanced")
        sig_prev = sig_map.get(prev_dt, {})

        # A. 除权除息
        for code, pos in stock_pos.items():
            ev = div_lookup.get((code, dt))
            if ev is not None:
                b10, c10 = ev
                cash_ps = c10 / 10.0
                mult = 1.0 + b10 / 10.0
                if cash_ps > 0:
                    cash += pos.shares * cash_ps
                if mult > 1.0:
                    pos.shares *= mult
                pos.entry_px = max(0.01, (pos.entry_px - cash_ps) / mult)
                pos.peak_close = max(0.01, (pos.peak_close - cash_ps) / mult)
                pos.last_close = max(0.01, (pos.last_close - cash_ps) / mult)

        is_off_prev = reg_prev in ("offensive", "extreme_offensive")
        reg_changed = (i >= 2) and (reg_prev != reg_map.get(dates[i - 2], reg_prev))

        # B. 评估 ETF 目标权重
        days_since_rebal += 1
        need_etf_eval = (days_since_rebal >= rebal_every) or (not etf_target_norm)
        if (not is_route_b) and reg_changed:
            need_etf_eval = True
        if need_etf_eval:
            etf_target_norm = _pick_etf_weighted(prev_dt, reg_prev, sig_prev)
            if anchor_phase > 0 and (i == 1 or ((not is_route_b) and reg_changed)):
                days_since_rebal = anchor_phase
            else:
                days_since_rebal = 0

        # C0. 计算当日个股目标总仓位上限（含 JFE 策略自身已实现波动率缩放！）
        if is_route_b:
            if spec.b_mode == "def_etf_only":
                dyn_stock_cap = 0.0
                allow_stock_open = False
                force_regime_exit = True
            elif spec.b_mode in ("pure_100stk", "pure_50_50"):
                w_sc = _vol_scale(wb_rvol_map.get(prev_dt), spec) if spec.scale_stocks else 1.0
                vol_scales_used.append(w_sc)
                dyn_stock_cap = spec.b_stock_max_cap * w_sc
                allow_stock_open = True
                force_regime_exit = False
            else:  # ma20_50_50
                on_trend = idx_above_ma20.get(prev_dt, False)
                w_sc = _vol_scale(wb_rvol_map.get(prev_dt), spec) if spec.scale_stocks else 1.0
                if on_trend:
                    vol_scales_used.append(w_sc)
                dyn_stock_cap = (spec.b_stock_max_cap * w_sc) if on_trend else 0.0
                allow_stock_open = on_trend
                force_regime_exit = not on_trend
        else:
            raw_cap = etf3._cap_ar45(prev_dt, reg_prev, sig_prev)
            if spec.scale_stocks and raw_cap > 0.0:
                w_sc = _vol_scale(ar_rvol_map.get(prev_dt), spec)
                vol_scales_used.append(w_sc)
                dyn_stock_cap = raw_cap * w_sc
            else:
                dyn_stock_cap = raw_cap
            allow_stock_open = is_off_prev and dyn_stock_cap > 0.0
            force_regime_exit = reg_prev in ("defensive", "extreme_panic") or (raw_cap <= 0.0)

        slot_w = dyn_stock_cap / max(1, max_slots)

        # C1. 股票退出 + JFE 波动率超配主动降仓（核心！当策略自身波动率飙升时，把现有持仓等比缩仓到新预算！）
        to_sell_stocks: list[tuple[str, str]] = []
        for code, pos in stock_pos.items():
            px_t = px_lookup.get((code, dt))
            if px_t is None:
                continue
            op, _hi, _lo, _cl, prev_cl = px_t
            if op <= 0 or (prev_cl > 0 and op <= prev_cl * 0.905):
                continue
            ret_prev = (pos.last_close / pos.entry_px) - 1.0
            dd_peak = (pos.last_close / pos.peak_close) - 1.0
            exit_reason = ""
            if ret_prev <= hard_stop_pct:
                exit_reason = "hard_stop"
            elif dd_peak <= -base_trail_pct:
                exit_reason = "trail_stop"
            elif force_regime_exit:
                exit_reason = "regime_exit"
            elif pos.days_held >= max_hold_days:
                exit_reason = "max_hold"
            if exit_reason:
                to_sell_stocks.append((code, exit_reason))

        for code, _ in to_sell_stocks:
            pos = stock_pos.pop(code)
            op = px_lookup[(code, dt)][0]
            cash += pos.shares * op * (1.0 - sell_cost)

        # JFE 波动率飙升时主动按比例减仓（仅在波动缩放开启、且 5 日重评日发现当前股仓超出目标上限 >5% 时降仓，严控换手！）
        cur_stock_val_open = sum(
            pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
            for c, pos in stock_pos.items()
        )
        cur_etf_val_open = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        total_eq_open = cash + cur_stock_val_open + cur_etf_val_open + panic_ab_val

        if spec.scale_stocks and need_etf_eval and stock_pos and total_eq_open > 1e-9:
            target_stk_val = total_eq_open * dyn_stock_cap
            # 若实际股仓显著高于 JFE 目标仓位 (+5% 总资产死区防高频碎单)，等比例缩仓回流国债/防守 ETF
            if cur_stock_val_open > target_stk_val + 0.05 * total_eq_open and (allow_stock_open or is_route_b):
                keep_ratio = max(0.0, target_stk_val / cur_stock_val_open)
                trim_ratio = 1.0 - keep_ratio
                for code in list(stock_pos.keys()):
                    px_t = px_lookup.get((code, dt))
                    if px_t is None:
                        continue
                    op, _hi, _lo, _cl, prev_cl = px_t
                    if op <= 0 or (prev_cl > 0 and op <= prev_cl * 0.905):
                        continue
                    pos = stock_pos[code]
                    sell_sh = pos.shares * trim_ratio
                    if lot_mode:
                        lot_sh = 100.0 / capital_yuan
                        n_l = int(sell_sh / lot_sh)
                        if n_l <= 0:
                            continue
                        sell_sh = min(pos.shares, n_l * lot_sh)
                    pos.shares -= sell_sh
                    cash += sell_sh * op * (1.0 - sell_cost)
                    if pos.shares <= 1e-12:
                        del stock_pos[code]

        # B2. 冰点 30m（仅现役 AR4.8 与路线 A；路线 B 彻底砍掉冰点 30m！）
        pab_ev = sl_wb_w.get(dt) if (not is_route_b) else None
        if pab_ev is not None and pab_ev.get("is_entry") and panic_ab_val <= 1e-9 and (not is_off_prev):
            target_pab = total_eq_open * 0.50
            _sell_etfs_for_cash(dt, target_pab)
            alloc_pab = min(target_pab, cash)
            if alloc_pab > 1e-6:
                cash -= alloc_pab
                panic_ab_val = alloc_pab
                panic_ab_triggers += 1

        # C2. 个股开仓
        if pending_stock_buys and allow_stock_open and dyn_stock_cap > 0.0:
            for cand in pending_stock_buys:
                code = cand["code"]
                if code in stock_pos or len(stock_pos) >= max_slots:
                    continue
                if cand["ind"] and any(p.industry == cand["ind"] for p in stock_pos.values()):
                    continue
                px_t = px_lookup.get((code, dt))
                if px_t is None:
                    continue
                op, _hi, _lo, _cl, prev_cl = px_t
                if op <= 0 or (prev_cl > 0 and op >= prev_cl * 1.095):
                    continue
                cur_stock_val_now = sum(
                    pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
                    for c, pos in stock_pos.items()
                )
                rem_budget = max(0.0, total_eq_open * dyn_stock_cap - cur_stock_val_now)
                target_notional = min(total_eq_open * slot_w, rem_budget)
                if target_notional <= 1e-4:
                    break
                if lot_mode:
                    lot_sh = 100.0 / capital_yuan
                    lot_cost = lot_sh * op
                    if lot_cost > target_notional * 1.15:
                        continue
                    n_lots = max(1, int(target_notional / lot_cost))
                    desired_spend = n_lots * lot_cost
                else:
                    desired_spend = target_notional
                _sell_etfs_for_cash(dt, desired_spend)
                if lot_mode:
                    lot_sh = 100.0 / capital_yuan
                    lot_cost = lot_sh * op
                    n_lots = min(int(cash / lot_cost), max(1, int(desired_spend / lot_cost)))
                    if n_lots <= 0:
                        continue
                    spend = n_lots * lot_cost
                else:
                    spend = min(desired_spend, cash)
                    if spend <= 1e-4:
                        break
                shares = (spend * (1.0 - buy_cost)) / op
                cash -= spend
                stock_pos[code] = StockPos(
                    code=code, name=cand["name"], industry=cand["ind"] or "未分类",
                    shares=shares, entry_px=op, entry_date=dt, signal_date=prev_dt,
                    notice_date=cand.get("notice_date", ""), report_date=cand.get("report_date", ""),
                    pit_np_yoy=float(cand.get("pit_np_yoy") or 0.0), peak_close=op, last_close=op,
                )
                stock_trades += 1
        pending_stock_buys = []

        # C3. ETF 配置（剩余资金全部自动泊入防守 ETF / 十年国债）
        cur_etf_val_after_stock = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        etf_pool_budget = cash + cur_etf_val_after_stock
        cur_etf_norm = {
            c: (sh * _etf_open(dt, c)) / etf_pool_budget
            for c, sh in etf_shares.items()
            if etf_pool_budget > 1e-9 and sh > 1e-12
        }
        drift = sum(
            abs(cur_etf_norm.get(c, 0.0) - etf_target_norm.get(c, 0.0))
            for c in set(cur_etf_norm) | set(etf_target_norm)
        )
        need_trade_etf = need_etf_eval or (cash > total_eq_open * 0.03) or (drift > 0.10)

        if need_trade_etf and etf_pool_budget > 1e-6 and etf_target_norm:
            min_gap_norm = (min_rebal_gap_yuan / capital_yuan) if lot_mode else 1e-6
            for ec in list(etf_shares.keys()):
                e_op = _etf_open(dt, ec)
                if e_op <= 0:
                    continue
                cur_val = etf_shares[ec] * e_op
                tgt_val = etf_pool_budget * etf_target_norm.get(ec, 0.0)
                excess = cur_val - tgt_val
                if excess > (min_gap_norm if tgt_val > 1e-6 else 1e-6):
                    if lot_mode and tgt_val > 1e-6:
                        lot_sh = 100.0 / capital_yuan
                        sell_lots = int(excess / (e_op * lot_sh))
                        if sell_lots <= 0:
                            continue
                        sell_sh = min(etf_shares[ec], sell_lots * lot_sh)
                    else:
                        sell_sh = min(etf_shares[ec], excess / e_op)
                    if sell_sh <= 1e-12:
                        continue
                    etf_shares[ec] -= sell_sh
                    cash += sell_sh * e_op * (1.0 - etf_cost)
                    if etf_shares[ec] <= 1e-12:
                        del etf_shares[ec]

            buy_needs: dict[str, float] = {}
            total_buy_need = 0.0
            for ec, w in etf_target_norm.items():
                e_op = _etf_open(dt, ec)
                if e_op <= 0 or w <= 0:
                    continue
                cur_val = etf_shares.get(ec, 0.0) * e_op
                tgt_val = etf_pool_budget * w
                gap = tgt_val - cur_val
                if gap > min_gap_norm:
                    buy_needs[ec] = gap
                    total_buy_need += gap

            if total_buy_need > 1e-6 and cash > 1e-6:
                scale = min(1.0, cash / total_buy_need)
                for ec, bn in buy_needs.items():
                    e_op = _etf_open(dt, ec)
                    if e_op <= 0:
                        continue
                    spend = min(cash, bn * scale)
                    if lot_mode:
                        lot_sh = 100.0 / capital_yuan
                        lot_cost = lot_sh * e_op
                        max_lots_cash = int(cash / lot_cost)
                        n_lots = min(max_lots_cash, int(spend / lot_cost))
                        if n_lots == 0 and bn >= 0.5 * lot_cost and max_lots_cash >= 1:
                            n_lots = 1
                        if n_lots <= 0:
                            continue
                        actual_spend = n_lots * lot_cost
                    else:
                        actual_spend = spend
                        if actual_spend <= 1e-9:
                            continue
                    add_sh = (actual_spend * (1.0 - etf_cost)) / e_op
                    etf_shares[ec] = etf_shares.get(ec, 0.0) + add_sh
                    cash -= actual_spend

        # D. 收盘估值
        if panic_ab_val > 1e-9 and pab_ev is not None:
            panic_ab_val *= (1.0 + float(pab_ev.get("daily_ret", 0.0)))
            if pab_ev.get("is_exit"):
                cash += panic_ab_val
                panic_ab_val = 0.0
        elif panic_ab_val > 1e-9:
            cash += panic_ab_val
            panic_ab_val = 0.0

        s_val_close = 0.0
        for code, pos in stock_pos.items():
            px_t = px_lookup.get((code, dt))
            if px_t is not None and px_t[3] > 0:
                pos.last_close = px_t[3]
                if pos.last_close > pos.peak_close:
                    pos.peak_close = pos.last_close
            pos.days_held += 1
            s_val_close += pos.shares * pos.last_close

        e_val_close = sum(sh * _etf_close(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        nav_list.append(cash + s_val_close + e_val_close + panic_ab_val)

        # E. T日收盘选股（Strict T -> T+1）
        if is_route_b:
            if spec.b_mode in ("pure_100stk", "pure_50_50") or (spec.b_mode == "ma20_50_50" and idx_above_ma20.get(dt, False)):
                cands = wb_cands_by_dt.get(dt)
                if cands:
                    pending_stock_buys = cands
        else:
            today_reg = reg_map.get(dt, "balanced")
            today_cap = etf3._cap_ar45(dt, today_reg, sig_map.get(dt, {}))
            if today_reg in ("offensive", "extreme_offensive") and today_cap > 0:
                cands = off_cands_cache.get(dt)
                if cands:
                    pending_stock_buys = cands

    nav = pd.Series(nav_list, index=dates, dtype=float)
    meta = {
        "spec_id": spec.spec_id,
        "track": spec.track,
        "stock_trades": stock_trades,
        "panic_ab_triggers": panic_ab_triggers,
        "avg_vol_scale": round(float(np.mean(vol_scales_used)), 3) if vol_scales_used else 1.0,
        "min_vol_scale": round(float(np.min(vol_scales_used)), 3) if vol_scales_used else 1.0,
    }
    return nav, meta


def compute_monthly_tail_and_ex2025(nav: pd.Series) -> dict[str, Any]:
    """按 JFE 论文标准统计月度尾部风险 + 剔除 2025 暴利年后的真实年化与夏普！"""
    s = nav.copy()
    s.index = pd.to_datetime(s.index)
    m_nav = s.resample("ME").last().dropna()
    m_rets = m_nav.pct_change().dropna()
    # 补首月相对 1.0 的收益
    if not m_nav.empty:
        first_r = pd.Series([m_nav.iloc[0] / s.iloc[0] - 1.0], index=[m_nav.index[0]])
        m_rets = pd.concat([first_r, m_rets])

    worst_m = float(m_rets.min() * 100.0) if len(m_rets) else 0.0
    best_m = float(m_rets.max() * 100.0) if len(m_rets) else 0.0
    m_gt10_loss = int((m_rets <= -0.10).sum())
    m_gt5_loss = int((m_rets <= -0.05).sum())
    m_win_rate = float((m_rets > 0.0).mean() * 100.0) if len(m_rets) else 0.0

    # 剔除 2025 单年暴利牛市，计算其余 6 年（2020~2024 + 2026）拼接真实收益与夏普！
    dr = s.pct_change().dropna()
    dr_ex25 = dr[dr.index.year != 2025]
    if len(dr_ex25) >= 20:
        nav_ex25 = (1.0 + dr_ex25).cumprod()
        ev_ex25 = _eval_nav(pd.Series(nav_ex25.values, index=[str(x)[:10] for x in nav_ex25.index]))
        ex25_ann = ev_ex25["ann_ret_pct"]
        ex25_dd = ev_ex25["max_dd_pct"]
        ex25_sh = ev_ex25["sharpe"]
        ex25_cal = ev_ex25["calmar"]
    else:
        ex25_ann = ex25_dd = ex25_sh = ex25_cal = 0.0

    return {
        "worst_month_pct": round(worst_m, 2),
        "best_month_pct": round(best_m, 2),
        "months_loss_gt10": m_gt10_loss,
        "months_loss_gt5": m_gt5_loss,
        "month_win_rate_pct": round(m_win_rate, 1),
        "ex25_ann_pct": ex25_ann,
        "ex25_dd_pct": ex25_dd,
        "ex25_sharpe": ex25_sh,
        "ex25_calmar": ex25_cal,
    }


def main() -> None:
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"=== [JFE Momentum Has Its Moments · A+B 同台对照] {FULL_START} ~ {FULL_END} (7年完整物理单账户) ===", flush=True)

    env = etf3.load_isolated_modern_env(FULL_START, FULL_END, include_commodity=True, use_layer1_cache=False)
    dates = env["dates"]
    jfe_sig = build_whitebox_and_unscaled_vol_signals(env)
    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])

    with etf3.scale_costs(1.0, "full"):
        sl_1x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
        sl_v17 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if d >= SEG_VAULT_L2[0]], env["breadth_map"], env["by_date_pit"], sel_pan)
    with etf3.scale_costs(3.0, "full"):
        sl_3x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)

    # 1. 硬校验 AR48_B0 与官方 simulate_ar45_physical 逐日完全等价
    sel_off = etf3.build_ar48_offensive_selector(env["cd_lookup"])
    nav_ref, meta_ref = simulate_ar45_physical(
        env["day_df"], env["sig_map"], env["by_date_pit"], env["px_lookup"], env["div_lookup"],
        env["piv_o"], env["piv_c"], env["code_to_class"],
        name="ref_b0", stock_cap_fn=etf3._cap_ar45, erp_active_exit=True,
        etf_policy="def_ram_top2_invvol", etf_vol_target=0.18, etf_vol_target_def_only=True,
        southbound_hk_filter=True, southbound_hk_boost=0.25,
        panic_ab_sleeve_map=sl_1x, panic_ab_weight=0.50,
        custom_selector_fn=sel_off, max_slots=4, hard_stop_pct=-0.10, base_trail_pct=0.10, max_hold_days=60, rebal_every=5,
    )
    b0_spec = JfeSpec("AR48_B0", "bench", param_count=18)
    nav_b0_chk, meta_b0_chk = simulate_jfe_strategy(env, jfe_sig, start_date=FULL_START, end_date=FULL_END, sl_wb=sl_1x, spec=b0_spec)
    diff = float(np.max(np.abs(nav_ref.to_numpy() - nav_b0_chk.to_numpy())))
    assert diff < 1e-12, f"Equivalence failed! diff={diff}"
    print(f"[Equivalence PASS] 7yr {FULL_START}~{FULL_END}: max_diff={diff:.2e}, stock_trades={meta_b0_chk['stock_trades']}, panic={meta_b0_chk['panic_ab_triggers']}", flush=True)

    # 2. 全 22 组同台运行（7年连续 5 相位均值 + 三分段独立切片 + 剔除2025 + 月度尾部风险 + 3x 成本 + Lot10w）
    specs = make_ab_specs()
    summary_rows: list[dict[str, Any]] = []
    print("\n[Main A+B Table] 5 相位去运气均值 (7年全期 / 剔除2025 / 20-21 / 22-25H1 / 25H2-26金库 / 月度尾部风险)...", flush=True)

    for sp in specs:
        ann7s, dd7s, sh7s, cal7s, sh7_3xs, cal7_3xs = [], [], [], [], [], []
        r_anc, dd_anc, sh_anc = [], [], []
        r_l1, dd_l1, sh_l1 = [], [], []
        r_l2, dd_l2, sh_l2 = [], [], []
        r_26 = []
        tail0: dict[str, Any] = {}
        meta0: dict[str, Any] = {}

        with etf3.scale_costs(1.0, "full"):
            for ph in range(5):
                nav, meta = simulate_jfe_strategy(env, jfe_sig, start_date=FULL_START, end_date=FULL_END, sl_wb=sl_1x, spec=sp, anchor_phase=ph)
                ev = _eval_nav(nav)
                ann7s.append(ev["ann_ret_pct"])
                dd7s.append(ev["max_dd_pct"])
                sh7s.append(ev["sharpe"])
                cal7s.append(ev["calmar"])

                m_a = etf3.slice_metrics(nav, dates, *SEG_ANCIENT)
                m_1 = etf3.slice_metrics(nav, dates, *SEG_MODERN_L1)
                m_2 = etf3.slice_metrics(nav, dates, *SEG_VAULT_L2)
                m_26 = etf3.slice_metrics(nav, dates, *SEG_2026)
                r_anc.append(m_a["cum_ret_pct"]); dd_anc.append(m_a["max_dd_pct"]); sh_anc.append(m_a["sharpe"])
                r_l1.append(m_1["cum_ret_pct"]); dd_l1.append(m_1["max_dd_pct"]); sh_l1.append(m_1["sharpe"])
                r_l2.append(m_2["cum_ret_pct"]); dd_l2.append(m_2["max_dd_pct"]); sh_l2.append(m_2["sharpe"])
                r_26.append(m_26["cum_ret_pct"])
                if ph == 0:
                    tail0 = compute_monthly_tail_and_ex2025(nav)
                    meta0 = meta

            nav_lot, _ = simulate_jfe_strategy(
                env, jfe_sig, start_date=SEG_VAULT_L2[0], end_date=FULL_END, sl_wb=sl_v17, spec=sp,
                anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
            )
            ev_lot = _eval_nav(nav_lot)

        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = simulate_jfe_strategy(env, jfe_sig, start_date=FULL_START, end_date=FULL_END, sl_wb=sl_3x, spec=sp, anchor_phase=ph)
                ev3 = _eval_nav(nav3)
                sh7_3xs.append(ev3["sharpe"])
                cal7_3xs.append(ev3["calmar"])

        row = {
            "spec_id": sp.spec_id,
            "track": sp.track,
            "params": sp.param_count,
            "ann7_mean": round(float(np.mean(ann7s)), 2),
            "dd7_mean": round(float(np.mean(dd7s)), 2),
            "sh7_mean": round(float(np.mean(sh7s)), 3),
            "cal7_mean": round(float(np.mean(cal7s)), 3),
            "sh7_3x": round(float(np.mean(sh7_3xs)), 3),
            "cal7_3x": round(float(np.mean(cal7_3xs)), 3),
            "ex25_ann": tail0["ex25_ann_pct"],
            "ex25_dd": tail0["ex25_dd_pct"],
            "ex25_sh": tail0["ex25_sharpe"],
            "ex25_cal": tail0["ex25_calmar"],
            "worst_m": tail0["worst_month_pct"],
            "m_loss_gt10": tail0["months_loss_gt10"],
            "m_loss_gt5": tail0["months_loss_gt5"],
            "m_wr": tail0["month_win_rate_pct"],
            "anc_ret": round(float(np.mean(r_anc)), 1),
            "anc_sh": round(float(np.mean(sh_anc)), 2),
            "l1_ret": round(float(np.mean(r_l1)), 1),
            "l1_sh": round(float(np.mean(sh_l1)), 2),
            "l2_ret": round(float(np.mean(r_l2)), 1),
            "l2_sh": round(float(np.mean(sh_l2)), 2),
            "r26_ret": round(float(np.mean(r_26)), 1),
            "lot_v17": ev_lot["cum_ret_pct"],
            "avg_w": meta0["avg_vol_scale"],
            "min_w": meta0["min_vol_scale"],
            "stk_tr": meta0["stock_trades"],
        }
        summary_rows.append(row)
        print(
            f"  {sp.spec_id:25s} [{sp.track:7s} p={sp.param_count:2d}] | "
            f"7Y:{row['ann7_mean']:+5.1f}% DD:{row['dd7_mean']:5.1f}% Sh:{row['sh7_mean']:.2f} Cal:{row['cal7_mean']:.2f} (3xSh:{row['sh7_3x']:.2f}) | "
            f"ex25:{row['ex25_ann']:+5.1f}%/Sh:{row['ex25_sh']:.2f} | "
            f"WM:{row['worst_m']:+6.1f}% >10%:{row['m_loss_gt10']} >5%:{row['m_loss_gt5']:2d} WR:{row['m_wr']:4.1f}% | "
            f"20-21:{row['anc_ret']:+5.1f}% 22-25H1:{row['l1_ret']:+5.1f}% V17:{row['l2_ret']:+6.1f}% (w={row['avg_w']:.2f})",
            flush=True,
        )

    _write_csv(summary_rows, REPORT_DIR / "jfe_vol_managed_ab_7yr.csv")
    (REPORT_DIR / "jfe_vol_managed_ab_7yr.json").write_text(
        json.dumps(
            {
                "generated_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
                "window": [FULL_START, FULL_END],
                "rows": summary_rows,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"\n[DONE in {time.time() - t0:.1f}s] Saved to {REPORT_DIR / 'jfe_vol_managed_ab_7yr.csv'}", flush=True)


if __name__ == "__main__":
    main()
