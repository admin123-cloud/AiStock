# -*- coding: utf-8 -*-
"""AR4.8 防守 ETF 买入/持仓时机优化 · 13 年跨牛熊全周期验证引擎（三视角 × 5 相位去运气）。

严格离线验证边界：
1. 零改动 services/、scripts/pipeline_scheduler.py 或任何实盘生产配置；
2. 对比 5 组策略（保留卖出侧 5 日轮动缓冲锁不变）：
   - B0_baseline    : 现役 AR4.8 基线
   - R1_b6_ma5      : 固定 +6% 乖离暂泊现金（Round1 对照）
   - I1_z50         : 思路 1 极简 1 参（bias_z > 5.0 暂泊现金，<=2.5 或 <=MA5 回踩买）
   - C_z50_trimz75  : I1_z50 + 老仓 bias_z > 7.5 右侧减半锁利回现金
   - C_z50_s2       : I1_z50 + 非进攻期 2 份错峰平滑轮动（offset=2, drift>=5%）
3. 三大验证视角（全部运行 phase in 0..4 五相位去运气 + 1x / 3x_full / 10万整手）：
   - 视角 B（纯净 ETF 腿 13 年：2014-01-02 ~ 2026-11-27）：100% 资金纯跑 AR4.8 防守跨资产 ETF 轮动（17 只无偏 ETF，严格满上市 60 交易日自然入池，511010 -> 511260 自然接力）；
   - 视角 A（全账户跨牛熊 13 年：2014-01-02 ~ 2026-11-27）：完整物理单账户 AR4.8-Whitebox（零退市偏差全市场日线 + PIT 基本面白盒 F2A/F3A + 真实除权派息 + AR1 五态大盘 + 17 只 ETF 防守腿）；
   - 视角 C（现役实盘同构 7 年：2020-01-02 ~ 2026-12-01）：ar46_7yr_sim_env + extend_vault_env_to_target + ClickHouse 15 只核心 ETF + CleanDual + Panic 30m WB + A0_Orig_15mClose。
"""
from __future__ import annotations

import json
import math
import sys
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.dataset as ds

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import research.factor_mining.ar48_defensive_etf_4ideas_5phase as r4  # noqa: E402
import research.factor_mining.ar48_defensive_etf_timing_3layer as round1  # noqa: E402
import scripts.ar1_alpha_experiment as ar1_mod  # noqa: E402
import scripts.ar3_cross_asset_experiment as ar3_mod  # noqa: E402
import services.mining.backtest_benchmark as bb_mod  # noqa: E402
from scripts.ar1_alpha_experiment import _eval_nav  # noqa: E402
from scripts.ar3f_fundamental_trend_experiment import StockPos  # noqa: E402
from utils.common.paths import artifacts_root  # noqa: E402

AR50_ROOT = Path(r"F:\Aistock\storage\artifacts\ar50_research")
AR50_DATA = AR50_ROOT / "data"
AR50_CACHE = AR50_ROOT / "cache"
REPORT_DIR = artifacts_root() / "factor_mining" / "reports"

OUT_JSON = REPORT_DIR / "ar48_13yr_validation_summary.json"
OUT_LENS_CSV = REPORT_DIR / "ar48_13yr_lens_summary.csv"
OUT_YEAR_CSV = REPORT_DIR / "ar48_13yr_yearly_breakdown.csv"

BJ_TZ = timezone(timedelta(hours=8))

SPEC_IDS = ["B0_baseline", "R1_b6_ma5", "I1_z50", "C_z50_trimz75", "C_z50_s2"]

ERAS_13YR = [
    ("Full_13Y", "2014-01-02", "2026-11-27"),
    ("Era1_Ancient5Y", "2014-01-02", "2018-12-28"),
    ("Era2_FundBull3Y", "2019-01-02", "2021-12-31"),
    ("Era_OOS_8Y", "2014-01-02", "2021-12-31"),
    ("Era3_Modern5Y", "2022-01-04", "2026-11-27"),
    ("Sub_Vault17m", "2025-07-01", "2026-11-27"),
]

