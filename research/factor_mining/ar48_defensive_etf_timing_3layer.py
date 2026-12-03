# -*- coding: utf-8 -*-
"""AR4.8 防守 ETF 买入时机优化（三层现代研究门禁）离线研究引擎。

严格遵循 Owner 2026-12-02 批复及「三层现代研究门禁」铁律：
1. 严格保留卖出侧 5 日轮动缓冲锁不变（绝不做每日破 MA20 清仓）；
2. 测试两组非债防守 ETF 买入时机优化方案（完整物理单账户 AR4.8：AllVol_18% + CleanDual + 冰点 30m 白盒 + A0_Orig_15mClose）：
   - 方案 A（乖离过热暂泊国债/现金）：新入选/新增非债防守 ETF 相对 MA20 乖离超阈值时，暂缓追高并将超额部分暂泊 511260 十年国债或零摩擦现金，待回踩 MA5/MA10 或乖离收窄后再切入；
   - 方案 B（5 份错峰/平滑分批轮动）：拆掉单日固定 5 天换仓锚点，测试 5 份滚动切片平滑调仓，量化其对时点运气离散度、交易摩擦与 100 股整手利用率的影响；
3. 三层现代研究门禁：
   - 第一层（--phase layer1_wf_freeze，2022-01-04 ~ 2025-06-30）：内存硬截断，零加载 2025-07-01+ 黑箱；严格执行 Rolling 2Y -> Next 6M 定型并输出唯一冻结签名与 SHA256 锁；
   - 第二层（--phase layer2_vault_unlock，2025-07-01 ~ 2026-12-01）：仅允许一次性开箱终验（1x / 3x_full / 3x_slip + 国债摩擦审计 + 10万整手物理执行检验），未过即直接淘汰 NO-GO，严禁看着黑箱回头改参；
   - 第三层（Live Shadow）：仅双层全过时建议接入 /g3/strategy-health 模拟替补席。
4. 工程隔离红线：纯离线研究脚本，严禁改动 services/、scripts/pipeline_scheduler.py 或实盘参数。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import pickle
import sys
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.ar1_alpha_experiment as ar1_mod  # noqa: E402
import scripts.ar3_cross_asset_experiment as ar3_mod  # noqa: E402
import scripts.ar45_calmar_deep_research as ar45_mod  # noqa: E402
import services.mining.backtest_benchmark as bb_mod  # noqa: E402
from scripts.ar1_alpha_experiment import _build_ar1_regimes, _eval_nav  # noqa: E402
from scripts.ar3_cross_asset_experiment import SAFE_BOND_CODE  # noqa: E402
from scripts.ar3f_fundamental_trend_experiment import StockPos  # noqa: E402
from scripts.ar45_calmar_deep_research import simulate_ar45_physical  # noqa: E402
from services.mining.feature_store import _classify_market_regime  # noqa: E402
from utils.common.paths import artifacts_root  # noqa: E402

CACHE_DIR = artifacts_root() / "factor_mining" / "cache"
REPORT_DIR = artifacts_root() / "factor_mining" / "reports"
LOCK_PATH = REPORT_DIR / "ar48_etf_timing_frozen_lock.json"
RECEIPT_PATH = REPORT_DIR / "ar48_etf_timing_vault_receipt.json"
LAYER1_CACHE_PATH = CACHE_DIR / "ar48_etf_timing_layer1_env_v1.pkl"

BJ_TZ = timezone(timedelta(hours=8))

# 严格事前锁定的时间窗口
MODERN_START = "2022-01-04"
PRE_VAULT_END = "2025-06-30"
WF_OOS_START = "2024-01-02"
VAULT_START = "2025-07-01"
VAULT_CACHE_END = "2026-11-26"
VAULT_TARGET_END = "2026-12-01"
SUB_2026_START = "2026-01-05"

LIVE_CORE_ETF_CLASSES = ("cn_broad", "cn_dividend", "gold", "commodity", "overseas", "bond")
LEGACY_CORE_ETF_CLASSES = ("cn_broad", "cn_dividend", "gold", "overseas", "bond")

ROLLING_WF_STEPS: list[dict[str, str]] = [
    {
        "step": "2024H1",
        "train_start": "2022-01-04",
        "train_end": "2023-12-29",
        "oos_start": "2024-01-02",
        "oos_end": "2024-06-28",
    },
    {
        "step": "2024H2",
        "train_start": "2022-07-01",
        "train_end": "2024-06-28",
        "oos_start": "2024-07-01",
        "oos_end": "2024-12-31",
    },
    {
        "step": "2025H1",
        "train_start": "2023-01-03",
        "train_end": "2024-12-31",
        "oos_start": "2025-01-02",
        "oos_end": "2025-06-30",
    },
]
FINAL_FREEZE_FOLD: dict[str, str] = {
    "step": "VaultFreeze_2Y",
    "train_start": "2023-07-03",
    "train_end": "2025-06-30",
    "oos_start": "2025-07-01",
    "oos_end": VAULT_TARGET_END,
}


@dataclass(frozen=True)
class EtfTimingSpec:
    """防守 ETF 买入时机候选规则签名（绝不含未来信息）。"""

    spec_id: str
    family: str  # "baseline" | "scheme_a" | "scheme_b"
    bias_thresh: float = 0.0
    reentry_rule: str = "none"  # "cool_half" | "ma5_or_cool" | "ma10_or_cool"
    defer_frac: float = 0.0     # 0.5 | 1.0
    park_to: str = "bond"       # "bond" | "cash" | "f3"
    stagger_mode: str = "none"  # "B1_def_stagger" | "B2_def_reg_reset" | "B3_both_stagger"
    min_drift: float = 0.0      # 0.02 | 0.05 | 0.10


def make_candidate_grid() -> list[EtfTimingSpec]:
    """构建事前锁定的低自由度防守 ETF 买入时机搜索空间（B0 + 方案 A 48 组 + 方案 B 9 组 = 58 组）。"""
    specs: list[EtfTimingSpec] = [EtfTimingSpec(spec_id="B0_baseline", family="baseline")]

    # 方案 A：MA20 乖离过热暂泊国债/现金（4 阈值 × 3 回踩条件 × 2 暂缓比例 × 2 泊车目标 = 48 组）
    for bt in (0.04, 0.05, 0.06, 0.08):
        bt_pct = int(round(bt * 100))
        for rr, rr_tag in [("cool_half", "cool"), ("ma5_or_cool", "ma5"), ("ma10_or_cool", "ma10")]:
            for df, df_tag in [(1.0, "d100"), (0.5, "d50")]:
                for pk in ("bond", "cash"):
                    specs.append(
                        EtfTimingSpec(
                            spec_id=f"A_b{bt_pct}_{rr_tag}_{df_tag}_{pk}",
                            family="scheme_a",
                            bias_thresh=bt,
                            reentry_rule=rr,
                            defer_frac=df,
                            park_to=pk,
                        )
                    )

    # 方案 B：5 份错峰/平滑分批轮动（3 状态机重置口径 × 3 调仓漂移门槛 = 9 组）
    for sm, sm_tag in [
        ("B1_def_stagger", "b1def"),
        ("B2_def_reg_reset", "b2reg"),
        ("B3_both_stagger", "b3all"),
    ]:
        for md in (0.02, 0.05, 0.10):
            md_pct = int(round(md * 100))
            specs.append(
                EtfTimingSpec(
                    spec_id=f"B_{sm_tag}_md{md_pct:02d}",
                    family="scheme_b",
                    stagger_mode=sm,
                    min_drift=md,
                )
            )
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


def _ch_query_df(sql: str, timeout: int = 60) -> pd.DataFrame:
    host = (os.environ.get("AISTOCK_CLICKHOUSE_HOST") or "127.0.0.1").strip()
    port = (os.environ.get("AISTOCK_CLICKHOUSE_PORT") or "8123").strip()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        f"http://{host}:{port}/",
        data=(sql.strip() + "\nFORMAT Parquet").encode("utf-8"),
        method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
    return pq.read_table(io.BytesIO(raw)).to_pandas() if raw else pd.DataFrame()


@contextmanager
def scale_costs(mult: float, mode: str = "full"):
    """临时缩放交易摩擦成本模块全局变量，退出即恢复。"""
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


def build_ar48_offensive_selector(cd_lookup: dict[str, dict[str, float]]):
    def _sel_off(df_d: pd.DataFrame) -> pd.DataFrame:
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

    return _sel_off


def _cap_ar45(dt: str, reg: str, s: dict[str, float]) -> float:
    if reg not in ("offensive", "extreme_offensive"):
        return 0.0
    erp = s.get("erp_pct", 5.5)
    if 0 < erp < 5.0:
        return 0.0
    p = s.get("nt_ratio_pctile_250d", 50.0)
    return 0.65 if p >= 70.0 else (0.35 if p < 30.0 else 0.50)


def load_etf_panels_from_ch(
    *,
    max_date: str,
    warm_start: str = "2021-08-01",
    include_commodity: bool = True,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, str], dict[str, str]]:
    """从 ClickHouse 加载现役跨资产 ETF（15 只含 159985 豆粕 或 14 只），物理截断至 <= max_date。"""
    classes = LIVE_CORE_ETF_CLASSES if include_commodity else LEGACY_CORE_ETF_CLASSES
    cls_sql = ",".join(f"'{c}'" for c in classes)
    raw = _ch_query_df(
        f"""
        SELECT code, name, asset_class, toString(trade_date) AS trade_date,
               toFloat64(open) AS open, toFloat64(close) AS close
        FROM stock.etf_kline_daily FINAL
        WHERE trade_date >= '{warm_start}' AND trade_date <= '{max_date}'
          AND asset_class IN ({cls_sql})
        ORDER BY code, trade_date
        """,
        timeout=60,
    )
    meta_df = raw.drop_duplicates("code")[["code", "name", "asset_class"]]
    code_to_class = dict(zip(meta_df["code"].astype(str), meta_df["asset_class"].astype(str)))
    code_to_name = dict(zip(meta_df["code"].astype(str), meta_df["name"].astype(str)))
    piv_o = norm_piv(raw.pivot(index="trade_date", columns="code", values="open").sort_index().ffill()).loc[:max_date]
    piv_c = norm_piv(raw.pivot(index="trade_date", columns="code", values="close").sort_index().ffill()).loc[:max_date]
    return piv_o, piv_c, code_to_class, code_to_name


def load_isolated_modern_env(
    min_date: str,
    max_date: str,
    *,
    include_commodity: bool = True,
    use_layer1_cache: bool = False,
) -> dict[str, Any]:
    """加载研究环境并物理截断至 [min_date, max_date]，绝不接触 > max_date 数据。"""
    if use_layer1_cache and min_date == MODERN_START and max_date == PRE_VAULT_END and include_commodity and LAYER1_CACHE_PATH.is_file():
        with open(LAYER1_CACHE_PATH, "rb") as fh:
            return pickle.load(fh)

    with open(CACHE_DIR / "ar46_7yr_sim_env.pkl", "rb") as fh:
        env = pickle.load(fh)

    all_dates = [str(d) for d in env["dates"]]
    dates = [d for d in all_dates if min_date <= d <= max_date]
    reg_map = {str(k): v for k, v in env["reg_map"].items() if min_date <= str(k) <= max_date}
    breadth_map = {str(k): v for k, v in env["breadth_map"].items() if min_date <= str(k) <= max_date}
    sig_map = {str(k): v for k, v in env["sig_map"].items() if min_date <= str(k) <= max_date}

    day_df = env["day_df"].copy()
    day_df["trade_date"] = day_df["trade_date"].astype(str).str[:10]
    day_df = day_df[(day_df["trade_date"] >= min_date) & (day_df["trade_date"] <= max_date)].reset_index(drop=True)

    pit_df = env["pit_df"].copy()
    pit_df["code"] = pit_df["code"].astype(str)
    if "trade_date_str" not in pit_df.columns:
        pit_df["trade_date_str"] = pit_df["trade_date"].astype(str).str[:10]
    pit_df = pit_df[(pit_df["trade_date_str"] >= min_date) & (pit_df["trade_date_str"] <= max_date)].copy()
    by_date_pit = {dt: g for dt, g in pit_df.groupby("trade_date_str", sort=False)}

    px_lookup = {k: v for k, v in env["px_lookup"].items() if min_date <= str(k[1]) <= max_date}
    div_lookup = {k: v for k, v in env["div_lookup"].items() if min_date <= str(k[1]) <= max_date}

    if include_commodity:
        piv_o, piv_c, code_to_class, code_to_name = load_etf_panels_from_ch(
            max_date=max_date, warm_start="2021-08-01", include_commodity=True
        )
    else:
        piv_o_full = norm_piv(env["piv_o"]).loc[:max_date]
        piv_c_full = norm_piv(env["piv_c"]).loc[:max_date]
        pos_start = int(piv_c_full.index.searchsorted(min_date))
        warm_dt = str(piv_c_full.index[max(0, pos_start - 90)])
        piv_o = piv_o_full.loc[warm_dt:max_date]
        piv_c = piv_c_full.loc[warm_dt:max_date]
        code_to_class = dict(env["code_to_class"])
        code_to_name = {}

    # 仅保留仿真实际使用的轻量进攻候选池（加速 20x 且保持逐日完全等价）
    wf_df = pd.read_parquet(
        CACHE_DIR / "phase2_wf_preds_7yr.parquet",
        columns=["code", "trade_date", "wf_base60_mse", "wf_v2_ranker"],
    )
    wf_df["trade_date_str"] = wf_df["trade_date"].astype(str).str[:10]
    wf_df = wf_df[(wf_df["trade_date_str"] >= min_date) & (wf_df["trade_date_str"] <= max_date)].copy()
    g_wf = wf_df.groupby("trade_date_str", sort=False)
    wf_df["cd_score"] = (
        0.50 * g_wf["wf_base60_mse"].rank(pct=True) + 0.50 * g_wf["wf_v2_ranker"].rank(pct=True)
    ).astype(np.float32)
    wf_df = wf_df.dropna(subset=["cd_score"])
    cd_lookup = {
        dt_k: dict(zip(g["code"].astype(str), g["cd_score"].astype(float)))
        for dt_k, g in wf_df.groupby("trade_date_str", sort=False)
    }

    pv_df = pd.read_parquet(
        CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet",
        columns=["code", "trade_date", "corr_pv_5d"],
    )
    pv_df["trade_date_str"] = pv_df["trade_date"].astype(str).str[:10]
    pv_df = pv_df[(pv_df["trade_date_str"] >= min_date) & (pv_df["trade_date_str"] <= max_date)].dropna(subset=["corr_pv_5d"])
    pv_corr_lookup = {
        dt_k: dict(zip(g["code"].astype(str), g["corr_pv_5d"].astype(float)))
        for dt_k, g in pv_df.groupby("trade_date_str", sort=False)
    }

    # 预构建轻量化进攻期 Top-24 选股表，并保留 by_date_pit 以供 ice-30m 与等价校验使用
    sel_off_fn = build_ar48_offensive_selector(cd_lookup)
    off_cands_cache: dict[str, list[dict[str, Any]]] = {}
    for dt in dates:
        if reg_map.get(dt) in ("offensive", "extreme_offensive"):
            tbl = by_date_pit.get(dt)
            if tbl is not None and not tbl.empty:
                ranked = sel_off_fn(tbl)
                if ranked is not None and not ranked.empty:
                    off_cands_cache[dt] = [
                        {
                            "code": str(row["code"]),
                            "name": str(row.get("name") or row["code"]),
                            "ind": str(row.get("industry") or ""),
                            "notice_date": str(row.get("pit_notice_date") or row.get("notice_date") or ""),
                            "report_date": str(row.get("pit_report_date") or row.get("report_date") or ""),
                            "pit_np_yoy": float(row.get("net_profit_yoy_pct") or 0.0),
                        }
                        for _, row in ranked.head(12).iterrows()
                    ]

    out = {
        "min_date": min_date,
        "max_date": max_date,
        "dates": dates,
        "day_df": day_df,
        "reg_map": reg_map,
        "breadth_map": breadth_map,
        "sig_map": sig_map,
        "by_date_pit": by_date_pit,
        "off_cands_cache": off_cands_cache,
        "px_lookup": px_lookup,
        "div_lookup": div_lookup,
        "piv_o": piv_o,
        "piv_c": piv_c,
        "code_to_class": code_to_class,
        "code_to_name": code_to_name,
        "cd_lookup": cd_lookup,
        "pv_corr_lookup": pv_corr_lookup,
    }
    if use_layer1_cache and min_date == MODERN_START and max_date == PRE_VAULT_END and include_commodity:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with open(LAYER1_CACHE_PATH, "wb") as fh:
            pickle.dump(out, fh, protocol=pickle.HIGHEST_PROTOCOL)
    return out


def extend_vault_env_to_target(
    env: dict[str, Any],
    target_end: str = VAULT_TARGET_END,
    *,
    include_commodity: bool = True,
) -> dict[str, Any]:
    """仅在 Phase 2 金库开箱阶段将环境延展至 2026-12-01（覆盖完整 17 个月黑箱窗口）。"""
    cur_end = env["dates"][-1]
    if cur_end >= target_end:
        return env

    piv_o_new, piv_c_new, code_to_class, code_to_name = load_etf_panels_from_ch(
        max_date=target_end, warm_start="2021-08-01", include_commodity=include_commodity
    )

    kd_tail = _ch_query_df(
        f"""
        SELECT code, toString(trade_date) AS trade_date,
               toFloat64(open) AS open, toFloat64(high) AS high,
               toFloat64(low) AS low, toFloat64(close) AS close,
               toFloat64(amount) AS amount
        FROM stock.kline_daily FINAL
        WHERE trade_date >= '2026-04-01' AND trade_date <= '{target_end}'
          AND close > 0 AND amount > 0
        ORDER BY code, trade_date
        """,
        timeout=120,
    )
    valid_stocks = _ch_query_df(
        """
        SELECT code, toString(list_date) AS list_date FROM stock.stocks FINAL
        WHERE type = 'stock' AND st = 0 AND quit = 0 AND listing_status = 'active'
          AND positionCaseInsensitive(name, 'ST') = 0 AND position(name, '退') = 0
        """,
        timeout=30,
    )
    valid_set = set(valid_stocks["code"].astype(str))
    list_date_map = dict(zip(valid_stocks["code"].astype(str), valid_stocks["list_date"].astype(str)))
    stk_kd = kd_tail[kd_tail["code"].isin(valid_set) & (kd_tail["code"].str.endswith(".SH") | kd_tail["code"].str.endswith(".SZ"))].copy()
    stk_kd = stk_kd.sort_values(["code", "trade_date"]).reset_index(drop=True)
    g_s = stk_kd.groupby("code", sort=False)
    stk_kd["prev_close"] = g_s["close"].shift(1).fillna(stk_kd["open"])
    stk_kd["ma20"] = g_s["close"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    stk_kd["amt20"] = g_s["amount"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    stk_kd["above_ma20"] = (stk_kd["close"] > stk_kd["ma20"]).astype(float)

    breadth_tail = (
        stk_kd.groupby("trade_date", as_index=False)["above_ma20"]
        .mean()
        .rename(columns={"above_ma20": "market_above_ma20_pct"})
    )
    breadth_tail["market_above_ma20_pct"] = breadth_tail["market_above_ma20_pct"] * 100.0
    age_days = (pd.to_datetime(stk_kd["trade_date"], errors="coerce") - pd.to_datetime(stk_kd["code"].map(list_date_map), errors="coerce")).dt.days
    stk_liq = stk_kd[(stk_kd["amt20"] >= 50_000_000.0) & (age_days.isna() | (age_days >= 120))].copy()

    idx_kd = kd_tail[kd_tail["code"].isin(["000001.SH", "000300.SH"])].copy()
    sh_tail = idx_kd[idx_kd["code"] == "000001.SH"][["trade_date", "close"]].rename(columns={"close": "idx_close"}).sort_values("trade_date")
    hs_tail = idx_kd[idx_kd["code"] == "000300.SH"][["trade_date", "open", "close"]].rename(
        columns={"open": "hs300_open", "close": "hs300_close"}
    ).sort_values("trade_date")
    hs_tail["hs300_ret_5d"] = (hs_tail["hs300_close"] / hs_tail["hs300_close"].shift(5) - 1.0) * 100.0
    hs_tail["hs300_ret_20d"] = (hs_tail["hs300_close"] / hs_tail["hs300_close"].shift(20) - 1.0) * 100.0
    hs_tail["hs300_next_open"] = np.nan
    hs_tail["hs300_fwd_ret_5d"] = np.nan

    b_merged = sh_tail.merge(hs_tail, on="trade_date", how="inner").merge(breadth_tail, on="trade_date", how="inner")
    reg_df_tail = _classify_market_regime(b_merged)
    b_merged = b_merged.merge(reg_df_tail[["trade_date", "idx_mom20_pct", "idx_mom60_pct", "market_regime"]], on="trade_date", how="left")
    ar1_tail = _build_ar1_regimes(stk_liq[["trade_date", "amount"]], b_merged)
    extra_day = ar1_tail[ar1_tail["trade_date"] > cur_end].copy()

    if not extra_day.empty:
        extra_dates = extra_day["trade_date"].astype(str).tolist()
        bad_off = extra_day[extra_day["ar1_regime"].isin(["offensive", "extreme_offensive"])]
        assert bad_off.empty, f"Extended dates contain offensive regime without CleanDual preds: {bad_off['trade_date'].tolist()}"

        macro_tail = _ch_query_df(
            f"""
            SELECT toString(trade_date) AS trade_date, erp_pct, nt_ratio_pctile_250d, broad6_net_inflow_5d_yi
            FROM stock.ar4_macro_daily FINAL
            WHERE trade_date > '{cur_end}' AND trade_date <= '{target_end}'
            ORDER BY trade_date
            """,
            timeout=20,
        )
        sb_tail = _ch_query_df(
            f"""
            SELECT toString(trade_date) AS trade_date, sb_net_yi, sb_net_5d_yi, sb_net_20d_yi
            FROM stock.ar4_southbound_daily FINAL
            WHERE trade_date > '{cur_end}' AND trade_date <= '{target_end}'
            ORDER BY trade_date
            """,
            timeout=20,
        )
        m_map = {str(r["trade_date"]): r for r in macro_tail.to_dict("records")}
        s_map = {str(r["trade_date"]): r for r in sb_tail.to_dict("records")}

        for r in extra_day.to_dict("records"):
            d = str(r["trade_date"])
            env["reg_map"][d] = str(r["ar1_regime"])
            env["breadth_map"][d] = float(r["market_above_ma20_pct"])
            mr = m_map.get(d, {})
            sr = s_map.get(d, {})
            env["sig_map"][d] = {
                "erp_pct": float(mr.get("erp_pct", 5.5)) if pd.notna(mr.get("erp_pct", np.nan)) else 5.5,
                "nt_ratio_pctile_250d": float(mr.get("nt_ratio_pctile_250d", 50.0)) if pd.notna(mr.get("nt_ratio_pctile_250d", np.nan)) else 50.0,
                "broad6_net_inflow_5d_yi": float(mr.get("broad6_net_inflow_5d_yi", 0.0)) if pd.notna(mr.get("broad6_net_inflow_5d_yi", np.nan)) else 0.0,
                "sb_net_yi": float(sr.get("sb_net_yi", 0.0)) if pd.notna(sr.get("sb_net_yi", np.nan)) else 0.0,
                "sb_net_5d_yi": float(sr.get("sb_net_5d_yi", 0.0)) if pd.notna(sr.get("sb_net_5d_yi", np.nan)) else 0.0,
                "sb_net_20d_yi": float(sr.get("sb_net_20d_yi", 0.0)) if pd.notna(sr.get("sb_net_20d_yi", np.nan)) else 0.0,
            }

        tail_px = stk_kd[stk_kd["trade_date"] > cur_end]
        for r in tail_px.itertuples(index=False):
            env["px_lookup"][(str(r.code), str(r.trade_date))] = (
                float(r.open), float(r.high), float(r.low), float(r.close), float(r.prev_close),
            )
        div_tail = _ch_query_df(
            f"""
            SELECT code, toString(ex_dividend_date) AS ex_date,
                   sum(bonus_per_10) AS b10, sum(cash_per_10) AS c10
            FROM stock.stock_dividend_events FINAL
            WHERE ex_dividend_date > '{cur_end}' AND ex_dividend_date <= '{target_end}'
            GROUP BY code, ex_date
            """,
            timeout=20,
        )
        for r in div_tail.itertuples(index=False):
            env["div_lookup"][(str(r.code), str(r.ex_date))] = (float(r.b10), float(r.c10))

        env["day_df"] = pd.concat([env["day_df"], extra_day[env["day_df"].columns]], ignore_index=True)
        env["dates"] = env["dates"] + extra_dates

    env["piv_o"] = piv_o_new
    env["piv_c"] = piv_c_new
    env["code_to_class"] = code_to_class
    env["code_to_name"] = code_to_name
    env["max_date"] = env["dates"][-1]
    return env


def simulate_ar48_etf_timing(
    env: dict[str, Any],
    *,
    start_date: str,
    end_date: str,
    sl_wb: dict[str, Any],
    spec: EtfTimingSpec,
    rebal_every: int = 5,
    anchor_phase: int = 0,
    lot_mode: bool = False,
    capital_yuan: float = 100_000.0,
    min_rebal_gap_yuan: float = 1800.0,
    spec_schedule_fn: Callable[[str], EtfTimingSpec] | None = None,
) -> tuple[pd.Series, dict[str, Any]]:
    """完整物理单账户 AR4.8 仿真引擎（支持方案 A 乖离过热暂泊、方案 B 5份错峰、锚点相位与 100 股整手执行）。

    当 spec.family == 'baseline' 且 anchor_phase == 0 且 lot_mode == False 时，
    逐日净值与交易笔数与 scripts.ar45_calmar_deep_research.simulate_ar45_physical 精确一致（max_diff < 1e-12）。
    """
    all_dates = env["dates"]
    dates = [d for d in all_dates if start_date <= d <= end_date]
    reg_map = env["reg_map"]
    breadth_map = env["breadth_map"]
    sig_map = env["sig_map"]
    off_cands_cache = env["off_cands_cache"]
    px_lookup = env["px_lookup"]
    div_lookup = env["div_lookup"]
    code_to_class = env["code_to_class"]

    piv_c_full = env["piv_c"]
    pos0 = int(piv_c_full.index.searchsorted(start_date))
    warm_dt = str(piv_c_full.index[max(0, pos0 - 90)])
    piv_o = env["piv_o"].loc[warm_dt:end_date]
    piv_c = piv_c_full.loc[warm_dt:end_date]

    sl_wb_w = {k: v for k, v in sl_wb.items() if start_date <= str(k) <= end_date}

    etf_cost = float(ar3_mod.ETF_ONE_WAY_COST)
    buy_cost = float(ar1_mod.BUY_COST)
    sell_cost = float(ar1_mod.SELL_COST)

    ret20 = piv_c.pct_change(20, fill_method=None)
    ma5 = piv_c.rolling(5).mean()
    ma10 = piv_c.rolling(10).mean()
    ma20 = piv_c.rolling(20).mean()
    above_ma20 = piv_c > ma20
    bias_ma20 = piv_c / ma20 - 1.0
    vol20 = piv_c.pct_change(fill_method=None).rolling(20).std() * np.sqrt(242.0)
    risk_adj_mom = ret20 / (vol20 + 0.05)

    all_etfs = list(piv_c.columns)
    non_cn_broad = [c for c in all_etfs if code_to_class.get(c) != "cn_broad"]
    cn_broad_codes = [c for c in all_etfs if code_to_class.get(c) == "cn_broad"]
    hk_codes = {"513180.SH", "513050.SH"}
    bond_codes = {SAFE_BOND_CODE, "511090.SH"}

    def _pick_etf_weighted(prev_dt: str, reg_prev: str, sig_prev: dict[str, float]) -> dict[str, float]:
        if prev_dt not in ret20.index:
            return {SAFE_BOND_CODE: 1.0}
        r20_row = ret20.loc[prev_dt]
        ram_row = risk_adj_mom.loc[prev_dt]
        a_row = above_ma20.loc[prev_dt]
        v_row = vol20.loc[prev_dt]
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

        # AllVol_18% 仅对非进攻防守腿非利率债 ETF 生效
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
    intended_cash_w = 0.0

    # 方案 A / 方案 B 状态
    locked_raw_target: dict[str, float] = {}
    pending_deferred: dict[str, float] = {}
    tranches: list[dict[str, float]] = []
    tranche_ptr = 0

    days_since_rebal = rebal_every
    panic_ab_val = 0.0
    panic_ab_triggers = 0
    stock_trades = 0
    nav_list: list[float] = [1.0]

    # 详尽归因与摩擦/整手统计
    etf_buy_notional = 0.0
    etf_sell_notional = 0.0
    etf_cost_paid_norm = 0.0
    bond_buy_notional = 0.0
    bond_sell_notional = 0.0
    bond_cost_paid_norm = 0.0
    etf_order_count = 0
    lot_skipped_gap_cnt = 0
    scheme_a_defer_events = 0
    scheme_a_reentry_events = 0
    scheme_a_expired_events = 0
    def_days = 0
    def_etf_deployed_ratios: list[float] = []
    def_etf_idle_cash_pcts: list[float] = []
    def_track_errs: list[float] = []
    def_daily_gross_rets: list[float] = []

    max_slots = 4
    hard_stop_pct = -0.10
    base_trail_pct = 0.10
    max_hold_days = 60

    def _apply_scheme_a_build(
        prev_dt: str,
        raw_t: dict[str, float],
        cur_w_map: dict[str, float],
        active_spec: EtfTimingSpec,
    ) -> tuple[dict[str, float], dict[str, float], float]:
        nonlocal scheme_a_defer_events
        eff: dict[str, float] = {}
        pending: dict[str, float] = {}
        park_sum = 0.0
        for ec, rw in raw_t.items():
            if rw <= 1e-9:
                continue
            if ec in bond_codes:
                eff[ec] = eff.get(ec, 0.0) + rw
                continue
            cur_w = float(cur_w_map.get(ec, 0.0))
            new_buy_w = max(0.0, rw - cur_w)
            b20 = bias_ma20.loc[prev_dt, ec] if (prev_dt in bias_ma20.index and ec in bias_ma20.columns) else np.nan
            if new_buy_w > 0.02 and pd.notna(b20) and float(b20) > active_spec.bias_thresh:
                def_w = new_buy_w * active_spec.defer_frac
                imm_w = rw - def_w
                if imm_w > 1e-9:
                    eff[ec] = eff.get(ec, 0.0) + imm_w
                pending[ec] = def_w
                park_sum += def_w
                scheme_a_defer_events += 1
            else:
                eff[ec] = eff.get(ec, 0.0) + rw
        cash_w = 0.0
        if park_sum > 1e-9:
            use_bond = active_spec.park_to == "bond"
            if active_spec.park_to == "f3":
                br20 = ret20.loc[prev_dt, SAFE_BOND_CODE] if (prev_dt in ret20.index and SAFE_BOND_CODE in ret20.columns) else np.nan
                use_bond = bool(pd.notna(br20) and float(br20) > 0.0)
            if use_bond:
                eff[SAFE_BOND_CODE] = eff.get(SAFE_BOND_CODE, 0.0) + park_sum
            else:
                cash_w = park_sum
        return eff, pending, cash_w

    def _scheme_a_pullback_hit(prev_dt: str, ec: str, active_spec: EtfTimingSpec) -> bool:
        if prev_dt not in piv_c.index or ec not in piv_c.columns:
            return False
        c_p = piv_c.loc[prev_dt, ec]
        m20_p = ma20.loc[prev_dt, ec]
        if pd.isna(c_p) or pd.isna(m20_p) or float(m20_p) <= 0 or float(c_p) <= float(m20_p):
            return False
        b20 = float(c_p) / float(m20_p) - 1.0
        if b20 <= active_spec.bias_thresh * 0.5:
            return True
        if active_spec.reentry_rule == "ma5_or_cool":
            m5_p = ma5.loc[prev_dt, ec]
            return bool(pd.notna(m5_p) and float(c_p) <= float(m5_p))
        if active_spec.reentry_rule == "ma10_or_cool":
            m10_p = ma10.loc[prev_dt, ec]
            return bool(pd.notna(m10_p) and float(c_p) <= float(m10_p) * 1.005)
        return False

    def _rebuild_scheme_a_targets(raw_t: dict[str, float], pending: dict[str, float], prev_dt: str, active_spec: EtfTimingSpec) -> tuple[dict[str, float], float]:
        eff: dict[str, float] = {}
        park_sum = 0.0
        for ec, rw in raw_t.items():
            dw = float(pending.get(ec, 0.0))
            rem = max(0.0, rw - dw)
            if rem > 1e-9:
                eff[ec] = eff.get(ec, 0.0) + rem
            park_sum += dw
        cash_w = 0.0
        if park_sum > 1e-9:
            use_bond = active_spec.park_to == "bond"
            if active_spec.park_to == "f3":
                br20 = ret20.loc[prev_dt, SAFE_BOND_CODE] if (prev_dt in ret20.index and SAFE_BOND_CODE in ret20.columns) else np.nan
                use_bond = bool(pd.notna(br20) and float(br20) > 0.0)
            if use_bond:
                eff[SAFE_BOND_CODE] = eff.get(SAFE_BOND_CODE, 0.0) + park_sum
            else:
                cash_w = park_sum
        return eff, cash_w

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

        is_off_prev = reg_prev in ("offensive", "extreme_offensive")
        reg_changed = (i >= 2) and (reg_prev != reg_map.get(dates[i - 2], reg_prev))
        is_off_prev2 = (reg_map.get(dates[i - 2], reg_prev) in ("offensive", "extreme_offensive")) if i >= 2 else is_off_prev
        off_boundary_crossed = (i >= 2) and (is_off_prev != is_off_prev2)

        # B. 评估 ETF 目标权重（严格保留卖出侧 5 日轮动锁）
        days_since_rebal += 1
        need_etf_eval = (days_since_rebal >= rebal_every) or (not etf_target_norm and intended_cash_w <= 1e-9)
        if reg_changed:
            need_etf_eval = True

        # 先记录未调仓前股票退出与开仓的资金变化，再在 C3 处理 ETF 仓位；
        # 注意：baseline 在 B 阶段已计算 etf_target_norm，scheme_a 需要 cur_etf_norm(开盘持仓比例) 来判"新入选"
        # 先在 C1/C2 之前按当日开盘算好需要评估的信号，再结合 C3 实际 cur_etf_norm 判定新买乖离
        raw_eval_target: dict[str, float] | None = None
        reentry_fired = False

        if active_spec.family == "scheme_b":
            use_stagger = (active_spec.stagger_mode == "B3_both_stagger") or (not is_off_prev)
            if not use_stagger:
                # B1 / B2 进攻期维持原 5 日轮动锁
                tranches = []
                if need_etf_eval:
                    etf_target_norm = _pick_etf_weighted(prev_dt, reg_prev, sig_prev)
                    days_since_rebal = 0
                intended_cash_w = 0.0
            else:
                w_today = _pick_etf_weighted(prev_dt, reg_prev, sig_prev)
                force_reset = (
                    (not tranches)
                    or off_boundary_crossed
                    or (active_spec.stagger_mode == "B2_def_reg_reset" and reg_changed)
                )
                if force_reset:
                    tranches = [dict(w_today) for _ in range(5)]
                    tranche_ptr = 0
                    need_etf_eval = True
                else:
                    tranches[tranche_ptr] = dict(w_today)
                    tranche_ptr = (tranche_ptr + 1) % 5
                agg: dict[str, float] = {}
                for tr in tranches:
                    for ec, wv in tr.items():
                        agg[ec] = agg.get(ec, 0.0) + wv / 5.0
                etf_target_norm = agg
                intended_cash_w = 0.0
                days_since_rebal = 0
        else:
            if need_etf_eval:
                if anchor_phase > 0 and reg_changed and not off_boundary_crossed and not etf_target_norm:
                    pass
                raw_eval_target = _pick_etf_weighted(prev_dt, reg_prev, sig_prev)
                if anchor_phase > 0 and (i == 1 or reg_changed):
                    # 仅在周期锚点起点施加相位偏移，不延迟大盘周期切换本身
                    days_since_rebal = anchor_phase
                else:
                    days_since_rebal = 0

        # C1. 股票退出
        dyn_stock_cap = _cap_ar45(prev_dt, reg_prev, sig_prev)
        slot_w = dyn_stock_cap / max(1, max_slots)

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
            force_erp_exit = dyn_stock_cap <= 0.0
            exit_reason = ""
            if ret_prev <= hard_stop_pct:
                exit_reason = "hard_stop"
            elif dd_peak <= -base_trail_pct:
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
                        gross_amt = sell_sh * e_op
                        fee_amt = gross_amt * etf_cost
                        etf_shares[ec] -= sell_sh
                        cash += gross_amt - fee_amt
                        etf_sell_notional += gross_amt
                        etf_cost_paid_norm += fee_amt
                        if ec in bond_codes:
                            bond_sell_notional += gross_amt
                            bond_cost_paid_norm += fee_amt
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
                if cash < target_notional and etf_shares:
                    need = (target_notional - cash) / (1.0 - etf_cost)
                    cur_e_val = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
                    if cur_e_val > 1e-9:
                        frac = min(1.0, need / cur_e_val)
                        for ec in list(etf_shares.keys()):
                            e_op = _etf_open(dt, ec)
                            if e_op <= 0 or etf_shares[ec] <= 1e-12:
                                continue
                            sell_sh = etf_shares[ec] * frac
                            gross_amt = sell_sh * e_op
                            fee_amt = gross_amt * etf_cost
                            etf_shares[ec] -= sell_sh
                            cash += gross_amt - fee_amt
                            etf_sell_notional += gross_amt
                            etf_cost_paid_norm += fee_amt
                            if ec in bond_codes:
                                bond_sell_notional += gross_amt
                                bond_cost_paid_norm += fee_amt
                            if etf_shares[ec] <= 1e-12:
                                del etf_shares[ec]
                spend = min(target_notional, cash)
                if spend <= 1e-4:
                    break
                shares = (spend * (1.0 - buy_cost)) / op
                cash -= spend
                stock_pos[code] = StockPos(
                    code=code,
                    name=cand["name"],
                    industry=cand["ind"] or "未分类",
                    shares=shares,
                    entry_px=op,
                    entry_date=dt,
                    signal_date=prev_dt,
                    notice_date=cand.get("notice_date", ""),
                    report_date=cand.get("report_date", ""),
                    pit_np_yoy=float(cand.get("pit_np_yoy") or 0.0),
                    peak_close=op,
                    last_close=op,
                )
                stock_trades += 1
        pending_stock_buys = []

        # C3. ETF 配置与方案 A/B 执行
        cur_etf_val_after_stock = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        etf_pool_budget = cash + cur_etf_val_after_stock
        cur_etf_norm = {
            c: (sh * _etf_open(dt, c)) / etf_pool_budget
            for c, sh in etf_shares.items()
            if etf_pool_budget > 1e-9 and sh > 1e-12
        }

        if active_spec.family != "scheme_b":
            if raw_eval_target is not None:
                if active_spec.family == "scheme_a" and not is_off_prev:
                    if pending_deferred:
                        scheme_a_expired_events += len(pending_deferred)
                    locked_raw_target = dict(raw_eval_target)
                    etf_target_norm, pending_deferred, intended_cash_w = _apply_scheme_a_build(
                        prev_dt, locked_raw_target, cur_etf_norm, active_spec
                    )
                else:
                    if pending_deferred:
                        scheme_a_expired_events += len(pending_deferred)
                    locked_raw_target = dict(raw_eval_target)
                    pending_deferred = {}
                    etf_target_norm = dict(raw_eval_target)
                    intended_cash_w = 0.0
            elif active_spec.family == "scheme_a" and not is_off_prev and pending_deferred:
                triggered_codes = [
                    ec for ec in list(pending_deferred.keys()) if _scheme_a_pullback_hit(prev_dt, ec, active_spec)
                ]
                if triggered_codes:
                    for ec in triggered_codes:
                        pending_deferred.pop(ec, None)
                        scheme_a_reentry_events += 1
                    etf_target_norm, intended_cash_w = _rebuild_scheme_a_targets(
                        locked_raw_target, pending_deferred, prev_dt, active_spec
                    )
                    reentry_fired = True

        cur_cash_norm = (cash / etf_pool_budget) if etf_pool_budget > 1e-9 else 0.0
        drift = sum(
            abs(cur_etf_norm.get(c, 0.0) - etf_target_norm.get(c, 0.0))
            for c in set(cur_etf_norm) | set(etf_target_norm)
        ) + (abs(cur_cash_norm - intended_cash_w) if intended_cash_w > 0.0 else 0.0)
        unintended_cash = max(0.0, cash - etf_pool_budget * intended_cash_w)

        if active_spec.family == "scheme_b" and ((active_spec.stagger_mode == "B3_both_stagger") or (not is_off_prev)):
            need_trade_etf = need_etf_eval or (unintended_cash > total_eq_open * 0.03) or (drift >= active_spec.min_drift)
        else:
            need_trade_etf = need_etf_eval or reentry_fired or (unintended_cash > total_eq_open * 0.03) or (drift > 0.10)

        if need_trade_etf and etf_pool_budget > 1e-6 and (etf_target_norm or intended_cash_w > 0.0):
            # 判断是否有实际持仓调仓发生
            if lot_mode:
                eff_cap_yuan = capital_yuan
                min_gap_norm = min_rebal_gap_yuan / eff_cap_yuan
            else:
                min_gap_norm = 1e-6

            # 1) 卖出超配 ETF
            for ec in list(etf_shares.keys()):
                e_op = _etf_open(dt, ec)
                if e_op <= 0:
                    continue
                cur_val = etf_shares[ec] * e_op
                tgt_val = etf_pool_budget * etf_target_norm.get(ec, 0.0)
                if reentry_fired and tgt_val > 1e-6 and abs(cur_val - tgt_val) < 0.01 * etf_pool_budget:
                    continue
                excess = cur_val - tgt_val
                if excess > (min_gap_norm if tgt_val > 1e-6 else 1e-6):
                    if lot_mode and tgt_val > 1e-6:
                        lot_sh = 100.0 / capital_yuan
                        sell_lots = int(excess / (e_op * lot_sh))
                        if sell_lots <= 0:
                            lot_skipped_gap_cnt += 1
                            continue
                        sell_sh = min(etf_shares[ec], sell_lots * lot_sh)
                    else:
                        sell_sh = min(etf_shares[ec], excess / e_op)
                    if sell_sh <= 1e-12:
                        continue
                    gross_amt = sell_sh * e_op
                    fee_amt = gross_amt * etf_cost
                    etf_shares[ec] -= sell_sh
                    cash += gross_amt - fee_amt
                    etf_sell_notional += gross_amt
                    etf_cost_paid_norm += fee_amt
                    etf_order_count += 1
                    if ec in bond_codes:
                        bond_sell_notional += gross_amt
                        bond_cost_paid_norm += fee_amt
                    if etf_shares[ec] <= 1e-12:
                        del etf_shares[ec]

            # 2) 买入欠配 ETF
            buy_needs: dict[str, float] = {}
            total_buy_need = 0.0
            for ec, w in etf_target_norm.items():
                e_op = _etf_open(dt, ec)
                if e_op <= 0 or w <= 0:
                    continue
                cur_val = etf_shares.get(ec, 0.0) * e_op
                tgt_val = etf_pool_budget * w
                if reentry_fired and abs(tgt_val - cur_val) < 0.01 * etf_pool_budget:
                    continue
                gap = tgt_val - cur_val
                if gap > min_gap_norm:
                    buy_needs[ec] = gap
                    total_buy_need += gap
                elif lot_mode and gap > 1e-6:
                    lot_skipped_gap_cnt += 1

            avail_buy_cash = max(0.0, cash - etf_pool_budget * intended_cash_w)
            if total_buy_need > 1e-6 and avail_buy_cash > 1e-6:
                scale = min(1.0, avail_buy_cash / total_buy_need)
                for ec, bn in buy_needs.items():
                    e_op = _etf_open(dt, ec)
                    if e_op <= 0:
                        continue
                    spend = min(avail_buy_cash, bn * scale)
                    if lot_mode:
                        lot_sh = 100.0 / capital_yuan
                        lot_cost = lot_sh * e_op
                        max_lots_cash = int(avail_buy_cash / lot_cost)
                        n_lots = min(max_lots_cash, int(spend / lot_cost))
                        if n_lots == 0 and bn >= 0.5 * lot_cost and max_lots_cash >= 1:
                            n_lots = 1
                        if n_lots <= 0:
                            lot_skipped_gap_cnt += 1
                            continue
                        actual_spend = n_lots * lot_cost
                        add_sh = (actual_spend * (1.0 - etf_cost)) / e_op
                    else:
                        actual_spend = spend
                        if actual_spend <= 1e-9:
                            continue
                        add_sh = (actual_spend * (1.0 - etf_cost)) / e_op
                    etf_shares[ec] = etf_shares.get(ec, 0.0) + add_sh
                    cash -= actual_spend
                    avail_buy_cash = max(0.0, avail_buy_cash - actual_spend)
                    etf_buy_notional += actual_spend
                    fee_amt = actual_spend * etf_cost
                    etf_cost_paid_norm += fee_amt
                    etf_order_count += 1
                    if ec in bond_codes:
                        bond_buy_notional += actual_spend
                        bond_cost_paid_norm += fee_amt

        # D. 收盘市值与冰点净值推进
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

        if not is_off_prev:
            def_days += 1
            def_daily_gross_rets.append(total_eq_close / max(1e-9, nav_list[-2]) - 1.0)
            pool_close = cash + e_val_close
            if pool_close > 1e-9:
                intended_etf_close = pool_close * max(0.0, 1.0 - intended_cash_w)
                if intended_etf_close > 1e-9:
                    def_etf_deployed_ratios.append(min(1.05, e_val_close / intended_etf_close))
                idle_cash_close = max(0.0, cash - pool_close * intended_cash_w)
                def_etf_idle_cash_pcts.append(idle_cash_close / pool_close * 100.0)
                cur_c_w = {c: (sh * _etf_close(dt, c)) / pool_close for c, sh in etf_shares.items() if sh > 1e-12}
                t_err = sum(abs(cur_c_w.get(c, 0.0) - etf_target_norm.get(c, 0.0)) for c in set(cur_c_w) | set(etf_target_norm))
                def_track_errs.append(t_err * 100.0)

        # E. T日收盘进攻选股（Strict T -> T+1）
        today_reg = reg_map.get(dt, "balanced")
        today_cap = _cap_ar45(dt, today_reg, sig_map.get(dt, {}))
        if today_reg in ("offensive", "extreme_offensive") and today_cap > 0:
            cands = off_cands_cache.get(dt)
            if cands:
                pending_stock_buys = cands

    nav = pd.Series(nav_list, index=dates, dtype=float)
    def_cum = 1.0
    for r in def_daily_gross_rets:
        def_cum *= (1.0 + r)
    meta = {
        "spec_id": spec.spec_id,
        "stock_trades": stock_trades,
        "panic_ab_triggers": panic_ab_triggers,
        "etf_turnover_oneway": round(etf_buy_notional + etf_sell_notional, 4),
        "etf_cost_pct_init": round(etf_cost_paid_norm * 100.0, 3),
        "bond_turnover_oneway": round(bond_buy_notional + bond_sell_notional, 4),
        "bond_cost_pct_init": round(bond_cost_paid_norm * 100.0, 3),
        "etf_order_count": int(etf_order_count),
        "lot_skipped_gap_cnt": int(lot_skipped_gap_cnt),
        "scheme_a_defers": int(scheme_a_defer_events),
        "scheme_a_reentries": int(scheme_a_reentry_events),
        "scheme_a_expired": int(scheme_a_expired_events),
        "def_days": int(def_days),
        "def_leg_comp_ret_pct": round((def_cum - 1.0) * 100.0, 2),
        "avg_etf_deployed_pct": round(float(np.mean(def_etf_deployed_ratios) * 100.0), 2) if def_etf_deployed_ratios else 100.0,
        "avg_idle_cash_pct": round(float(np.mean(def_etf_idle_cash_pcts)), 2) if def_etf_idle_cash_pcts else 0.0,
        "avg_track_err_pct": round(float(np.mean(def_track_errs)), 2) if def_track_errs else 0.0,
    }
    return nav, meta


def verify_baseline_equivalence(env: dict[str, Any], sl_wb: dict[str, Any]) -> None:
    """硬校验 simulate_ar48_etf_timing(B0_baseline) 与官方 simulate_ar45_physical 逐日净值完全相等。"""
    dates = env["dates"]
    day_df = env["day_df"]
    sel_off = build_ar48_offensive_selector(env["cd_lookup"])

    nav_ref, meta_ref = simulate_ar45_physical(
        day_df,
        env["sig_map"],
        env["by_date_pit"],
        env["px_lookup"],
        env["div_lookup"],
        env["piv_o"],
        env["piv_c"],
        env["code_to_class"],
        name="ref_b0",
        stock_cap_fn=_cap_ar45,
        erp_active_exit=True,
        etf_policy="def_ram_top2_invvol",
        etf_vol_target=0.18,
        etf_vol_target_def_only=True,
        southbound_hk_filter=True,
        southbound_hk_boost=0.25,
        panic_ab_sleeve_map=sl_wb,
        panic_ab_weight=0.50,
        custom_selector_fn=sel_off,
        max_slots=4,
        hard_stop_pct=-0.10,
        base_trail_pct=0.10,
        max_hold_days=60,
        rebal_every=5,
    )
    b0_spec = EtfTimingSpec(spec_id="B0_baseline", family="baseline")
    nav_new, meta_new = simulate_ar48_etf_timing(
        env, start_date=dates[0], end_date=dates[-1], sl_wb=sl_wb, spec=b0_spec
    )
    diff = float(np.max(np.abs(nav_ref.to_numpy() - nav_new.to_numpy())))
    assert diff < 1e-12, f"Equivalence mismatch! max_diff={diff}"
    assert meta_ref["stock_trades"] == meta_new["stock_trades"], "Stock trade count mismatch!"
    assert meta_ref["panic_ab_triggers"] == meta_new["panic_ab_triggers"], "Panic triggers mismatch!"
    print(
        f"[Equivalence PASS] {dates[0]}~{dates[-1]} (ETF={len(env['piv_c'].columns)}只): "
        f"max_diff={diff:.2e}, stock_trades={meta_new['stock_trades']}, panic={meta_new['panic_ab_triggers']}",
        flush=True,
    )


def score_fold_with_plateau(fold_rows: list[dict[str, Any]]) -> tuple[pd.DataFrame, EtfTimingSpec, bool, dict[str, EtfTimingSpec]]:
    """根据事前锁定高原目标 J(c) 对单个 Rolling 2Y 训练折评分，返回整体 Top1、gate 与分族冠军。"""
    df = pd.DataFrame(fold_rows)
    b0 = df[df["spec_id"] == "B0_baseline"].iloc[0]
    b0_cal1, b0_cal3, b0_sh1 = float(b0["calmar_1x"]), float(b0["calmar_3x"]), float(b0["sharpe_1x"])

    df["d_cal1"] = df["calmar_1x"] - b0_cal1
    df["d_cal3"] = df["calmar_3x"] - b0_cal3
    df["d_sh1"] = df["sharpe_1x"] - b0_sh1

    a_map = {
        (round(float(r["bias_thresh"]), 3), str(r["reentry_rule"]), round(float(r["defer_frac"]), 2), str(r["park_to"])): (
            float(r["d_cal1"]),
            float(r["d_cal3"]),
        )
        for _, r in df[df["family"] == "scheme_a"].iterrows()
    }
    b_map = {
        (str(r["stagger_mode"]), round(float(r["min_drift"]), 3)): (float(r["d_cal1"]), float(r["d_cal3"]))
        for _, r in df[df["family"] == "scheme_b"].iterrows()
    }
    bt_grid = [0.04, 0.05, 0.06, 0.08]
    md_grid = [0.02, 0.05, 0.10]

    p_dcal1, p_dcal3 = [], []
    for _, r in df.iterrows():
        fam = str(r["family"])
        if fam == "baseline":
            p_dcal1.append(0.0)
            p_dcal3.append(0.0)
            continue
        if fam == "scheme_a":
            bt = round(float(r["bias_thresh"]), 3)
            idx = bt_grid.index(bt)
            nbrs = [bt_grid[j] for j in (idx - 1, idx, idx + 1) if 0 <= j < len(bt_grid)]
            vals = [a_map[(nb, str(r["reentry_rule"]), round(float(r["defer_frac"]), 2), str(r["park_to"]))] for nb in nbrs]
        else:
            md = round(float(r["min_drift"]), 3)
            idx = md_grid.index(md)
            nbrs = [md_grid[j] for j in (idx - 1, idx, idx + 1) if 0 <= j < len(md_grid)]
            vals = [b_map[(str(r["stagger_mode"]), nm)] for nm in nbrs]
        p_dcal1.append(float(np.mean([v[0] for v in vals])))
        p_dcal3.append(float(np.mean([v[1] for v in vals])))

    df["plateau_dcal1"] = p_dcal1
    df["plateau_dcal3"] = p_dcal3
    df["score_J"] = 0.5 * df["plateau_dcal1"] + 0.5 * df["plateau_dcal3"] + 0.1 * df["d_sh1"]

    def _row_to_spec(row: pd.Series) -> EtfTimingSpec:
        return EtfTimingSpec(
            spec_id=str(row["spec_id"]),
            family=str(row["family"]),
            bias_thresh=float(row["bias_thresh"]),
            reentry_rule=str(row["reentry_rule"]),
            defer_frac=float(row["defer_frac"]),
            park_to=str(row["park_to"]),
            stagger_mode=str(row["stagger_mode"]),
            min_drift=float(row["min_drift"]),
        )

    active = df[df["family"] != "baseline"].sort_values(["score_J", "d_cal3", "d_cal1"], ascending=False)
    top = active.iloc[0]
    best_spec = _row_to_spec(top)
    passed_gate = bool(
        (float(top["plateau_dcal1"]) > 0.0)
        and (float(top["plateau_dcal3"]) > 0.0)
        and (float(top["d_cal1"]) > 0.0)
        and (float(top["d_cal3"]) > 0.0)
    )
    best_by_fam: dict[str, EtfTimingSpec] = {}
    for fam in ("scheme_a", "scheme_b"):
        sub_f = active[active["family"] == fam]
        if not sub_f.empty:
            best_by_fam[fam] = _row_to_spec(sub_f.iloc[0])
    return df, best_spec, passed_gate, best_by_fam


def run_phase_layer1_wf_freeze() -> None:
    """第一层：严格现代窗口（2022-01-04 ~ 2025-06-30）Rolling 2Y -> Next 6M 定型、整手/摩擦/锚点审计与参数冻结。"""
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"=== [Layer 1: Modern Rolling 2Y -> Next 6M] {MODERN_START} ~ {PRE_VAULT_END}（零 2014~2021 选参 · 黑箱 {VAULT_START}+ 零加载）===", flush=True)

    env = load_isolated_modern_env(MODERN_START, PRE_VAULT_END, include_commodity=True, use_layer1_cache=True)
    dates = env["dates"]
    assert min(dates) >= MODERN_START and max(dates) <= PRE_VAULT_END, f"Boundary breach: {min(dates)}..{max(dates)}"

    _sel_pan = build_panic_whitebox_selector(env["pv_corr_lookup"])
    sl_wb_pre = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], _sel_pan)

    # 1. 硬校验与官方 simulate_ar45_physical 精确等价
    verify_baseline_equivalence(env, sl_wb_pre)

    # 2. 诊断：基线 B0 在 5 个 5日轮动锚点相位上的离散度 (2022~2025H1 & 18m OOS)
    b0_spec = EtfTimingSpec(spec_id="B0_baseline", family="baseline")
    phase_rows: list[dict[str, Any]] = []
    for ph in range(5):
        nav_p, meta_p = simulate_ar48_etf_timing(
            env, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_wb_pre, spec=b0_spec, anchor_phase=ph
        )
        m_full = _eval_nav(nav_p)
        m_18m = slice_metrics(nav_p, dates, WF_OOS_START, PRE_VAULT_END)
        phase_rows.append({
            "phase": ph,
            "full_ret": m_full["cum_ret_pct"],
            "full_dd": m_full["max_dd_pct"],
            "full_cal": m_full["calmar"],
            "oos18m_ret": m_18m["cum_ret_pct"],
            "oos18m_dd": m_18m["max_dd_pct"],
            "oos18m_cal": m_18m["calmar"],
            "etf_turn": meta_p["etf_turnover_oneway"],
        })
    _write_csv(phase_rows, REPORT_DIR / "ar48_etf_timing_anchor_phases_l1.csv")
    ph_df = pd.DataFrame(phase_rows)
    print(
        f"\n[Step 1.1] B0 五锚点相位离散度 (18m OOS {WF_OOS_START}..{PRE_VAULT_END}): "
        f"Ret [{ph_df['oos18m_ret'].min():+.2f}% .. {ph_df['oos18m_ret'].max():+.2f}%] (std={ph_df['oos18m_ret'].std():.2f}pp) | "
        f"Cal [{ph_df['oos18m_cal'].min():.2f} .. {ph_df['oos18m_cal'].max():.2f}]",
        flush=True,
    )

    # 3. Rolling 2Y 训练折评估 (Fold 1/2/3 + FinalFreeze_2Y)
    specs = make_candidate_grid()
    spec_map = {s.spec_id: s for s in specs}
    all_folds = [*ROLLING_WF_STEPS, FINAL_FREEZE_FOLD]

    fold_eval_rows: list[dict[str, Any]] = []
    wf_forced_all: dict[str, EtfTimingSpec] = {}
    wf_gated_all: dict[str, EtfTimingSpec] = {}
    wf_forced_a: dict[str, EtfTimingSpec] = {}
    wf_forced_b: dict[str, EtfTimingSpec] = {}
    fold_gate_flags: dict[str, bool] = {}

    print(f"\n[Step 1.2] 运行 Rolling 2Y 训练折（{len(all_folds)} 折 × {len(specs)} 组 × 2 成本口径）...", flush=True)
    for fcfg in all_folds:
        step = fcfg["step"]
        tr_start, tr_end = fcfg["train_start"], fcfg["train_end"]
        dates_f = [d for d in dates if tr_start <= d <= tr_end]

        res_1x, res_3x = {}, {}
        for cost_lbl, mult in [("1x", 1.0), ("3x_full", 3.0)]:
            with scale_costs(mult, "full"):
                sl_wb_f = bb_mod._build_ar46_panic_30m_sleeve_map(dates_f, env["breadth_map"], env["by_date_pit"], _sel_pan)
                for sp in specs:
                    nav_f, meta_f = simulate_ar48_etf_timing(
                        env, start_date=tr_start, end_date=tr_end, sl_wb=sl_wb_f, spec=sp
                    )
                    ev = _eval_nav(nav_f)
                    (res_1x if cost_lbl == "1x" else res_3x)[sp.spec_id] = (ev, meta_f)

        raw_fold: list[dict[str, Any]] = []
        for sp in specs:
            e1, m1 = res_1x[sp.spec_id]
            e3, m3 = res_3x[sp.spec_id]
            raw_fold.append({
                "wf_step": step,
                "train_start": tr_start,
                "train_end": tr_end,
                "spec_id": sp.spec_id,
                "family": sp.family,
                "bias_thresh": sp.bias_thresh,
                "reentry_rule": sp.reentry_rule,
                "defer_frac": sp.defer_frac,
                "park_to": sp.park_to,
                "stagger_mode": sp.stagger_mode,
                "min_drift": sp.min_drift,
                "ret_1x": e1["cum_ret_pct"],
                "dd_1x": e1["max_dd_pct"],
                "calmar_1x": e1["calmar"],
                "sharpe_1x": e1["sharpe"],
                "ret_3x": e3["cum_ret_pct"],
                "dd_3x": e3["max_dd_pct"],
                "calmar_3x": e3["calmar"],
                "sharpe_3x": e3["sharpe"],
                "etf_turn_1x": m1["etf_turnover_oneway"],
                "etf_cost_1x_pct": m1["etf_cost_pct_init"],
                "bond_cost_1x_pct": m1["bond_cost_pct_init"],
                "bond_cost_3x_pct": m3["bond_cost_pct_init"],
                "def_leg_ret_1x": m1["def_leg_comp_ret_pct"],
                "defers_1x": m1["scheme_a_defers"],
                "reentries_1x": m1["scheme_a_reentries"],
            })

        df_scored, top_sp, gated_ok, fam_top = score_fold_with_plateau(raw_fold)
        wf_forced_all[step] = top_sp
        wf_gated_all[step] = top_sp if gated_ok else b0_spec
        wf_forced_a[step] = fam_top["scheme_a"]
        wf_forced_b[step] = fam_top["scheme_b"]
        fold_gate_flags[step] = gated_ok
        fold_eval_rows.extend(df_scored.to_dict("records"))

        top_r = df_scored[df_scored["spec_id"] == top_sp.spec_id].iloc[0]
        b0_r = df_scored[df_scored["spec_id"] == "B0_baseline"].iloc[0]
        a_r = df_scored[df_scored["spec_id"] == fam_top["scheme_a"].spec_id].iloc[0]
        b_r = df_scored[df_scored["spec_id"] == fam_top["scheme_b"].spec_id].iloc[0]
        print(
            f"  [Fold {step:14s}] Top={top_sp.spec_id:24s} Cal1={top_r['calmar_1x']:.2f}(B0={b0_r['calmar_1x']:.2f}) "
            f"Cal3={top_r['calmar_3x']:.2f}(B0={b0_r['calmar_3x']:.2f}) Pl=[{top_r['plateau_dcal1']:+.2f},{top_r['plateau_dcal3']:+.2f}] "
            f"Gate={'PASS' if gated_ok else 'FALLBACK_B0'}\n"
            f"     BestA={fam_top['scheme_a'].spec_id:24s} Cal1={a_r['calmar_1x']:.2f} Cal3={a_r['calmar_3x']:.2f} | "
            f"BestB={fam_top['scheme_b'].spec_id:18s} Cal1={b_r['calmar_1x']:.2f} Cal3={b_r['calmar_3x']:.2f}",
            flush=True,
        )

    _write_csv(fold_eval_rows, REPORT_DIR / "ar48_etf_timing_training_folds.csv")

    # 4. Rolling 2Y -> Next 6M 纯样本外验证 (2024H1 -> 2024H2 -> 2025H1)
    def _make_sched(step_dict: dict[str, EtfTimingSpec]):
        def _fn(dt_s: str) -> EtfTimingSpec:
            if dt_s < WF_OOS_START:
                return b0_spec
            if dt_s <= "2024-06-30":
                return step_dict["2024H1"]
            if dt_s <= "2024-12-31":
                return step_dict["2024H2"]
            return step_dict["2025H1"]
        return _fn

    frozen_spec = wf_forced_all[FINAL_FREEZE_FOLD["step"]]
    frozen_a = wf_forced_a[FINAL_FREEZE_FOLD["step"]]
    frozen_b = wf_forced_b[FINAL_FREEZE_FOLD["step"]]

    challengers: list[tuple[str, str, Callable[[str], EtfTimingSpec]]] = [
        ("B0_baseline", "baseline", lambda _d: b0_spec),
        ("WF_Roll2Y_Forced", "wf_forced_all", _make_sched(wf_forced_all)),
        ("WF_Roll2Y_Gated", "wf_gated_all", _make_sched(wf_gated_all)),
        ("WF_SchemeA_Forced", "wf_forced_a", _make_sched(wf_forced_a)),
        ("WF_SchemeB_Forced", "wf_forced_b", _make_sched(wf_forced_b)),
        ("Static_Final2Y_Top1", "static_final2y", lambda d, s=frozen_spec: b0_spec if d < WF_OOS_START else s),
    ]

    oos_rows: list[dict[str, Any]] = []
    indep_rows: list[dict[str, Any]] = []

    print("\n[Step 1.3] 现代样本外 Next-6M 物理单账户验证（连续 + 独立 6M 重置 + 10万整手物理执行）...", flush=True)
    for cost_lbl, mult in [("1x", 1.0), ("3x_full", 3.0)]:
        with scale_costs(mult, "full"):
            sl_wb_full = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], _sel_pan)
            for cid, ctype, sched_fn in challengers:
                # 连续账户 (2022~2023跑B0对齐起点 -> 2024H1..2025H1样本外)
                nav_c, meta_c = simulate_ar48_etf_timing(
                    env, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_wb_full, spec=b0_spec, spec_schedule_fn=sched_fn
                )
                m_18m = slice_metrics(nav_c, dates, WF_OOS_START, PRE_VAULT_END)
                m_24h1 = slice_metrics(nav_c, dates, "2024-01-02", "2024-06-28")
                m_24h2 = slice_metrics(nav_c, dates, "2024-07-01", "2024-12-31")
                m_25h1 = slice_metrics(nav_c, dates, "2025-01-02", PRE_VAULT_END)

                # 10万整手物理执行 (仅在 18m OOS 上对比真实整手利用率、未用闲置现金与跟踪误差)
                nav_lot, meta_lot = simulate_ar48_etf_timing(
                    env, start_date=WF_OOS_START, end_date=PRE_VAULT_END,
                    sl_wb=bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if d >= WF_OOS_START], env["breadth_map"], env["by_date_pit"], _sel_pan),
                    spec=b0_spec, spec_schedule_fn=sched_fn, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
                )
                m_lot = _eval_nav(nav_lot)

                oos_rows.append({
                    "cid": cid,
                    "ctype": ctype,
                    "cost_tier": cost_lbl,
                    "oos18m_ret": m_18m["cum_ret_pct"],
                    "oos18m_dd": m_18m["max_dd_pct"],
                    "oos18m_cal": m_18m["calmar"],
                    "oos18m_sh": m_18m["sharpe"],
                    "ret_24H1": m_24h1["cum_ret_pct"],
                    "ret_24H2": m_24h2["cum_ret_pct"],
                    "ret_25H1": m_25h1["cum_ret_pct"],
                    "etf_turn": meta_c["etf_turnover_oneway"],
                    "etf_cost_pct": meta_c["etf_cost_pct_init"],
                    "bond_cost_pct": meta_c["bond_cost_pct_init"],
                    "lot10w_ret": m_lot["cum_ret_pct"],
                    "lot10w_dd": m_lot["max_dd_pct"],
                    "lot10w_cal": m_lot["calmar"],
                    "lot10w_deployed_pct": meta_lot["avg_etf_deployed_pct"],
                    "lot10w_idle_cash_pct": meta_lot["avg_idle_cash_pct"],
                    "lot10w_track_err_pct": meta_lot["avg_track_err_pct"],
                    "lot10w_orders": meta_lot["etf_order_count"],
                    "lot10w_skipped": meta_lot["lot_skipped_gap_cnt"],
                })

                # 独立 Reset-Cash Next-6M 串联
                prod_f = 1.0
                hy_rets = {}
                for fcfg in ROLLING_WF_STEPS:
                    st, sd, ed = fcfg["step"], fcfg["oos_start"], fcfg["oos_end"]
                    sl_s = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if sd <= d <= ed], env["breadth_map"], env["by_date_pit"], _sel_pan)
                    nav_s, _ = simulate_ar48_etf_timing(
                        env, start_date=sd, end_date=ed, sl_wb=sl_s, spec=b0_spec, spec_schedule_fn=sched_fn
                    )
                    ev_s = _eval_nav(nav_s)
                    hy_rets[st] = ev_s["cum_ret_pct"]
                    prod_f *= (1.0 + ev_s["cum_ret_pct"] / 100.0)
                indep_rows.append({
                    "cid": cid,
                    "ctype": ctype,
                    "cost_tier": cost_lbl,
                    "chained_18m_ret": round((prod_f - 1.0) * 100.0, 2),
                    **{f"indep_{k}": v for k, v in hy_rets.items()},
                })

    _write_csv(oos_rows, REPORT_DIR / "ar48_etf_timing_wf_oos.csv")
    _write_csv(indep_rows, REPORT_DIR / "ar48_etf_timing_indep_6m_chain.csv")

    oos_df = pd.DataFrame(oos_rows)
    ind_df = pd.DataFrame(indep_rows)
    df1 = oos_df[oos_df["cost_tier"] == "1x"].set_index("cid")
    df3 = oos_df[oos_df["cost_tier"] == "3x_full"].set_index("cid")
    ind1 = ind_df[ind_df["cost_tier"] == "1x"].set_index("cid")
    b0_1, b0_3, b0_ind1 = df1.loc["B0_baseline"], df3.loc["B0_baseline"], ind1.loc["B0_baseline"]

    print("\n=== [Layer 1 Rolling 2Y -> Next 6M OOS 汇总] ===", flush=True)
    for cid, _, _ in challengers:
        r1, r3, ri = df1.loc[cid], df3.loc[cid], ind1.loc[cid]
        print(
            f"  {cid:20s} | 1x 18m:{r1['oos18m_ret']:+6.2f}% DD:{r1['oos18m_dd']:5.2f}% Cal:{r1['oos18m_cal']:4.2f} "
            f"(24H1:{r1['ret_24H1']:+5.1f}% 24H2:{r1['ret_24H2']:+5.1f}% 25H1:{r1['ret_25H1']:+5.1f}%) "
            f"| Indep:{ri['chained_18m_ret']:+6.2f}% | 3x Cal:{r3['oos18m_cal']:4.2f} "
            f"| Lot10w:{r1['lot10w_ret']:+5.1f}%/Cal:{r1['lot10w_cal']:.2f} Dep:{r1['lot10w_deployed_pct']:.1f}% Idle:{r1['lot10w_idle_cash_pct']:.1f}% Ord:{int(r1['lot10w_orders'])}",
            flush=True,
        )

    # 5. Layer 1 准入门禁判定 (针对 WF_Roll2Y_Forced，并与 B0 对标)
    wf1, wf3, wfi1 = df1.loc["WF_Roll2Y_Forced"], df3.loc["WF_Roll2Y_Forced"], ind1.loc["WF_Roll2Y_Forced"]
    cont_wins = int(wf1["ret_24H1"] > b0_1["ret_24H1"]) + int(wf1["ret_24H2"] > b0_1["ret_24H2"]) + int(wf1["ret_25H1"] > b0_1["ret_25H1"])
    indep_wins = int(wfi1["indep_2024H1"] > b0_ind1["indep_2024H1"]) + int(wfi1["indep_2024H2"] > b0_ind1["indep_2024H2"]) + int(wfi1["indep_2025H1"] > b0_ind1["indep_2025H1"])

    l1_checks = {
        "wf_oos_1x_calmar_and_ret": bool((wf1["oos18m_cal"] > b0_1["oos18m_cal"]) and (wf1["oos18m_ret"] >= b0_1["oos18m_ret"]) and (wf1["oos18m_dd"] <= b0_1["oos18m_dd"] + 0.50)),
        "wf_oos_3x_calmar": bool(wf3["oos18m_cal"] > b0_3["oos18m_cal"]),
        "wf_oos_halfyear_wins": bool((cont_wins >= 2) and (indep_wins >= 2) and (wfi1["chained_18m_ret"] >= b0_ind1["chained_18m_ret"])),
        "wf_oos_lot10w_calmar": bool((wf1["lot10w_cal"] >= b0_1["lot10w_cal"]) and (wf1["lot10w_ret"] >= b0_1["lot10w_ret"] - 0.50)),
        "final_2y_fold_plateau_and_3x": bool(fold_gate_flags[FINAL_FREEZE_FOLD["step"]]),
    }
    gate1_pass = all(l1_checks.values())

    # 6. 14只遗留ETF池对比检查 (仅在Layer 1内作稳健性交叉检查)
    env_14 = load_isolated_modern_env(MODERN_START, PRE_VAULT_END, include_commodity=False, use_layer1_cache=False)
    sl_14 = bb_mod._build_ar46_panic_30m_sleeve_map(env_14["dates"], env_14["breadth_map"], env_14["by_date_pit"], _sel_pan)
    nav14_b0, _ = simulate_ar48_etf_timing(env_14, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_14, spec=b0_spec)
    nav14_fr, _ = simulate_ar48_etf_timing(env_14, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_14, spec=frozen_spec)
    m14_b0 = slice_metrics(nav14_b0, env_14["dates"], "2023-07-03", PRE_VAULT_END)
    m14_fr = slice_metrics(nav14_fr, env_14["dates"], "2023-07-03", PRE_VAULT_END)

    sig_payload: dict[str, Any] = {
        "frozen_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "protocol": "AR4.8_Defensive_ETF_Timing_Modern_3Layer_Gate",
        "modern_train_window": f"{MODERN_START} ~ {PRE_VAULT_END}",
        "vault_range": f"{VAULT_START} ~ {VAULT_TARGET_END}",
        "etf_universe": "15_core_live_including_159985",
        "frozen_challenger_id": f"Modern_{frozen_spec.spec_id}",
        "frozen_vault_spec": asdict(frozen_spec),
        "frozen_best_scheme_a": asdict(frozen_a),
        "frozen_best_scheme_b": asdict(frozen_b),
        "rolling_wf_forced_schedule": {k: asdict(v) for k, v in wf_forced_all.items()},
        "rolling_wf_gated_schedule": {k: asdict(v) for k, v in wf_gated_all.items()},
        "rolling_wf_scheme_a_schedule": {k: asdict(v) for k, v in wf_forced_a.items()},
        "rolling_wf_scheme_b_schedule": {k: asdict(v) for k, v in wf_forced_b.items()},
        "fold_gate_flags": fold_gate_flags,
        "layer1_checks": l1_checks,
        "layer1_gate_pass": gate1_pass,
        "layer1_summary": {
            "cont_6m_wins": f"{cont_wins}/3",
            "indep_6m_wins": f"{indep_wins}/3",
            "b0_1x": b0_1.to_dict(),
            "b0_3x": b0_3.to_dict(),
            "wf_forced_1x": wf1.to_dict(),
            "wf_forced_3x": wf3.to_dict(),
            "wf_scheme_a_1x": df1.loc["WF_SchemeA_Forced"].to_dict(),
            "wf_scheme_b_1x": df1.loc["WF_SchemeB_Forced"].to_dict(),
            "legacy_14etf_final2y_b0": m14_b0,
            "legacy_14etf_final2y_frozen": m14_fr,
        },
        "already_unlocked": False,
    }
    sig_canonical = json.dumps(sig_payload["frozen_vault_spec"], sort_keys=True, ensure_ascii=False)
    sig_payload["signature_sha256"] = hashlib.sha256(sig_canonical.encode("utf-8")).hexdigest()
    LOCK_PATH.write_text(json.dumps(sig_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== [Layer 1 冻结签字完成] -> {LOCK_PATH} ===", flush=True)
    print(f"  Final 2Y 唯一冻结挑战者 : {frozen_spec.spec_id} -> {asdict(frozen_spec)}", flush=True)
    print(f"  同折 Scheme A 最优      : {frozen_a.spec_id}", flush=True)
    print(f"  同折 Scheme B 最优      : {frozen_b.spec_id}", flush=True)
    print(f"  14只ETF对照(23H2~25H1)  : B0={m14_b0['cum_ret_pct']:+.2f}%/Cal {m14_b0['calmar']:.2f} vs Frozen={m14_fr['cum_ret_pct']:+.2f}%/Cal {m14_fr['calmar']:.2f}", flush=True)
    print(f"  签名 SHA256             : {sig_payload['signature_sha256']}", flush=True)
    for ck, cv in l1_checks.items():
        print(f"    {ck:32s}: {'PASS' if cv else 'FAIL'}", flush=True)
    print(f"  Layer 1 总门禁          : {'PASS' if gate1_pass else 'FAIL'} ({time.time() - t0:.1f}s)", flush=True)


def run_phase_layer2_vault_unlock(*, allow_if_gate1_fail: bool = False) -> None:
    """第二层：严格一次性开箱近期 17 个月黑箱金库（2025-07-01 ~ 2026-12-01），严禁二次重跑或改参。"""
    t0 = time.time()
    if not LOCK_PATH.is_file():
        raise RuntimeError(f"冻结锁文件不存在，请先执行 --phase layer1_wf_freeze: {LOCK_PATH}")

    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    if bool(lock.get("already_unlocked")):
        raise RuntimeError(f"黑箱金库已于 {lock.get('unlocked_at_bj')} 完成一次性开箱！严禁重复开箱或看结果调参。")
    if RECEIPT_PATH.is_file():
        raise RuntimeError(f"金库开箱回执已存在，严禁二次开箱: {RECEIPT_PATH}")
    if (not bool(lock.get("layer1_gate_pass"))) and (not allow_if_gate1_fail):
        raise RuntimeError(
            "Layer 1 现代滚动门禁未通过（layer1_gate_pass=False），按三层门禁默认阻止开箱。"
            "若仅作一次性闭环证伪终验（不改任何参数），请显式传入 --allow-if-gate1-fail。"
        )

    raw_spec = lock["frozen_vault_spec"]
    sig_check = hashlib.sha256(json.dumps(raw_spec, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    assert sig_check == lock["signature_sha256"], "冻结签名校验失败，参数疑似被篡改！"

    frozen_cid = str(lock["frozen_challenger_id"])
    frozen_spec = EtfTimingSpec(**raw_spec)
    b0_spec = EtfTimingSpec(spec_id="B0_baseline", family="baseline")
    wf_forced_sched = {k: EtfTimingSpec(**v) for k, v in lock["rolling_wf_forced_schedule"].items()}

    print(f"=== [Layer 2: One-Shot Black-Box Vault Unlock] {VAULT_START} ~ {VAULT_TARGET_END} ===", flush=True)
    print(f"  Frozen Challenger : {frozen_cid} | {raw_spec}", flush=True)
    print(f"  Signature SHA256  : {sig_check}", flush=True)

    env = load_isolated_modern_env(MODERN_START, VAULT_CACHE_END, include_commodity=True, use_layer1_cache=False)
    env = extend_vault_env_to_target(env, VAULT_TARGET_END, include_commodity=True)
    dates = env["dates"]
    vault_end_actual = dates[-1]
    _sel_pan = build_panic_whitebox_selector(env["pv_corr_lookup"])

    def _cont_sched(dt_s: str) -> EtfTimingSpec:
        if dt_s < WF_OOS_START:
            return b0_spec
        if dt_s <= "2024-06-30":
            return wf_forced_sched["2024H1"]
        if dt_s <= "2024-12-31":
            return wf_forced_sched["2024H2"]
        if dt_s <= PRE_VAULT_END:
            return wf_forced_sched["2025H1"]
        return frozen_spec

    vault_results: list[dict[str, Any]] = []
    for cost_mode, cost_lbl, mult in [("full", "1x", 1.0), ("full", "3x_full", 3.0), ("slippage_only", "3x_slip", 3.0)]:
        print(f"\n--- [Vault Cost Tier: {cost_lbl}] ---", flush=True)
        with scale_costs(mult, cost_mode):
            sl_wb_full = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], _sel_pan)
            nav_b0_c, meta_b0_c = simulate_ar48_etf_timing(
                env, start_date=MODERN_START, end_date=vault_end_actual, sl_wb=sl_wb_full, spec=b0_spec
            )
            nav_ch_c, meta_ch_c = simulate_ar48_etf_timing(
                env, start_date=MODERN_START, end_date=vault_end_actual, sl_wb=sl_wb_full, spec=b0_spec, spec_schedule_fn=_cont_sched
            )

            sl_v17 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if VAULT_START <= d <= vault_end_actual], env["breadth_map"], env["by_date_pit"], _sel_pan)
            nav_b0_r17, meta_b0_r17 = simulate_ar48_etf_timing(
                env, start_date=VAULT_START, end_date=vault_end_actual, sl_wb=sl_v17, spec=b0_spec
            )
            nav_ch_r17, meta_ch_r17 = simulate_ar48_etf_timing(
                env, start_date=VAULT_START, end_date=vault_end_actual, sl_wb=sl_v17, spec=frozen_spec
            )
            nav_b0_lot, meta_b0_lot = simulate_ar48_etf_timing(
                env, start_date=VAULT_START, end_date=vault_end_actual, sl_wb=sl_v17, spec=b0_spec,
                lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
            )
            nav_ch_lot, meta_ch_lot = simulate_ar48_etf_timing(
                env, start_date=VAULT_START, end_date=vault_end_actual, sl_wb=sl_v17, spec=frozen_spec,
                lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
            )

            sl_v26 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if SUB_2026_START <= d <= vault_end_actual], env["breadth_map"], env["by_date_pit"], _sel_pan)
            nav_b0_r26, _ = simulate_ar48_etf_timing(
                env, start_date=SUB_2026_START, end_date=vault_end_actual, sl_wb=sl_v26, spec=b0_spec
            )
            nav_ch_r26, _ = simulate_ar48_etf_timing(
                env, start_date=SUB_2026_START, end_date=vault_end_actual, sl_wb=sl_v26, spec=frozen_spec
            )

            for label, nav_c, r17_nav, r17_meta, r26_nav, lot_nav, lot_meta in [
                ("B0_baseline", nav_b0_c, nav_b0_r17, meta_b0_r17, nav_b0_r26, nav_b0_lot, meta_b0_lot),
                (frozen_cid, nav_ch_c, nav_ch_r17, meta_ch_r17, nav_ch_r26, nav_ch_lot, meta_ch_lot),
            ]:
                m_c17 = slice_metrics(nav_c, dates, VAULT_START, vault_end_actual)
                m_c25h2 = slice_metrics(nav_c, dates, VAULT_START, "2025-12-31")
                m_c26 = slice_metrics(nav_c, dates, SUB_2026_START, vault_end_actual)
                m_r17 = _eval_nav(r17_nav)
                m_r26 = _eval_nav(r26_nav)
                m_lot = _eval_nav(lot_nav)

                row = {
                    "strategy": label,
                    "cost_tier": cost_lbl,
                    "vault_end": vault_end_actual,
                    "cont_v17_ret": m_c17["cum_ret_pct"],
                    "cont_v17_dd": m_c17["max_dd_pct"],
                    "cont_v17_cal": m_c17["calmar"],
                    "cont_v17_sh": m_c17["sharpe"],
                    "cont_25h2_ret": m_c25h2["cum_ret_pct"],
                    "cont_26_ret": m_c26["cum_ret_pct"],
                    "cont_26_dd": m_c26["max_dd_pct"],
                    "cont_26_cal": m_c26["calmar"],
                    "reset_v17_ret": m_r17["cum_ret_pct"],
                    "reset_v17_dd": m_r17["max_dd_pct"],
                    "reset_v17_cal": m_r17["calmar"],
                    "reset_26_ret": m_r26["cum_ret_pct"],
                    "reset_26_dd": m_r26["max_dd_pct"],
                    "reset_26_cal": m_r26["calmar"],
                    "r17_etf_turn": r17_meta["etf_turnover_oneway"],
                    "r17_etf_cost_pct": r17_meta["etf_cost_pct_init"],
                    "r17_bond_cost_pct": r17_meta["bond_cost_pct_init"],
                    "r17_def_leg_ret": r17_meta["def_leg_comp_ret_pct"],
                    "lot10w_v17_ret": m_lot["cum_ret_pct"],
                    "lot10w_v17_dd": m_lot["max_dd_pct"],
                    "lot10w_v17_cal": m_lot["calmar"],
                    "lot10w_deployed_pct": lot_meta["avg_etf_deployed_pct"],
                    "lot10w_idle_cash_pct": lot_meta["avg_idle_cash_pct"],
                    "lot10w_track_err_pct": lot_meta["avg_track_err_pct"],
                    "lot10w_orders": lot_meta["etf_order_count"],
                }
                vault_results.append(row)
                print(
                    f"  {label:26s} | Cont17m:{m_c17['cum_ret_pct']:+6.2f}% DD:{m_c17['max_dd_pct']:5.2f}% Cal:{m_c17['calmar']:4.2f} "
                    f"(25H2:{m_c25h2['cum_ret_pct']:+6.2f}% 26:{m_c26['cum_ret_pct']:+6.2f}% Cal26:{m_c26['calmar']:4.2f}) | "
                    f"Reset17m:{m_r17['cum_ret_pct']:+6.2f}% Cal:{m_r17['calmar']:4.2f} | "
                    f"Lot10w:{m_lot['cum_ret_pct']:+6.2f}% Cal:{m_lot['calmar']:4.2f} BondCost:{r17_meta['bond_cost_pct_init']:.2f}%",
                    flush=True,
                )

    _write_csv(vault_results, REPORT_DIR / "ar48_etf_timing_vault_results.csv")
    vr_df = pd.DataFrame(vault_results)
    b1 = vr_df[(vr_df["strategy"] == "B0_baseline") & (vr_df["cost_tier"] == "1x")].iloc[0]
    c1 = vr_df[(vr_df["strategy"] == frozen_cid) & (vr_df["cost_tier"] == "1x")].iloc[0]
    b3f = vr_df[(vr_df["strategy"] == "B0_baseline") & (vr_df["cost_tier"] == "3x_full")].iloc[0]
    c3f = vr_df[(vr_df["strategy"] == frozen_cid) & (vr_df["cost_tier"] == "3x_full")].iloc[0]
    b3s = vr_df[(vr_df["strategy"] == "B0_baseline") & (vr_df["cost_tier"] == "3x_slip")].iloc[0]
    c3s = vr_df[(vr_df["strategy"] == frozen_cid) & (vr_df["cost_tier"] == "3x_slip")].iloc[0]

    gates = {
        "layer1_modern_wf_gate": bool(lock["layer1_gate_pass"]),
        "layer2_vault_1x_cont_and_reset": bool(
            (c1["cont_v17_cal"] >= b1["cont_v17_cal"]) and (c1["cont_v17_ret"] >= b1["cont_v17_ret"]) and (c1["cont_v17_dd"] <= b1["cont_v17_dd"] + 0.50)
            and (c1["reset_v17_cal"] >= b1["reset_v17_cal"]) and (c1["reset_v17_ret"] >= b1["reset_v17_ret"]) and (c1["reset_v17_dd"] <= b1["reset_v17_dd"] + 0.50)
        ),
        "layer2_vault_2026_sub": bool(
            (c1["cont_26_ret"] >= b1["cont_26_ret"] - 1.0) and (c1["cont_26_cal"] >= b1["cont_26_cal"] - 0.05)
            and (c1["reset_26_ret"] >= b1["reset_26_ret"] - 1.0) and (c1["reset_26_cal"] >= b1["reset_26_cal"] - 0.05)
        ),
        "layer2_vault_3x_resilience": bool(
            (c3f["cont_v17_cal"] > b3f["cont_v17_cal"]) and (c3f["reset_v17_cal"] > b3f["reset_v17_cal"])
            and (c3s["cont_v17_cal"] > b3s["cont_v17_cal"]) and (c3s["reset_v17_cal"] > b3s["reset_v17_cal"])
        ),
        "layer2_vault_lot10w_and_bond_friction": bool(
            (c1["lot10w_v17_cal"] >= b1["lot10w_v17_cal"]) and (c1["lot10w_v17_ret"] >= b1["lot10w_v17_ret"] - 0.50)
        ),
    }
    verdict = "GO_TO_LAYER3_SHADOW" if all(gates.values()) else "NO-GO"

    now_bj = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    lock["already_unlocked"] = True
    lock["unlocked_at_bj"] = now_bj
    LOCK_PATH.write_text(json.dumps(lock, ensure_ascii=False, indent=2), encoding="utf-8")

    receipt = {
        "unlocked_at_bj": now_bj,
        "vault_window": f"{VAULT_START} ~ {vault_end_actual}",
        "frozen_challenger_id": frozen_cid,
        "frozen_vault_spec": raw_spec,
        "signature_sha256": sig_check,
        "gates": gates,
        "final_verdict": verdict,
        "layer3_shadow_advice": (
            "建议接入 /g3/strategy-health 模拟替补席前瞻观察 1~3 个月（本周 11-30~12-04 现役 AR4.8 严格冻结，严禁直接切实盘）。"
            if verdict == "GO_TO_LAYER3_SHADOW"
            else "未通过三层现代研究门禁，直接淘汰为 NO-GO，保持现役 AR4.8 原状不动，不接入替补席。"
        ),
        "vault_results": vault_results,
    }
    RECEIPT_PATH.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== [Layer 2 One-Shot Vault Verdict: {verdict}] ===", flush=True)
    for gk, gv in gates.items():
        print(f"  {gk:38s}: {'PASS' if gv else 'FAIL'}", flush=True)
    print(f"  Receipt written to: {RECEIPT_PATH} ({time.time() - t0:.1f}s)", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=["layer1_wf_freeze", "layer2_vault_unlock"], required=True)
    parser.add_argument("--allow-if-gate1-fail", action="store_true")
    args = parser.parse_args()
    if args.phase == "layer1_wf_freeze":
        run_phase_layer1_wf_freeze()
    else:
        run_phase_layer2_vault_unlock(allow_if_gate1_fail=args.allow_if_gate1_fail)


if __name__ == "__main__":
    main()
