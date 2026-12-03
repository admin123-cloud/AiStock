# -*- coding: utf-8 -*-
"""AR4.8 进攻期 CleanDual 温和行业景气/动量加权 7 年物理单账户离线消融研究（只读研究脚本，零生产改动）。

研究边界与防漂移铁律：
1. 严格基于官方 7 年物理单账户引擎 `scripts.ar45_calmar_deep_research.simulate_ar45_physical`（零杠杆、T+1、整手取整、`one_per_industry`）；
2. 完整对齐现役 `AR4.8` 底座：`AllVol_18%` + `ERP<5%` + `南向20d` + `CleanDual (0.50*wf_base60_mse + 0.50*wf_v2_ranker, alpha=0.60)` + `冰点30m透明白盒 + A0_Orig_15mClose` + `F3A dd_from_high20 >= -20%`；
3. 严禁修改任何生产代码或实盘参数；仅读取 `ar46_7yr_sim_env.pkl`、`phase2_wf_preds_7yr.parquet`、`factor_panel_v2_7yr_2020_2026.parquet` 与 `research_panel_7yr_2020-01-02_2026-11-26.parquet`，且全部新增行业因子严格在 T 日收盘截面上因果构建，绝无未来函数；
4. 全面输出 `2020~2026` 7 年总账、`IS (2020~2024) / Val (2025) / 2026 熊市 OOS` 三段拆分、`2020~2022` 远古盲测、`2022~2026` CleanDual 生效期、参数高原、`3x` 滑点压力测试与 `ex-Top1/2/3` 交易层审计。
"""
from __future__ import annotations

import argparse
import csv
import json
import pickle
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.ar1_alpha_experiment as ar1_mod  # noqa: E402
import scripts.ar3_cross_asset_experiment as ar3_mod  # noqa: E402
import scripts.ar45_calmar_deep_research as ar45_mod  # noqa: E402
import services.mining.backtest_benchmark as bb_mod  # noqa: E402
from scripts.ar1_alpha_experiment import _eval_nav  # noqa: E402
from scripts.ar45_calmar_deep_research import simulate_ar45_physical  # noqa: E402
from utils.common.paths import artifacts_root  # noqa: E402

CACHE_DIR = artifacts_root() / "factor_mining" / "cache"
REPORT_DIR = artifacts_root() / "factor_mining" / "reports"


@dataclass(frozen=True)
class AblationSpec:
    """单个消融实验配置规格。"""

    exp_id: str
    family: str
    desc: str
    metric: str
    weight: float
    placement: str = "per_leg"     # "per_leg" | "post_interleave"
    pool_rank: bool = False        # False=跨行业自然[0,1]分位/宽度; True=候选池内截面rank(pct=True)
    cd_active_only: bool = False   # False=全7年进攻日均叠加; True=仅2022+ CleanDual有预测日叠加


def _write_csv(rows: list[dict[str, Any]], path: Path, cols: list[str] | None = None) -> None:
    """使用标准库 csv.DictWriter 导出 UTF-8-SIG CSV，规避部分环境下 pandas zstandard 版本探测报错。"""
    if not rows:
        path.write_text("", encoding="utf-8-sig")
        return
    fieldnames = cols or list(rows[0].keys())
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


@contextmanager
def scale_costs(mult: float, mode: str = "full"):
    """安全临时缩放全部交易摩擦成本模块全局变量，退出即无痕恢复。"""
    mods = [ar1_mod, ar3_mod, ar45_mod, bb_mod]
    saved: list[tuple[Any, str, float]] = []
    if mode == "full":
        new_buy = 0.00105 * mult
        new_sell = 0.00155 * mult
        new_etf = 0.0006 * mult
    elif mode == "slippage_only":
        # 默认佣金规费固定（买5.5bp/卖10.5bp/ETF 1bp）+ 5bp滑点按mult放大
        new_buy = 0.00055 + 0.0005 * mult
        new_sell = 0.00105 + 0.0005 * mult
        new_etf = 0.0001 + 0.0005 * mult
    else:
        raise ValueError(f"Unsupported cost mode: {mode}")

    for m in mods:
        for attr, nv in [("BUY_COST", new_buy), ("SELL_COST", new_sell), ("ETF_ONE_WAY_COST", new_etf)]:
            if hasattr(m, attr):
                saved.append((m, attr, float(getattr(m, attr))))
                setattr(m, attr, float(nv))
    try:
        yield (new_buy, new_sell, new_etf)
    finally:
        for m, attr, old in saved:
            setattr(m, attr, old)


def norm_piv(df: pd.DataFrame) -> pd.DataFrame:
    """统一标准化 ETF 开盘/收盘透视表日期索引，保证与 simulate_ar45_physical 完全对齐。"""
    out = pd.DataFrame(
        df.apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float),
        index=pd.Index([str(x)[:10] for x in df.index]),
        columns=pd.Index([str(c) for c in df.columns]),
    )
    return out[~out.index.duplicated(keep="last")].sort_index()


def slice_metrics(nav: pd.Series, dates: list[str], start: str, end: str) -> dict[str, Any]:
    """按官方连贯复利口子截取子区间绩效（含 i0-1 基准日）。"""
    sub_dates = [d for d in dates if start <= d <= end]
    if not sub_dates:
        return {"cum_ret_pct": 0.0, "ann_ret_pct": 0.0, "max_dd_pct": 0.0, "sharpe": 0.0, "calmar": 0.0}
    i0 = dates.index(sub_dates[0])
    use_dates = ([dates[i0 - 1]] if i0 > 0 else []) + sub_dates
    sub_nav = nav.reindex(use_dates).dropna()
    return _eval_nav(sub_nav)


