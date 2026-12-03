# -*- coding: utf-8 -*-
"""AR4.8 上升周期（offensive）强势买法系统研究：三层现代研究门禁 + 5 相位去运气 + 剔除2025稳健性 + 远古盲测。

严格遵循 AiStock 量化研究铁律：
1. 工程红线：纯离线研究脚本，零改动 services/、api/、scripts/pipeline_scheduler.py 或任何实盘参数；
2. 完整物理单账户 AR4.8 底座（启动即硬校验 B0_baseline vs simulate_ar45_physical max_diff < 1e-12）；
3. 严苛物理撮合：次日开盘一字涨停（open >= prev_close * 1.095）不可买跳过、跌停顺延、除权除息精确处理、
   全池统一安全底线（~has_earnings_mine & net_profit > 0 & amt_20d_yi >= 2.0），杜绝小微垃圾票/一字板幻觉；
4. 四大上升周期强势买法方向（事前锁定 20 组低自由度配置）：
   - O1（60日新高放量突破 · 替补6改良，仅限进攻期）：纯4槽、+CleanDual、+绩优、2+2双核混编、宽追踪；
   - O2（强主线行业领涨龙头 · 替补7改良，仅限进攻期）：纯4槽、+CleanDual、2+2混编、双猛龙组合；
   - O3（改造现役 F2A/F3A 买点上限与结构）：纯F2A、解除ret_20d<=35%上限、新高放量加权、-13%宽追踪止盈；
   - O4（进攻启动早半拍右侧先手仓 + 与 JFE 进攻宽基波动率管理联合）：N=1试探30%、N=2快启、强攻+JFE稳宽基；
5. 三层现代研究门禁：
   - Layer 1 (--phase layer1_wf_freeze, 2022-01-04 ~ 2025-06-30)：物理截断零加载黑箱，5 相位均值 + Rolling 2Y -> Next 6M，冻结唯一签名锁；
   - Layer 2 (--phase layer2_vault_unlock, 2025-07-01 ~ 2026-11-26)：一次性开箱 17m 黑箱金库（1x/3x_full/3x_slip/Lot10w）+ 2020~2021 远古盲测 + 7年剔除2025暴利年稳健性体检。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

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
LOCK_PATH = REPORT_DIR / "ar48_off_strong_frozen_lock.json"
RECEIPT_PATH = REPORT_DIR / "ar48_off_strong_vault_receipt.json"

BJ_TZ = timezone(timedelta(hours=8))

MODERN_START = "2022-01-04"
PRE_VAULT_END = "2025-06-30"
WF_OOS_START = "2024-01-02"
VAULT_START = "2025-07-01"
VAULT_END = "2026-11-26"
SUB_2026_START = "2026-01-05"
FULL_START = "2020-01-02"
ANCIENT_END = "2021-12-31"

ROLLING_WF_STEPS: list[dict[str, str]] = [
    {"step": "2024H1", "train_start": "2022-01-04", "train_end": "2023-12-29", "oos_start": "2024-01-02", "oos_end": "2024-06-28"},
    {"step": "2024H2", "train_start": "2022-07-01", "train_end": "2024-06-28", "oos_start": "2024-07-01", "oos_end": "2024-12-31"},
    {"step": "2025H1", "train_start": "2023-01-03", "train_end": "2024-12-31", "oos_start": "2025-01-02", "oos_end": "2025-06-30"},
]
FINAL_FREEZE_FOLD: dict[str, str] = {
    "step": "VaultFreeze_2Y",
    "train_start": "2023-07-03",
    "train_end": "2025-06-30",
    "oos_start": VAULT_START,
    "oos_end": VAULT_END,
}


@dataclass(frozen=True)
class OffBuySpec:
    """上升周期强势买法低自由度规则签名。"""

    spec_id: str
    family: str       # "baseline" | "o1_hi60" | "o2_seclead" | "o3_f2a_mod" | "o4_early"
    pool_key: str     # 对应预构建进攻候选池键名
    base_trail_pct: float = 0.10
    hard_stop_pct: float = -0.10
    max_slots: int = 4
    early_mode: str = "n3"       # "n3"(现役) | "n1_30pct" | "n2_full"
    jfe_off_etf: bool = False    # 是否叠加刚才验证的 JFE 进攻宽基 60d/25%/γ=1.3 波动率管理


def make_candidate_grid() -> list[OffBuySpec]:
    return [
        OffBuySpec("B0_baseline", "baseline", "cd_base"),
        # --- O1: 60日新高放量突破（仅进攻期，6 组） ---
        OffBuySpec("O1_hi60_pure_4slot", "o1_hi60", "hi60_pure"),
        OffBuySpec("O1_hi60_cd_4slot", "o1_hi60", "hi60_cd"),
        OffBuySpec("O1_hi60_growth_4slot", "o1_hi60", "hi60_growth"),
        OffBuySpec("O1_mix_2cd_2hi60", "o1_hi60", "mix_cd_hi60"),
        OffBuySpec("O1_mix_2cd_2hi60_gr", "o1_hi60", "mix_cd_hi60_gr"),
        OffBuySpec("O1_mix_2cd_2hi60_tr12", "o1_hi60", "mix_cd_hi60", base_trail_pct=0.12),
        # --- O2: 强主线行业领涨龙头（仅进攻期，4 组） ---
        OffBuySpec("O2_seclead_pure_4slot", "o2_seclead", "seclead_pure"),
        OffBuySpec("O2_seclead_cd_4slot", "o2_seclead", "seclead_cd"),
        OffBuySpec("O2_mix_2cd_2seclead", "o2_seclead", "mix_cd_seclead"),
        OffBuySpec("O2_mix_2hi60_2seclead", "o2_seclead", "mix_hi60_seclead"),
        # --- O3: 改造现役 F2A/F3A 买点上限与结构（5 组） ---
        OffBuySpec("O3_f2a_only_cd", "o3_f2a_mod", "f2a_only_cd"),
        OffBuySpec("O3_f2a_uncap80_cd", "o3_f2a_mod", "f2a_uncap80_cd"),
        OffBuySpec("O3_ab_uncap80_cd", "o3_f2a_mod", "ab_uncap80_cd"),
        OffBuySpec("O3_cd_hi60_boost", "o3_f2a_mod", "cd_hi60_boost"),
        OffBuySpec("O3_cd_base_tr13", "o3_f2a_mod", "cd_base", base_trail_pct=0.13),
        # --- O4: 启动早半拍右侧先手仓 + JFE 稳宽基（4 组） ---
        OffBuySpec("O4_early_n1_30pct", "o4_early", "cd_base", early_mode="n1_30pct"),
        OffBuySpec("O4_early_n2_full", "o4_early", "cd_base", early_mode="n2_full"),
        OffBuySpec("O4_early_n2_mix_hi60", "o4_early", "mix_cd_hi60", early_mode="n2_full"),
        OffBuySpec("O4_mix_hi60_plus_jfe_etf", "o4_early", "mix_cd_hi60", jfe_off_etf=True),
    ]


def _write_csv(rows: list[dict[str, Any]], path: Path) -> None:
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()), extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _pack_rows(df: pd.DataFrame, limit: int = 12) -> list[dict[str, Any]]:
    if df is None or df.empty:
        return []
    return [
        {
            "code": str(row["code"]),
            "name": str(row.get("name") or row["code"]),
            "ind": str(row.get("industry") or ""),
            "notice_date": str(row.get("pit_notice_date") or row.get("notice_date") or ""),
            "report_date": str(row.get("pit_report_date") or row.get("report_date") or ""),
            "pit_np_yoy": float(row.get("net_profit_yoy_pct") or 0.0),
        }
        for _, row in df.head(limit).iterrows()
    ]


def _interleave_lists(a: list[dict[str, Any]], b: list[dict[str, Any]], limit: int = 12) -> list[dict[str, Any]]:
    out, seen = [], set()
    for k in range(max(len(a), len(b))):
        if k < len(a):
            c = a[k]["code"]
            if c not in seen:
                out.append(a[k])
                seen.add(c)
        if k < len(b):
            c = b[k]["code"]
            if c not in seen:
                out.append(b[k])
                seen.add(c)
        if len(out) >= limit:
            break
    return out[:limit]


def build_offensive_pools_and_early_flags(env: dict[str, Any], min_date: str, max_date: str) -> dict[str, Any]:
    """严格因果地构建全部 12 种进攻选股候选池，以及 N=1/N=2 启动先手标志（绝不接触 > max_date 数据）。"""
    t0 = time.time()
    dates = [d for d in env["dates"] if min_date <= d <= max_date]
    reg_map = env["reg_map"]
    by_date_pit = env["by_date_pit"]
    cd_lookup = env["cd_lookup"]
    day_df = env["day_df"].copy()
    day_df["trade_date"] = day_df["trade_date"].astype(str).str[:10]
    day_df = day_df.sort_values("trade_date").reset_index(drop=True)

    # 1) 精确计算每日 raw_off 连续天数（严格对齐 AR1 状态机：b>=52 & close>ma20 & mom20>1.0）
    closes = pd.to_numeric(day_df["idx_close"], errors="coerce").to_numpy(dtype=float)
    breadths = pd.to_numeric(day_df["market_above_ma20_pct"], errors="coerce").fillna(50.0).to_numpy(dtype=float)
    dts_day = day_df["trade_date"].tolist()
    raw_off_streak: dict[str, int] = {}
    streak = 0
    for i in range(len(dts_day)):
        w_cls = closes[max(0, i - 19) : i + 1]
        ma20 = float(np.mean(w_cls)) if len(w_cls) >= 10 else closes[i]
        mom20 = ((closes[i] / closes[i - 20] - 1.0) * 100.0) if (i >= 20 and closes[i - 20] > 0) else 0.0
        r_off = (breadths[i] >= 52.0) and (closes[i] > ma20) and (mom20 > 1.0)
        streak = (streak + 1) if r_off else 0
        raw_off_streak[dts_day[i]] = streak

    # 2) 加载严格截断 <= max_date 的精确 high_60d、is_one_word_up、amt_ratio_5_20、corr_pv_5d
    rp = pd.read_parquet(
        CACHE_DIR / "research_panel_7yr_2020-01-02_2026-11-26.parquet",
        columns=["code", "trade_date", "adj_open", "adj_high", "adj_low", "adj_close", "adj_prev_close"],
    )
    rp["trade_date"] = rp["trade_date"].astype(str).str[:10]
    # 预热 90 自然日算精确 60 日新高，严格截断 <= max_date
    warm_s = (datetime.strptime(min_date, "%Y-%m-%d") - timedelta(days=120)).strftime("%Y-%m-%d")
    rp = rp[(rp["trade_date"] >= warm_s) & (rp["trade_date"] <= max_date)].copy()
    rp["code"] = rp["code"].astype(str)
    rp = rp.sort_values(["code", "trade_date"]).reset_index(drop=True)
    g = rp.groupby("code", sort=False)
    rp["high_60d"] = g["adj_high"].rolling(60, min_periods=40).max().reset_index(level=0, drop=True)
    rp["near_hi60"] = (rp["high_60d"].notna()) & (rp["adj_close"] >= rp["high_60d"] * 0.985)
    rp["is_one_word_up"] = (
        (rp["adj_high"] == rp["adj_low"])
        & (rp["adj_prev_close"] > 0)
        & (rp["adj_close"] >= rp["adj_prev_close"] * 1.085)
    )
    rp = rp[rp["trade_date"] >= min_date]
    rp_by_dt = {dt: grp[["code", "near_hi60", "is_one_word_up"]] for dt, grp in rp.groupby("trade_date", sort=False)}

    fp = pd.read_parquet(
        CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet",
        columns=["code", "trade_date", "amt_ratio_5_20", "corr_pv_5d"],
    )
    fp["trade_date"] = fp["trade_date"].astype(str).str[:10]
    fp = fp[(fp["trade_date"] >= min_date) & (fp["trade_date"] <= max_date)].copy()
    fp["code"] = fp["code"].astype(str)
    fp_by_dt = {dt: grp[["code", "amt_ratio_5_20", "corr_pv_5d"]] for dt, grp in fp.groupby("trade_date", sort=False)}

    # 3) 只在进攻日（含 N>=1 早启日）构建所有候选池
    pools: dict[str, dict[str, list[dict[str, Any]]]] = {
        k: {}
        for k in (
            "cd_base", "hi60_pure", "hi60_cd", "hi60_growth",
            "mix_cd_hi60", "mix_cd_hi60_gr",
            "seclead_pure", "seclead_cd", "mix_cd_seclead", "mix_hi60_seclead",
            "f2a_only_cd", "f2a_uncap80_cd", "ab_uncap80_cd", "cd_hi60_boost",
        )
    }

    off_days = 0
    for dt in dates:
        reg_d = reg_map.get(dt, "balanced")
        is_off_or_early = (reg_d in ("offensive", "extreme_offensive")) or (raw_off_streak.get(dt, 0) >= 1)
        if not is_off_or_early:
            continue
        pit = by_date_pit.get(dt)
        if pit is None or pit.empty:
            continue
        off_days += 1

        cmap = cd_lookup.get(dt) or {}
        has_cd = len(cmap) >= 2

        def _apply_cd(sub: pd.DataFrame, weight: float = 0.60) -> pd.DataFrame:
            if sub.empty or not has_cd:
                return sub
            out = sub.copy()
            cd_s = out["code"].astype(str).map(cmap)
            if len(out) >= 2 and cd_s.notna().sum() >= 2:
                out["score"] = out["score"].astype(float) + weight * cd_s.rank(pct=True).fillna(0.5)
                return out.sort_values("score", ascending=False)
            return out

        # 合并辅助特征
        df = pit.copy()
        if dt in rp_by_dt:
            df = df.merge(rp_by_dt[dt], on="code", how="left")
        else:
            df["near_hi60"] = False
            df["is_one_word_up"] = False
        if dt in fp_by_dt:
            df = df.merge(fp_by_dt[dt], on="code", how="left")
        else:
            df["amt_ratio_5_20"] = np.nan
            df["corr_pv_5d"] = np.nan
        df["near_hi60"] = df["near_hi60"].fillna(False).astype(bool)
        df["is_one_word_up"] = df["is_one_word_up"].fillna(False).astype(bool)

        # A. 现役 CleanDual 基线（严格与 env["off_cands_cache"] 一致）
        f3_cd = _apply_cd(etf3._sel_f3a_raw(pit)).head(8)
        f2_cd = _apply_cd(etf3._sel_f2a_raw(pit)).head(8)
        cd_base_df = etf3._interleave(f3_cd, f2_cd)
        cd_base_list = _pack_rows(cd_base_df, 12)
        pools["cd_base"][dt] = cd_base_list
        pools["f2a_only_cd"][dt] = _pack_rows(f2_cd, 12)

        # B. 解除 F2A ret_20d <= 35% 上限（放宽至 80%）
        m_f2_u = (
            (~df["has_earnings_mine"])
            & (df["pit_days_since_notice"] <= 185)
            & (df["net_profit_yoy_pct"] >= 30.0)
            & (df["revenue_yoy_pct"] >= 15.0)
            & (df["roe_pct"] >= 6.0)
            & (df["net_profit"] >= 50_000_000.0)
            & (df["amt_20d_yi"] >= 2.0)
            & (df["above_ma20"] > 0)
            & (df["ma_bull_align"] > 0)
            & (df["ret_20d_pct"].between(3.0, 80.0))
        )
        sub_f2u = df.loc[m_f2_u].copy()
        if not sub_f2u.empty:
            sub_f2u["score"] = 0.55 * sub_f2u["rs20_rank"].fillna(0.5) + 0.45 * sub_f2u["np_yoy_rank"].fillna(0.5)
            sub_f2u = _apply_cd(sub_f2u.sort_values("score", ascending=False)).head(8)
        pools["f2a_uncap80_cd"][dt] = _pack_rows(sub_f2u, 12)
        pools["ab_uncap80_cd"][dt] = _pack_rows(etf3._interleave(f3_cd, sub_f2u), 12)

        # C. 现役 CleanDual 内部给「60日新高+放量」加分 (+0.35)
        def _boost_hi60(sub_in: pd.DataFrame) -> pd.DataFrame:
            if sub_in.empty:
                return sub_in
            m_map = dict(zip(df["code"].astype(str), (df["near_hi60"] & (df["amt_ratio_5_20"].fillna(0.0) >= 1.20)).astype(float)))
            out = sub_in.copy()
            out["score"] = out["score"].astype(float) + 0.35 * out["code"].astype(str).map(m_map).fillna(0.0)
            return out.sort_values("score", ascending=False)

        pools["cd_hi60_boost"][dt] = _pack_rows(etf3._interleave(_boost_hi60(f3_cd), _boost_hi60(f2_cd)), 12)

        # 统一安全底线池（实盘硬安全底线：非业绩雷 + 盈利>0 + 流动性>=2亿）
        safe = df[
            (~df["has_earnings_mine"].fillna(False).astype(bool))
            & (df["net_profit"].fillna(0.0) > 0.0)
            & (df["amt_20d_yi"].fillna(0.0) >= 2.0)
        ]

        # D. O1: 60日新高放量突破（对齐替补6）
        m_hi60 = (
            safe["near_hi60"]
            & (safe["amt_ratio_5_20"].fillna(0.0) >= 1.20)
            & (safe["ret_5d_pct"].fillna(999.0) <= 20.0)
            & (~safe["is_one_word_up"])
        )
        sub_h60 = safe.loc[m_hi60].copy()
        if not sub_h60.empty:
            sub_h60["score"] = (
                0.45 * sub_h60["amt_ratio_5_20"].rank(pct=True)
                + 0.35 * sub_h60["ret_20d_pct"].rank(pct=True).fillna(0.5)
                + 0.20 * (-sub_h60["corr_pv_5d"]).rank(pct=True).fillna(0.5)
            )
            sub_h60 = sub_h60.sort_values("score", ascending=False)
            hi60_pure_list = _pack_rows(sub_h60, 12)
            hi60_cd_list = _pack_rows(_apply_cd(sub_h60), 12)
            sub_h60_gr = sub_h60[(sub_h60["net_profit_yoy_pct"].fillna(-999.0) >= 15.0) & (sub_h60["roe_pct"].fillna(0.0) >= 6.0)]
            hi60_gr_list = _pack_rows(_apply_cd(sub_h60_gr), 12)
        else:
            hi60_pure_list, hi60_cd_list, hi60_gr_list = [], [], []

        pools["hi60_pure"][dt] = hi60_pure_list
        pools["hi60_cd"][dt] = hi60_cd_list
        pools["hi60_growth"][dt] = hi60_gr_list
        pools["mix_cd_hi60"][dt] = _interleave_lists(cd_base_list, hi60_pure_list, 12)
        pools["mix_cd_hi60_gr"][dt] = _interleave_lists(cd_base_list, hi60_gr_list, 12)

        # E. O2: 强主线行业领涨龙头（对齐替补7）
        ind_grp = safe[safe["industry"].astype(str) != ""].groupby("industry")["ret_20d_pct"].agg(["mean", "count"])
        top5_df = ind_grp[ind_grp["count"] >= 4].sort_values("mean", ascending=False).head(5)
        ind_rank_map = {ind: idx + 1 for idx, ind in enumerate(top5_df.index.tolist())}
        sub_sl = safe[
            safe["industry"].isin(ind_rank_map)
            & (safe["above_ma20"] > 0)
            & (safe["ret_5d_pct"].fillna(999.0) <= 20.0)
            & (~safe["is_one_word_up"])
        ].copy()
        if not sub_sl.empty:
            ind_med = sub_sl.groupby("industry")["amt_20d_yi"].transform("median")
            sub_sl = sub_sl[sub_sl["amt_20d_yi"] >= ind_med].copy()
        if not sub_sl.empty:
            sub_sl["_irk"] = sub_sl["industry"].map(ind_rank_map).astype(float)
            sub_sl["score"] = (
                0.45 * sub_sl["ret_20d_pct"].rank(pct=True).fillna(0.5)
                + 0.35 * sub_sl["amt_20d_yi"].rank(pct=True)
                + 0.20 * (-sub_sl["_irk"]).rank(pct=True)
            )
            sub_sl = sub_sl.sort_values("score", ascending=False)
            sl_pure_list = _pack_rows(sub_sl, 12)
            sl_cd_list = _pack_rows(_apply_cd(sub_sl), 12)
        else:
            sl_pure_list, sl_cd_list = [], []

        pools["seclead_pure"][dt] = sl_pure_list
        pools["seclead_cd"][dt] = sl_cd_list
        pools["mix_cd_seclead"][dt] = _interleave_lists(cd_base_list, sl_pure_list, 12)
        pools["mix_hi60_seclead"][dt] = _interleave_lists(hi60_pure_list, sl_pure_list, 12)

    print(f"[OffPools] {min_date}~{max_date}: off_or_early_days={off_days} built in {time.time() - t0:.1f}s", flush=True)
    return {"pools": pools, "raw_off_streak": raw_off_streak}


def simulate_ar48_off_buy(
    env: dict[str, Any],
    off_data: dict[str, Any],
    *,
    start_date: str,
    end_date: str,
    sl_wb: dict[str, Any],
    spec: OffBuySpec,
    rebal_every: int = 5,
    anchor_phase: int = 0,
    lot_mode: bool = False,
    capital_yuan: float = 100_000.0,
    min_rebal_gap_yuan: float = 1800.0,
    spec_schedule_fn: Callable[[str], OffBuySpec] | None = None,
) -> tuple[pd.Series, dict[str, Any]]:
    """完整物理单账户 AR4.8 + 上升周期强势买法仿真引擎。"""
    all_dates = env["dates"]
    dates = [d for d in all_dates if start_date <= d <= end_date]
    reg_map = env["reg_map"]
    sig_map = env["sig_map"]
    px_lookup = env["px_lookup"]
    div_lookup = env["div_lookup"]
    code_to_class = env["code_to_class"]
    pools = off_data["pools"]
    raw_off_streak = off_data["raw_off_streak"]

    piv_c_full = env["piv_c"]
    pos0 = int(piv_c_full.index.searchsorted(start_date))
    warm_dt = str(piv_c_full.index[max(0, pos0 - 100)])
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
    etf_rvol_60 = np.sqrt((daily_etf_r ** 2).rolling(60, min_periods=20).mean() * 252.0)
    risk_adj_mom = ret20 / (vol20 + 0.05)

    all_etfs = list(piv_c.columns)
    non_cn_broad = [c for c in all_etfs if code_to_class.get(c) != "cn_broad"]
    cn_broad_codes = [c for c in all_etfs if code_to_class.get(c) == "cn_broad"]
    hk_codes = {"513180.SH", "513050.SH"}
    bond_codes = {SAFE_BOND_CODE, "511090.SH"}

    def _effective_off_state(dt_k: str, active_spec: OffBuySpec) -> tuple[bool, float]:
        """返回 (is_offensive_eff, stock_cap_eff)。"""
        reg_k = reg_map.get(dt_k, "balanced")
        sig_k = sig_map.get(dt_k, {})
        base_is_off = reg_k in ("offensive", "extreme_offensive")
        if base_is_off:
            return True, etf3._cap_ar45(dt_k, reg_k, sig_k)
        # 早半拍模式（仅在 balanced 态且 raw_off 连续满足 1~2 天时生效，绝不在 defensive/panic 抢跑！）
        if reg_k == "balanced":
            st = raw_off_streak.get(dt_k, 0)
            erp = float(sig_k.get("erp_pct", 5.5))
            if erp > 0 and erp < 5.0:
                return False, 0.0
            if active_spec.early_mode == "n1_30pct" and st >= 1:
                return True, 0.30
            if active_spec.early_mode == "n2_full" and st >= 2:
                return True, etf3._cap_ar45(dt_k, "offensive", sig_k)
        return False, 0.0

    def _pick_etf_weighted(prev_dt: str, is_off: bool, sig_prev: dict[str, float], active_spec: OffBuySpec) -> dict[str, float]:
        if prev_dt not in ret20.index:
            return {SAFE_BOND_CODE: 1.0}
        r20_row = ret20.loc[prev_dt]
        ram_row = risk_adj_mom.loc[prev_dt]
        a_row = above_ma20.loc[prev_dt]
        v_row = vol20.loc[prev_dt]
        rv60_row = etf_rvol_60.loc[prev_dt]
        sb20 = float(sig_prev.get("sb_net_20d_yi", 0.0))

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

        if is_off:
            cands = _score_pool(cn_broad_codes, use_ram=False)[:2]
            if not cands:
                cands = _score_pool(non_cn_broad, use_ram=True)[:1]
        else:
            cands = _score_pool(non_cn_broad, use_ram=True)[:2]

        if not cands:
            return {SAFE_BOND_CODE: 1.0}
        if len(cands) >= 2:
            ivs = [1.0 / v for _, _, v in cands]
            s_iv = sum(ivs)
            weights = {c: iv / s_iv for (c, _, _), iv in zip(cands, ivs)}
        else:
            weights = {cands[0][0]: 1.0}

        if not is_off:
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
            weights = scaled
        elif active_spec.jfe_off_etf:
            scaled = {}
            bond_add = 0.0
            for c, w in weights.items():
                if c in bond_codes:
                    scaled[c] = scaled.get(c, 0.0) + w
                else:
                    rv = float(rv60_row.get(c, np.nan)) if pd.notna(rv60_row.get(c)) else 0.25
                    mult = float(np.clip((0.25 / max(0.05, rv)) ** 1.3, 0.20, 1.0))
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
    closed_stock_rets: list[float] = []
    off_daily_rets: list[float] = []
    nav_list: list[float] = [1.0]
    max_hold_days = 60

    for i in range(1, len(dates)):
        prev_dt = dates[i - 1]
        dt = dates[i]
        reg_prev = reg_map.get(prev_dt, "balanced")
        sig_prev = sig_map.get(prev_dt, {})
        active_spec = spec_schedule_fn(prev_dt) if spec_schedule_fn is not None else spec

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

        is_off_prev, dyn_stock_cap = _effective_off_state(prev_dt, active_spec)
        if i >= 2:
            prev2_dt = dates[i - 2]
            prev2_spec = spec_schedule_fn(prev2_dt) if spec_schedule_fn is not None else spec
            is_off_prev2, _ = _effective_off_state(prev2_dt, prev2_spec)
            reg_changed = (reg_prev != reg_map.get(prev2_dt, reg_prev)) or (is_off_prev != is_off_prev2)
        else:
            reg_changed = False

        # B. 评估 ETF 目标权重
        days_since_rebal += 1
        need_etf_eval = (days_since_rebal >= rebal_every) or (not etf_target_norm)
        if reg_changed:
            need_etf_eval = True
        if need_etf_eval:
            etf_target_norm = _pick_etf_weighted(prev_dt, is_off_prev, sig_prev, active_spec)
            if anchor_phase > 0 and (i == 1 or reg_changed):
                days_since_rebal = anchor_phase
            else:
                days_since_rebal = 0

        # C1. 进攻股票退出
        slot_w = dyn_stock_cap / max(1, active_spec.max_slots)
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
            # 与原版严格等价：当 dyn_stock_cap <= 0.0（balanced/defensive/ERP<5%）时，balanced 仅停开新仓不强清旧股！
            # 注意原版 simulate_ar45_physical 中 force_erp_exit = (dyn_stock_cap <= 0.0) 在 balanced 也会清仓！
            # 必须严格与 ar48_defensive_etf_timing_3layer.py 第 984 行完全一致以保证 Equivalence PASS！
            force_erp_exit = dyn_stock_cap <= 0.0
            exit_reason = ""
            if ret_prev <= active_spec.hard_stop_pct:
                exit_reason = "hard_stop"
            elif dd_peak <= -active_spec.base_trail_pct:
                exit_reason = "trail_stop"
            elif reg_prev in ("defensive", "extreme_panic"):
                exit_reason = "regime_exit"
            elif force_erp_exit:
                exit_reason = "erp_exit"
            elif pos.days_held >= max_hold_days:
                exit_reason = "max_hold"
            if exit_reason:
                to_sell_stocks.append((code, exit_reason))

        for code, _ in to_sell_stocks:
            pos = stock_pos.pop(code)
            op = px_lookup[(code, dt)][0]
            cash += pos.shares * op * (1.0 - sell_cost)
            net_r = (op * (1.0 - sell_cost)) / (pos.entry_px / (1.0 - buy_cost)) - 1.0
            closed_stock_rets.append(net_r)

        cur_stock_val_open = sum(
            pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
            for c, pos in stock_pos.items()
        )
        cur_etf_val_open = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        total_eq_open = cash + cur_stock_val_open + cur_etf_val_open + panic_ab_val

        # B2. 冰点 30m 半仓资金划转
        pab_ev = sl_wb_w.get(dt)
        if pab_ev is not None and pab_ev.get("is_entry") and panic_ab_val <= 1e-9 and (not is_off_prev):
            target_pab = total_eq_open * 0.50
            if cash < target_pab and etf_shares:
                need = (target_pab - cash) / (1.0 - etf_cost)
                cur_e_val = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
                if cur_e_val > 1e-9:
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
            alloc_pab = min(target_pab, cash)
            if alloc_pab > 1e-6:
                cash -= alloc_pab
                panic_ab_val = alloc_pab
                panic_ab_triggers += 1

        # C2. 进攻个股开仓
        if pending_stock_buys and is_off_prev and dyn_stock_cap > 0.0:
            for cand in pending_stock_buys:
                code = cand["code"]
                if code in stock_pos or len(stock_pos) >= active_spec.max_slots:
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

                if cash < desired_spend and etf_shares:
                    need = (desired_spend - cash) / (1.0 - etf_cost)
                    cur_e_val = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
                    if cur_e_val > 1e-9:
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

        # C3. ETF 配置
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

        # D. 收盘市值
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
        total_eq_close = cash + s_val_close + e_val_close + panic_ab_val
        nav_list.append(total_eq_close)

        if is_off_prev:
            off_daily_rets.append(total_eq_close / max(1e-9, nav_list[-2]) - 1.0)

        # E. T日收盘选股
        next_spec = spec_schedule_fn(dt) if spec_schedule_fn is not None else spec
        is_off_today, cap_today = _effective_off_state(dt, next_spec)
        if is_off_today and cap_today > 0.0:
            cands = pools[next_spec.pool_key].get(dt)
            if cands:
                pending_stock_buys = cands

    nav = pd.Series(nav_list, index=dates, dtype=float)
    off_comp = 1.0
    for r in off_daily_rets:
        off_comp *= (1.0 + r)
    wins = [r for r in closed_stock_rets if r > 0]
    losses = [-r for r in closed_stock_rets if r < 0]
    pf = (sum(wins) / sum(losses)) if losses else (99.0 if wins else 0.0)
    wr = (len(wins) / len(closed_stock_rets) * 100.0) if closed_stock_rets else 0.0
    avg_r = (float(np.mean(closed_stock_rets)) * 100.0) if closed_stock_rets else 0.0

    meta = {
        "spec_id": spec.spec_id,
        "family": spec.family,
        "stock_trades": stock_trades,
        "panic_ab_triggers": panic_ab_triggers,
        "off_leg_comp_ret_pct": round((off_comp - 1.0) * 100.0, 2),
        "stk_win_rate_pct": round(wr, 1),
        "stk_avg_ret_pct": round(avg_r, 2),
        "stk_pf": round(pf, 2),
    }
    return nav, meta


def verify_baseline_equivalence(env: dict[str, Any], off_data: dict[str, Any], sl_wb: dict[str, Any]) -> None:
    dates = env["dates"]
    sel_off = etf3.build_ar48_offensive_selector(env["cd_lookup"])
    nav_ref, meta_ref = simulate_ar45_physical(
        env["day_df"], env["sig_map"], env["by_date_pit"], env["px_lookup"], env["div_lookup"],
        env["piv_o"], env["piv_c"], env["code_to_class"],
        name="ref_b0", stock_cap_fn=etf3._cap_ar45, erp_active_exit=True,
        etf_policy="def_ram_top2_invvol", etf_vol_target=0.18, etf_vol_target_def_only=True,
        southbound_hk_filter=True, southbound_hk_boost=0.25,
        panic_ab_sleeve_map=sl_wb, panic_ab_weight=0.50,
        custom_selector_fn=sel_off, max_slots=4, hard_stop_pct=-0.10, base_trail_pct=0.10, max_hold_days=60, rebal_every=5,
    )
    b0 = OffBuySpec("B0_baseline", "baseline", "cd_base")
    nav_new, meta_new = simulate_ar48_off_buy(env, off_data, start_date=dates[0], end_date=dates[-1], sl_wb=sl_wb, spec=b0)
    diff = float(np.max(np.abs(nav_ref.to_numpy() - nav_new.to_numpy())))
    assert diff < 1e-12, f"Equivalence mismatch! max_diff={diff}"
    assert meta_ref["stock_trades"] == meta_new["stock_trades"]
    assert meta_ref["panic_ab_triggers"] == meta_new["panic_ab_triggers"]
    print(f"[Equivalence PASS] {dates[0]}~{dates[-1]}: max_diff={diff:.2e}, stock_trades={meta_new['stock_trades']}, panic={meta_new['panic_ab_triggers']}", flush=True)


def run_phase_layer1() -> None:
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"=== [Layer 1: 上升周期强势买法 20组×5相位] {MODERN_START} ~ {PRE_VAULT_END}（黑箱 {VAULT_START}+ 零加载）===", flush=True)

    env = etf3.load_isolated_modern_env(MODERN_START, PRE_VAULT_END, include_commodity=True, use_layer1_cache=True)
    dates = env["dates"]
    off_data = build_offensive_pools_and_early_flags(env, MODERN_START, PRE_VAULT_END)
    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])
    sl_wb_pre = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
    verify_baseline_equivalence(env, off_data, sl_wb_pre)

    specs = make_candidate_grid()
    spec_by_id = {s.spec_id: s for s in specs}
    b0_spec = spec_by_id["B0_baseline"]

    with etf3.scale_costs(1.0, "full"):
        sl_1x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
        sl_18m_1x = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if d >= WF_OOS_START], env["breadth_map"], env["by_date_pit"], sel_pan)
    with etf3.scale_costs(3.0, "full"):
        sl_3x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)

    print("\n[Step 1.1] 20 组上升周期强势买法 × 5 锚点相位去运气 (2022-01 ~ 2025-06)...", flush=True)
    l1_rows: list[dict[str, Any]] = []
    b0_ph35, b0_ph18 = [], []

    for sp in specs:
        r35, dd35, cal35, sh35, r18, cal18, cal35_3x, off_legs = [], [], [], [], [], [], [], []
        meta0: dict[str, Any] = {}
        with etf3.scale_costs(1.0, "full"):
            for ph in range(5):
                nav, meta = simulate_ar48_off_buy(env, off_data, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_1x, spec=sp, anchor_phase=ph)
                ev = _eval_nav(nav)
                ev18 = etf3.slice_metrics(nav, dates, WF_OOS_START, PRE_VAULT_END)
                r35.append(ev["cum_ret_pct"]); dd35.append(ev["max_dd_pct"]); cal35.append(ev["calmar"]); sh35.append(ev["sharpe"])
                r18.append(ev18["cum_ret_pct"]); cal18.append(ev18["calmar"])
                off_legs.append(meta["off_leg_comp_ret_pct"])
                if ph == 0:
                    meta0 = meta
            nav_lot, _ = simulate_ar48_off_buy(
                env, off_data, start_date=WF_OOS_START, end_date=PRE_VAULT_END, sl_wb=sl_18m_1x, spec=sp,
                anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
            )
            ev_lot = _eval_nav(nav_lot)
        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = simulate_ar48_off_buy(env, off_data, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_3x, spec=sp, anchor_phase=ph)
                cal35_3x.append(_eval_nav(nav3)["calmar"])

        if sp.family == "baseline":
            b0_ph35, b0_ph18 = list(r35), list(r18)
        w35 = sum(1 for a, b in zip(r35, b0_ph35) if a > b + 1e-6)
        w18 = sum(1 for a, b in zip(r18, b0_ph18) if a > b + 1e-6)
        row = {
            "spec_id": sp.spec_id, "family": sp.family,
            "ret35_mean": round(float(np.mean(r35)), 2), "dd35_mean": round(float(np.mean(dd35)), 2),
            "cal35_mean": round(float(np.mean(cal35)), 3), "cal35_3x_mean": round(float(np.mean(cal35_3x)), 3),
            "sh35_mean": round(float(np.mean(sh35)), 3), "win_ph_35y": w35,
            "ret18_mean": round(float(np.mean(r18)), 2), "cal18_mean": round(float(np.mean(cal18)), 3), "win_ph_18m": w18,
            "lot18_ret": ev_lot["cum_ret_pct"], "lot18_cal": ev_lot["calmar"],
            "off_leg_ret_mean": round(float(np.mean(off_legs)), 2),
            "stk_trades": meta0.get("stock_trades", 0), "stk_wr": meta0.get("stk_win_rate_pct", 0.0),
            "stk_avg_ret": meta0.get("stk_avg_ret_pct", 0.0), "stk_pf": meta0.get("stk_pf", 0.0),
        }
        l1_rows.append(row)
        print(
            f"  {sp.spec_id:25s} | 3.5Y:{row['ret35_mean']:+6.2f}% DD:{row['dd35_mean']:5.2f}% Cal:{row['cal35_mean']:.3f} "
            f"3xCal:{row['cal35_3x_mean']:.3f} Sh:{row['sh35_mean']:.2f} ({w35}/5) | 18m:{row['ret18_mean']:+6.2f}% ({w18}/5) | "
            f"OFF:{row['off_leg_ret_mean']:+6.2f}% tr={row['stk_trades']:3d} WR={row['stk_wr']:4.1f}% PF={row['stk_pf']:4.2f}",
            flush=True,
        )
    _write_csv(l1_rows, REPORT_DIR / "ar48_off_strong_l1_5phase.csv")

    # Step 1.2: Rolling 2Y -> Next 6M
    print("\n[Step 1.2] Rolling 2Y -> Next 6M 滚动训练定型（5相位均值 1x+3x 联合门禁）...", flush=True)
    fold_picks: dict[str, dict[str, Any]] = {}
    fold_rows_all: list[dict[str, Any]] = []
    for fcfg in ROLLING_WF_STEPS + [FINAL_FREEZE_FOLD]:
        step, tr_s, tr_e = fcfg["step"], fcfg["train_start"], fcfg["train_end"]
        dates_f = [d for d in dates if tr_s <= d <= tr_e]
        with etf3.scale_costs(1.0, "full"):
            sl_f1 = bb_mod._build_ar46_panic_30m_sleeve_map(dates_f, env["breadth_map"], env["by_date_pit"], sel_pan)
        with etf3.scale_costs(3.0, "full"):
            sl_f3 = bb_mod._build_ar46_panic_30m_sleeve_map(dates_f, env["breadth_map"], env["by_date_pit"], sel_pan)
        f_rows = []
        for sp in specs:
            c1s, r1s, d1s, sh1s, c3s = [], [], [], [], []
            with etf3.scale_costs(1.0, "full"):
                for ph in range(5):
                    nav, _ = simulate_ar48_off_buy(env, off_data, start_date=tr_s, end_date=tr_e, sl_wb=sl_f1, spec=sp, anchor_phase=ph)
                    ev = _eval_nav(nav)
                    c1s.append(ev["calmar"]); r1s.append(ev["cum_ret_pct"]); d1s.append(ev["max_dd_pct"]); sh1s.append(ev["sharpe"])
            with etf3.scale_costs(3.0, "full"):
                for ph in range(5):
                    nav3, _ = simulate_ar48_off_buy(env, off_data, start_date=tr_s, end_date=tr_e, sl_wb=sl_f3, spec=sp, anchor_phase=ph)
                    c3s.append(_eval_nav(nav3)["calmar"])
            f_rows.append({
                "fold": step, "spec_id": sp.spec_id, "family": sp.family,
                "ret_1x": round(float(np.mean(r1s)), 2), "dd_1x": round(float(np.mean(d1s)), 2),
                "cal_1x": round(float(np.mean(c1s)), 4), "cal_3x": round(float(np.mean(c3s)), 4),
                "sh_1x": round(float(np.mean(sh1s)), 4),
            })
        fdf = pd.DataFrame(f_rows)
        b0_r = fdf[fdf["spec_id"] == "B0_baseline"].iloc[0]
        fdf["d_cal1"] = fdf["cal_1x"] - float(b0_r["cal_1x"])
        fdf["d_cal3"] = fdf["cal_3x"] - float(b0_r["cal_3x"])
        fdf["d_dd"] = fdf["dd_1x"] - float(b0_r["dd_1x"])
        fdf["score_J"] = 0.5 * fdf["d_cal1"] + 0.5 * fdf["d_cal3"] + 0.1 * (fdf["sh_1x"] - float(b0_r["sh_1x"]))
        active = fdf[fdf["family"] != "baseline"].sort_values(["score_J", "d_cal3"], ascending=False)
        top = active.iloc[0]
        passed = bool((float(top["d_cal1"]) > 0.0) and (float(top["d_cal3"]) > 0.0) and (float(top["d_dd"]) <= 1.5))
        fold_picks[step] = {
            "top_spec_id": str(top["spec_id"]),
            "passed_gate": passed,
            "effective_spec_id": str(top["spec_id"]) if passed else "B0_baseline",
            "d_cal1": round(float(top["d_cal1"]), 4),
            "d_cal3": round(float(top["d_cal3"]), 4),
            "d_dd": round(float(top["d_dd"]), 2),
            "b0_ret": float(b0_r["ret_1x"]),
            "top_ret": float(top["ret_1x"]),
        }
        fold_rows_all.extend(fdf.to_dict("records"))
        print(
            f"  [{step:14s}] B0={b0_r['ret_1x']:+6.2f}%/Cal {b0_r['cal_1x']:.3f} | "
            f"Top1={top['spec_id']:24s} {top['ret_1x']:+6.2f}%/Cal {top['cal_1x']:.3f} "
            f"(dCal1={top['d_cal1']:+.3f}, dCal3={top['d_cal3']:+.3f}, dDD={top['d_dd']:+.2f}pp) -> {'PASS' if passed else 'FALLBACK_B0'}",
            flush=True,
        )
    _write_csv(fold_rows_all, REPORT_DIR / "ar48_off_strong_wf_folds.csv")

    # Step 1.3: 18m 滚动 OOS
    def _make_wf_sched(gated: bool) -> Callable[[str], OffBuySpec]:
        def _fn(dt: str) -> OffBuySpec:
            if dt < WF_OOS_START:
                return b0_spec
            for fc in ROLLING_WF_STEPS:
                if fc["oos_start"] <= dt <= fc["oos_end"]:
                    pk = fold_picks[fc["step"]]
                    return spec_by_id[pk["effective_spec_id"] if gated else pk["top_spec_id"]]
            return b0_spec
        return _fn

    print("\n[Step 1.3] 现代样本外 18m Rolling OOS 验证 (2024H1 -> 2024H2 -> 2025H1, 5相位均值)...", flush=True)
    wf_oos_rows: list[dict[str, Any]] = []
    for label, sched in [("B0_baseline", None), ("WF_Gated", _make_wf_sched(True)), ("WF_Forced", _make_wf_sched(False))]:
        r18, dd18, c18_1, c18_3 = [], [], [], []
        h_rets = {"2024H1": [], "2024H2": [], "2025H1": []}
        with etf3.scale_costs(1.0, "full"):
            for ph in range(5):
                nav, _ = simulate_ar48_off_buy(env, off_data, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_1x, spec=b0_spec, anchor_phase=ph, spec_schedule_fn=sched)
                m18 = etf3.slice_metrics(nav, dates, WF_OOS_START, PRE_VAULT_END)
                r18.append(m18["cum_ret_pct"]); dd18.append(m18["max_dd_pct"]); c18_1.append(m18["calmar"])
                for fc in ROLLING_WF_STEPS:
                    h_rets[fc["step"]].append(etf3.slice_metrics(nav, dates, fc["oos_start"], fc["oos_end"])["cum_ret_pct"])
            nav_lot, _ = simulate_ar48_off_buy(
                env, off_data, start_date=WF_OOS_START, end_date=PRE_VAULT_END, sl_wb=sl_18m_1x, spec=b0_spec,
                anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0, spec_schedule_fn=sched,
            )
            ev_lot = _eval_nav(nav_lot)
        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = simulate_ar48_off_buy(env, off_data, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_3x, spec=b0_spec, anchor_phase=ph, spec_schedule_fn=sched)
                c18_3.append(etf3.slice_metrics(nav3, dates, WF_OOS_START, PRE_VAULT_END)["calmar"])
        row = {
            "challenger": label,
            "oos18_ret_mean": round(float(np.mean(r18)), 2), "oos18_dd_mean": round(float(np.mean(dd18)), 2),
            "oos18_cal_1x": round(float(np.mean(c18_1)), 3), "oos18_cal_3x": round(float(np.mean(c18_3)), 3),
            "h24_1": round(float(np.mean(h_rets["2024H1"])), 2), "h24_2": round(float(np.mean(h_rets["2024H2"])), 2),
            "h25_1": round(float(np.mean(h_rets["2025H1"])), 2),
            "lot18_ret": ev_lot["cum_ret_pct"], "lot18_cal": ev_lot["calmar"],
        }
        wf_oos_rows.append(row)
        print(
            f"  {label:12s} | 18m:{row['oos18_ret_mean']:+6.2f}% DD:{row['oos18_dd_mean']:5.2f}% "
            f"Cal1x:{row['oos18_cal_1x']:.3f} Cal3x:{row['oos18_cal_3x']:.3f} | "
            f"24H1:{row['h24_1']:+5.2f}% 24H2:{row['h24_2']:+5.2f}% 25H1:{row['h25_1']:+5.2f}% | Lot10w:{row['lot18_ret']:+6.2f}%",
            flush=True,
        )
    _write_csv(wf_oos_rows, REPORT_DIR / "ar48_off_strong_wf_oos.csv")

    vf = fold_picks["VaultFreeze_2Y"]
    frozen_spec = spec_by_id[vf["top_spec_id"]]
    df_l1 = pd.DataFrame(l1_rows)
    fam_bests: dict[str, dict[str, Any]] = {}
    for fam in ("o1_hi60", "o2_seclead", "o3_f2a_mod", "o4_early"):
        sub = df_l1[df_l1["family"] == fam].sort_values(["cal35_3x_mean", "cal35_mean"], ascending=False)
        if not sub.empty:
            fam_bests[fam] = asdict(spec_by_id[str(sub.iloc[0]["spec_id"])])

    b0_oos = next(x for x in wf_oos_rows if x["challenger"] == "B0_baseline")
    wf_g = next(x for x in wf_oos_rows if x["challenger"] == "WF_Gated")
    wf_f = next(x for x in wf_oos_rows if x["challenger"] == "WF_Forced")
    eval_wf = wf_g if any(fold_picks[fc["step"]]["passed_gate"] for fc in ROLLING_WF_STEPS) else wf_f

    l1_checks = {
        "wf_oos_cal1x_beat_b0": bool(eval_wf["oos18_cal_1x"] > b0_oos["oos18_cal_1x"]),
        "wf_oos_cal3x_beat_b0": bool(eval_wf["oos18_cal_3x"] > b0_oos["oos18_cal_3x"]),
        "wf_oos_lot10w_beat_b0": bool(eval_wf["lot18_cal"] >= b0_oos["lot18_cal"]),
        "wf_half_year_win_ge2": bool(sum(1 for k in ("h24_1", "h24_2", "h25_1") if eval_wf[k] > b0_oos[k]) >= 2),
        "vault_freeze_fold_pass": bool(vf["passed_gate"]),
    }
    gate1_pass = all(l1_checks.values())

    lock_payload = {
        "schema": "ar48_off_strong_frozen_lock/1",
        "created_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "gate1_pass": gate1_pass,
        "gate1_checks": l1_checks,
        "fold_picks": fold_picks,
        "frozen_challenger": asdict(frozen_spec),
        "family_bests_l1": fam_bests,
    }
    raw_sig = json.dumps(lock_payload["frozen_challenger"], sort_keys=True, ensure_ascii=False).encode("utf-8")
    lock_payload["frozen_sha256"] = hashlib.sha256(raw_sig).hexdigest()
    LOCK_PATH.write_text(json.dumps(lock_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"\n[Layer 1 DONE in {time.time() - t0:.1f}s] Gate1={'PASS' if gate1_pass else 'FAIL'} {l1_checks}\n"
        f"  Frozen Challenger: {frozen_spec.spec_id} (SHA256={lock_payload['frozen_sha256'][:12]}...)\n"
        f"  Family Bests: { {k: v['spec_id'] for k, v in fam_bests.items()} }",
        flush=True,
    )


def _compute_ex2025(nav: pd.Series) -> tuple[float, float]:
    s = nav.copy()
    s.index = pd.to_datetime(s.index)
    dr = s.pct_change().dropna()
    dr_ex = dr[dr.index.year != 2025]
    if len(dr_ex) < 20:
        return 0.0, 0.0
    n_ex = (1.0 + dr_ex).cumprod()
    ev = _eval_nav(pd.Series(n_ex.values, index=[str(x)[:10] for x in n_ex.index]))
    return float(ev["ann_ret_pct"]), float(ev["sharpe"])


def run_phase_layer2_vault(allow_if_gate1_fail: bool = False) -> None:
    t0 = time.time()
    assert LOCK_PATH.is_file(), f"Missing frozen lock: {LOCK_PATH}"
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    if (not lock.get("gate1_pass")) and (not allow_if_gate1_fail):
        print("[Layer 2 BLOCKED] Gate 1 FAIL. Pass --allow-if-gate1-fail for diagnostic unboxing.", flush=True)
        return

    frozen_spec = OffBuySpec(**lock["frozen_challenger"])
    b0_spec = OffBuySpec("B0_baseline", "baseline", "cd_base")
    test_specs = [b0_spec, frozen_spec]
    seen_ids = {b0_spec.spec_id, frozen_spec.spec_id}
    for fam, d in (lock.get("family_bests_l1") or {}).items():
        if d["spec_id"] not in seen_ids:
            test_specs.append(OffBuySpec(**d))
            seen_ids.add(d["spec_id"])

    print(
        f"=== [Layer 2: 上升周期强势买法黑箱金库一次性开箱 + 7年跨周期与剔除2025体检] ===\n"
        f"  Frozen Challenger: {frozen_spec.spec_id} (SHA256={lock['frozen_sha256'][:12]}...)",
        flush=True,
    )

    env_full = etf3.load_isolated_modern_env(FULL_START, VAULT_END, include_commodity=True, use_layer1_cache=False)
    dates_full = env_full["dates"]
    off_full = build_offensive_pools_and_early_flags(env_full, FULL_START, VAULT_END)
    sel_pan = etf3.build_panic_whitebox_selector(env_full["pv_corr_lookup"])

    vault_rows: list[dict[str, Any]] = []
    for cost_mode, cost_lbl, mult in [("full", "1x", 1.0), ("full", "3x_full", 3.0), ("slippage_only", "3x_slip", 3.0)]:
        print(f"\n--- [Vault Cost Tier: {cost_lbl}] ({VAULT_START} ~ {VAULT_END}) ---", flush=True)
        with etf3.scale_costs(mult, cost_mode):
            sl_v17 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates_full if VAULT_START <= d <= VAULT_END], env_full["breadth_map"], env_full["by_date_pit"], sel_pan)
            sl_v26 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates_full if SUB_2026_START <= d <= VAULT_END], env_full["breadth_map"], env_full["by_date_pit"], sel_pan)
            for sp in test_specs:
                r17, dd17, cal17, sh17, r26, dd26, cal26, off17 = [], [], [], [], [], [], [], []
                m0: dict[str, Any] = {}
                for ph in range(5):
                    nav17, meta17 = simulate_ar48_off_buy(env_full, off_full, start_date=VAULT_START, end_date=VAULT_END, sl_wb=sl_v17, spec=sp, anchor_phase=ph)
                    ev17 = _eval_nav(nav17)
                    r17.append(ev17["cum_ret_pct"]); dd17.append(ev17["max_dd_pct"]); cal17.append(ev17["calmar"]); sh17.append(ev17["sharpe"])
                    off17.append(meta17["off_leg_comp_ret_pct"])
                    if ph == 0:
                        m0 = meta17
                    nav26, _ = simulate_ar48_off_buy(env_full, off_full, start_date=SUB_2026_START, end_date=VAULT_END, sl_wb=sl_v26, spec=sp, anchor_phase=ph)
                    ev26 = _eval_nav(nav26)
                    r26.append(ev26["cum_ret_pct"]); dd26.append(ev26["max_dd_pct"]); cal26.append(ev26["calmar"])

                nav_lot, _ = simulate_ar48_off_buy(
                    env_full, off_full, start_date=VAULT_START, end_date=VAULT_END, sl_wb=sl_v17, spec=sp,
                    anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
                )
                ev_lot = _eval_nav(nav_lot)
                row = {
                    "cost_tier": cost_lbl, "spec_id": sp.spec_id,
                    "v17_ret_mean": round(float(np.mean(r17)), 2), "v17_dd_mean": round(float(np.mean(dd17)), 2),
                    "v17_cal_mean": round(float(np.mean(cal17)), 3), "v17_sh_mean": round(float(np.mean(sh17)), 3),
                    "v26_ret_mean": round(float(np.mean(r26)), 2), "v26_cal_mean": round(float(np.mean(cal26)), 3),
                    "lot17_ret": ev_lot["cum_ret_pct"], "lot17_cal": ev_lot["calmar"],
                    "off_leg_ret_mean": round(float(np.mean(off17)), 2),
                    "stk_trades": m0.get("stock_trades", 0), "stk_wr": m0.get("stk_win_rate_pct", 0.0), "stk_pf": m0.get("stk_pf", 0.0),
                }
                vault_rows.append(row)
                print(
                    f"  {sp.spec_id:25s} | V17:{row['v17_ret_mean']:+6.2f}% DD:{row['v17_dd_mean']:5.2f}% Cal:{row['v17_cal_mean']:.3f} Sh:{row['v17_sh_mean']:.2f} | "
                    f"2026:{row['v26_ret_mean']:+6.2f}% Cal:{row['v26_cal_mean']:.3f} | Lot10w:{row['lot17_ret']:+6.2f}%/Cal:{row['lot17_cal']:.2f} | "
                    f"OFF:{row['off_leg_ret_mean']:+6.2f}% tr={row['stk_trades']} WR={row['stk_wr']:4.1f}% PF={row['stk_pf']:.2f}",
                    flush=True,
                )

    # 7 年完整跨周期 + 2020~2021 远古盲测 + 剔除 2025 暴利年稳健性
    print(f"\n--- [7-Year Full + 2020~2021 Ancient + Ex-2025 Robustness (5相位均值, 1x)] ---", flush=True)
    full7_rows: list[dict[str, Any]] = []
    with etf3.scale_costs(1.0, "full"):
        sl_7y = bb_mod._build_ar46_panic_30m_sleeve_map(dates_full, env_full["breadth_map"], env_full["by_date_pit"], sel_pan)
        for sp in test_specs:
            ann7, dd7, sh7, cal7, r2021 = [], [], [], [], []
            ex25_a, ex25_s = 0.0, 0.0
            for ph in range(5):
                nav7, _ = simulate_ar48_off_buy(env_full, off_full, start_date=FULL_START, end_date=VAULT_END, sl_wb=sl_7y, spec=sp, anchor_phase=ph)
                ev7 = _eval_nav(nav7)
                ann7.append(ev7["ann_ret_pct"]); dd7.append(ev7["max_dd_pct"]); sh7.append(ev7["sharpe"]); cal7.append(ev7["calmar"])
                r2021.append(etf3.slice_metrics(nav7, dates_full, FULL_START, ANCIENT_END)["cum_ret_pct"])
                if ph == 0:
                    ex25_a, ex25_s = _compute_ex2025(nav7)
            frow = {
                "spec_id": sp.spec_id,
                "ann7_mean": round(float(np.mean(ann7)), 2), "dd7_mean": round(float(np.mean(dd7)), 2),
                "sh7_mean": round(float(np.mean(sh7)), 3), "cal7_mean": round(float(np.mean(cal7)), 3),
                "anc_20_21_ret": round(float(np.mean(r2021)), 2),
                "ex25_ann": round(ex25_a, 2), "ex25_sh": round(ex25_s, 3),
            }
            full7_rows.append(frow)
            print(
                f"  {sp.spec_id:25s} | 7Y:{frow['ann7_mean']:+5.2f}% DD:{frow['dd7_mean']:5.2f}% Sh:{frow['sh7_mean']:.3f} Cal:{frow['cal7_mean']:.3f} | "
                f"20-21:{frow['anc_20_21_ret']:+6.2f}% | ex25:{frow['ex25_ann']:+5.2f}%/Sh:{frow['ex25_sh']:.3f}",
                flush=True,
            )

    _write_csv(vault_rows, REPORT_DIR / "ar48_off_strong_vault_results.csv")
    _write_csv(full7_rows, REPORT_DIR / "ar48_off_strong_7yr.csv")

    def _pick(tier: str, sid: str) -> dict[str, Any]:
        return next(x for x in vault_rows if x["cost_tier"] == tier and x["spec_id"] == sid)

    v1_b0, v1_ch = _pick("1x", "B0_baseline"), _pick("1x", frozen_spec.spec_id)
    v3f_b0, v3f_ch = _pick("3x_full", "B0_baseline"), _pick("3x_full", frozen_spec.spec_id)
    v3s_b0, v3s_ch = _pick("3x_slip", "B0_baseline"), _pick("3x_slip", frozen_spec.spec_id)
    f7_b0 = next(x for x in full7_rows if x["spec_id"] == "B0_baseline")
    f7_ch = next(x for x in full7_rows if x["spec_id"] == frozen_spec.spec_id)

    vault_checks = {
        "v17_1x_calmar_beat": bool(v1_ch["v17_cal_mean"] > v1_b0["v17_cal_mean"]),
        "v17_3x_full_calmar_beat": bool(v3f_ch["v17_cal_mean"] > v3f_b0["v17_cal_mean"]),
        "v17_3x_slip_calmar_beat": bool(v3s_ch["v17_cal_mean"] > v3s_b0["v17_cal_mean"]),
        "v26_1x_calmar_beat": bool(v1_ch["v26_cal_mean"] >= v1_b0["v26_cal_mean"]),
        "lot10w_1x_calmar_beat": bool(v1_ch["lot17_cal"] > v1_b0["lot17_cal"]),
        "ex25_sharpe_no_drag": bool(f7_ch["ex25_sh"] >= f7_b0["ex25_sh"]),
    }
    vault_pass = all(vault_checks.values())
    final_verdict = "GO_TO_LIVE_SHADOW" if (bool(lock.get("gate1_pass")) and vault_pass) else "NO_GO"

    receipt = {
        "schema": "ar48_off_strong_vault_receipt/1",
        "unboxed_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "frozen_spec_id": frozen_spec.spec_id,
        "frozen_sha256": lock["frozen_sha256"],
        "gate1_pass": bool(lock.get("gate1_pass")),
        "vault_pass": vault_pass,
        "vault_checks": vault_checks,
        "final_verdict": final_verdict,
        "vault_results": vault_rows,
        "full7_results": full7_rows,
    }
    RECEIPT_PATH.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[Layer 2 DONE in {time.time() - t0:.1f}s] Vault={'PASS' if vault_pass else 'FAIL'} {vault_checks} => FINAL VERDICT: {final_verdict}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["layer1_wf_freeze", "layer2_vault_unlock"], required=True)
    ap.add_argument("--allow-if-gate1-fail", action="store_true")
    args = ap.parse_args()
    if args.phase == "layer1_wf_freeze":
        run_phase_layer1()
    else:
        run_phase_layer2_vault(allow_if_gate1_fail=bool(args.allow_if_gate1_fail))


if __name__ == "__main__":
    main()