ERAS_7YR = [
    ("Full_7Y", "2020-01-02", "2026-12-01"),
    ("Blind_20_21", "2020-01-02", "2021-12-31"),
    ("Modern_22_26", "2022-01-04", "2026-12-01"),
    ("Sub_Vault17m", "2025-07-01", "2026-12-01"),
]


def get_target_specs() -> list[r4.IdeaSpec]:
    by_id = {s.spec_id: s for s in r4.build_4ideas_specs()}
    return [by_id[k] for k in SPEC_IDS]


def _compute_ar50_ar1_regimes(mkt_df: pd.DataFrame) -> tuple[dict[str, str], dict[str, float]]:
    """按 _build_ar1_regimes 原生公式计算 2013~2026 每日五态大盘（注意 sh_ret20 为小数需 *100）。"""
    df = mkt_df.sort_values("trade_date").reset_index(drop=True).copy()
    df["amt_ratio_5d"] = df["mkt_total_amt"] / (df["mkt_total_amt"].rolling(5, min_periods=3).mean() + 1.0)
    close_sh = df["sh_close"].astype(float)
    ma20_sh = close_sh.rolling(20, min_periods=10).mean()
    # 已验证 ar50_market_day 中 sh_ret20 为小数 (0.05 = 5%), 统一转换为百分点以匹配原阈值
    mom20 = df["sh_ret20"].astype(float).fillna(0.0) * 100.0
    breadth = df["breadth_ma20_pct"].astype(float).fillna(50.0)
    vol_r = df["amt_ratio_5d"].astype(float).fillna(1.0)

    raw_def = (breadth < 30.0) | ((close_sh < ma20_sh) & (mom20 < -2.0))
    def2 = raw_def.astype(int).rolling(2, min_periods=2).sum() == 2
    raw_off = (breadth >= 52.0) & (close_sh > ma20_sh) & (mom20 > 1.0)
    off3 = raw_off.astype(int).rolling(3, min_periods=3).sum() == 3

    reg_map: dict[str, str] = {}
    breadth_map: dict[str, float] = {}
    for dt, d2, o3, b, m20, vr in zip(df["trade_date"].astype(str), def2, off3, breadth, mom20, vol_r):
        if d2 and b <= 18.0:
            r = "extreme_panic"
        elif d2 or b < 25.0:
            r = "defensive"
        elif o3 and b >= 75.0 and m20 >= 6.0 and vr >= 1.05:
            r = "extreme_offensive"
        elif o3:
            r = "offensive"
        else:
            r = "balanced"
        reg_map[dt] = r
        breadth_map[dt] = float(b)
    return reg_map, breadth_map