def build_causal_industry_lookups(
    dates: list[str],
    reg_map: dict[str, str],
    pit_df: pd.DataFrame,
) -> dict[str, dict[str, dict[str, float]]]:
    """构建进攻期严格的 T 日收盘因果行业景气/动量查表（按 metric -> trade_date -> industry）。

    注意：
    - `fs_ret5d_rank` 与 `fs_abv20_01` 来自 feature_store 预计算的现役直达字段 (`industry_ret_5d_rank`, `industry_above_ma20_pct/100`)。
    - `adj_ret5d_rank` 来自 `research_panel` 前复权/后复权 `adj_close` 计算个股 5 日收益后按 `pit_df.industry` 因果截面排名。
    - `fv2_rs20_rank`、`fv2_breadth_01`、`fv2_breadth_rank`、`fv2_amt_accel_rank` 来自严格因果 `factor_panel_v2` 的行业均值/广度/资金吸金加速度。
    - 复合指标 `fs_combo_01` (`0.5*fs_ret5d_rank + 0.5*fs_abv20_01`)、`fv2_rs20_breadth`、`mix_ret5_amt` 均由上述因果日频截面合成，`"未分类"` 一律给中性值 `0.5`。
    """
    off_dates = {d for d in dates if reg_map.get(d) in ("offensive", "extreme_offensive")}
    print(f"[CausalInd] Precomputing causal industry maps for {len(off_dates)} offensive dates...", flush=True)

    lookups: dict[str, dict[str, dict[str, float]]] = {
        m: {}
        for m in [
            "fs_ret5d_rank",
            "fs_abv20_01",
            "fs_combo_01",
            "adj_ret5d_rank",
            "fv2_rs20_rank",
            "fv2_breadth_01",
            "fv2_breadth_rank",
            "fv2_amt_accel_rank",
            "fv2_rs20_breadth",
            "mix_ret5_amt",
        ]
    }

    # 1. feature_store fields directly on pit_df (offensive dates slice)
    pit_off = pit_df.loc[
        pit_df["trade_date_str"].isin(off_dates),
        ["trade_date_str", "industry", "industry_ret_5d_rank", "industry_above_ma20_pct"],
    ].copy()
    pit_off["industry"] = pit_off["industry"].astype(str)
    fs_g = pit_off.groupby(["trade_date_str", "industry"], as_index=False).agg(
        r5=("industry_ret_5d_rank", "mean"),
        a20=("industry_above_ma20_pct", "mean"),
    )
    for dt_s, g in fs_g.groupby("trade_date_str", sort=False):
        m_r5: dict[str, float] = {}
        m_a20: dict[str, float] = {}
        m_cmb: dict[str, float] = {}
        for row in g.itertuples(index=False):
            ind = str(row.industry)
            if ind == "未分类":
                r5_v, a20_v = 0.5, 0.5
            else:
                r5_v = float(np.clip(row.r5 if pd.notna(row.r5) else 0.5, 0.0, 1.0))
                a20_v = float(np.clip((row.a20 if pd.notna(row.a20) else 50.0) / 100.0, 0.0, 1.0))
            m_r5[ind] = r5_v
            m_a20[ind] = a20_v
            m_cmb[ind] = 0.5 * r5_v + 0.5 * a20_v
        lookups["fs_ret5d_rank"][str(dt_s)] = m_r5
        lookups["fs_abv20_01"][str(dt_s)] = m_a20
        lookups["fs_combo_01"][str(dt_s)] = m_cmb

    # 2. factor_panel_v2 causal sector_stocks industry metrics (offensive dates slice)
    fv2_off = pd.read_parquet(
        CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet",
        columns=["trade_date", "industry", "ind_rs20_mean", "ind_breadth_ma20", "ind_amt_share_accel"],
    )
    fv2_off["trade_date_str"] = fv2_off["trade_date"].astype(str).str[:10]
    fv2_off = fv2_off[fv2_off["trade_date_str"].isin(off_dates)].copy()
    fv2_off["industry"] = fv2_off["industry"].astype(str)
    fv2_ind = fv2_off.groupby(["trade_date_str", "industry"], as_index=False).first()

    for dt_s, g in fv2_ind.groupby("trade_date_str", sort=False):
        cls_mask = g["industry"] != "未分类"
        sub = g.loc[cls_mask].copy()
        sub["rs20_rk"] = sub["ind_rs20_mean"].rank(pct=True)
        sub["br_rk"] = sub["ind_breadth_ma20"].rank(pct=True)
        sub["amt_rk"] = sub["ind_amt_share_accel"].rank(pct=True)
        d_rs, d_br01, d_brrk, d_amt, d_rsbr, d_r5amt = {}, {}, {}, {}, {}, {}
        fs_r5_day = lookups["fs_ret5d_rank"].get(str(dt_s), {})
        for row in sub.itertuples(index=False):
            ind = str(row.industry)
            rs_v = float(row.rs20_rk) if pd.notna(row.rs20_rk) else 0.5
            br01_v = float(np.clip(row.ind_breadth_ma20 if pd.notna(row.ind_breadth_ma20) else 0.5, 0.0, 1.0))
            brrk_v = float(row.br_rk) if pd.notna(row.br_rk) else 0.5
            amt_v = float(row.amt_rk) if pd.notna(row.amt_rk) else 0.5
            r5_v = fs_r5_day.get(ind, 0.5)
            d_rs[ind] = rs_v
            d_br01[ind] = br01_v
            d_brrk[ind] = brrk_v
            d_amt[ind] = amt_v
            d_rsbr[ind] = 0.5 * rs_v + 0.5 * br01_v
            d_r5amt[ind] = 0.5 * r5_v + 0.5 * amt_v
        for d_map in (d_rs, d_br01, d_brrk, d_amt, d_rsbr, d_r5amt):
            d_map["未分类"] = 0.5
        lookups["fv2_rs20_rank"][str(dt_s)] = d_rs
        lookups["fv2_breadth_01"][str(dt_s)] = d_br01
        lookups["fv2_breadth_rank"][str(dt_s)] = d_brrk
        lookups["fv2_amt_accel_rank"][str(dt_s)] = d_amt
        lookups["fv2_rs20_breadth"][str(dt_s)] = d_rsbr
        lookups["mix_ret5_amt"][str(dt_s)] = d_r5amt

    # 3. Clean dividend-adjusted 5d industry momentum rank on sector_stocks industry
    rp = pd.read_parquet(
        CACHE_DIR / "research_panel_7yr_2020-01-02_2026-11-26.parquet",
        columns=["code", "trade_date", "adj_close"],
    )
    rp["code"] = rp["code"].astype(str)
    rp["trade_date_str"] = rp["trade_date"].astype(str).str[:10]
    rp = rp.sort_values(["code", "trade_date_str"], kind="mergesort")
    rp["adj_ret_5d"] = rp.groupby("code", sort=False)["adj_close"].pct_change(5) * 100.0
    rp_off = rp[rp["trade_date_str"].isin(off_dates)][["code", "trade_date_str", "adj_ret_5d"]]
    code_ind = pit_df.loc[
        pit_df["trade_date_str"].isin(off_dates), ["code", "trade_date_str", "industry"]
    ].copy()
    code_ind["code"] = code_ind["code"].astype(str)
    merged_adj = code_ind.merge(rp_off, on=["code", "trade_date_str"], how="left")
    adj_ind = merged_adj[merged_adj["industry"] != "未分类"].groupby(
        ["trade_date_str", "industry"], as_index=False
    )["adj_ret_5d"].mean()
    adj_ind["adj_r5_rk"] = adj_ind.groupby("trade_date_str")["adj_ret_5d"].rank(pct=True)
    for dt_s, g in adj_ind.groupby("trade_date_str", sort=False):
        mp = {str(r.industry): float(r.adj_r5_rk) if pd.notna(r.adj_r5_rk) else 0.5 for r in g.itertuples(index=False)}
        mp["未分类"] = 0.5
        lookups["adj_ret5d_rank"][str(dt_s)] = mp

    print("[CausalInd] Done precomputing causal industry maps.", flush=True)
    return lookups


