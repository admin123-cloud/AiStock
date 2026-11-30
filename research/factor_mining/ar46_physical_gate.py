# -*- coding: utf-8 -*-
"""AR4.6 7 年（2020-01-02 ~ 2026-11-26）物理单账户零杠杆终审门禁衔接引擎。

职责：
1. 100% 复现现役 AR4.6 冠军基准（+432.73% / 年化 +27.39% / DD 28.81% / Calmar 0.95 / Sharpe 1.21），
   并缓存 7 年 OHLC/除权/ETF/分钟线冰点事件快照至 `storage/artifacts/factor_mining/cache/`，使后续每组因子消融仅需 ~2s；
2. 将 `factor_panel_7yr_2020_2026.parquet` 中筛选出的 IS-Val-OOS 稳健正交因子，按严格零未来函数（T 日收盘打分 -> T+1 开盘撮合）
   注入 AR4.6 的 `F2A / F3A / AB_BLEND` 排序或滤网门禁；
3. 按 Owner 指定三段（IS 2020~2023 / Val 2024~2025 / OOS 2026熊市）+ 远古(20-22) vs 近4年(23-26) + 双腿微观期望进行终审！
"""
from __future__ import annotations

import json
import pickle
import sys
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

CODE_ROOT = Path(r"F:\Aistock\code")
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

# 复用既有 7 年 AR4.6 物理单账户验真脚本中的核心仿真与数据加载器（严格只读，零修改原文件）
SCRATCH_7YR_DIR = Path(r"C:\Users\Administrator\.gemini\antigravity\brain\5ac331c7-e67f-48a3-9464-fa16db276a1e\scratch")
if str(SCRATCH_7YR_DIR) not in sys.path:
    sys.path.insert(0, str(SCRATCH_7YR_DIR))

from audit_ar46_7year_2020_2026 import (  # noqa: E402
    END_DATE,
    START_DATE,
    _build_ar1_regimes,
    _calc_trade_stats,
    _cap_ar45,
    _eval_nav,
    _merge_ab_blend,
    _sel_f2a_base,
    _sel_f3a_base,
    _slice_nav_years,
    attach_ashape_features_7yr,
    attach_pit_fundamentals_7yr,
    build_or_load_feature_panel,
    build_panic_sleeve_with_selector,
    load_dividend_lookup_7yr,
    load_etf_panels_core5,
    load_full_price_lookup_7yr,
    load_macro_sig_map_7yr,
    load_panic_minute_cache_7yr,
    simulate_ar46_physical_with_trades,
    summarize_legs_split,
)
from research.factor_mining.ch_data_loader import CACHE_DIR, REPORT_DIR  # noqa: E402


def _slice_nav_dates(nav: pd.Series, d0: str, d1: str) -> dict[str, float]:
    idx_list = list(nav.index)
    pos_map = {d: i for i, d in enumerate(idx_list)}
    sub_dates = [d for d in idx_list if d0 <= d <= d1]
    if len(sub_dates) < 2:
        return {"cum_ret_pct": 0.0, "ann_ret_pct": 0.0, "max_dd_pct": 0.0, "sharpe": 0.0, "calmar": 0.0}
    i0 = pos_map[sub_dates[0]]
    i1 = pos_map[sub_dates[-1]]
    sub_nav = nav.iloc[max(0, i0 - 1): i1 + 1] if i0 > 0 else nav.iloc[i0: i1 + 1]
    return _eval_nav(sub_nav)


def summarize_nav_phase1(nav: pd.Series) -> dict[str, Any]:
    """同时按 Phase1 三段 (IS 20-23 / Val 24-25 / OOS 26熊) 与 远古(20-22)/近4年(23-26) 与逐年输出绩效。"""
    years = ["2020", "2021", "2022", "2023", "2024", "2025", "2026"]
    return {
        "full_7yr": _eval_nav(nav),
        "is_2020_2023": _slice_nav_dates(nav, "2020-01-02", "2023-12-31"),
        "val_2024_2025": _slice_nav_dates(nav, "2024-01-02", "2025-12-31"),
        "oos_2026_bear": _slice_nav_dates(nav, "2026-01-05", "2026-11-26"),
        "oos_2020_2022": _slice_nav_years(nav, "2020", "2022"),
        "recent_2023_2026": _slice_nav_years(nav, "2023", "2026"),
        "by_year": {yr: _slice_nav_years(nav, yr, yr) for yr in years},
    }