def _build_17etf_fast_panels(dates: list[str], reg_map: dict[str, str], sig_map: dict[str, dict[str, float]] | None = None) -> dict[str, Any]:
    """从 etf_daily_2013_2026.parquet 构建 17 只无偏 ETF 特征与上市满 60 日严格门禁缓存。"""
    etf_df = pd.read_parquet(AR50_DATA / "etf_daily_2013_2026.parquet")
    etf_df["trade_date"] = etf_df["trade_date"].astype(str).str[:10]
    etf_df = etf_df.sort_values(["code", "trade_date"]).reset_index(drop=True)

    meta = etf_df.drop_duplicates("code")[["code", "asset_class"]]
    code_to_class = dict(zip(meta["code"].astype(str), meta["asset_class"].astype(str)))

    def _piv(col: str) -> pd.DataFrame:
        p = round1.norm_piv(etf_df.pivot(index="trade_date", columns="code", values=col).sort_index().ffill())
        return p

    piv_o = _piv("open")
    piv_h = _piv("high")
    piv_l = _piv("low")
    piv_c = _piv("close")

    # 严格按各 ETF 自身首个真实成交日索引计算上市交易日数 (>= 60 才允许入池)
    raw_c = etf_df.pivot(index="trade_date", columns="code", values="close").sort_index()
    all_etf_dates = [str(d) for d in raw_c.index]
    date_to_idx = {d: idx for idx, d in enumerate(all_etf_dates)}
    first_valid_idx: dict[str, int] = {}
    for c in raw_c.columns:
        fv = raw_c[c].first_valid_index()
        if fv is not None:
            first_valid_idx[str(c)] = date_to_idx[str(fv)[:10]]

    def _is_listed(c: str, dt: str) -> bool:
        d_idx = date_to_idx.get(dt)
        f_idx = first_valid_idx.get(c)
        if d_idx is None or f_idx is None:
            return False
        return (d_idx - f_idx) >= 60

    ret20 = piv_c.pct_change(20, fill_method=None)
    ma5 = piv_c.rolling(5).mean()
    ma20 = piv_c.rolling(20).mean()
    daily_ret = piv_c.pct_change(fill_method=None)
    vol20 = daily_ret.rolling(20).std() * np.sqrt(242.0)
    daily_std20 = daily_ret.rolling(20).std().clip(lower=0.003)
    bias_ma20 = piv_c / ma20 - 1.0
    bias_z = bias_ma20 / daily_std20
    risk_adj_mom = ret20 / (vol20 + 0.05)

    prev_c = piv_c.shift(1)
    tr = (piv_h - piv_l).abs().combine((piv_h - prev_c).abs(), np.fmax).combine((piv_l - prev_c).abs(), np.fmax)
    atr20 = tr.rolling(20).mean()
    bias_atr = (piv_c - ma20) / atr20.clip(lower=1e-6)

    etf_open_d = r4._df_to_nested_dict(piv_o)
    etf_close_d = r4._df_to_nested_dict(piv_c)
    ret20_d = r4._df_to_nested_dict(ret20)
    ma5_d = r4._df_to_nested_dict(ma5)
    ma20_d = r4._df_to_nested_dict(ma20)
    vol20_d = r4._df_to_nested_dict(vol20)
    ram_d = r4._df_to_nested_dict(risk_adj_mom)
    bias20_d = r4._df_to_nested_dict(bias_ma20)
    bias_z_d = r4._df_to_nested_dict(bias_z)
    bias_atr_d = r4._df_to_nested_dict(bias_atr)

    all_etfs = list(piv_c.columns)
    non_cn_broad = [c for c in all_etfs if code_to_class.get(c) != "cn_broad"]
    cn_broad_codes = [c for c in all_etfs if code_to_class.get(c) == "cn_broad"]
    bond_codes = {"511260.SH", "511010.SH", "511090.SH"}

    def _safe_bond(dt: str) -> str:
        # 511260 上市满 60 日后优先切为 511260，否则用 2013 年已上市的 511010
        if _is_listed("511260.SH", dt) and etf_close_d.get(dt, {}).get("511260.SH", 0.0) > 0:
            return "511260.SH"
        return "511010.SH"

    pick_cache: dict[tuple[str, bool], dict[str, float]] = {}
    for prev_dt in dates:
        r20_row = ret20_d.get(prev_dt)
        ram_row = ram_d.get(prev_dt)
        c_row = etf_close_d.get(prev_dt, {})
        m20_row = ma20_d.get(prev_dt, {})
        v_row = vol20_d.get(prev_dt, {})
        bond_c = _safe_bond(prev_dt)

        def _score_pool(pool: list[str], use_ram: bool) -> list[tuple[str, float, float]]:
            if not r20_row or not ram_row:
                return []
            res = []
            for c in pool:
                if not _is_listed(c, prev_dt):
                    continue
                r20_v = r20_row.get(c)
                ram_v = ram_row.get(c)
                c_v = c_row.get(c)
                m20_v = m20_row.get(c)
                if r20_v is None or ram_v is None or c_v is None or m20_v is None:
                    continue
                if not (c_v > m20_v and r20_v > 0.0):
                    continue
                sc = float(ram_v if use_ram else r20_v)
                vol = float(v_row.get(c, 0.20))
                res.append((c, sc, max(0.04, vol)))
            res.sort(key=lambda x: x[1], reverse=True)
            return res

        for is_off in (True, False):
            if not r20_row:
                pick_cache[(prev_dt, is_off)] = {bond_c: 1.0}
                continue
            if is_off:
                cands = _score_pool(cn_broad_codes, use_ram=False)[:2]
                if not cands:
                    cands = _score_pool(non_cn_broad, use_ram=True)[:1]
            else:
                cands = _score_pool(non_cn_broad, use_ram=True)[:2]

            if not cands:
                pick_cache[(prev_dt, is_off)] = {bond_c: 1.0}
                continue

            if len(cands) >= 2:
                inv_vols = [1.0 / v for _, _, v in cands]
                s_iv = sum(inv_vols)
                weights = {c: iv / s_iv for (c, _, _), iv in zip(cands, inv_vols)}
            else:
                weights = {c: 1.0 / len(cands) for c, _, _ in cands}

            if not is_off:
                scaled: dict[str, float] = {}
                bond_add = 0.0
                for c, w in weights.items():
                    if c in bond_codes:
                        scaled[c] = scaled.get(c, 0.0) + w
                    else:
                        v = float(v_row.get(c, 0.20))
                        mult = min(1.0, 0.18 / max(0.05, v))
                        scaled[c] = scaled.get(c, 0.0) + w * mult
                        bond_add += w * (1.0 - mult)
                if bond_add > 0.01:
                    scaled[bond_c] = scaled.get(bond_c, 0.0) + bond_add
                weights = scaled
            pick_cache[(prev_dt, is_off)] = weights

    return {
        "bond_codes": bond_codes,
        "etf_open_d": etf_open_d,
        "etf_close_d": etf_close_d,
        "ma5_d": ma5_d,
        "ma20_d": ma20_d,
        "bias20_d": bias20_d,
        "bias_z_d": bias_z_d,
        "bias_atr_d": bias_atr_d,
        "amt_r5_d": {},
        "amt_r1_d": {},
        "pick_cache": pick_cache,
    }