def summarize_offensive_trades(
    trades: list[dict[str, Any]],
    b0_trade_keys: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """统计进攻期个股逐笔交易指标（含胜率、PF、行业集中度、重合度及 Ex-Top1/2/3 生存测试）。"""
    stk = [t for t in trades if t.get("leg") == "offensive_stock"]
    if not stk:
        return {
            "n_off_records": 0,
            "win_rate_pct": 0.0,
            "avg_ret_pct": 0.0,
            "med_ret_pct": 0.0,
            "pf_pnl": 0.0,
            "pf_ex_top1": 0.0,
            "pf_ex_top2": 0.0,
            "pf_ex_top3": 0.0,
            "pf_ret": 0.0,
            "uniq_industries": 0,
            "top3_ind_share_pct": 0.0,
            "overlap_vs_b0_pct": 0.0,
        }
    rets = np.array([float(t.get("ret_pct") or 0.0) for t in stk], dtype=float)
    pnls = np.array([float(t.get("pnl_yuan") or 0.0) for t in stk], dtype=float)
    inds = pd.Series([str(t.get("industry") or "未分类") for t in stk])
    ind_counts = inds.value_counts()
    top3_share = float(ind_counts.head(3).sum() / len(stk) * 100.0)

    def _pf(arr: np.ndarray) -> float:
        pos = float(arr[arr > 0].sum())
        neg = float(np.abs(arr[arr < 0]).sum())
        if neg <= 1e-9:
            return round(pos, 2) if pos > 0 else 0.0
        return round(pos / neg, 3)

    sorted_pnls = np.sort(pnls)[::-1]
    keys = {(str(t.get("entry_date") or ""), str(t.get("code") or "")) for t in stk}
    overlap = (len(keys & b0_trade_keys) / len(b0_trade_keys) * 100.0) if b0_trade_keys else 100.0

    return {
        "n_off_records": int(len(stk)),
        "n_unique_entries": int(len(keys)),
        "win_rate_pct": round(float((rets > 0).mean() * 100.0), 2),
        "avg_ret_pct": round(float(np.mean(rets)), 2),
        "med_ret_pct": round(float(np.median(rets)), 2),
        "avg_hold_days": round(float(np.mean([float(t.get("days_held") or 0.0) for t in stk])), 2),
        "pf_pnl": _pf(pnls),
        "pf_ex_top1": _pf(sorted_pnls[1:]) if len(sorted_pnls) > 1 else 0.0,
        "pf_ex_top2": _pf(sorted_pnls[2:]) if len(sorted_pnls) > 2 else 0.0,
        "pf_ex_top3": _pf(sorted_pnls[3:]) if len(sorted_pnls) > 3 else 0.0,
        "total_pnl_yuan": round(float(pnls.sum()), 1),
        "ex_top3_pnl_yuan": round(float(sorted_pnls[3:].sum()) if len(sorted_pnls) > 3 else 0.0, 1),
        "pf_ret": _pf(rets),
        "uniq_industries": int(inds.nunique()),
        "top3_ind_share_pct": round(top3_share, 2),
        "overlap_vs_b0_pct": round(float(overlap), 2),
        "top_industries": ind_counts.head(5).to_dict(),
    }


def make_specs() -> list[AblationSpec]:
    """构建完整、反过拟合的消融方案矩阵（含参数高原、因子对照与负权重对照组）。"""
    specs = [
        AblationSpec("B0_baseline", "Baseline", "AR4.8 现役基线(CleanDual 0.60 + 无行业加权)", "none", 0.0),
    ]
    # Family A: 行业5日动量分位 (industry_ret_5d_rank)
    for w in (0.05, 0.10, 0.15, 0.20, 0.30):
        specs.append(AblationSpec(f"A_ret5d_w{int(round(w*100)):02d}", "FamA_Ret5dRank", f"行业5日动量分位 +{w:.2f}", "fs_ret5d_rank", w))
    specs.append(AblationSpec("A_adj_ret5d_w15", "FamA_Ret5dRank", "因果adj_close 5日行业动量分位 +0.15(口径核验)", "adj_ret5d_rank", 0.15))
    specs.append(AblationSpec("A_ret5d_22plus_w15", "FamA_Ret5dRank", "行业5日动量分位 +0.15(仅2022+ CleanDual生效日)", "fs_ret5d_rank", 0.15, cd_active_only=True))
    specs.append(AblationSpec("A_neg_ret5d_w15", "FamA_Control", "行业5日动量分位反向对照 -0.15", "fs_ret5d_rank", -0.15))

    # Family B: 行业站上MA20宽度 (industry_above_ma20_pct / 100)
    for w in (0.05, 0.10, 0.15, 0.20, 0.30):
        specs.append(AblationSpec(f"B_abv20_w{int(round(w*100)):02d}", "FamB_BreadthMA20", f"行业MA20宽度(0~1) +{w:.2f}", "fs_abv20_01", w))
    specs.append(AblationSpec("B_breadth_rk_w15", "FamB_BreadthMA20", "行业MA20宽度截面分位(fv2) +0.15", "fv2_breadth_rank", 0.15))
    specs.append(AblationSpec("B_neg_abv20_w15", "FamB_Control", "行业MA20宽度反向对照 -0.15", "fs_abv20_01", -0.15))

    # Family C: 双因子温和行业景气复合 (0.5 * ind_ret_5d_rank + 0.5 * above_ma20_01)
    for w in (0.05, 0.10, 0.15, 0.20, 0.30):
        specs.append(AblationSpec(f"C_combo_w{int(round(w*100)):02d}", "FamC_ComboRet5Breadth", f"5d动量+MA20宽度复合 +{w:.2f}", "fs_combo_01", w))
    # 候选池内截面分位化复合参数高原审计 (0.05~0.30)
    for w in (0.05, 0.10, 0.15, 0.20, 0.30):
        specs.append(AblationSpec(f"C_combo_poolrk_w{int(round(w*100)):02d}", "FamC_ComboPoolRank", f"候选池内截面分位化复合 +{w:.2f}", "fs_combo_01", w, pool_rank=True))

    # Family D: 中周期行业相对强弱 & 行业资金吸金加速度
    for w in (0.10, 0.15, 0.20):
        specs.append(AblationSpec(f"D_rs20_w{int(round(w*100)):02d}", "FamD_MidMomFlow", f"行业20日超额RS分位 +{w:.2f}", "fv2_rs20_rank", w))
    specs.append(AblationSpec("D_amt_accel_w15", "FamD_MidMomFlow", "行业成交额占比5d/20d吸金加速度分位 +0.15", "fv2_amt_accel_rank", 0.15))
    specs.append(AblationSpec("D_rs20_breadth_w15", "FamD_MidMomFlow", "行业20日RS+MA20宽度复合 +0.15", "fv2_rs20_breadth", 0.15))
    specs.append(AblationSpec("D_ret5_amt_w15", "FamD_MidMomFlow", "行业5d动量+吸金加速度复合 +0.15", "mix_ret5_amt", 0.15))

    # Family E: 结构控制（不改F3A/F2A Top8入围集，仅调整混排优先顺序）与负向复合对照
    specs.append(AblationSpec("E_post_combo_w15", "FamE_Structure", "保持Top8入围不变仅调整混排槽位优先级(复合 +0.15)", "fs_combo_01", 0.15, placement="post_interleave"))
    specs.append(AblationSpec("E_neg_combo_w15", "FamE_Control", "双因子行业景气反向对照 -0.15", "fs_combo_01", -0.15))

    return specs


def build_selectors(
    cd_lookup: dict[str, dict[str, float]],
    pv_corr_lookup: dict[str, dict[str, float]],
    ind_lookups: dict[str, dict[str, dict[str, float]]],
):
    """构造完全对齐 AR4.8 的选股器工厂与冰点白盒选股器。"""

    def _sel_f2a(df: pd.DataFrame) -> pd.DataFrame:
        m = (
            (~df["has_earnings_mine"])
            & (df["pit_days_since_notice"] <= 185)
            & (df["net_profit_yoy_pct"] >= 30.0)
            & (df["revenue_yoy_pct"] >= 15.0)
            & (df["roe_pct"] >= 6.0)
            & (df["net_profit"] >= 50_000_000.0)
            & (df["amt_20d_yi"] >= 2.0)
            & (df["above_ma20"] > 0)
            & (df["ma_bull_align"] > 0)
            & (df["ret_20d_pct"].between(3.0, 35.0))
        )
        sub = df.loc[m].copy()
        if sub.empty:
            return sub
        sub["score"] = 0.55 * sub["rs20_rank"].fillna(0.5) + 0.45 * sub["np_yoy_rank"].fillna(0.5)
        return sub.sort_values("score", ascending=False)

    def _sel_f3a(df: pd.DataFrame) -> pd.DataFrame:
        m = (
            (~df["has_earnings_mine"])
            & (df["pit_days_since_notice"] <= 185)
            & (df["net_profit_yoy_pct"] >= 30.0)
            & (df["revenue_yoy_pct"] >= 15.0)
            & (df["roe_pct"] >= 8.0)
            & (df["net_profit"] >= 50_000_000.0)
            & (df["amt_20d_yi"] >= 2.0)
            & (df["ma20_bias_pct"] < df["ma60_bias_pct"])
            & (df["ma10_bias_pct"].between(-3.0, 2.0))
            & (df["ret_1d_pct"] > 0.5)
            & (df["vol_ratio_20d"] <= 1.3)
        )
        if "dist_to_hi20_pct" in df.columns:
            m = m & (df["dist_to_hi20_pct"] >= -20.0)
        sub = df.loc[m].copy()
        if sub.empty:
            return sub
        sub["score"] = 0.5 * sub["np_yoy_rank"].fillna(0.5) + 0.5 * sub["rs20_rank"].fillna(0.5)
        return sub.sort_values("score", ascending=False)

    def _interleave(a: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
        if a.empty:
            return b
        if b.empty:
            return a
        rows_b, seen_b = [], set()
        for k in range(max(len(a), len(b))):
            if k < len(a):
                c = str(a.iloc[k]["code"])
                if c not in seen_b:
                    rows_b.append(a.iloc[[k]])
                    seen_b.add(c)
            if k < len(b):
                c = str(b.iloc[k]["code"])
                if c not in seen_b:
                    rows_b.append(b.iloc[[k]])
                    seen_b.add(c)
        return pd.concat(rows_b, ignore_index=True) if rows_b else a

    def _rerank_panic_wb(sub_df: pd.DataFrame) -> pd.DataFrame:
        if sub_df.empty:
            return sub_df
        out = sub_df.copy()
        dt_s = str(out["trade_date_str"].iloc[0])
        pmap = pv_corr_lookup.get(dt_s) or {}
        roe_rk = pd.to_numeric(out["roe_pct"], errors="coerce").rank(pct=True).fillna(0.5)
        pv_s = out["code"].astype(str).map(pmap)
        neg_pv_rk = (-pv_s).rank(pct=True).fillna(0.5) if pv_s.notna().sum() >= 2 else pd.Series(0.5, index=out.index)
        out["score"] = out["score"].astype(float) + 0.30 * roe_rk + 0.25 * neg_pv_rk
        return out.sort_values("score", ascending=False)

    def _sel_pan(df_d: pd.DataFrame) -> pd.DataFrame:
        return _interleave(_rerank_panic_wb(_sel_f3a(df_d)).head(8), _rerank_panic_wb(_sel_f2a(df_d)).head(8))

    def _apply_ind_weight(df_sub: pd.DataFrame, dt_s: str, spec: AblationSpec, base_scores: pd.Series) -> pd.Series:
        if spec.weight == 0.0 or spec.metric == "none" or df_sub.empty:
            return base_scores
        ind_map = ind_lookups[spec.metric].get(dt_s)
        if not ind_map:
            return base_scores
        raw_ind = df_sub["industry"].astype(str).map(ind_map).fillna(0.5)
        if spec.pool_rank and len(raw_ind) >= 2 and raw_ind.nunique() >= 2:
            ind_val = raw_ind.rank(pct=True)
        else:
            ind_val = raw_ind
        return base_scores + spec.weight * ind_val

    def make_offensive_selector(spec: AblationSpec):
        def _rerank_leg(sub_df: pd.DataFrame) -> pd.DataFrame:
            if sub_df.empty:
                return sub_df
            dt_s = str(sub_df["trade_date_str"].iloc[0])
            cmap = cd_lookup.get(dt_s)
            has_cd = bool(cmap) and len(cmap) >= 2
            if not has_cd and spec.weight == 0.0:
                return sub_df
            out = sub_df.copy()
            s = out["score"].astype(float)
            if has_cd:
                cd_s = out["code"].astype(str).map(cmap)
                if len(out) >= 2 and cd_s.notna().sum() >= 2:
                    s = s + 0.60 * cd_s.rank(pct=True).fillna(0.5)
            if spec.placement == "per_leg" and spec.weight != 0.0:
                if (not spec.cd_active_only) or has_cd:
                    s = _apply_ind_weight(out, dt_s, spec, s)
            out["score"] = s
            return out.sort_values("score", ascending=False)

        def _sel_off(df_d: pd.DataFrame) -> pd.DataFrame:
            a = _rerank_leg(_sel_f3a(df_d)).head(8)
            b = _rerank_leg(_sel_f2a(df_d)).head(8)
            blended = _interleave(a, b)
            if spec.placement == "post_interleave" and spec.weight != 0.0 and not blended.empty:
                dt_s = str(blended["trade_date_str"].iloc[0])
                has_cd = bool(cd_lookup.get(dt_s))
                if (not spec.cd_active_only) or has_cd:
                    n_b = len(blended)
                    pos_score = pd.Series(1.0 - np.arange(n_b) / max(n_b, 1), index=blended.index, dtype=float)
                    blended = blended.copy()
                    blended["score"] = _apply_ind_weight(blended, dt_s, spec, pos_score)
                    blended = blended.sort_values("score", ascending=False)
            return blended

        return _sel_off

    return _sel_pan, make_offensive_selector


def run_single_spec(
    spec: AblationSpec,
    *,
    day_df: pd.DataFrame,
    sig_map: dict[str, dict[str, float]],
    by_date_pit: dict[str, pd.DataFrame],
    px_lookup: dict,
    div_lookup: dict,
    piv_o: pd.DataFrame,
    piv_c: pd.DataFrame,
    code_to_class: dict,
    dates: list[str],
    sl_wb: dict,
    cap_fn: Any,
    sel_off_fn: Any,
    cost_label: str,
    b0_trade_keys: set[tuple[str, str]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], set[tuple[str, str]]]:
    """在物理单账户 simulate_ar45_physical 中执行单组实验并萃取多维指标。"""
    t0 = time.perf_counter()
    nav, meta = simulate_ar45_physical(
        day_df,
        sig_map,
        by_date_pit,
        px_lookup,
        div_lookup,
        piv_o,
        piv_c,
        code_to_class,
        name=f"{spec.exp_id}_{cost_label}",
        stock_cap_fn=cap_fn,
        erp_active_exit=True,
        etf_policy="def_ram_top2_invvol",
        etf_vol_target=0.18,
        etf_vol_target_def_only=True,
        southbound_hk_filter=True,
        southbound_hk_boost=0.25,
        panic_ab_sleeve_map=sl_wb,
        panic_ab_weight=0.50,
        custom_selector_fn=sel_off_fn,
        max_slots=4,
        hard_stop_pct=-0.10,
        base_trail_pct=0.10,
        max_hold_days=60,
        rebal_every=5,
        record_trades=True,
    )
    elapsed = time.perf_counter() - t0

    m_7y = _eval_nav(nav)
    m_is = slice_metrics(nav, dates, "2020-01-01", "2024-12-31")
    m_val = slice_metrics(nav, dates, "2025-01-01", "2025-12-31")
    m_oos = slice_metrics(nav, dates, "2026-01-01", "2026-12-31")
    m_anc = slice_metrics(nav, dates, "2020-01-01", "2022-12-31")
    m_wf5 = slice_metrics(nav, dates, "2022-01-04", "2026-12-31")

    trades = meta.get("trades", [])
    stk_keys = {
        (str(t.get("entry_date") or ""), str(t.get("code") or ""))
        for t in trades
        if t.get("leg") == "offensive_stock"
    }
    tr_audit = summarize_offensive_trades(trades, b0_trade_keys=b0_trade_keys)

    row: dict[str, Any] = {
        "exp_id": spec.exp_id,
        "family": spec.family,
        "desc": spec.desc,
        "metric": spec.metric,
        "weight": spec.weight,
        "placement": spec.placement,
        "pool_rank": spec.pool_rank,
        "cd_active_only": spec.cd_active_only,
        "cost_tier": cost_label,
        "elapsed_s": round(elapsed, 2),
        "stock_trades_meta": int(meta.get("stock_trades", 0)),
        "panic_triggers": int(meta.get("panic_ab_triggers", 0)),
    }
    for prefix, md in [
        ("y7", m_7y),
        ("is", m_is),
        ("val", m_val),
        ("oos", m_oos),
        ("anc2022", m_anc),
        ("wf5", m_wf5),
    ]:
        row[f"{prefix}_ret_pct"] = md["cum_ret_pct"]
        row[f"{prefix}_ann_pct"] = md["ann_ret_pct"]
        row[f"{prefix}_dd_pct"] = md["max_dd_pct"]
        row[f"{prefix}_calmar"] = md["calmar"]
        row[f"{prefix}_sharpe"] = md["sharpe"]

    yearly_rows = []
    for yr in ["2020", "2021", "2022", "2023", "2024", "2025", "2026"]:
        my = slice_metrics(nav, dates, f"{yr}-01-01", f"{yr}-12-31")
        row[f"ret_{yr}"] = my["cum_ret_pct"]
        yearly_rows.append({
            "exp_id": spec.exp_id,
            "cost_tier": cost_label,
            "year": yr,
            "ret_pct": my["cum_ret_pct"],
            "max_dd_pct": my["max_dd_pct"],
            "sharpe": my["sharpe"],
            "calmar": my["calmar"],
        })

    for k, v in tr_audit.items():
        if k != "top_industries":
            row[f"tr_{k}"] = v
    row["_top_industries"] = tr_audit.get("top_industries", {})

    return row, yearly_rows, stk_keys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=["all", "stage1", "stage2"], default="all")
    args = parser.parse_args()

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stage1_cache_path = REPORT_DIR / "_stage1_1x_cache.pkl"
    print(f"[Init] Loading 7-year simulation environment (stage={args.stage})...", flush=True)
    with open(CACHE_DIR / "ar46_7yr_sim_env.pkl", "rb") as f:
        env = pickle.load(f)

    dates: list[str] = env["dates"]
    reg_map: dict[str, str] = env["reg_map"]
    pit_df: pd.DataFrame = env["pit_df"].copy()
    pit_df["code"] = pit_df["code"].astype(str)
    if "trade_date_str" not in pit_df.columns:
        pit_df["trade_date_str"] = pit_df["trade_date"].astype(str).str[:10]
    by_date_pit = {dt: g for dt, g in pit_df.groupby("trade_date_str", sort=False)}
    day_df = env["day_df"]
    breadth_map = env["breadth_map"]
    px_lookup = env["px_lookup"]
    div_lookup = env["div_lookup"]
    code_to_class = env["code_to_class"]
    sig_map = env["sig_map"]
    piv_o = norm_piv(env["piv_o"])
    piv_c = norm_piv(env["piv_c"])

    # Build CleanDual lookup
    wf_df = pd.read_parquet(
        CACHE_DIR / "phase2_wf_preds_7yr.parquet",
        columns=["code", "trade_date", "wf_base60_mse", "wf_v2_ranker"],
    )
    wf_df["trade_date_str"] = wf_df["trade_date"].astype(str).str[:10]
    wf_df = wf_df[wf_df["trade_date_str"] >= dates[0]].copy()
    g_wf = wf_df.groupby("trade_date_str", sort=False)
    wf_df["cd_score"] = (
        0.50 * g_wf["wf_base60_mse"].rank(pct=True) + 0.50 * g_wf["wf_v2_ranker"].rank(pct=True)
    ).astype(np.float32)
    wf_df = wf_df.dropna(subset=["cd_score"])
    cd_lookup = {
        dt_k: dict(zip(g["code"].astype(str), g["cd_score"].astype(float)))
        for dt_k, g in wf_df.groupby("trade_date_str", sort=False)
    }

    # Build corr_pv_5d lookup for panic whitebox
    pv_df = pd.read_parquet(
        CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet",
        columns=["code", "trade_date", "corr_pv_5d"],
    )
    pv_df["trade_date_str"] = pv_df["trade_date"].astype(str).str[:10]
    pv_df = pv_df[pv_df["trade_date_str"] >= dates[0]].dropna(subset=["corr_pv_5d"])
    pv_corr_lookup = {
        dt_k: dict(zip(g["code"].astype(str), g["corr_pv_5d"].astype(float)))
        for dt_k, g in pv_df.groupby("trade_date_str", sort=False)
    }

    ind_lookups = build_causal_industry_lookups(dates, reg_map, pit_df)
    _sel_pan, make_sel_off = build_selectors(cd_lookup, pv_corr_lookup, ind_lookups)

    def _cap_ar45(dt: str, reg: str, s: dict[str, float]) -> float:
        if reg not in ("offensive", "extreme_offensive"):
            return 0.0
        erp = s.get("erp_pct", 5.5)
        if 0 < erp < 5.0:
            return 0.0
        p = s.get("nt_ratio_pctile_250d", 50.0)
        return 0.65 if p >= 70.0 else (0.35 if p < 30.0 else 0.50)

    specs = make_specs()

    # ==================== STAGE 1: 1x 全矩阵 7Y 物理单账户消融 ====================
    if args.stage in ("all", "stage1"):
        print(f"\n================ [Stage 1] 1x 默认成本全矩阵消融 ({len(specs)}组) ================", flush=True)
        sl_wb_1x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, breadth_map, by_date_pit, _sel_pan)

        rows_1x: list[dict[str, Any]] = []
        yearly_1x: list[dict[str, Any]] = []
        b0_keys: set[tuple[str, str]] | None = None

        for idx, spec in enumerate(specs, 1):
            sel_off_fn = make_sel_off(spec)
            row, y_rows, stk_keys = run_single_spec(
                spec,
                day_df=day_df,
                sig_map=sig_map,
                by_date_pit=by_date_pit,
                px_lookup=px_lookup,
                div_lookup=div_lookup,
                piv_o=piv_o,
                piv_c=piv_c,
                code_to_class=code_to_class,
                dates=dates,
                sl_wb=sl_wb_1x,
                cap_fn=_cap_ar45,
                sel_off_fn=sel_off_fn,
                cost_label="1x",
                b0_trade_keys=b0_keys,
            )
            if spec.exp_id == "B0_baseline":
                b0_keys = stk_keys
                assert abs(row["y7_ret_pct"] - 535.72) < 0.05, f"Baseline mismatch: {row['y7_ret_pct']}"
                assert abs(row["y7_dd_pct"] - 20.25) < 0.05, f"Baseline DD mismatch: {row['y7_dd_pct']}"
                assert row["stock_trades_meta"] == 174, f"Baseline trades mismatch: {row['stock_trades_meta']}"

            rows_1x.append(row)
            yearly_1x.extend(y_rows)
            print(
                f"[{idx:02d}/{len(specs)}] {spec.exp_id:22s} | "
                f"7Y:{row['y7_ret_pct']:+7.2f}% DD:{row['y7_dd_pct']:5.2f}% Cal:{row['y7_calmar']:4.2f} Sh:{row['y7_sharpe']:4.2f} | "
                f"IS:{row['is_ret_pct']:+6.2f}% VAL:{row['val_ret_pct']:+6.2f}% OOS26:{row['oos_ret_pct']:+6.2f}% | "
                f"PF:{row['tr_pf_pnl']:4.2f} ExT3:{row['tr_pf_ex_top3']:4.2f} Ov:{row['tr_overlap_vs_b0_pct']:5.1f}%",
                flush=True,
            )

        with stage1_cache_path.open("wb") as fh:
            pickle.dump({"rows_1x": rows_1x, "yearly_1x": yearly_1x}, fh)
    else:
        with stage1_cache_path.open("rb") as fh:
            st1 = pickle.load(fh)
        rows_1x = st1["rows_1x"]
        yearly_1x = st1["yearly_1x"]
        print(f"[Stage 1] Loaded {len(rows_1x)} cached 1x results from {stage1_cache_path}", flush=True)

    df_1x = pd.DataFrame(rows_1x)
    rows_1x_export = [{k: v for k, v in r.items() if k != "_top_industries"} for r in rows_1x]
    _write_csv(rows_1x_export, REPORT_DIR / "ar48_cleandual_industry_ablation_1x.csv")

    trade_audit_cols = [c for c in rows_1x_export[0].keys() if c in ("exp_id", "family", "desc") or c.startswith("tr_") or c.startswith("y7_") or c in ("is_ret_pct", "val_ret_pct", "oos_ret_pct", "wf5_ret_pct", "anc2022_ret_pct")]
    _write_csv(rows_1x_export, REPORT_DIR / "ar48_cleandual_industry_trade_audit.csv", cols=trade_audit_cols)

    if args.stage == "stage1":
        _write_csv(yearly_1x, REPORT_DIR / "ar48_cleandual_industry_ablation_yearly.csv")
        print("[Stage 1 Only] Done.", flush=True)
        return

    # ==================== STAGE 2: 3x 滑点压力测试 ====================
    # 无偏筛选：覆盖基线 + A/B/C/C_poolrk 各参数高原核心(w=0.10/0.15/0.20) + D/E代表 + 任何1x 7Y Calmar前5与IS/VAL/OOS综合最优
    fixed_3x_ids = {
        "B0_baseline",
        "A_ret5d_w10", "A_ret5d_w15", "A_ret5d_w20", "A_adj_ret5d_w15", "A_neg_ret5d_w15",
        "B_abv20_w10", "B_abv20_w15", "B_abv20_w20", "B_neg_abv20_w15",
        "C_combo_w10", "C_combo_w15", "C_combo_w20",
        "C_combo_poolrk_w05", "C_combo_poolrk_w10", "C_combo_poolrk_w15", "C_combo_poolrk_w20",
        "D_rs20_w15", "D_amt_accel_w15", "D_rs20_breadth_w15", "D_ret5_amt_w15",
        "E_post_combo_w15", "E_neg_combo_w15",
    }
    top_7y = df_1x.sort_values(["y7_calmar", "y7_ret_pct"], ascending=False)["exp_id"].head(5).tolist()
    top_oos = df_1x.sort_values(["oos_calmar", "oos_ret_pct"], ascending=False)["exp_id"].head(3).tolist()
    top_is = df_1x.sort_values(["is_calmar", "is_ret_pct"], ascending=False)["exp_id"].head(3).tolist()
    stress_ids = fixed_3x_ids | set(top_7y) | set(top_oos) | set(top_is)
    stress_specs = [s for s in specs if s.exp_id in stress_ids]

    rows_3x: list[dict[str, Any]] = []
    yearly_all: list[dict[str, Any]] = list(yearly_1x)
    for cost_mode, cost_label in [("full", "3x_full"), ("slippage_only", "3x_slip")]:
        print(f"\n================ [Stage 2] {cost_label} 压力测试 ({len(stress_specs)}组) ================", flush=True)
        with scale_costs(3.0, cost_mode) as scaled_c:
            print(f"  Scaled costs (buy, sell, etf) = {scaled_c}", flush=True)
            sl_wb_3x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, breadth_map, by_date_pit, _sel_pan)
            b0_keys_c: set[tuple[str, str]] | None = None
            for idx, spec in enumerate(stress_specs, 1):
                sel_off_fn = make_sel_off(spec)
                row, y_rows, stk_keys = run_single_spec(
                    spec,
                    day_df=day_df,
                    sig_map=sig_map,
                    by_date_pit=by_date_pit,
                    px_lookup=px_lookup,
                    div_lookup=div_lookup,
                    piv_o=piv_o,
                    piv_c=piv_c,
                    code_to_class=code_to_class,
                    dates=dates,
                    sl_wb=sl_wb_3x,
                    cap_fn=_cap_ar45,
                    sel_off_fn=sel_off_fn,
                    cost_label=cost_label,
                    b0_trade_keys=b0_keys_c,
                )
                if spec.exp_id == "B0_baseline":
                    b0_keys_c = stk_keys
                rows_3x.append(row)
                yearly_all.extend(y_rows)
                print(
                    f"  [{idx:02d}/{len(stress_specs)}] {spec.exp_id:22s} ({cost_label}) | "
                    f"7Y:{row['y7_ret_pct']:+7.2f}% DD:{row['y7_dd_pct']:5.2f}% Cal:{row['y7_calmar']:4.2f} Sh:{row['y7_sharpe']:4.2f} | "
                    f"IS:{row['is_ret_pct']:+6.2f}% VAL:{row['val_ret_pct']:+6.2f}% OOS26:{row['oos_ret_pct']:+6.2f}%",
                    flush=True,
                )

    df_3x = pd.DataFrame(rows_3x)
    rows_3x_export = [{k: v for k, v in r.items() if k != "_top_industries"} for r in rows_3x]
    _write_csv(rows_3x_export, REPORT_DIR / "ar48_cleandual_industry_ablation_3x.csv")
    _write_csv(yearly_all, REPORT_DIR / "ar48_cleandual_industry_ablation_yearly.csv")

    summary_payload = {
        "study": "AR4.8 进攻期 CleanDual 温和行业景气/动量加权 7 年物理单账户离线消融",
        "period": f"{dates[0]} ~ {dates[-1]} ({len(dates)} trading days)",
        "baseline_verified": rows_1x[0],
        "specs": [asdict(s) for s in specs],
        "results_1x": df_1x.to_dict(orient="records"),
        "results_3x": df_3x.to_dict(orient="records"),
    }
    (REPORT_DIR / "ar48_cleandual_industry_ablation_summary.json").write_text(
        json.dumps(summary_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n[Done] Reports saved under: {REPORT_DIR}", flush=True)


if __name__ == "__main__":
    main()