def load_or_build_ar46_7yr_env(*, force_rebuild: bool = False) -> dict[str, Any]:
    """加载并缓存完整 7 年 AR4.6 物理仿真底座环境。"""
    env_cache = CACHE_DIR / "ar46_7yr_sim_env.pkl"
    if not force_rebuild and env_cache.exists():
        t0 = time.time()
        with open(env_cache, "rb") as f:
            env = pickle.load(f)
        print(f"[加载 AR4.6 7年物理仿真底座缓存] ({time.time()-t0:.1f}s)", flush=True)
        return env

    t0 = time.time()
    panel_raw, bench_raw = build_or_load_feature_panel(
        start_date="2019-10-01", end_date=END_DATE, min_amt_20d=50_000_000.0
    )
    day_full = _build_ar1_regimes(panel_raw, bench_raw)
    day_df = day_full.loc[day_full["trade_date"] >= START_DATE].reset_index(drop=True)
    panel_df = panel_raw.loc[panel_raw["trade_date"] >= START_DATE].reset_index(drop=True)
    dates = day_df["trade_date"].astype(str).tolist()
    breadth_map = dict(zip(dates, day_df["market_above_ma20_pct"].fillna(50.0).tolist()))
    reg_map = dict(zip(dates, day_df["ar1_regime"].tolist()))

    pit_df = attach_pit_fundamentals_7yr(panel_df, END_DATE)
    pit_df = attach_ashape_features_7yr(pit_df, "2019-11-01", END_DATE)
    by_date_pit = {dt: g for dt, g in pit_df.groupby("trade_date_str", sort=False)}
    px_lookup = load_full_price_lookup_7yr(set(pit_df["code"].astype(str).unique()), dates[0], dates[-1])
    div_lookup = load_dividend_lookup_7yr("2020-01-01", "2026-11-30")
    piv_o, piv_c, code_to_class, _ = load_etf_panels_core5("2019-07-01", END_DATE)
    sig_map, _ = load_macro_sig_map_7yr(dates)
    cache_7yr = load_panic_minute_cache_7yr(dates, breadth_map, by_date_pit)

    env = {
        "day_df": day_df,
        "dates": dates,
        "breadth_map": breadth_map,
        "reg_map": reg_map,
        "pit_df": pit_df,
        "px_lookup": px_lookup,
        "div_lookup": div_lookup,
        "piv_o": piv_o,
        "piv_c": piv_c,
        "code_to_class": code_to_class,
        "sig_map": sig_map,
        "cache_7yr": cache_7yr,
    }
    with open(env_cache, "wb") as f:
        pickle.dump(env, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"[AR4.6 7年物理仿真底座缓存落盘] ({time.time()-t0:.1f}s) -> {env_cache}", flush=True)
    return env


def attach_factors_to_ar46_pit(
    pit_df: pd.DataFrame,
    factor_cols: list[str],
) -> dict[str, pd.DataFrame]:
    """将 factor_panel_7yr_2020_2026.parquet 中精选的因果因子注入 AR4.6 pit_df 并生成逐日截面分位表。"""
    fac_path = CACHE_DIR / "factor_panel_7yr_2020_2026.parquet"
    fac = pd.read_parquet(fac_path, columns=["code", "trade_date", *factor_cols])
    fac = fac.rename(columns={"trade_date": "trade_date_str"})
    merged = pit_df.merge(fac, on=["code", "trade_date_str"], how="left")
    return {dt: g for dt, g in merged.groupby("trade_date_str", sort=False)}