def build_13yr_ar50_fenv() -> tuple[dict[str, Any], dict[str, Any]]:
    """流式加载 AR50 13 年全市场数据，同时构建视角 A（全账户白盒）与视角 B（纯净 ETF 腿）环境。"""
    t0 = time.time()
    mkt_df = pd.read_parquet(AR50_CACHE / "ar50_market_day_2013_2026_FULL.parquet")
    mkt_df["trade_date"] = mkt_df["trade_date"].astype(str).str[:10]
    reg_map_full, _ = _compute_ar50_ar1_regimes(mkt_df)

    dates = sorted([d for d in mkt_df["trade_date"].astype(str) if "2014-01-02" <= d <= "2026-11-27"])
    off_dates = {d for d in dates if reg_map_full.get(d) in ("offensive", "extreme_offensive")}
    print(f"  [AR50] 13年交易日={len(dates)} ({dates[0]}~{dates[-1]}), 进攻日={len(off_dates)}", flush=True)

    # 1. 流式扫描股票面板：仅筛出进攻日符合白盒硬门槛的候选股
    panel_path = AR50_CACHE / "ar50_stock_panel_2013_2026_FULL.parquet"
    sel_cols = [
        "code", "name", "industry", "trade_date",
        "has_earnings_mine", "pit_days_since_notice", "net_profit_yoy_pct",
        "revenue_yoy_pct", "roe_pct", "net_profit", "amt_20d",
        "above_ma20", "above_ma60", "ma_bull", "ret_20d",
        "ma20_bias_pct", "ma10_bias_pct", "ret_1d", "vol_ratio_5_20", "dist_hi20_pct",
    ]
    dataset = ds.dataset(panel_path)
    scanner = dataset.scanner(
        columns=sel_cols,
        filter=(
            (ds.field("trade_date") >= "2014-01-02")
            & (ds.field("trade_date") <= "2026-11-27")
            & (ds.field("has_earnings_mine") == 0)
            & (ds.field("pit_days_since_notice") <= 185)
            & (ds.field("net_profit_yoy_pct") >= 30.0)
            & (ds.field("revenue_yoy_pct") >= 15.0)
            & (ds.field("roe_pct") >= 6.0)
            & (ds.field("net_profit") >= 50_000_000.0)
            & (ds.field("amt_20d") >= 200_000_000.0)
        ),
    )
    cand_df = scanner.to_table().to_pandas()
    cand_df["trade_date"] = cand_df["trade_date"].astype(str).str[:10]
    cand_df = cand_df[cand_df["trade_date"].isin(off_dates)].copy()

    # 构建 F2A + F3A 交错 Top-12 候选表
    off_cands_cache: dict[str, list[dict[str, Any]]] = {}
    used_codes: set[str] = set()
    for dt, g in cand_df.groupby("trade_date", sort=False):
        if g.empty:
            continue
        r20_rk = g["ret_20d"].rank(pct=True).fillna(0.5)
        np_rk = g["net_profit_yoy_pct"].rank(pct=True).fillna(0.5)

        m2 = (g["above_ma20"] > 0) & (g["ma_bull"] > 0) & g["ret_20d"].between(0.03, 0.35)
        f2 = g.loc[m2].copy()
        if not f2.empty:
            f2["score"] = 0.55 * r20_rk.loc[f2.index] + 0.45 * np_rk.loc[f2.index]
            f2 = f2.sort_values("score", ascending=False).head(8)

        m3 = (
            (g["roe_pct"] >= 8.0)
            & (g["above_ma60"] > 0)
            & (g["ma20_bias_pct"] < 12.0)
            & g["ma10_bias_pct"].between(-3.0, 2.0)
            & (g["ret_1d"] > 0.005)
            & (g["vol_ratio_5_20"] <= 1.3)
            & (g["dist_hi20_pct"] >= -20.0)
        )
        f3 = g.loc[m3].copy()
        if not f3.empty:
            f3["score"] = 0.50 * np_rk.loc[f3.index] + 0.50 * r20_rk.loc[f3.index]
            f3 = f3.sort_values("score", ascending=False).head(8)

        merged = round1._interleave(f3, f2)
        if merged is not None and not merged.empty:
            top_rows = []
            for row in merged.head(12).itertuples(index=False):
                c = str(row.code)
                used_codes.add(c)
                top_rows.append({
                    "code": c,
                    "name": str(getattr(row, "name", c) or c),
                    "ind": str(getattr(row, "industry", "") or ""),
                    "notice_date": "",
                    "report_date": "",
                    "pit_np_yoy": 0.0,
                })
            off_cands_cache[str(dt)] = top_rows

    print(f"  [AR50] 进攻候选日={len(off_cands_cache)}, 涉及标的={len(used_codes)}只 ({time.time()-t0:.1f}s)", flush=True)

    # 2. 仅加载入选过的股票撮合价格 + 除权除息
    px_tbl = dataset.scanner(
        columns=["code", "trade_date", "open", "high", "low", "close", "prev_close_raw"],
        filter=(
            (ds.field("trade_date") >= "2014-01-02")
            & (ds.field("trade_date") <= "2026-11-27")
            & ds.field("code").isin(sorted(used_codes))
        ),
    ).to_table().to_pandas()
    px_lookup: dict[tuple[str, str], tuple[float, float, float, float, float]] = {}
    for row in px_tbl.itertuples(index=False):
        px_lookup[(str(row.code), str(row.trade_date)[:10])] = (
            float(row.open),
            float(row.high),
            float(row.low),
            float(row.close),
            float(row.prev_close_raw) if pd.notna(row.prev_close_raw) else float(row.open),
        )

    div_df = pd.read_parquet(AR50_CACHE / "ar50_effective_div_2013_2026_FULL.parquet")
    div_lookup: dict[tuple[str, str], tuple[float, float]] = {}
    for row in div_df.itertuples(index=False):
        c = str(row.code)
        if c in used_codes:
            div_lookup[(c, str(row.trade_date)[:10])] = (float(row.bonus_per_10), float(row.cash_per_10))

    sig_map_full = {d: {"erp_pct": 5.5, "nt_ratio_pctile_250d": 50.0, "sb_net_20d_yi": 0.0} for d in dates}
    etf_panels = _build_17etf_fast_panels(dates, reg_map_full, sig_map_full)

    # 视角 A: 13 年全账户白盒
    fenv_13yr_acc = {
        "dates": dates,
        "sig_map": sig_map_full,
        "px_lookup": px_lookup,
        "div_lookup": div_lookup,
        "off_cands_cache": off_cands_cache,
        "hyst_reg_maps": {"raw": reg_map_full},
        **etf_panels,
    }

    # 视角 B: 13 年纯跨资产防守 ETF 腿（全周期锁定为非进攻态 balanced，0% 个股、0% 冰点，100% 纯跑 ETF 腿）
    reg_map_def_only = {d: "balanced" for d in dates}
    fenv_13yr_etf = {
        "dates": dates,
        "sig_map": sig_map_full,
        "px_lookup": {},
        "div_lookup": {},
        "off_cands_cache": {},
        "hyst_reg_maps": {"raw": reg_map_def_only},
        **etf_panels,
    }
    print(f"  [AR50] 双环境构建完成 ({time.time()-t0:.1f}s)", flush=True)
    return fenv_13yr_acc, fenv_13yr_etf


