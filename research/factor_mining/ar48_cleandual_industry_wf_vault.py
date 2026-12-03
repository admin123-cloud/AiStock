# -*- coding: utf-8 -*-
"""AR4.8 进攻期 CleanDual 温和行业加权：Walk-Forward + 近期黑箱隔离一次性开箱研究。

严格遵循 Owner 2026-12-01 方法论硬性纠偏铁律：
1. 严禁使用完整 4Y / 7Y 混跑调参/筛选，严禁把 2025~2026 混入筛选/对比选优池；
2. 双隔离协议：
   - 协议 A (Walk-Forward 滚动前向验证，--phase wf_freeze)：
     * 物理截断至 2025-06-30，内存中完全不加载/不触碰 2025-07-01 ~ 2026-11-26 黑箱金库；
     * 严格按年递推：第 N 年 (2022, 2023, 2024, 2025H1) 的规则/权重仅由 < N 年（扩展前缀 2020~(N-1) 与 3年滚动 t-3~(N-1)）定型，仅在第 N 年纯样本外运行 1 次；
     * 仅基于 <= 2024-12-31 的 Walk-Forward 表现与邻域高原/3x韧性选出唯一候选方案并冻结参数签名（写入 JSON + SHA256 锁文件）；
   - 协议 B (近期黑箱金库一次性开箱，--phase vault_unlock)：
     * 将最近 17 个月 2025-07-01 ~ 2026-11-26（含 2025H2 牛市 + 2026 熊市/震荡，共 91 个进攻日）设为不可触碰黑箱禁区；
     * 读取冻结签名锁，严禁二次改参或重跑，一次性开箱对比 B0_baseline 与唯一冻结候选（1x / 3x_full / 3x_slip，含连续接续与独立 reset-cash 金库及 2026 子段），未过事前锁定门禁直接判 NO-GO。
3. 工程隔离红线：纯离线科研脚本，零修改 services/、scripts/pipeline_scheduler.py 或实盘参数。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import pickle
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone, timedelta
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
LOCK_PATH = REPORT_DIR / "ar48_wf_vault_frozen_lock.json"
RECEIPT_PATH = REPORT_DIR / "ar48_wf_vault_unlock_receipt.json"

BJ_TZ = timezone(timedelta(hours=8))

# 严格时间边界（事前锁定，严禁事后修改）
PRE_VAULT_END = "2025-06-30"
VAULT_START = "2025-07-01"
VAULT_END = "2026-11-26"
SUB_2026_START = "2026-01-01"

WEIGHT_GRID: tuple[float, ...] = (0.05, 0.10, 0.15, 0.20, 0.25)
PRIMARY_METRICS: tuple[str, ...] = (
    "fs_ret5d_rank",
    "fs_abv20_01",
    "fs_combo_01",
    "fv2_rs20_rank",
    "fv2_amt_accel_rank",
    "fv2_rs20_breadth",
)

# 预注册 Walk-Forward 步骤（均严格 < VAULT_START）
WF_STEPS: list[dict[str, str]] = [
    {"step": "2022", "oos_start": "2022-01-04", "oos_end": "2022-12-30", "exp_start": "2020-01-02", "roll_start": "2020-01-02", "train_end": "2021-12-31"},
    {"step": "2023", "oos_start": "2023-01-03", "oos_end": "2023-12-29", "exp_start": "2020-01-02", "roll_start": "2020-01-02", "train_end": "2022-12-30"},
    {"step": "2024", "oos_start": "2024-01-02", "oos_end": "2024-12-31", "exp_start": "2020-01-02", "roll_start": "2021-01-04", "train_end": "2023-12-29"},
    {"step": "2025H1", "oos_start": "2025-01-02", "oos_end": "2025-06-30", "exp_start": "2020-01-02", "roll_start": "2022-01-04", "train_end": "2024-12-31"},
]


@dataclass(frozen=True)
class IndSpec:
    """单个行业加权候选规则签名（严禁含未来状态）。"""

    spec_id: str
    metric: str
    weight: float
    placement: str = "per_leg"  # "per_leg" | "post_interleave"
    pool_rank: bool = False


def make_candidate_grid() -> list[IndSpec]:
    """构建事前锁定的低自由度行业加权搜索空间（含 B0 基线）。"""
    specs: list[IndSpec] = [
        IndSpec("B0_baseline", "none", 0.0, "per_leg", False),
    ]
    for m in PRIMARY_METRICS:
        for w in WEIGHT_GRID:
            specs.append(IndSpec(f"{m}__w{int(round(w*100)):02d}", m, w, "per_leg", False))
    for m in ("fs_combo_01", "fv2_rs20_breadth"):
        for w in WEIGHT_GRID:
            specs.append(IndSpec(f"{m}__pr__w{int(round(w*100)):02d}", m, w, "per_leg", True))
    for m in ("fs_combo_01", "fv2_rs20_breadth"):
        for w in (0.10, 0.15, 0.20):
            specs.append(IndSpec(f"{m}__post__w{int(round(w*100)):02d}", m, w, "post_interleave", False))
    return specs


def _write_csv(rows: list[dict[str, Any]], path: Path, cols: list[str] | None = None) -> None:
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
    """临时缩放全部交易摩擦成本模块全局变量，退出即恢复。"""
    mods = [ar1_mod, ar3_mod, ar45_mod, bb_mod]
    saved: list[tuple[Any, str, float]] = []
    if mode == "full":
        new_buy, new_sell, new_etf = 0.00105 * mult, 0.00155 * mult, 0.0006 * mult
    elif mode == "slippage_only":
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
    out = pd.DataFrame(
        df.apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float),
        index=pd.Index([str(x)[:10] for x in df.index]),
        columns=pd.Index([str(c) for c in df.columns]),
    )
    return out[~out.index.duplicated(keep="last")].sort_index()


def slice_metrics(nav: pd.Series, dates: list[str], start: str, end: str) -> dict[str, Any]:
    sub_dates = [d for d in dates if start <= d <= end]
    if not sub_dates:
        return {"cum_ret_pct": 0.0, "ann_ret_pct": 0.0, "max_dd_pct": 0.0, "sharpe": 0.0, "calmar": 0.0}
    i0 = dates.index(sub_dates[0])
    use_dates = ([dates[i0 - 1]] if i0 > 0 else []) + sub_dates
    sub_nav = nav.reindex(use_dates).dropna()
    return _eval_nav(sub_nav)


def load_isolated_env(max_date: str) -> dict[str, Any]:
    """加载并严格按 max_date 物理截断环境，防止任何 > max_date 数据泄漏到内存。"""
    with open(CACHE_DIR / "ar46_7yr_sim_env.pkl", "rb") as fh:
        env = pickle.load(fh)

    dates = [str(d) for d in env["dates"] if str(d) <= max_date]
    reg_map = {str(k): v for k, v in env["reg_map"].items() if str(k) <= max_date}
    breadth_map = {str(k): v for k, v in env["breadth_map"].items() if str(k) <= max_date}
    sig_map = {str(k): v for k, v in env["sig_map"].items() if str(k) <= max_date}

    day_df = env["day_df"].copy()
    day_df["trade_date"] = day_df["trade_date"].astype(str).str[:10]
    day_df = day_df[day_df["trade_date"] <= max_date].reset_index(drop=True)

    pit_df = env["pit_df"].copy()
    pit_df["code"] = pit_df["code"].astype(str)
    if "trade_date_str" not in pit_df.columns:
        pit_df["trade_date_str"] = pit_df["trade_date"].astype(str).str[:10]
    pit_df = pit_df[pit_df["trade_date_str"] <= max_date].copy()
    by_date_pit = {dt: g for dt, g in pit_df.groupby("trade_date_str", sort=False)}

    px_lookup = {k: v for k, v in env["px_lookup"].items() if str(k[1]) <= max_date}
    div_lookup = {k: v for k, v in env["div_lookup"].items() if str(k[1]) <= max_date}
    piv_o = norm_piv(env["piv_o"]).loc[:max_date]
    piv_c = norm_piv(env["piv_c"]).loc[:max_date]
    code_to_class = env["code_to_class"]

    # CleanDual predictions (strictly <= max_date, non-null)
    wf_df = pd.read_parquet(
        CACHE_DIR / "phase2_wf_preds_7yr.parquet",
        columns=["code", "trade_date", "wf_base60_mse", "wf_v2_ranker"],
    )
    wf_df["trade_date_str"] = wf_df["trade_date"].astype(str).str[:10]
    wf_df = wf_df[(wf_df["trade_date_str"] >= dates[0]) & (wf_df["trade_date_str"] <= max_date)].copy()
    g_wf = wf_df.groupby("trade_date_str", sort=False)
    wf_df["cd_score"] = (
        0.50 * g_wf["wf_base60_mse"].rank(pct=True) + 0.50 * g_wf["wf_v2_ranker"].rank(pct=True)
    ).astype(np.float32)
    wf_df = wf_df.dropna(subset=["cd_score"])
    cd_lookup = {
        dt_k: dict(zip(g["code"].astype(str), g["cd_score"].astype(float)))
        for dt_k, g in wf_df.groupby("trade_date_str", sort=False)
    }

    # Panic whitebox corr_pv_5d (strictly <= max_date)
    pv_df = pd.read_parquet(
        CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet",
        columns=["code", "trade_date", "corr_pv_5d"],
    )
    pv_df["trade_date_str"] = pv_df["trade_date"].astype(str).str[:10]
    pv_df = pv_df[(pv_df["trade_date_str"] >= dates[0]) & (pv_df["trade_date_str"] <= max_date)].dropna(subset=["corr_pv_5d"])
    pv_corr_lookup = {
        dt_k: dict(zip(g["code"].astype(str), g["corr_pv_5d"].astype(float)))
        for dt_k, g in pv_df.groupby("trade_date_str", sort=False)
    }

    return {
        "max_date": max_date,
        "dates": dates,
        "day_df": day_df,
        "reg_map": reg_map,
        "breadth_map": breadth_map,
        "sig_map": sig_map,
        "pit_df": pit_df,
        "by_date_pit": by_date_pit,
        "px_lookup": px_lookup,
        "div_lookup": div_lookup,
        "piv_o": piv_o,
        "piv_c": piv_c,
        "code_to_class": code_to_class,
        "cd_lookup": cd_lookup,
        "pv_corr_lookup": pv_corr_lookup,
    }


def build_causal_industry_lookups(
    dates: list[str],
    reg_map: dict[str, str],
    pit_df: pd.DataFrame,
    max_date: str,
) -> dict[str, dict[str, dict[str, float]]]:
    """构建严格因果且物理截断至 max_date 的进攻期行业景气/动量查表。"""
    off_dates = {d for d in dates if d <= max_date and reg_map.get(d) in ("offensive", "extreme_offensive")}
    lookups: dict[str, dict[str, dict[str, float]]] = {m: {} for m in (*PRIMARY_METRICS, "adj_ret5d_rank")}

    # 1. feature_store fields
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
        m_r5, m_a20, m_cmb = {}, {}, {}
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

    # 2. factor_panel_v2 causal sector metrics (strictly <= max_date)
    fv2_off = pd.read_parquet(
        CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet",
        columns=["trade_date", "industry", "ind_rs20_mean", "ind_breadth_ma20", "ind_amt_share_accel"],
    )
    fv2_off["trade_date_str"] = fv2_off["trade_date"].astype(str).str[:10]
    fv2_off = fv2_off[(fv2_off["trade_date_str"] <= max_date) & (fv2_off["trade_date_str"].isin(off_dates))].copy()
    fv2_off["industry"] = fv2_off["industry"].astype(str)
    fv2_ind = fv2_off.groupby(["trade_date_str", "industry"], as_index=False).first()

    for dt_s, g in fv2_ind.groupby("trade_date_str", sort=False):
        sub = g.loc[g["industry"] != "未分类"].copy()
        sub["rs20_rk"] = sub["ind_rs20_mean"].rank(pct=True)
        sub["amt_rk"] = sub["ind_amt_share_accel"].rank(pct=True)
        d_rs, d_amt, d_rsbr = {}, {}, {}
        for row in sub.itertuples(index=False):
            ind = str(row.industry)
            rs_v = float(row.rs20_rk) if pd.notna(row.rs20_rk) else 0.5
            br01_v = float(np.clip(row.ind_breadth_ma20 if pd.notna(row.ind_breadth_ma20) else 0.5, 0.0, 1.0))
            amt_v = float(row.amt_rk) if pd.notna(row.amt_rk) else 0.5
            d_rs[ind] = rs_v
            d_amt[ind] = amt_v
            d_rsbr[ind] = 0.5 * rs_v + 0.5 * br01_v
        for d_map in (d_rs, d_amt, d_rsbr):
            d_map["未分类"] = 0.5
        lookups["fv2_rs20_rank"][str(dt_s)] = d_rs
        lookups["fv2_amt_accel_rank"][str(dt_s)] = d_amt
        lookups["fv2_rs20_breadth"][str(dt_s)] = d_rsbr

    # 3. Clean dividend-adjusted 5d industry momentum rank (strictly <= max_date)
    rp = pd.read_parquet(
        CACHE_DIR / "research_panel_7yr_2020-01-02_2026-11-26.parquet",
        columns=["code", "trade_date", "adj_close"],
    )
    rp["trade_date_str"] = rp["trade_date"].astype(str).str[:10]
    rp = rp[rp["trade_date_str"] <= max_date].copy()
    rp["code"] = rp["code"].astype(str)
    rp = rp.sort_values(["code", "trade_date_str"], kind="mergesort")
    rp["adj_ret_5d"] = rp.groupby("code", sort=False)["adj_close"].pct_change(5) * 100.0
    rp_off = rp[rp["trade_date_str"].isin(off_dates)][["code", "trade_date_str", "adj_ret_5d"]]
    code_ind = pit_df.loc[
        pit_df["trade_date_str"].isin(off_dates), ["code", "trade_date_str", "industry"]
    ].copy()
    merged_adj = code_ind.merge(rp_off, on=["code", "trade_date_str"], how="left")
    adj_ind = merged_adj[merged_adj["industry"] != "未分类"].groupby(
        ["trade_date_str", "industry"], as_index=False
    )["adj_ret_5d"].mean()
    adj_ind["adj_r5_rk"] = adj_ind.groupby("trade_date_str")["adj_ret_5d"].rank(pct=True)
    for dt_s, g in adj_ind.groupby("trade_date_str", sort=False):
        mp = {str(r.industry): float(r.adj_r5_rk) if pd.notna(r.adj_r5_rk) else 0.5 for r in g.itertuples(index=False)}
        mp["未分类"] = 0.5
        lookups["adj_ret5d_rank"][str(dt_s)] = mp

    return lookups


def _sel_f2a_raw(df: pd.DataFrame) -> pd.DataFrame:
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


def _sel_f3a_raw(df: pd.DataFrame) -> pd.DataFrame:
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


def build_panic_whitebox_selector(pv_corr_lookup: dict[str, dict[str, float]]):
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
        return _interleave(_rerank_panic_wb(_sel_f3a_raw(df_d)).head(8), _rerank_panic_wb(_sel_f2a_raw(df_d)).head(8))

    return _sel_pan


def build_offensive_pool_cache(
    dates: list[str],
    reg_map: dict[str, str],
    by_date_pit: dict[str, pd.DataFrame],
    cd_lookup: dict[str, dict[str, float]],
) -> dict[str, tuple[pd.DataFrame, pd.DataFrame]]:
    """预缓存每个进攻日已过滤并附加 CleanDual 基准分的 F3A/F2A 候选表，零改变逻辑，提速 ~10x。"""
    keep_cols = [
        "code", "name", "industry", "trade_date_str",
        "pit_notice_date", "pit_report_date", "net_profit_yoy_pct", "score",
    ]
    out: dict[str, tuple[pd.DataFrame, pd.DataFrame]] = {}
    for dt in dates:
        if reg_map.get(dt) not in ("offensive", "extreme_offensive"):
            continue
        df_d = by_date_pit.get(dt)
        if df_d is None or df_d.empty:
            continue
        cmap = cd_lookup.get(dt)
        has_cd = bool(cmap) and len(cmap) >= 2

        def _prep(sub: pd.DataFrame) -> pd.DataFrame:
            if sub.empty:
                return pd.DataFrame(columns=keep_cols)
            cols_use = [c for c in keep_cols if c in sub.columns]
            w = sub[cols_use].copy()
            for mc in ("pit_notice_date", "pit_report_date"):
                if mc not in w.columns:
                    w[mc] = ""
            if has_cd:
                cd_s = w["code"].astype(str).map(cmap)
                if len(w) >= 2 and cd_s.notna().sum() >= 2:
                    w["score"] = w["score"].astype(float) + 0.60 * cd_s.rank(pct=True).fillna(0.5)
                    w = w.sort_values("score", ascending=False)
            w["base_cd_score"] = w["score"].astype(float)
            return w

        out[dt] = (_prep(_sel_f3a_raw(df_d)), _prep(_sel_f2a_raw(df_d)))
    return out


def make_schedule_selector(
    pool_cache: dict[str, tuple[pd.DataFrame, pd.DataFrame]],
    ind_lookups: dict[str, dict[str, dict[str, float]]],
    spec_by_date_fn: Any,
):
    """构造按交易日动态路由（支持静态单方案或 Walk-Forward 逐年冻结规则）的进攻选股器。"""

    def _apply_ind(sub: pd.DataFrame, dt_s: str, spec: IndSpec, base_s: pd.Series) -> pd.Series:
        if spec.weight == 0.0 or spec.metric == "none" or sub.empty:
            return base_s
        ind_map = ind_lookups[spec.metric].get(dt_s)
        if not ind_map:
            return base_s
        raw_ind = sub["industry"].astype(str).map(ind_map).fillna(0.5)
        if spec.pool_rank and len(raw_ind) >= 2 and raw_ind.nunique() >= 2:
            ind_val = raw_ind.rank(pct=True)
        else:
            ind_val = raw_ind
        return base_s + spec.weight * ind_val

    def _sel_off(df_d: pd.DataFrame) -> pd.DataFrame:
        if df_d is None or df_d.empty:
            return pd.DataFrame()
        dt_s = str(df_d["trade_date_str"].iloc[0])
        pair = pool_cache.get(dt_s)
        if pair is None:
            return pd.DataFrame()
        a_base, b_base = pair
        spec: IndSpec = spec_by_date_fn(dt_s)

        def _rerank(sub: pd.DataFrame) -> pd.DataFrame:
            if sub.empty:
                return sub
            if spec.weight == 0.0 or spec.placement != "per_leg":
                return sub
            out = sub.copy()
            out["score"] = _apply_ind(out, dt_s, spec, out["base_cd_score"].astype(float))
            return out.sort_values("score", ascending=False)

        a = _rerank(a_base).head(8)
        b = _rerank(b_base).head(8)
        blended = _interleave(a, b)
        if spec.placement == "post_interleave" and spec.weight != 0.0 and not blended.empty:
            n_b = len(blended)
            pos_score = pd.Series(1.0 - np.arange(n_b) / max(n_b, 1), index=blended.index, dtype=float)
            blended = blended.copy()
            blended["score"] = _apply_ind(blended, dt_s, spec, pos_score)
            blended = blended.sort_values("score", ascending=False)
        return blended

    return _sel_off


def _cap_ar45(dt: str, reg: str, s: dict[str, float]) -> float:
    if reg not in ("offensive", "extreme_offensive"):
        return 0.0
    erp = s.get("erp_pct", 5.5)
    if 0 < erp < 5.0:
        return 0.0
    p = s.get("nt_ratio_pctile_250d", 50.0)
    return 0.65 if p >= 70.0 else (0.35 if p < 30.0 else 0.50)


def summarize_offensive_trades(
    trades: list[dict[str, Any]],
    b0_trade_keys: set[tuple[str, str]] | None = None,
    min_entry_date: str | None = None,
    max_entry_date: str | None = None,
) -> dict[str, Any]:
    stk = [t for t in trades if t.get("leg") == "offensive_stock"]
    if min_entry_date:
        stk = [t for t in stk if str(t.get("entry_date") or "") >= min_entry_date]
    if max_entry_date:
        stk = [t for t in stk if str(t.get("entry_date") or "") <= max_entry_date]
    if not stk:
        return {
            "n_off_records": 0, "win_rate_pct": 0.0, "avg_ret_pct": 0.0, "med_ret_pct": 0.0,
            "avg_hold_days": 0.0, "pf_pnl": 0.0, "pf_ex_top1": 0.0, "pf_ex_top3": 0.0,
            "total_pnl_yuan": 0.0, "ex_top3_pnl_yuan": 0.0, "uniq_industries": 0,
            "top3_ind_share_pct": 0.0, "overlap_vs_b0_pct": 100.0,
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
        "win_rate_pct": round(float((rets > 0).mean() * 100.0), 2),
        "avg_ret_pct": round(float(np.mean(rets)), 2),
        "med_ret_pct": round(float(np.median(rets)), 2),
        "avg_hold_days": round(float(np.mean([float(t.get("days_held") or 0.0) for t in stk])), 2),
        "pf_pnl": _pf(pnls),
        "pf_ex_top1": _pf(sorted_pnls[1:]) if len(sorted_pnls) > 1 else 0.0,
        "pf_ex_top3": _pf(sorted_pnls[3:]) if len(sorted_pnls) > 3 else 0.0,
        "total_pnl_yuan": round(float(pnls.sum()), 1),
        "ex_top3_pnl_yuan": round(float(sorted_pnls[3:].sum()) if len(sorted_pnls) > 3 else 0.0, 1),
        "uniq_industries": int(inds.nunique()),
        "top3_ind_share_pct": round(top3_share, 2),
        "overlap_vs_b0_pct": round(float(overlap), 2),
    }


def run_sim_window(
    env: dict[str, Any],
    *,
    start_date: str,
    end_date: str,
    sl_wb: dict[str, Any],
    sel_off_fn: Any,
    name: str,
    record_trades: bool = False,
) -> tuple[pd.Series, dict[str, Any], list[str]]:
    """严格按 [start_date, end_date] 切片物理环境并执行 simulate_ar45_physical。"""
    dates_w = [d for d in env["dates"] if start_date <= d <= end_date]
    day_df_w = env["day_df"][(env["day_df"]["trade_date"] >= start_date) & (env["day_df"]["trade_date"] <= end_date)].reset_index(drop=True)
    piv_o_w = env["piv_o"].loc[:end_date]
    piv_c_w = env["piv_c"].loc[:end_date]
    sl_wb_w = {k: v for k, v in sl_wb.items() if start_date <= str(k) <= end_date}

    nav, meta = simulate_ar45_physical(
        day_df_w,
        env["sig_map"],
        env["by_date_pit"],
        env["px_lookup"],
        env["div_lookup"],
        piv_o_w,
        piv_c_w,
        env["code_to_class"],
        name=name,
        stock_cap_fn=_cap_ar45,
        erp_active_exit=True,
        etf_policy="def_ram_top2_invvol",
        etf_vol_target=0.18,
        etf_vol_target_def_only=True,
        southbound_hk_filter=True,
        southbound_hk_boost=0.25,
        panic_ab_sleeve_map=sl_wb_w,
        panic_ab_weight=0.50,
        custom_selector_fn=sel_off_fn,
        max_slots=4,
        hard_stop_pct=-0.10,
        base_trail_pct=0.10,
        max_hold_days=60,
        rebal_every=5,
        record_trades=record_trades,
    )
    return nav, meta, dates_w


def compute_purged_prior_ic(
    env: dict[str, Any],
    pool_cache: dict[str, tuple[pd.DataFrame, pd.DataFrame]],
    ind_lookups: dict[str, dict[str, dict[str, float]]],
    max_exit_date: str = "2024-12-31",
) -> list[dict[str, Any]]:
    """计算严格 <= 2024-12-31 且 Purged 平仓日约束下的行业指标先验 RankIC（零触碰 2025~2026）。"""
    tgt = pd.read_parquet(
        CACHE_DIR / "ar46_targets_v2_7yr.parquet",
        columns=["code", "trade_date", "fwd_trail10_ret_pct", "fwd_trail10_exit_date"],
    )
    tgt["dt_s"] = tgt["trade_date"].astype(str).str[:10]
    tgt["ex_s"] = tgt["fwd_trail10_exit_date"].astype(str).str[:10]
    tgt = tgt[(tgt["dt_s"] <= max_exit_date) & (tgt["ex_s"] <= max_exit_date)].copy()

    fp = pd.read_parquet(
        CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet",
        columns=["code", "trade_date", "fwd_ret_5d_oc_pct", "fwd_ret_10d_oc_pct"],
    )
    fp["dt_s"] = fp["trade_date"].astype(str).str[:10]
    fp = fp[fp["dt_s"] <= max_exit_date].copy()

    tgt_map = tgt.set_index(["dt_s", "code"])["fwd_trail10_ret_pct"].to_dict()
    r5_map = fp.set_index(["dt_s", "code"])["fwd_ret_5d_oc_pct"].to_dict()
    r10_map = fp.set_index(["dt_s", "code"])["fwd_ret_10d_oc_pct"].to_dict()

    records: list[dict[str, Any]] = []
    for dt_s, (f3a, f2a) in sorted(pool_cache.items()):
        if dt_s > max_exit_date:
            continue
        blended = _interleave(f3a.head(8), f2a.head(8))
        for pool_name, df_p in [("F2A", f2a), ("Blend_Top16", blended)]:
            if len(df_p) < 5:
                continue
            codes = df_p["code"].astype(str).tolist()
            inds = df_p["industry"].astype(str).tolist()
            y_tr = [tgt_map.get((dt_s, c), np.nan) for c in codes]
            y_5 = [r5_map.get((dt_s, c), np.nan) for c in codes]
            y_10 = [r10_map.get((dt_s, c), np.nan) for c in codes]
            for metric in (*PRIMARY_METRICS, "adj_ret5d_rank"):
                imap = ind_lookups[metric].get(dt_s) or {}
                xv = pd.Series([imap.get(ind, 0.5) for ind in inds], dtype=float)
                if xv.nunique() < 3:
                    continue
                for y_name, y_vals in [("trail10", y_tr), ("ret5d_oc", y_5), ("ret10d_oc", y_10)]:
                    yv = pd.Series(y_vals, dtype=float)
                    msk = xv.notna() & yv.notna()
                    if int(msk.sum()) >= 5 and yv[msk].nunique() >= 3:
                        ic = float(xv[msk].rank().corr(yv[msk].rank()))
                        if np.isfinite(ic):
                            records.append({
                                "dt": dt_s, "year": dt_s[:4], "pool": pool_name,
                                "metric": metric, "target": y_name, "ic": ic,
                            })

    ic_df = pd.DataFrame(records)
    rows: list[dict[str, Any]] = []
    slices = [
        ("2020-2021", ("2020", "2021")),
        ("2022", ("2022",)),
        ("2023", ("2023",)),
        ("2024", ("2024",)),
        ("2020-2024", ("2020", "2021", "2022", "2023", "2024")),
        ("2022-2024_CD", ("2022", "2023", "2024")),
    ]
    for pool in ("F2A", "Blend_Top16"):
        for target in ("trail10", "ret5d_oc", "ret10d_oc"):
            for metric in (*PRIMARY_METRICS, "adj_ret5d_rank"):
                row: dict[str, Any] = {"pool": pool, "target": target, "metric": metric}
                for sl_name, yrs in slices:
                    sub = ic_df[(ic_df["pool"] == pool) & (ic_df["target"] == target) & (ic_df["metric"] == metric) & (ic_df["year"].isin(yrs))]
                    row[f"{sl_name}_n"] = int(len(sub))
                    row[f"{sl_name}_ic"] = round(float(sub["ic"].mean()), 4) if len(sub) > 0 else np.nan
                    row[f"{sl_name}_pos_pct"] = round(float((sub["ic"] > 0).mean() * 100.0), 1) if len(sub) > 0 else np.nan
                rows.append(row)
    return rows


def score_fold_with_plateau(fold_rows: list[dict[str, Any]]) -> tuple[pd.DataFrame, IndSpec, bool]:
    """根据事前锁定高原目标 J(c) 对单个 Walk-Forward 训练折评分，并返回 forced 与 gate 结果。"""
    df = pd.DataFrame(fold_rows)
    b0 = df[df["spec_id"] == "B0_baseline"].iloc[0]
    b0_cal1, b0_cal3, b0_sh1 = float(b0["calmar_1x"]), float(b0["calmar_3x"]), float(b0["sharpe_1x"])

    df["d_cal1"] = df["calmar_1x"] - b0_cal1
    df["d_cal3"] = df["calmar_3x"] - b0_cal3
    df["d_sh1"] = df["sharpe_1x"] - b0_sh1

    # 按 (metric, placement, pool_rank) 对权重邻域做高原平滑
    p_dcal1, p_dcal3 = [], []
    grp_map = {
        (r["metric"], r["placement"], bool(r["pool_rank"]), round(float(r["weight"]), 2)): (float(r["d_cal1"]), float(r["d_cal3"]))
        for _, r in df.iterrows()
    }
    for _, r in df.iterrows():
        if r["spec_id"] == "B0_baseline":
            p_dcal1.append(0.0)
            p_dcal3.append(0.0)
            continue
        m, pl, pr, w = r["metric"], r["placement"], bool(r["pool_rank"]), round(float(r["weight"]), 2)
        nbrs = [round(w + dw, 2) for dw in (-0.05, 0.0, 0.05)]
        vals = [grp_map[(m, pl, pr, nw)] for nw in nbrs if (m, pl, pr, nw) in grp_map]
        p_dcal1.append(float(np.mean([v[0] for v in vals])))
        p_dcal3.append(float(np.mean([v[1] for v in vals])))

    df["plateau_dcal1"] = p_dcal1
    df["plateau_dcal3"] = p_dcal3
    df["score_J"] = 0.5 * df["plateau_dcal1"] + 0.5 * df["plateau_dcal3"] + 0.1 * df["d_sh1"]

    active = df[df["spec_id"] != "B0_baseline"].sort_values(["score_J", "d_cal3", "d_cal1"], ascending=False)
    top = active.iloc[0]
    best_spec = IndSpec(
        spec_id=str(top["spec_id"]),
        metric=str(top["metric"]),
        weight=float(top["weight"]),
        placement=str(top["placement"]),
        pool_rank=bool(top["pool_rank"]),
    )
    passed_gate = bool(
        (float(top["plateau_dcal1"]) > 0.0)
        and (float(top["plateau_dcal3"]) > 0.0)
        and (float(top["d_cal1"]) > 0.0)
        and (float(top["d_cal3"]) > 0.0)
        and (float(top.get("prior_ic_trail10", 0.0)) > 0.0)
    )
    return df, best_spec, passed_gate


def verify_cache_equivalence(env: dict[str, Any], pool_cache: dict[str, tuple[pd.DataFrame, pd.DataFrame]], ind_lookups: dict[str, dict[str, dict[str, float]]], sl_wb: dict[str, Any]) -> None:
    """在 <= 2025-06-30 上硬校验预缓存选股器与全量现算选股器 NAV 精确相等。"""
    cd_lookup = env["cd_lookup"]

    def _uncached_b0(df_d: pd.DataFrame) -> pd.DataFrame:
        if df_d is None or df_d.empty:
            return pd.DataFrame()
        dt_s = str(df_d["trade_date_str"].iloc[0])
        cmap = cd_lookup.get(dt_s)
        has_cd = bool(cmap) and len(cmap) >= 2

        def _rr(sub: pd.DataFrame) -> pd.DataFrame:
            if sub.empty or not has_cd:
                return sub
            out = sub.copy()
            cd_s = out["code"].astype(str).map(cmap)
            if len(out) >= 2 and cd_s.notna().sum() >= 2:
                out["score"] = out["score"].astype(float) + 0.60 * cd_s.rank(pct=True).fillna(0.5)
                return out.sort_values("score", ascending=False)
            return out

        return _interleave(_rr(_sel_f3a_raw(df_d)).head(8), _rr(_sel_f2a_raw(df_d)).head(8))

    b0_spec = IndSpec("B0_baseline", "none", 0.0)
    sel_cached = make_schedule_selector(pool_cache, ind_lookups, lambda _dt: b0_spec)

    nav_u, meta_u, _ = run_sim_window(env, start_date="2020-01-02", end_date=PRE_VAULT_END, sl_wb=sl_wb, sel_off_fn=_uncached_b0, name="verify_uncached")
    nav_c, meta_c, _ = run_sim_window(env, start_date="2020-01-02", end_date=PRE_VAULT_END, sl_wb=sl_wb, sel_off_fn=sel_cached, name="verify_cached")
    diff = float(np.max(np.abs(nav_u.to_numpy() - nav_c.to_numpy())))
    assert diff < 1e-12, f"Cache mismatch: max diff={diff}"
    assert meta_u["stock_trades"] == meta_c["stock_trades"], "Trade count mismatch"
    print(f"[Equivalence] Pre-vault cache vs uncached B0 verified: max_diff={diff:.2e}, trades={meta_c['stock_trades']}", flush=True)


def run_phase_wf_freeze() -> None:
    """阶段一（协议 A）：严格在 <= 2025-06-30 上运行 Walk-Forward 与候选定型冻结，严禁加载 2025-07-01+ 数据。"""
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"=== [Phase 1: Walk-Forward + Freeze] 硬截断至 <= {PRE_VAULT_END}（黑箱金库 {VAULT_START}~{VAULT_END} 零触碰）===", flush=True)

    env = load_isolated_env(PRE_VAULT_END)
    dates = env["dates"]
    assert max(dates) <= PRE_VAULT_END, f"Isolation breach: max(dates)={max(dates)}"

    ind_lookups = build_causal_industry_lookups(dates, env["reg_map"], env["pit_df"], PRE_VAULT_END)
    pool_cache = build_offensive_pool_cache(dates, env["reg_map"], env["by_date_pit"], env["cd_lookup"])
    _sel_pan = build_panic_whitebox_selector(env["pv_corr_lookup"])
    sl_wb_pre = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], _sel_pan)

    verify_cache_equivalence(env, pool_cache, ind_lookups, sl_wb_pre)

    # 1. Purged Prior IC (strictly <= 2024-12-31)
    ic_rows = compute_purged_prior_ic(env, pool_cache, ind_lookups, max_exit_date="2024-12-31")
    _write_csv(ic_rows, REPORT_DIR / "ar48_wf_vault_prior_ic_2020_2024.csv")
    ic_df = pd.DataFrame(ic_rows)
    print("\n[Step 1.2] 严格 <=2024-12-31 Purged 先验 RankIC (Blend_Top16 -> fwd_trail10):", flush=True)
    for _, r in ic_df[(ic_df["pool"] == "Blend_Top16") & (ic_df["target"] == "trail10")].iterrows():
        print(
            f"  {r['metric']:18s} | 20-21:{r['2020-2021_ic']:+.4f} 22:{r['2022_ic']:+.4f} "
            f"23:{r['2023_ic']:+.4f} 24:{r['2024_ic']:+.4f} | 20-24:{r['2020-2024_ic']:+.4f} 22-24CD:{r['2022-2024_CD_ic']:+.4f}",
            flush=True,
        )

    # 2. Inner Walk-Forward Training Fold Evaluation (< N for N in 2022, 2023, 2024, 2025H1)
    specs = make_candidate_grid()
    spec_map = {s.spec_id: s for s in specs}
    fold_eval_rows: list[dict[str, Any]] = []
    wf_selections: dict[str, dict[str, Any]] = {"exp_forced": {}, "exp_gated": {}, "roll_forced": {}, "roll_gated": {}}

    # 为加快速度同时保持 100% 物理等价，按唯一训练区间缓存 sl_wb 与模拟结果
    fold_cache: dict[tuple[str, str], pd.DataFrame] = {}
    tgt_all_pre = pd.read_parquet(
        CACHE_DIR / "ar46_targets_v2_7yr.parquet",
        columns=["code", "trade_date", "fwd_trail10_ret_pct", "fwd_trail10_exit_date"],
    )
    tgt_all_pre["dt_s"] = tgt_all_pre["trade_date"].astype(str).str[:10]
    tgt_all_pre["ex_s"] = tgt_all_pre["fwd_trail10_exit_date"].astype(str).str[:10]
    tgt_all_pre = tgt_all_pre[tgt_all_pre["ex_s"] <= "2024-12-31"].copy()

    for step_cfg in WF_STEPS:
        step = step_cfg["step"]
        tr_end = step_cfg["train_end"]
        for mode_key, tr_start in [("exp", step_cfg["exp_start"]), ("roll", step_cfg["roll_start"])]:
            key = (tr_start, tr_end)
            if key not in fold_cache:
                dates_f = [d for d in dates if tr_start <= d <= tr_end]
                sl_wb_f = bb_mod._build_ar46_panic_30m_sleeve_map(dates_f, env["breadth_map"], env["by_date_pit"], _sel_pan)

                # 精确取 [tr_start, tr_end] 内且平仓日 <= tr_end 的日级 Purged IC
                ic_exact_map: dict[str, float] = {}
                tgt_f = tgt_all_pre[(tgt_all_pre["dt_s"] >= tr_start) & (tgt_all_pre["dt_s"] <= tr_end) & (tgt_all_pre["ex_s"] <= tr_end)]
                t_lk = tgt_f.set_index(["dt_s", "code"])["fwd_trail10_ret_pct"].to_dict()
                for m in PRIMARY_METRICS:
                    vals_ic = []
                    for dt_s, (f3a, f2a) in pool_cache.items():
                        if not (tr_start <= dt_s <= tr_end):
                            continue
                        bl = _interleave(f3a.head(8), f2a.head(8))
                        if len(bl) < 5:
                            continue
                        imap = ind_lookups[m].get(dt_s) or {}
                        xv = pd.Series([imap.get(str(ind), 0.5) for ind in bl["industry"]], dtype=float)
                        yv = pd.Series([t_lk.get((dt_s, str(c)), np.nan) for c in bl["code"]], dtype=float)
                        msk = xv.notna() & yv.notna()
                        if int(msk.sum()) >= 5 and xv[msk].nunique() >= 3 and yv[msk].nunique() >= 3:
                            icv = float(xv[msk].rank().corr(yv[msk].rank()))
                            if np.isfinite(icv):
                                vals_ic.append(icv)
                    ic_exact_map[m] = float(np.mean(vals_ic)) if vals_ic else 0.0

                rows_1x, rows_3x = {}, {}
                for cost_lbl, mult in [("1x", 1.0), ("3x_full", 3.0)]:
                    with scale_costs(mult, "full"):
                        for sp in specs:
                            sel_fn = make_schedule_selector(pool_cache, ind_lookups, lambda _d, s=sp: s)
                            nav_f, meta_f, _ = run_sim_window(env, start_date=tr_start, end_date=tr_end, sl_wb=sl_wb_f, sel_off_fn=sel_fn, name=f"tr_{sp.spec_id}_{cost_lbl}")
                            ev = _eval_nav(nav_f)
                            (rows_1x if cost_lbl == "1x" else rows_3x)[sp.spec_id] = (ev, int(meta_f["stock_trades"]))

                raw_fold = []
                for sp in specs:
                    e1, tr1 = rows_1x[sp.spec_id]
                    e3, _ = rows_3x[sp.spec_id]
                    raw_fold.append({
                        "train_start": tr_start, "train_end": tr_end,
                        "spec_id": sp.spec_id, "metric": sp.metric, "weight": sp.weight,
                        "placement": sp.placement, "pool_rank": sp.pool_rank,
                        "ret_1x": e1["cum_ret_pct"], "dd_1x": e1["max_dd_pct"], "calmar_1x": e1["calmar"], "sharpe_1x": e1["sharpe"],
                        "ret_3x": e3["cum_ret_pct"], "dd_3x": e3["max_dd_pct"], "calmar_3x": e3["calmar"], "sharpe_3x": e3["sharpe"],
                        "trades_1x": tr1, "prior_ic_trail10": round(ic_exact_map.get(sp.metric, 0.0), 4),
                    })
                df_scored, _, _ = score_fold_with_plateau(raw_fold)
                fold_cache[key] = df_scored

            df_f = fold_cache[key]
            _, top_sp, gated_ok = score_fold_with_plateau(df_f.to_dict("records"))
            wf_selections[f"{mode_key}_forced"][step] = top_sp
            wf_selections[f"{mode_key}_gated"][step] = top_sp if gated_ok else spec_map["B0_baseline"]
            for _, rr in df_f.iterrows():
                d_row = rr.to_dict()
                d_row["wf_step"] = step
                d_row["wf_window_mode"] = mode_key
                fold_eval_rows.append(d_row)

            top_row = df_f[df_f["spec_id"] == top_sp.spec_id].iloc[0]
            b0_row = df_f[df_f["spec_id"] == "B0_baseline"].iloc[0]
            print(
                f"  [WF Fold {step:6s} | {mode_key:4s}: {tr_start}..{tr_end}] "
                f"Top={top_sp.spec_id:30s} | Cal1x={top_row['calmar_1x']:.2f}(B0={b0_row['calmar_1x']:.2f}) "
                f"Cal3x={top_row['calmar_3x']:.2f}(B0={b0_row['calmar_3x']:.2f}) "
                f"IC={top_row['prior_ic_trail10']:+.4f} | Gate={'PASS' if gated_ok else 'FALLBACK_B0'}",
                flush=True,
            )

    _write_csv(fold_eval_rows, REPORT_DIR / "ar48_wf_vault_training_folds.csv")

    # 3. 串联 Walk-Forward 纯样本外评价 (2022 -> 2023 -> 2024 -> 2025H1)
    # 所有策略在 2020~2021 统一按 B0_baseline 跑至 2021-12-31，使 2022-01-04 进入样本外时具有完全一致的物理持仓初态！
    def _make_wf_schedule_fn(step_dict: dict[str, IndSpec]):
        def _fn(dt_s: str) -> IndSpec:
            if dt_s < "2022-01-04":
                return spec_map["B0_baseline"]
            if dt_s <= "2022-12-31":
                return step_dict["2022"]
            if dt_s <= "2023-12-31":
                return step_dict["2023"]
            if dt_s <= "2024-12-31":
                return step_dict["2024"]
            return step_dict["2025H1"]
        return _fn

    def _make_fixed_oos_schedule_fn(sp: IndSpec):
        # 2020~2021 运行 B0（严格不让 2020~2021 路径差异污染 2022+ OOS 起点），自 2022-01-04 起应用固定规则
        return lambda dt_s, s=sp: spec_map["B0_baseline"] if dt_s < "2022-01-04" else s

    challengers: list[tuple[str, str, Any]] = [
        ("B0_baseline", "baseline", lambda _dt: spec_map["B0_baseline"]),
        ("WF_Exp_Forced", "adaptive_wf", _make_wf_schedule_fn(wf_selections["exp_forced"])),
        ("WF_Exp_Gated", "adaptive_wf", _make_wf_schedule_fn(wf_selections["exp_gated"])),
        ("WF_Roll3Y_Forced", "adaptive_wf", _make_wf_schedule_fn(wf_selections["roll_forced"])),
        ("WF_Roll3Y_Gated", "adaptive_wf", _make_wf_schedule_fn(wf_selections["roll_gated"])),
    ]
    for sp in specs:
        if sp.spec_id != "B0_baseline":
            challengers.append((f"Fixed_{sp.spec_id}", "fixed_from_2022", _make_fixed_oos_schedule_fn(sp)))

    oos_rows: list[dict[str, Any]] = []
    b0_keys_by_cost: dict[str, set[tuple[str, str]]] = {}

    for cost_lbl, mult in [("1x", 1.0), ("3x_full", 3.0)]:
        print(f"\n[Step 1.3] 串联物理单账户 Walk-Forward OOS 检验 ({cost_lbl}, <= {PRE_VAULT_END})...", flush=True)
        with scale_costs(mult, "full"):
            for cid, ctype, sched_fn in challengers:
                sel_fn = make_schedule_selector(pool_cache, ind_lookups, sched_fn)
                nav, meta, _ = run_sim_window(
                    env, start_date="2020-01-02", end_date=PRE_VAULT_END, sl_wb=sl_wb_pre,
                    sel_off_fn=sel_fn, name=f"pre_{cid}_{cost_lbl}", record_trades=True,
                )
                m_wf22_24 = slice_metrics(nav, dates, "2022-01-04", "2024-12-31")
                m_wf22_25h1 = slice_metrics(nav, dates, "2022-01-04", PRE_VAULT_END)
                m_22 = slice_metrics(nav, dates, "2022-01-04", "2022-12-30")
                m_23 = slice_metrics(nav, dates, "2023-01-03", "2023-12-29")
                m_24 = slice_metrics(nav, dates, "2024-01-02", "2024-12-31")
                m_25h1 = slice_metrics(nav, dates, "2025-01-02", PRE_VAULT_END)

                trades = meta.get("trades", [])
                if cid == "B0_baseline":
                    b0_keys_by_cost[cost_lbl] = {
                        (str(t.get("entry_date") or ""), str(t.get("code") or ""))
                        for t in trades if t.get("leg") == "offensive_stock" and str(t.get("entry_date") or "") >= "2022-01-04"
                    }
                tr_22_24 = summarize_offensive_trades(
                    trades, b0_trade_keys=b0_keys_by_cost[cost_lbl], min_entry_date="2022-01-04", max_entry_date="2024-12-31"
                )
                tr_22_25h1 = summarize_offensive_trades(
                    trades, b0_trade_keys=b0_keys_by_cost[cost_lbl], min_entry_date="2022-01-04", max_entry_date=PRE_VAULT_END
                )
                oos_rows.append({
                    "cid": cid, "ctype": ctype, "cost_tier": cost_lbl,
                    "wf22_24_ret": m_wf22_24["cum_ret_pct"], "wf22_24_dd": m_wf22_24["max_dd_pct"],
                    "wf22_24_cal": m_wf22_24["calmar"], "wf22_24_sh": m_wf22_24["sharpe"],
                    "wf22_25h1_ret": m_wf22_25h1["cum_ret_pct"], "wf22_25h1_dd": m_wf22_25h1["max_dd_pct"],
                    "wf22_25h1_cal": m_wf22_25h1["calmar"], "wf22_25h1_sh": m_wf22_25h1["sharpe"],
                    "ret_2022": m_22["cum_ret_pct"], "ret_2023": m_23["cum_ret_pct"],
                    "ret_2024": m_24["cum_ret_pct"], "ret_2025H1": m_25h1["cum_ret_pct"],
                    "pf_22_24": tr_22_24["pf_pnl"], "ex3_pf_22_24": tr_22_24["pf_ex_top3"],
                    "pf_22_25h1": tr_22_25h1["pf_pnl"], "ex3_pf_22_25h1": tr_22_25h1["pf_ex_top3"],
                    "n_tr_22_24": tr_22_24["n_off_records"], "ov_22_24": tr_22_24["overlap_vs_b0_pct"],
                })

    oos_df = pd.DataFrame(oos_rows)
    _write_csv(oos_rows, REPORT_DIR / "ar48_wf_vault_pre_vault_oos.csv")

    # 3b. 独立逐年清零重置对照 (2022, 2023, 2024, 2025H1 各自 1.0 起步串联验证)
    print("\n[Step 1.3b] 独立逐年重置盲测串联对照 (1x)...", flush=True)
    standalone_rows: list[dict[str, Any]] = []
    for cid, ctype, sched_fn in challengers[:5]:
        sel_fn = make_schedule_selector(pool_cache, ind_lookups, sched_fn)
        prod_factor = 1.0
        yr_rets = {}
        for step_cfg in WF_STEPS:
            st, sd, ed = step_cfg["step"], step_cfg["oos_start"], step_cfg["oos_end"]
            sl_s = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if sd <= d <= ed], env["breadth_map"], env["by_date_pit"], _sel_pan)
            nav_y, _, _ = run_sim_window(env, start_date=sd, end_date=ed, sl_wb=sl_s, sel_off_fn=sel_fn, name=f"indep_{cid}_{st}")
            ev_y = _eval_nav(nav_y)
            yr_rets[st] = ev_y["cum_ret_pct"]
            prod_factor *= (1.0 + ev_y["cum_ret_pct"] / 100.0)
        standalone_rows.append({
            "cid": cid, "ctype": ctype,
            "chained_22_24_ret": round((((1 + yr_rets["2022"] / 100) * (1 + yr_rets["2023"] / 100) * (1 + yr_rets["2024"] / 100)) - 1) * 100, 2),
            "chained_22_25h1_ret": round((prod_factor - 1.0) * 100.0, 2),
            **{f"indep_{k}": v for k, v in yr_rets.items()},
        })
    _write_csv(standalone_rows, REPORT_DIR / "ar48_wf_vault_standalone_yearly_chain.csv")

    # 4. 严格仅依据 <= 2024-12-31 的 Walk-Forward OOS 表现选出唯一主动挑战者并冻结（不看 2025H1 选优！）
    df1 = oos_df[oos_df["cost_tier"] == "1x"].set_index("cid")
    df3 = oos_df[oos_df["cost_tier"] == "3x_full"].set_index("cid")
    b0_1 = df1.loc["B0_baseline"]
    b0_3 = df3.loc["B0_baseline"]

    print("\n=== [Walk-Forward Pre-Vault 结果汇总 (1x & 3x_full)] ===", flush=True)
    for cid in ["B0_baseline", "WF_Exp_Forced", "WF_Exp_Gated", "WF_Roll3Y_Forced", "WF_Roll3Y_Gated"]:
        r1, r3 = df1.loc[cid], df3.loc[cid]
        print(
            f"  {cid:18s} | 1x WF22-24:{r1['wf22_24_ret']:+6.2f}% DD:{r1['wf22_24_dd']:5.2f}% Cal:{r1['wf22_24_cal']:4.2f} "
            f"(22:{r1['ret_2022']:+5.1f}% 23:{r1['ret_2023']:+5.1f}% 24:{r1['ret_2024']:+5.1f}% | 25H1:{r1['ret_2025H1']:+5.1f}%) "
            f"| 3x WF22-24:{r3['wf22_24_ret']:+6.2f}% Cal:{r3['wf22_24_cal']:4.2f} | PF:{r1['pf_22_24']:.2f} Ex3:{r1['ex3_pf_22_24']:.2f}",
            flush=True,
        )

    # 计算 Fixed 候选的邻域高原分并从 <=2024 WF22-24 选出 Fixed Top1
    fixed_scores: list[dict[str, Any]] = []
    for sp in specs:
        if sp.spec_id == "B0_baseline":
            continue
        cid = f"Fixed_{sp.spec_id}"
        r1, r3 = df1.loc[cid], df3.loc[cid]
        # 邻域高原平均 (仅 <=2024 WF22-24)
        nbr_1, nbr_3 = [], []
        for dw in (-0.05, 0.0, 0.05):
            nw = round(sp.weight + dw, 2)
            for cand_sp in specs:
                if cand_sp.metric == sp.metric and cand_sp.placement == sp.placement and cand_sp.pool_rank == sp.pool_rank and round(cand_sp.weight, 2) == nw:
                    ncid = f"Fixed_{cand_sp.spec_id}"
                    nbr_1.append(float(df1.loc[ncid]["wf22_24_cal"]) - float(b0_1["wf22_24_cal"]))
                    nbr_3.append(float(df3.loc[ncid]["wf22_24_cal"]) - float(b0_3["wf22_24_cal"]))
        pl_1 = float(np.mean(nbr_1))
        pl_3 = float(np.mean(nbr_3))
        yr_wins = int(r1["ret_2022"] > b0_1["ret_2022"]) + int(r1["ret_2023"] > b0_1["ret_2023"]) + int(r1["ret_2024"] > b0_1["ret_2024"])
        sel_score = 0.5 * pl_1 + 0.5 * pl_3 + 0.1 * (float(r1["wf22_24_sh"]) - float(b0_1["wf22_24_sh"]))
        fixed_scores.append({
            "cid": cid, "spec_id": sp.spec_id, "yr_wins_22_24": yr_wins,
            "pl_dcal1": round(pl_1, 4), "pl_dcal3": round(pl_3, 4), "sel_score": round(sel_score, 4),
            "wf22_24_ret": r1["wf22_24_ret"], "wf22_24_cal": r1["wf22_24_cal"], "wf22_24_cal3x": r3["wf22_24_cal"],
            "ex3_pf_22_24": r1["ex3_pf_22_24"],
        })
    fixed_rank_df = pd.DataFrame(fixed_scores).sort_values(["sel_score", "yr_wins_22_24", "wf22_24_cal3x"], ascending=False)
    _write_csv(fixed_rank_df.to_dict("records"), REPORT_DIR / "ar48_wf_vault_fixed_22_24_ranking.csv")
    fixed_top1_cid = str(fixed_rank_df.iloc[0]["cid"])
    fixed_top1_spec = spec_map[str(fixed_rank_df.iloc[0]["spec_id"])]

    print(f"\n[Fixed Top-5 on <=2024 WF22-24 (zero 2025~2026)]:", flush=True)
    for _, fr in fixed_rank_df.head(5).iterrows():
        print(
            f"  {fr['cid']:36s} | Score:{fr['sel_score']:+.4f} Wins:{fr['yr_wins_22_24']}/3 | "
            f"Ret:{fr['wf22_24_ret']:+6.2f}% Cal1x:{fr['wf22_24_cal']:.2f} Cal3x:{fr['wf22_24_cal3x']:.2f} Ex3PF:{fr['ex3_pf_22_24']:.2f}",
            flush=True,
        )

    # 在 3 类主动挑战者 (WF_Exp_Forced, WF_Roll3Y_Forced, Fixed_Top1) 中按 <=2024 WF22-24 规则选出唯一进入金库的冻结挑战者
    pool_finalists: list[tuple[str, IndSpec, float]] = []
    for fc_id, fc_spec in [
        ("WF_Exp_Forced", wf_selections["exp_forced"]["2025H1"]),
        ("WF_Roll3Y_Forced", wf_selections["roll_forced"]["2025H1"]),
        (fixed_top1_cid, fixed_top1_spec),
    ]:
        r1, r3 = df1.loc[fc_id], df3.loc[fc_id]
        sc = 0.5 * (float(r1["wf22_24_cal"]) - float(b0_1["wf22_24_cal"])) + 0.5 * (float(r3["wf22_24_cal"]) - float(b0_3["wf22_24_cal"]))
        pool_finalists.append((fc_id, fc_spec, sc))
    pool_finalists.sort(key=lambda x: x[2], reverse=True)
    frozen_cid, frozen_vault_spec, frozen_score = pool_finalists[0]

    # 判断 Protocol A 门禁是否通过（严格记录，不影响执行一次金库终验以提供完整闭环证据）
    fr1, fr3 = df1.loc[frozen_cid], df3.loc[frozen_cid]
    wf_wins_3 = int(fr1["ret_2022"] > b0_1["ret_2022"]) + int(fr1["ret_2023"] > b0_1["ret_2023"]) + int(fr1["ret_2024"] > b0_1["ret_2024"])
    wf_wins_4 = wf_wins_3 + int(fr1["ret_2025H1"] > b0_1["ret_2025H1"])
    gate1_pass = bool(
        (float(fr1["wf22_24_cal"]) > float(b0_1["wf22_24_cal"]))
        and (float(fr3["wf22_24_cal"]) > float(b0_3["wf22_24_cal"]))
        and (float(fr1["wf22_25h1_cal"]) > float(b0_1["wf22_25h1_cal"]))
        and (float(fr3["wf22_25h1_cal"]) > float(b0_3["wf22_25h1_cal"]))
        and (wf_wins_3 >= 2)
        and (wf_wins_4 >= 3)
    )

    sig_payload = {
        "frozen_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "pre_vault_end": PRE_VAULT_END,
        "vault_range": f"{VAULT_START} ~ {VAULT_END}",
        "selection_cutoff": "2024-12-31",
        "frozen_challenger_id": frozen_cid,
        "frozen_vault_spec": asdict(frozen_vault_spec),
        "wf_exp_schedule": {k: asdict(v) for k, v in wf_selections["exp_forced"].items()},
        "wf_exp_gated_schedule": {k: asdict(v) for k, v in wf_selections["exp_gated"].items()},
        "wf_roll_schedule": {k: asdict(v) for k, v in wf_selections["roll_forced"].items()},
        "wf_roll_gated_schedule": {k: asdict(v) for k, v in wf_selections["roll_gated"].items()},
        "pre_vault_gate1_pass": gate1_pass,
        "pre_vault_summary": {
            "b0_wf22_24_1x": df1.loc["B0_baseline"].to_dict(),
            "b0_wf22_24_3x": df3.loc["B0_baseline"].to_dict(),
            "frozen_wf22_24_1x": fr1.to_dict(),
            "frozen_wf22_24_3x": fr3.to_dict(),
            "wf_wins_22_24": f"{wf_wins_3}/3",
            "wf_wins_22_25h1": f"{wf_wins_4}/4",
            "selection_score_22_24": round(frozen_score, 4),
        },
        "already_unlocked": False,
    }
    sig_canonical = json.dumps(sig_payload["frozen_vault_spec"], sort_keys=True, ensure_ascii=False)
    sig_payload["signature_sha256"] = hashlib.sha256(sig_canonical.encode("utf-8")).hexdigest()
    LOCK_PATH.write_text(json.dumps(sig_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== [Phase 1 冻结签字完成] -> {LOCK_PATH} ===", flush=True)
    print(f"  唯一冻结挑战者 : {frozen_cid} -> {asdict(frozen_vault_spec)}", flush=True)
    print(f"  签名 SHA256    : {sig_payload['signature_sha256']}", flush=True)
    print(f"  Protocol A Gate1 (WF 22-24 & 22-25H1 1x/3x 全过): {'PASS' if gate1_pass else 'FAIL'} (wins 22-24={wf_wins_3}/3, 22-25H1={wf_wins_4}/4)", flush=True)
    print(f"  Elapsed        : {time.time() - t0:.1f}s", flush=True)


def run_phase_vault_unlock() -> None:
    """阶段二（协议 B）：严格一次性开箱检验近期黑箱金库（2025-07-01 ~ 2026-11-26），严禁重复或改参。"""
    t0 = time.time()
    if not LOCK_PATH.is_file():
        raise RuntimeError(f"冻结锁文件不存在，请先执行 --phase wf_freeze: {LOCK_PATH}")

    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    if bool(lock.get("already_unlocked")):
        raise RuntimeError(
            f"黑箱金库已于 {lock.get('unlocked_at_bj')} 完成一次性开箱！按协议 B 铁律严禁重复开箱或看着结果调参。"
        )
    if RECEIPT_PATH.is_file():
        raise RuntimeError(f"金库开箱回执已存在，严禁二次开箱: {RECEIPT_PATH}")

    raw_spec = lock["frozen_vault_spec"]
    sig_check = hashlib.sha256(json.dumps(raw_spec, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    assert sig_check == lock["signature_sha256"], "冻结签名校验失败，参数疑似被篡改！"

    frozen_cid = str(lock["frozen_challenger_id"])
    frozen_spec = IndSpec(**raw_spec)
    b0_spec = IndSpec("B0_baseline", "none", 0.0)

    print(f"=== [Phase 2: One-Shot Vault Unlock] 解封黑箱金库 {VAULT_START} ~ {VAULT_END} ===", flush=True)
    print(f"  Frozen Challenger : {frozen_cid} | {raw_spec}", flush=True)
    print(f"  Signature SHA256  : {sig_check}", flush=True)

    env = load_isolated_env(VAULT_END)
    dates = env["dates"]
    ind_lookups = build_causal_industry_lookups(dates, env["reg_map"], env["pit_df"], VAULT_END)
    pool_cache = build_offensive_pool_cache(dates, env["reg_map"], env["by_date_pit"], env["cd_lookup"])
    _sel_pan = build_panic_whitebox_selector(env["pv_corr_lookup"])
    sl_wb_full = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], _sel_pan)

    # 构造连续接续调度（2020-2021 B0；2022~2025H1 按锁定历史规则；2025-07-01~2026-11-26 按唯一冻结签名 frozen_spec）
    wf_sched_map = {
        "WF_Exp_Forced": {k: IndSpec(**v) for k, v in lock["wf_exp_schedule"].items()},
        "WF_Roll3Y_Forced": {k: IndSpec(**v) for k, v in lock["wf_roll_schedule"].items()},
    }

    def _cont_challenger_sched(dt_s: str) -> IndSpec:
        if dt_s < "2022-01-04":
            return b0_spec
        if frozen_cid in wf_sched_map:
            mp = wf_sched_map[frozen_cid]
            if dt_s <= "2022-12-31":
                return mp["2022"]
            if dt_s <= "2023-12-31":
                return mp["2023"]
            if dt_s <= "2024-12-31":
                return mp["2024"]
            if dt_s <= PRE_VAULT_END:
                return mp["2025H1"]
        return frozen_spec

    vault_results: list[dict[str, Any]] = []
    trade_swaps: list[dict[str, Any]] = []

    for cost_mode, cost_lbl, mult in [("full", "1x", 1.0), ("full", "3x_full", 3.0), ("slippage_only", "3x_slip", 3.0)]:
        print(f"\n--- [Vault Cost Tier: {cost_lbl}] ---", flush=True)
        with scale_costs(mult, cost_mode):
            b0_sel = make_schedule_selector(pool_cache, ind_lookups, lambda _d: b0_spec)
            ch_cont_sel = make_schedule_selector(pool_cache, ind_lookups, _cont_challenger_sched)
            ch_reset_sel = make_schedule_selector(pool_cache, ind_lookups, lambda _d: frozen_spec)

            # (V1) 连续账户接续至 2026-11-26（在 2025-06-30 收盘对齐切出 Vault 17m / 2025H2 / 2026 子段）
            nav_b0_c, meta_b0_c, _ = run_sim_window(env, start_date="2020-01-02", end_date=VAULT_END, sl_wb=sl_wb_full, sel_off_fn=b0_sel, name=f"v_cont_b0_{cost_lbl}", record_trades=True)
            nav_ch_c, meta_ch_c, _ = run_sim_window(env, start_date="2020-01-02", end_date=VAULT_END, sl_wb=sl_wb_full, sel_off_fn=ch_cont_sel, name=f"v_cont_ch_{cost_lbl}", record_trades=True)

            # (V2) 独立 Reset-Cash 金库（2025-07-01~2026-11-26 与 2026-01-05~2026-11-26 各自现金 1.0 起步）
            sl_v17 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if VAULT_START <= d <= VAULT_END], env["breadth_map"], env["by_date_pit"], _sel_pan)
            nav_b0_r17, meta_b0_r17, _ = run_sim_window(env, start_date=VAULT_START, end_date=VAULT_END, sl_wb=sl_v17, sel_off_fn=b0_sel, name=f"v_r17_b0_{cost_lbl}", record_trades=True)
            nav_ch_r17, meta_ch_r17, _ = run_sim_window(env, start_date=VAULT_START, end_date=VAULT_END, sl_wb=sl_v17, sel_off_fn=ch_reset_sel, name=f"v_r17_ch_{cost_lbl}", record_trades=True)

            sl_v26 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if SUB_2026_START <= d <= VAULT_END], env["breadth_map"], env["by_date_pit"], _sel_pan)
            nav_b0_r26, _, _ = run_sim_window(env, start_date=SUB_2026_START, end_date=VAULT_END, sl_wb=sl_v26, sel_off_fn=b0_sel, name=f"v_r26_b0_{cost_lbl}")
            nav_ch_r26, _, _ = run_sim_window(env, start_date=SUB_2026_START, end_date=VAULT_END, sl_wb=sl_v26, sel_off_fn=ch_reset_sel, name=f"v_r26_ch_{cost_lbl}")

            b0_vkeys = {(str(t.get("entry_date") or ""), str(t.get("code") or "")) for t in meta_b0_c.get("trades", []) if t.get("leg") == "offensive_stock" and str(t.get("entry_date") or "") >= VAULT_START}
            b0_rkeys = {(str(t.get("entry_date") or ""), str(t.get("code") or "")) for t in meta_b0_r17.get("trades", []) if t.get("leg") == "offensive_stock"}

            for label, nav_obj, meta_obj, r17_nav, r26_nav, is_ch in [
                ("B0_baseline", nav_b0_c, meta_b0_c, nav_b0_r17, nav_b0_r26, False),
                (frozen_cid, nav_ch_c, meta_ch_c, nav_ch_r17, nav_ch_r26, True),
            ]:
                m_c17 = slice_metrics(nav_obj, dates, VAULT_START, VAULT_END)
                m_c25h2 = slice_metrics(nav_obj, dates, VAULT_START, "2025-12-31")
                m_c26 = slice_metrics(nav_obj, dates, SUB_2026_START, VAULT_END)
                m_r17 = _eval_nav(r17_nav)
                m_r26 = _eval_nav(r26_nav)
                tr_v = summarize_offensive_trades(meta_obj.get("trades", []), b0_trade_keys=b0_vkeys, min_entry_date=VAULT_START, max_entry_date=VAULT_END)
                tr_wf_v = summarize_offensive_trades(meta_obj.get("trades", []), min_entry_date="2022-01-04", max_entry_date=VAULT_END)
                tr_r17 = summarize_offensive_trades((meta_ch_r17 if is_ch else meta_b0_r17).get("trades", []), b0_trade_keys=b0_rkeys)

                row = {
                    "strategy": label, "cost_tier": cost_lbl,
                    "cont_v17_ret": m_c17["cum_ret_pct"], "cont_v17_dd": m_c17["max_dd_pct"], "cont_v17_cal": m_c17["calmar"], "cont_v17_sh": m_c17["sharpe"],
                    "cont_25h2_ret": m_c25h2["cum_ret_pct"], "cont_25h2_dd": m_c25h2["max_dd_pct"],
                    "cont_26_ret": m_c26["cum_ret_pct"], "cont_26_dd": m_c26["max_dd_pct"], "cont_26_cal": m_c26["calmar"],
                    "reset_v17_ret": m_r17["cum_ret_pct"], "reset_v17_dd": m_r17["max_dd_pct"], "reset_v17_cal": m_r17["calmar"], "reset_v17_sh": m_r17["sharpe"],
                    "reset_26_ret": m_r26["cum_ret_pct"], "reset_26_dd": m_r26["max_dd_pct"], "reset_26_cal": m_r26["calmar"],
                    "v_n_tr": tr_v["n_off_records"], "v_pf": tr_v["pf_pnl"], "v_ex3_pf": tr_v["pf_ex_top3"],
                    "v_pnl": tr_v["total_pnl_yuan"], "v_ov_pct": tr_v["overlap_vs_b0_pct"],
                    "r17_pf": tr_r17["pf_pnl"], "r17_ex3_pf": tr_r17["pf_ex_top3"],
                    "wf_plus_v_pf": tr_wf_v["pf_pnl"], "wf_plus_v_ex3_pf": tr_wf_v["pf_ex_top3"],
                }
                vault_results.append(row)
                print(
                    f"  {label:18s} | Cont17m:{m_c17['cum_ret_pct']:+6.2f}% DD:{m_c17['max_dd_pct']:5.2f}% Cal:{m_c17['calmar']:4.2f} "
                    f"(25H2:{m_c25h2['cum_ret_pct']:+6.2f}% 26:{m_c26['cum_ret_pct']:+6.2f}% Cal26:{m_c26['calmar']:4.2f}) | "
                    f"Reset17m:{m_r17['cum_ret_pct']:+6.2f}% Cal:{m_r17['calmar']:4.2f} | V_PF:{tr_v['pf_pnl']:.2f} Ex3:{tr_v['pf_ex_top3']:.2f}",
                    flush=True,
                )

            if cost_lbl == "1x":
                b0_map = {(str(t.get("entry_date")), str(t.get("code"))): t for t in meta_b0_c.get("trades", []) if t.get("leg") == "offensive_stock" and str(t.get("entry_date")) >= VAULT_START}
                ch_map = {(str(t.get("entry_date")), str(t.get("code"))): t for t in meta_ch_c.get("trades", []) if t.get("leg") == "offensive_stock" and str(t.get("entry_date")) >= VAULT_START}
                for k in sorted(set(b0_map) - set(ch_map)):
                    t = b0_map[k]
                    trade_swaps.append({"action": "DROPPED_FROM_B0", "entry_date": k[0], "code": k[1], "name": t.get("name"), "industry": t.get("industry"), "ret_pct": t.get("ret_pct"), "pnl_yuan": t.get("pnl_yuan")})
                for k in sorted(set(ch_map) - set(b0_map)):
                    t = ch_map[k]
                    trade_swaps.append({"action": "ENTERED_BY_CHALLENGER", "entry_date": k[0], "code": k[1], "name": t.get("name"), "industry": t.get("industry"), "ret_pct": t.get("ret_pct"), "pnl_yuan": t.get("pnl_yuan")})

    _write_csv(vault_results, REPORT_DIR / "ar48_wf_vault_one_shot_results.csv")
    _write_csv(trade_swaps, REPORT_DIR / "ar48_wf_vault_trade_swaps_1x.csv")

    # 判定 5 道事前锁定门禁
    vr_df = pd.DataFrame(vault_results)
    b1 = vr_df[(vr_df["strategy"] == "B0_baseline") & (vr_df["cost_tier"] == "1x")].iloc[0]
    c1 = vr_df[(vr_df["strategy"] == frozen_cid) & (vr_df["cost_tier"] == "1x")].iloc[0]
    b3f = vr_df[(vr_df["strategy"] == "B0_baseline") & (vr_df["cost_tier"] == "3x_full")].iloc[0]
    c3f = vr_df[(vr_df["strategy"] == frozen_cid) & (vr_df["cost_tier"] == "3x_full")].iloc[0]
    b3s = vr_df[(vr_df["strategy"] == "B0_baseline") & (vr_df["cost_tier"] == "3x_slip")].iloc[0]
    c3s = vr_df[(vr_df["strategy"] == frozen_cid) & (vr_df["cost_tier"] == "3x_slip")].iloc[0]

    swap_drop_pnl = sum(float(x["pnl_yuan"] or 0.0) for x in trade_swaps if x["action"] == "DROPPED_FROM_B0")
    swap_add_pnl = sum(float(x["pnl_yuan"] or 0.0) for x in trade_swaps if x["action"] == "ENTERED_BY_CHALLENGER")

    gates = {
        "gate1_protocol_a_wf": bool(lock["pre_vault_gate1_pass"]),
        "gate2_vault_1x_cont_and_reset": bool(
            (c1["cont_v17_cal"] >= b1["cont_v17_cal"]) and (c1["cont_v17_ret"] >= b1["cont_v17_ret"]) and (c1["cont_v17_dd"] <= b1["cont_v17_dd"] + 0.50)
            and (c1["reset_v17_cal"] >= b1["reset_v17_cal"]) and (c1["reset_v17_ret"] >= b1["reset_v17_ret"]) and (c1["reset_v17_dd"] <= b1["reset_v17_dd"] + 0.50)
        ),
        "gate3_vault_2026_sub": bool(
            (c1["cont_26_ret"] >= b1["cont_26_ret"] - 1.0) and (c1["cont_26_cal"] >= b1["cont_26_cal"] - 0.05)
            and (c1["reset_26_ret"] >= b1["reset_26_ret"] - 1.0) and (c1["reset_26_cal"] >= b1["reset_26_cal"] - 0.05)
        ),
        "gate4_vault_3x_resilience": bool(
            (c3f["cont_v17_cal"] > b3f["cont_v17_cal"]) and (c3f["reset_v17_cal"] > b3f["reset_v17_cal"])
            and (c3s["cont_v17_cal"] > b3s["cont_v17_cal"]) and (c3s["reset_v17_cal"] > b3s["reset_v17_cal"])
        ),
        "gate5_trade_quality_ex_top3": bool(
            (c1["v_pf"] >= b1["v_pf"] - 0.05) and (c1["v_ex3_pf"] >= b1["v_ex3_pf"])
            and (c1["wf_plus_v_ex3_pf"] >= b1["wf_plus_v_ex3_pf"]) and (swap_add_pnl >= swap_drop_pnl)
        ),
    }
    verdict = "GO" if all(gates.values()) else "NO-GO"

    now_bj = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    lock["already_unlocked"] = True
    lock["unlocked_at_bj"] = now_bj
    LOCK_PATH.write_text(json.dumps(lock, ensure_ascii=False, indent=2), encoding="utf-8")

    receipt = {
        "unlocked_at_bj": now_bj,
        "frozen_challenger_id": frozen_cid,
        "frozen_vault_spec": raw_spec,
        "signature_sha256": sig_check,
        "gates": gates,
        "final_verdict": verdict,
        "swap_net_diff_yuan_1x": round(swap_add_pnl - swap_drop_pnl, 1),
        "vault_results": vault_results,
        "trade_swaps_1x": trade_swaps,
    }
    RECEIPT_PATH.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== [Protocol B One-Shot Vault Verdict: {verdict}] ===", flush=True)
    for gk, gv in gates.items():
        print(f"  {gk:32s}: {'PASS' if gv else 'FAIL'}", flush=True)
    print(f"  Vault 1x swap net PnL diff (added - dropped): {swap_add_pnl - swap_drop_pnl:+.1f} 元", flush=True)
    print(f"  Receipt written to: {RECEIPT_PATH} ({time.time() - t0:.1f}s)", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=["wf_freeze", "vault_unlock"], required=True)
    args = parser.parse_args()
    if args.phase == "wf_freeze":
        run_phase_wf_freeze()
    else:
        run_phase_vault_unlock()


if __name__ == "__main__":
    main()