def eval_ar46_variant(
    env: dict[str, Any],
    by_date_pit: dict[str, pd.DataFrame],
    *,
    name: str,
    off_selector: Callable[[pd.DataFrame], pd.DataFrame],
    panic_selector: Callable[[pd.DataFrame], pd.DataFrame],
) -> dict[str, Any]:
    """在完整 7 年 AR4.6 物理单账户引擎上运行一组选股器消融对比。"""
    dates = env["dates"]
    reg_map = env["reg_map"]
    sig_map = env["sig_map"]
    breadth_map = env["breadth_map"]

    pre_off: dict[str, list[dict[str, Any]]] = {}
    for dt in dates:
        reg_t = reg_map.get(dt, "balanced")
        sig_t = sig_map.get(dt, {})
        if reg_t in ("offensive", "extreme_offensive") and _cap_ar45(dt, reg_t, sig_t) > 0:
            day_tbl = by_date_pit.get(dt)
            if day_tbl is not None and not day_tbl.empty:
                ranked = off_selector(day_tbl)
                if ranked is not None and not ranked.empty:
                    pre_off[dt] = [
                        {
                            "code": str(row["code"]),
                            "name": str(row.get("name") or row["code"]),
                            "ind": str(row.get("industry") or ""),
                            "notice_date": str(row.get("notice_date") or ""),
                            "report_date": str(row.get("report_date") or ""),
                            "pit_np_yoy": float(row.get("net_profit_yoy_pct") or 0.0),
                            "engine_src": str(row.get("engine_src") or ""),
                            "dd_from_high20_pct": round(float(row["dd_from_high20_pct"]), 2)
                            if pd.notna(row.get("dd_from_high20_pct")) else None,
                        }
                        for _, row in ranked.head(12).iterrows()
                    ]

    smap, camps = build_panic_sleeve_with_selector(
        env["cache_7yr"], dates, breadth_map, by_date_pit, panic_selector
    )
    nav, meta = simulate_ar46_physical_with_trades(
        env["day_df"],
        sig_map,
        env["px_lookup"],
        env["div_lookup"],
        env["piv_o"],
        env["piv_c"],
        env["code_to_class"],
        name=name,
        stock_cap_fn=_cap_ar45,
        precomputed_off_buys=pre_off,
        panic_ab_sleeve_map=smap,
        panic_ab_weight=0.50,
    )
    exec_set = {x["t0"] for x in meta["executed_entries"]}
    legs = summarize_legs_split(meta["off_trades"], camps, exec_set)
    perf = summarize_nav_phase1(nav)
    return {"name": name, "perf": perf, "legs": legs}


def make_augmented_ab_selector(
    *,
    f3a_dd_min: float | None = -20.0,
    head_per_engine: int | None = None,
    score_terms: list[tuple[str, float, float]] | None = None,
    extra_filter_fn: Callable[[pd.DataFrame], pd.Series] | None = None,
) -> Callable[[pd.DataFrame], pd.DataFrame]:
    """构造增强型 AB_BLEND 选股器。

    score_terms: [(factor_col, direction (+1/-1), weight_alpha), ...]
    在原始 F2A / F3A 基础上按当日合格池截面秩百分位叠加正交因子增量打分，并保持严格因果零泄漏。
    """
    terms = score_terms or []

    def _augment(sub: pd.DataFrame, base_score: pd.Series) -> pd.DataFrame:
        if sub.empty:
            return sub
        out = sub.copy()
        s = base_score.copy()
        if terms and len(out) >= 2:
            for col, direction, alpha in terms:
                if col not in out.columns:
                    continue
                vals = pd.to_numeric(out[col], errors="coerce")
                if vals.notna().sum() >= 2:
                    rk = (vals * float(direction)).rank(pct=True).fillna(0.5)
                    s = s + float(alpha) * rk
        elif terms and len(out) == 1:
            pass
        out["score"] = s
        return out.sort_values("score", ascending=False)

    def _sel(df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame()
        work = df
        if extra_filter_fn is not None:
            mask_ex = extra_filter_fn(work)
            work = work.loc[mask_ex]
            if work.empty:
                return pd.DataFrame()
        a_raw = _sel_f3a_base(work, dd_min=f3a_dd_min)
        b_raw = _sel_f2a_base(work, dd_min=None)
        a = _augment(a_raw, a_raw["score"]) if not a_raw.empty else a_raw
        b = _augment(b_raw, b_raw["score"]) if not b_raw.empty else b_raw
        return _merge_ab_blend(a, b, head_per_engine=head_per_engine)

    return _sel


if __name__ == "__main__":
    env = load_or_build_ar46_7yr_env()
    by_date_base = {dt: g for dt, g in env["pit_df"].groupby("trade_date_str", sort=False)}
    off_b = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=None)
    pan_b = make_augmented_ab_selector(f3a_dd_min=-20.0, head_per_engine=8)
    res = eval_ar46_variant(env, by_date_base, name="AR4.6_现役冠军基线复核", off_selector=off_b, panic_selector=pan_b)
    print("复核基线结果:", json.dumps(res["perf"], ensure_ascii=False, indent=2))