def build_7yr_live_fenv() -> tuple[dict[str, Any], dict[str, Any]]:
    """加载 2020-01-02 ~ 2026-12-01（7 年现役实盘同构，含 CleanDual + 冰点 30m WB）。"""
    env = round1.load_isolated_modern_env("2020-01-02", "2026-11-26", include_commodity=True, use_layer1_cache=False)
    env = round1.extend_vault_env_to_target(env, "2026-12-01", include_commodity=True)
    ohlcv = r4.load_etf_ohlcv_from_ch("2026-12-01", warm_start="2019-06-01")
    fenv = r4.precompute_fast_env(env, ohlcv)
    _sel_pan = round1.build_panic_whitebox_selector(env["pv_corr_lookup"])
    sl_wb = bb_mod._build_ar46_panic_30m_sleeve_map(fenv["dates"], env["breadth_map"], env["by_date_pit"], _sel_pan)
    return fenv, sl_wb


def run_lens_5phase(
    lens_name: str,
    fenv: dict[str, Any],
    sl_wb: dict[str, Any],
    specs: list[r4.IdeaSpec],
    eras: list[tuple[str, str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """在指定视角上跑 5 策略 × 5 相位 × (1x, 3x_full, lot10w)，输出时代汇总与逐年明细。"""
    dates = fenv["dates"]
    start_d, end_d = dates[0], dates[-1]
    years = sorted({d[:4] for d in dates})

    navs: dict[tuple[str, str, int], tuple[pd.Series, dict[str, Any]]] = {}
    for tier, mult, lot in [("1x", 1.0, False), ("3x", 3.0, False), ("lot10w", 1.0, True)]:
        with round1.scale_costs(mult, "full"):
            for sp in specs:
                for ph in range(5):
                    nav, meta = r4.simulate_ar48_4ideas(
                        fenv, start_date=start_d, end_date=end_d, sl_wb=sl_wb, spec=sp,
                        anchor_phase=ph, lot_mode=lot, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
                    )
                    navs[(sp.spec_id, tier, ph)] = (nav, meta)

    lens_rows: list[dict[str, Any]] = []
    for era_name, es, ee in eras:
        era_vals: dict[str, dict[str, Any]] = {}
        for sp in specs:
            r1s, dd1s, cal1s, cal3s, rls, calls, ords = [], [], [], [], [], [], []
            for ph in range(5):
                n1, _ = navs[(sp.spec_id, "1x", ph)]
                n3, _ = navs[(sp.spec_id, "3x", ph)]
                nl, ml = navs[(sp.spec_id, "lot10w", ph)]
                e1 = round1.slice_metrics(n1, dates, es, ee)
                e3 = round1.slice_metrics(n3, dates, es, ee)
                el = round1.slice_metrics(nl, dates, es, ee)
                r1s.append(e1["cum_ret_pct"])
                dd1s.append(e1["max_dd_pct"])
                cal1s.append(e1["calmar"])
                cal3s.append(e3["calmar"])
                rls.append(el["cum_ret_pct"])
                calls.append(el["calmar"])
                ords.append(ml["etf_order_count"])
            era_vals[sp.spec_id] = {
                "r1s": r1s, "cal1s": cal1s, "cal3s": cal3s, "dd1s": dd1s,
                "rls": rls, "calls": calls, "ords": ords,
            }
        b0_v = era_vals["B0_baseline"]
        for sp in specs:
            v = era_vals[sp.spec_id]
            wins_ph = sum(int(c > bc) for c, bc in zip(v["cal1s"], b0_v["cal1s"]))
            lens_rows.append({
                "lens": lens_name,
                "era": era_name,
                "range": f"{es}~{ee}",
                "spec_id": sp.spec_id,
                "mean_ret_1x": round(float(np.mean(v["r1s"])), 2),
                "std_ret_1x": round(float(np.std(v["r1s"], ddof=1)), 2),
                "mean_dd_1x": round(float(np.mean(v["dd1s"])), 2),
                "mean_cal_1x": round(float(np.mean(v["cal1s"])), 3),
                "mean_cal_3x": round(float(np.mean(v["cal3s"])), 3),
                "mean_ret_lot10w": round(float(np.mean(v["rls"])), 2),
                "mean_cal_lot10w": round(float(np.mean(v["calls"])), 3),
                "mean_orders_full": round(float(np.mean(v["ords"])), 1),
                "wins_vs_b0_phases": f"{wins_ph}/5",
                "diff_ret_vs_b0": round(float(np.mean(v["r1s"]) - np.mean(b0_v["r1s"])), 2),
                "diff_cal_vs_b0": round(float(np.mean(v["cal1s"]) - np.mean(b0_v["cal1s"])), 3),
            })

    year_rows: list[dict[str, Any]] = []
    for yr in years:
        yd = [d for d in dates if d.startswith(yr)]
        ys, ye = yd[0], yd[-1]
        y_vals: dict[str, dict[str, list[float]]] = {}
        for sp in specs:
            r1s, dd1s, cal1s = [], [], []
            for ph in range(5):
                n1, _ = navs[(sp.spec_id, "1x", ph)]
                ev = round1.slice_metrics(n1, dates, ys, ye)
                r1s.append(ev["cum_ret_pct"])
                dd1s.append(ev["max_dd_pct"])
                cal1s.append(ev["calmar"])
            y_vals[sp.spec_id] = {"r1s": r1s, "dd1s": dd1s, "cal1s": cal1s}
        b0_y = y_vals["B0_baseline"]
        for sp in specs:
            v = y_vals[sp.spec_id]
            year_rows.append({
                "lens": lens_name,
                "year": yr,
                "spec_id": sp.spec_id,
                "mean_ret_1x": round(float(np.mean(v["r1s"])), 2),
                "mean_dd_1x": round(float(np.mean(v["dd1s"])), 2),
                "mean_cal_1x": round(float(np.mean(v["cal1s"])), 3),
                "diff_ret_vs_b0": round(float(np.mean(v["r1s"]) - np.mean(b0_y["r1s"])), 2),
                "beat_b0_ret": bool(np.mean(v["r1s"]) >= np.mean(b0_y["r1s"])),
            })

    return lens_rows, year_rows


def _print_lens_report(lens_name: str, lens_rows: list[dict[str, Any]], year_rows: list[dict[str, Any]]) -> None:
    print(f"\n==================== [{lens_name}] 分时代 5 相位均值 ====================", flush=True)
    eras_order = []
    for r in lens_rows:
        if r["era"] not in eras_order:
            eras_order.append(r["era"])
    for era in eras_order:
        sub = [r for r in lens_rows if r["era"] == era]
        rng = sub[0]["range"]
        print(f"  -- {era} ({rng}) --", flush=True)
        for r in sub:
            print(
                f"    {r['spec_id']:14s} | 1x:{r['mean_ret_1x']:+8.2f}% (d={r['diff_ret_vs_b0']:+6.2f} std={r['std_ret_1x']:5.1f}) "
                f"DD:{r['mean_dd_1x']:5.2f}% Cal:{r['mean_cal_1x']:5.2f} 3xCal:{r['mean_cal_3x']:5.2f} "
                f"| Lot10w:{r['mean_ret_lot10w']:+8.2f}% Cal:{r['mean_cal_lot10w']:5.2f} | Win:{r['wins_vs_b0_phases']}",
                flush=True,
            )
    print(f"  -- [{lens_name}] 逐自然年 5 相位均值收益对比 --", flush=True)
    yrs = sorted({r["year"] for r in year_rows})
    hdr = f"    {'Year':6s} | " + " | ".join(f"{sid:>14s}" for sid in SPEC_IDS)
    print(hdr, flush=True)
    for yr in yrs:
        ymap = {r["spec_id"]: r for r in year_rows if r["year"] == yr}
        cells = [f"{ymap[sid]['mean_ret_1x']:+7.2f}%/{ymap[sid]['mean_dd_1x']:4.1f}" for sid in SPEC_IDS]
        print(f"    {yr:6s} | " + " | ".join(cells), flush=True)
    # 逐年胜B0统计
    for sid in SPEC_IDS[1:]:
        wins = sum(1 for r in year_rows if r["spec_id"] == sid and r["beat_b0_ret"])
        print(f"    {sid:14s} 逐年收益跑赢 B0 年数: {wins}/{len(yrs)}", flush=True)


def main() -> None:
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    specs = get_target_specs()

    print("=== [1/4] 构建 AR50 13 年（2014~2026）全账户白盒与纯 ETF 腿双环境 ===", flush=True)
    fenv_13_acc, fenv_13_etf = build_13yr_ar50_fenv()

    print("\n=== [2/4] 构建 7 年现役实盘同构（2020~2026）环境 ===", flush=True)
    fenv_7_live, sl_wb_7 = build_7yr_live_fenv()

    print("\n=== [3/4] 运行三大视角 × 5 策略 × 5 相位（1x / 3x / Lot10w）===", flush=True)
    l_etf, y_etf = run_lens_5phase("LensB_13Y_PureETF", fenv_13_etf, {}, specs, ERAS_13YR)
    print(f"  -> LensB (13Y 纯 ETF) 完成 ({time.time()-t0:.1f}s)", flush=True)

    l_acc, y_acc = run_lens_5phase("LensA_13Y_WhiteboxAcc", fenv_13_acc, {}, specs, ERAS_13YR)
    print(f"  -> LensA (13Y 全账户白盒) 完成 ({time.time()-t0:.1f}s)", flush=True)

    l_live, y_live = run_lens_5phase("LensC_7Y_LiveIsomorphic", fenv_7_live, sl_wb_7, specs, ERAS_7YR)
    print(f"  -> LensC (7Y 现役同构) 完成 ({time.time()-t0:.1f}s)", flush=True)

    all_lens = l_etf + l_acc + l_live
    all_years = y_etf + y_acc + y_live
    round1._write_csv(all_lens, OUT_LENS_CSV)
    round1._write_csv(all_years, OUT_YEAR_CSV)
    OUT_JSON.write_text(
        json.dumps(
            {
                "generated_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                "specs": [asdict(s) for s in specs],
                "lens_summary": all_lens,
                "yearly_breakdown": all_years,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    _print_lens_report("LensB_13Y_PureETF", l_etf, y_etf)
    _print_lens_report("LensA_13Y_WhiteboxAcc", l_acc, y_acc)
    _print_lens_report("LensC_7Y_LiveIsomorphic", l_live, y_live)
    print(f"\n[Done] 输出写入 {OUT_LENS_CSV}, {OUT_YEAR_CSV}, {OUT_JSON} ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
