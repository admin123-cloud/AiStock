# -*- coding: utf-8 -*-
"""AR4.8 进攻期 CleanDual 温和行业加权：三层现代研究门禁终版（2026-12-01 21:33 定型）。

严格遵循 Owner 2026-12-01 21:33 最终定型「三层现代研究门禁」铁律：
1. 严禁两头失真（严禁 4Y/7Y 混跑，也严禁使用 2014~2021 远古风格数据挑选现代个股/行业参数）：
   - 全部研究、先验 RankIC、训练折定型与参数冻结严格限定在现代量化生态窗口
     `2022-01-04 ~ 2025-06-30`（CleanDual 自 2022-01-04 起生效）；
   - 仅保留 ETF 20 日技术均线热身（`piv_o/piv_c` 前推 90 个交易日价量），绝不使用任何 2014~2021
     个股交易路径、个股 RankIC 或个股收益参与参数选择或打分。
2. 第一层 · 现代生态短窗滚动 Walk-Forward（--phase layer1_wf_freeze，2022-01-04 ~ 2025-06-30）：
   - 内存中物理截断至 `<= 2025-06-30`，零加载/零触碰 `2025-07-01+` 黑箱金库；
   - 严格执行 **`Rolling 2Y -> Next 6M`** 滚动前向定型与样本外验证：
     * Fold 1: Train `2022-01-04 ~ 2023-12-29` (2Y) -> OOS `2024H1` (`2024-01-02 ~ 2024-06-28`)
     * Fold 2: Train `2022-07-01 ~ 2024-06-28` (2Y) -> OOS `2024H2` (`2024-07-01 ~ 2024-12-31`)
     * Fold 3: Train `2023-01-03 ~ 2024-12-31` (2Y) -> OOS `2025H1` (`2025-01-02 ~ 2025-06-30`)
     * Final Freeze Fold: Train `2023-07-03 ~ 2025-06-30` (2Y) -> 冻结唯一主动挑战者参数签名 + SHA256 锁
3. 第二层 · 近期黑箱禁区一次性开箱（--phase layer2_vault_unlock，2025-07-01 ~ 2026-12-01）：
   - 读取冻结参数锁并校验 SHA256，仅允许一次性开箱对比现役 `B0_baseline` 与唯一冻结挑战者
     （`1x` / `3x_full` / `3x_slip`，同时报告连续账户接续、独立 Reset-Cash 金库、2026 熊市子段，
      以及 ClickHouse 延展至 `2026-12-01` 完整 17 个月与缓存快照 `2026-11-26` 双口径校验）；
   - 未过事前锁定门禁（或 `3x` 滑点不敌现役 AR4.8）即直接裁决为 NO-GO，严禁看着黑箱结果回头改参。
4. 第三层 · 实时影子盘前瞻建议（Live Shadow）：
   - 仅当第一层 + 第二层全过时，才提出接入 `/g3/strategy-health` 模拟替补席前瞻观察 1~3 个月；
     本周 `11-30 ~ 12-04` 现役 AR4.8 参数严格冻结。
5. 工程隔离红线：纯离线研究脚本，严禁改动 `services/`、`scripts/pipeline_scheduler.py` 或实盘参数。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import pickle
import sys
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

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
from scripts.ar45_calmar_deep_research import simulate_ar45_physical  # noqa: E402
from services.mining.feature_store import _classify_market_regime  # noqa: E402
from utils.common.paths import artifacts_root  # noqa: E402

CACHE_DIR = artifacts_root() / "factor_mining" / "cache"
REPORT_DIR = artifacts_root() / "factor_mining" / "reports"
LOCK_PATH = REPORT_DIR / "ar48_modern3l_frozen_lock.json"
RECEIPT_PATH = REPORT_DIR / "ar48_modern3l_vault_receipt.json"

BJ_TZ = timezone(timedelta(hours=8))

# 严格事前锁定时间边界
MODERN_START = "2022-01-04"
PRE_VAULT_END = "2025-06-30"
WF_OOS_START = "2024-01-02"
VAULT_START = "2025-07-01"
VAULT_CACHE_END = "2026-11-26"
VAULT_TARGET_END = "2026-12-01"
SUB_2026_START = "2026-01-05"

CORE_ETF_CLASSES = ("cn_broad", "cn_dividend", "gold", "overseas", "bond")
WEIGHT_GRID: tuple[float, ...] = (0.05, 0.10, 0.15, 0.20, 0.25)
PRIMARY_METRICS: tuple[str, ...] = (
    "fs_ret5d_rank",
    "fs_abv20_01",
    "fs_combo_01",
    "fv2_rs20_rank",
    "fv2_amt_accel_rank",
    "fv2_rs20_breadth",
    "fv2_amt_rs20",
)

# 第一层：严格现代窗口 Rolling 2Y -> Next 6M 滚动设计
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
class IndSpec:
    """单个行业加权候选规则签名（严禁含未来状态）。"""

    spec_id: str
    metric: str
    weight: float
    placement: str = "per_leg"  # "per_leg" | "post_interleave"
    pool_rank: bool = False


def make_candidate_grid() -> list[IndSpec]:
    """构建事前锁定的低自由度行业加权搜索空间（含 B0 基线，共 60 组）。"""
    specs: list[IndSpec] = [
        IndSpec("B0_baseline", "none", 0.0, "per_leg", False),
    ]
    for m in PRIMARY_METRICS:
        for w in WEIGHT_GRID:
            specs.append(IndSpec(f"{m}__w{int(round(w * 100)):02d}", m, w, "per_leg", False))
    for m in ("fs_combo_01", "fv2_rs20_breadth", "fv2_amt_accel_rank"):
        for w in WEIGHT_GRID:
            specs.append(IndSpec(f"{m}__pr__w{int(round(w * 100)):02d}", m, w, "per_leg", True))
    for m in ("fs_combo_01", "fv2_rs20_breadth", "fv2_amt_accel_rank"):
        for w in (0.10, 0.15, 0.20):
            specs.append(IndSpec(f"{m}__post__w{int(round(w * 100)):02d}", m, w, "post_interleave", False))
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
    """临时缩放全部交易摩擦成本模块全局变量，退出即无痕恢复。"""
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


def load_isolated_modern_env(min_date: str, max_date: str) -> dict[str, Any]:
    """加载环境并物理截断至 [min_date, max_date]，仅保留 ETF 90 日价量热身。"""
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

    # ETF 透视表保留前 90 个交易日（仅作 MA20/Vol20 滚动技术指标热身，绝不用于选股）
    piv_o_full = norm_piv(env["piv_o"]).loc[:max_date]
    piv_c_full = norm_piv(env["piv_c"]).loc[:max_date]
    pos_start = int(piv_c_full.index.searchsorted(min_date))
    warm_idx = max(0, pos_start - 90)
    warm_dt = str(piv_c_full.index[warm_idx])
    piv_o = piv_o_full.loc[warm_dt:max_date]
    piv_c = piv_c_full.loc[warm_dt:max_date]
    code_to_class = env["code_to_class"]

    # CleanDual predictions (strictly [min_date, max_date], non-null)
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

    # Panic whitebox corr_pv_5d (strictly [min_date, max_date])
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

    return {
        "min_date": min_date,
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


def extend_vault_env_to_target(env: dict[str, Any], target_end: str = VAULT_TARGET_END) -> dict[str, Any]:
    """仅在 Phase 2 金库阶段将环境从 2026-11-26 无缝延展至 2026-12-01（覆盖完整 17 个月黑箱窗口）。"""
    cur_end = env["dates"][-1]
    if cur_end >= target_end:
        return env

    # 1. 拉取核心 14 只 ETF 最新日线至 target_end
    cls_sql = ",".join(f"'{c}'" for c in CORE_ETF_CLASSES)
    etf_raw = _ch_query_df(
        f"""
        SELECT code, toString(trade_date) AS trade_date,
               toFloat64(open) AS open, toFloat64(close) AS close
        FROM stock.etf_kline_daily FINAL
        WHERE trade_date >= '2021-08-01' AND trade_date <= '{target_end}'
          AND asset_class IN ({cls_sql})
        ORDER BY code, trade_date
        """,
        timeout=60,
    )
    piv_o_new = etf_raw.pivot(index="trade_date", columns="code", values="open").sort_index().ffill()
    piv_c_new = etf_raw.pivot(index="trade_date", columns="code", values="close").sort_index().ffill()
    piv_o_new = norm_piv(piv_o_new).loc[str(env["piv_o"].index[0]):target_end]
    piv_c_new = norm_piv(piv_c_new).loc[str(env["piv_c"].index[0]):target_end]

    # 2. 计算 2026-11-27 ~ target_end 的全市场宽度、指数动量与 AR1 五态（严格对齐 feature_store 口径）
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

    # 全市场宽度对全部有效股票（与 feature_store line 329 一致），成交额聚合过滤流动性达标+上市满120日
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
        # 若其中仍有意外 offensive 日则报错提醒重建特征面板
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

        # 补充延长日的个股 OHLC 与除权（供冰点或跨日持有退出撮合）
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
    env["max_date"] = env["dates"][-1]
    print(f"[VaultExtend] Extended end date {cur_end} -> {env['dates'][-1]} (+{len(env['dates']) - len(all_dates_count(env['dates'], cur_end))} days)", flush=True)
    return env


def all_dates_count(dates: list[str], cutoff: str) -> list[str]:
    return [d for d in dates if d <= cutoff]


def build_causal_industry_lookups(
    dates: list[str],
    reg_map: dict[str, str],
    pit_df: pd.DataFrame,
    min_date: str,
    max_date: str,
) -> dict[str, dict[str, dict[str, float]]]:
    """构建严格因果且物理截断至 [min_date, max_date] 的进攻期行业景气/动量查表。"""
    off_dates = {d for d in dates if min_date <= d <= max_date and reg_map.get(d) in ("offensive", "extreme_offensive")}
    lookups: dict[str, dict[str, dict[str, float]]] = {m: {} for m in PRIMARY_METRICS}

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
    fv2_off = fv2_off[(fv2_off["trade_date_str"] >= min_date) & (fv2_off["trade_date_str"] <= max_date) & (fv2_off["trade_date_str"].isin(off_dates))].copy()
    fv2_off["industry"] = fv2_off["industry"].astype(str)
    fv2_ind = fv2_off.groupby(["trade_date_str", "industry"], as_index=False).first()

    for dt_s, g in fv2_ind.groupby("trade_date_str", sort=False):
        sub = g.loc[g["industry"] != "未分类"].copy()
        sub["rs20_rk"] = sub["ind_rs20_mean"].rank(pct=True)
        sub["amt_rk"] = sub["ind_amt_share_accel"].rank(pct=True)
        d_rs, d_amt, d_rsbr, d_amtrs = {}, {}, {}, {}
        for row in sub.itertuples(index=False):
            ind = str(row.industry)
            rs_v = float(row.rs20_rk) if pd.notna(row.rs20_rk) else 0.5
            br01_v = float(np.clip(row.ind_breadth_ma20 if pd.notna(row.ind_breadth_ma20) else 0.5, 0.0, 1.0))
            amt_v = float(row.amt_rk) if pd.notna(row.amt_rk) else 0.5
            d_rs[ind] = rs_v
            d_amt[ind] = amt_v
            d_rsbr[ind] = 0.5 * rs_v + 0.5 * br01_v
            d_amtrs[ind] = 0.5 * amt_v + 0.5 * rs_v
        for d_map in (d_rs, d_amt, d_rsbr, d_amtrs):
            d_map["未分类"] = 0.5
        lookups["fv2_rs20_rank"][str(dt_s)] = d_rs
        lookups["fv2_amt_accel_rank"][str(dt_s)] = d_amt
        lookups["fv2_rs20_breadth"][str(dt_s)] = d_rsbr
        lookups["fv2_amt_rs20"][str(dt_s)] = d_amtrs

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
    """预缓存每个进攻日已过滤并附加 CleanDual 基准分的 F3A/F2A 候选表，零改变逻辑。"""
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
                return pd.DataFrame(columns=[*keep_cols, "base_cd_score"])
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
    """构造按交易日动态路由（支持静态单方案或 Rolling 2Y->6M 滚动规则）的进攻选股器。"""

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
            if sub.empty or spec.weight == 0.0 or spec.placement != "per_leg":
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
    # 仅截取前 90 个交易日 ETF 价量用于 20 日均线/波动率热身（100% 物理等价，提速明显）
    piv_c_full = env["piv_c"]
    pos0 = int(piv_c_full.index.searchsorted(start_date))
    warm_dt = str(piv_c_full.index[max(0, pos0 - 90)])
    piv_o_w = env["piv_o"].loc[warm_dt:end_date]
    piv_c_w = piv_c_full.loc[warm_dt:end_date]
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


def compute_modern_prior_ic(
    pool_cache: dict[str, tuple[pd.DataFrame, pd.DataFrame]],
    ind_lookups: dict[str, dict[str, dict[str, float]]],
    min_date: str = MODERN_START,
    max_exit_date: str = PRE_VAULT_END,
) -> list[dict[str, Any]]:
    """严格仅在现代区间 [min_date, max_exit_date] 计算 Purged 平仓日约束下的行业先验 RankIC（零 2014~2021）。"""
    tgt = pd.read_parquet(
        CACHE_DIR / "ar46_targets_v2_7yr.parquet",
        columns=["code", "trade_date", "fwd_trail10_ret_pct", "fwd_trail10_exit_date"],
    )
    tgt["dt_s"] = tgt["trade_date"].astype(str).str[:10]
    tgt["ex_s"] = tgt["fwd_trail10_exit_date"].astype(str).str[:10]
    tgt = tgt[(tgt["dt_s"] >= min_date) & (tgt["dt_s"] <= max_exit_date) & (tgt["ex_s"] <= max_exit_date)].copy()

    fp = pd.read_parquet(
        CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet",
        columns=["code", "trade_date", "fwd_ret_5d_oc_pct", "fwd_ret_10d_oc_pct"],
    )
    fp["dt_s"] = fp["trade_date"].astype(str).str[:10]
    fp = fp[(fp["dt_s"] >= min_date) & (fp["dt_s"] <= max_exit_date)].copy()

    tgt_map = tgt.set_index(["dt_s", "code"])["fwd_trail10_ret_pct"].to_dict()
    r5_map = fp.set_index(["dt_s", "code"])["fwd_ret_5d_oc_pct"].to_dict()
    r10_map = fp.set_index(["dt_s", "code"])["fwd_ret_10d_oc_pct"].to_dict()

    records: list[dict[str, Any]] = []
    for dt_s, (f3a, f2a) in sorted(pool_cache.items()):
        if not (min_date <= dt_s <= max_exit_date):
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
            for metric in PRIMARY_METRICS:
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
                            hy = dt_s[:4] + ("H1" if dt_s[5:7] <= "06" else "H2")
                            records.append({
                                "dt": dt_s, "hy": hy, "pool": pool_name,
                                "metric": metric, "target": y_name, "ic": ic,
                            })

    ic_df = pd.DataFrame(records)
    rows: list[dict[str, Any]] = []
    slices = [
        ("2022", ("2022H1", "2022H2")),
        ("2023", ("2023H1", "2023H2")),
        ("2024H1", ("2024H1",)),
        ("2024H2", ("2024H2",)),
        ("2025H1", ("2025H1",)),
        ("2022_25H1", ("2022H1", "2022H2", "2023H1", "2023H2", "2024H1", "2024H2", "2025H1")),
    ]
    for pool in ("F2A", "Blend_Top16"):
        for target in ("trail10", "ret5d_oc", "ret10d_oc"):
            for metric in PRIMARY_METRICS:
                row: dict[str, Any] = {"pool": pool, "target": target, "metric": metric}
                for sl_name, hys in slices:
                    sub = ic_df[(ic_df["pool"] == pool) & (ic_df["target"] == target) & (ic_df["metric"] == metric) & (ic_df["hy"].isin(hys))]
                    row[f"{sl_name}_n"] = int(len(sub))
                    row[f"{sl_name}_ic"] = round(float(sub["ic"].mean()), 4) if len(sub) > 0 else np.nan
                    row[f"{sl_name}_pos_pct"] = round(float((sub["ic"] > 0).mean() * 100.0), 1) if len(sub) > 0 else np.nan
                rows.append(row)
    return rows


def score_fold_with_plateau(fold_rows: list[dict[str, Any]]) -> tuple[pd.DataFrame, IndSpec, bool]:
    """根据事前锁定高原目标 J(c) 对单个 Rolling 2Y 训练折评分，返回 Top1 与 fold gate 判定。"""
    df = pd.DataFrame(fold_rows)
    b0 = df[df["spec_id"] == "B0_baseline"].iloc[0]
    b0_cal1, b0_cal3, b0_sh1 = float(b0["calmar_1x"]), float(b0["calmar_3x"]), float(b0["sharpe_1x"])

    df["d_cal1"] = df["calmar_1x"] - b0_cal1
    df["d_cal3"] = df["calmar_3x"] - b0_cal3
    df["d_sh1"] = df["sharpe_1x"] - b0_sh1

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
        and (float(top.get("prior_ic_blend", 0.0)) > 0.0)
    )
    return df, best_spec, passed_gate


def verify_cache_equivalence(
    env: dict[str, Any],
    pool_cache: dict[str, tuple[pd.DataFrame, pd.DataFrame]],
    ind_lookups: dict[str, dict[str, dict[str, float]]],
    sl_wb: dict[str, Any],
) -> None:
    """在 2022-01-04 ~ 2025-06-30 上硬校验预缓存选股器与全量现算选股器 NAV 精确相等。"""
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

    nav_u, meta_u, _ = run_sim_window(env, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_wb, sel_off_fn=_uncached_b0, name="verify_uncached")
    nav_c, meta_c, _ = run_sim_window(env, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_wb, sel_off_fn=sel_cached, name="verify_cached")
    diff = float(np.max(np.abs(nav_u.to_numpy() - nav_c.to_numpy())))
    assert diff < 1e-12, f"Cache mismatch: max diff={diff}"
    assert meta_u["stock_trades"] == meta_c["stock_trades"], "Trade count mismatch"
    print(f"[Equivalence] 2022~2025H1 cache vs uncached B0 verified: max_diff={diff:.2e}, trades={meta_c['stock_trades']}", flush=True)


def run_phase_layer1_wf_freeze() -> None:
    """第一层：严格现代窗口（2022-01-04 ~ 2025-06-30）Rolling 2Y -> Next 6M 定型与参数签名冻结。"""
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"=== [Layer 1: Modern Rolling 2Y -> Next 6M] {MODERN_START} ~ {PRE_VAULT_END}（零 2014~2021 个股选参 · 黑箱 {VAULT_START}+ 零加载）===", flush=True)

    env = load_isolated_modern_env(MODERN_START, PRE_VAULT_END)
    dates = env["dates"]
    assert min(dates) >= MODERN_START and max(dates) <= PRE_VAULT_END, f"Boundary breach: {min(dates)}..{max(dates)}"

    ind_lookups = build_causal_industry_lookups(dates, env["reg_map"], env["pit_df"], MODERN_START, PRE_VAULT_END)
    pool_cache = build_offensive_pool_cache(dates, env["reg_map"], env["by_date_pit"], env["cd_lookup"])
    _sel_pan = build_panic_whitebox_selector(env["pv_corr_lookup"])
    sl_wb_pre = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], _sel_pan)

    verify_cache_equivalence(env, pool_cache, ind_lookups, sl_wb_pre)

    # 1. Modern Purged Prior RankIC (strictly 2022-01-04 ~ 2025-06-30, zero 2014~2021)
    ic_rows = compute_modern_prior_ic(pool_cache, ind_lookups, min_date=MODERN_START, max_exit_date=PRE_VAULT_END)
    _write_csv(ic_rows, REPORT_DIR / "ar48_modern3l_prior_ic.csv")
    ic_df = pd.DataFrame(ic_rows)
    print("\n[Step 1.1] 现代生态 Purged 先验 RankIC (Blend_Top16 -> fwd_trail10, 零 2014~2021):", flush=True)
    for _, r in ic_df[(ic_df["pool"] == "Blend_Top16") & (ic_df["target"] == "trail10")].iterrows():
        print(
            f"  {r['metric']:18s} | 22:{r['2022_ic']:+.4f} 23:{r['2023_ic']:+.4f} "
            f"24H1:{r['2024H1_ic']:+.4f} 24H2:{r['2024H2_ic']:+.4f} 25H1:{r['2025H1_ic']:+.4f} | "
            f"All(22-25H1):{r['2022_25H1_ic']:+.4f}",
            flush=True,
        )

    # 2. Rolling 2Y Training Folds (Fold 1, Fold 2, Fold 3 + FinalFreeze_2Y)
    specs = make_candidate_grid()
    spec_map = {s.spec_id: s for s in specs}
    tgt_modern = pd.read_parquet(
        CACHE_DIR / "ar46_targets_v2_7yr.parquet",
        columns=["code", "trade_date", "fwd_trail10_ret_pct", "fwd_trail10_exit_date"],
    )
    tgt_modern["dt_s"] = tgt_modern["trade_date"].astype(str).str[:10]
    tgt_modern["ex_s"] = tgt_modern["fwd_trail10_exit_date"].astype(str).str[:10]
    tgt_modern = tgt_modern[(tgt_modern["dt_s"] >= MODERN_START) & (tgt_modern["ex_s"] <= PRE_VAULT_END)].copy()

    all_folds = [*ROLLING_WF_STEPS, FINAL_FREEZE_FOLD]
    fold_eval_rows: list[dict[str, Any]] = []
    wf_forced: dict[str, IndSpec] = {}
    wf_gated: dict[str, IndSpec] = {}
    fold_gate_flags: dict[str, bool] = {}

    print(f"\n[Step 1.2] 运行 Rolling 2Y 训练折评估（{len(all_folds)} 个 2Y 窗口 × {len(specs)} 组 × 2 口径）...", flush=True)
    for fcfg in all_folds:
        step = fcfg["step"]
        tr_start, tr_end = fcfg["train_start"], fcfg["train_end"]
        dates_f = [d for d in dates if tr_start <= d <= tr_end]

        # 精确计算当前 2Y 折内且平仓日 <= tr_end 的 Purged Prior IC (Blend_Top16 & F2A)
        tgt_f = tgt_modern[(tgt_modern["dt_s"] >= tr_start) & (tgt_modern["dt_s"] <= tr_end) & (tgt_modern["ex_s"] <= tr_end)]
        t_lk = tgt_f.set_index(["dt_s", "code"])["fwd_trail10_ret_pct"].to_dict()
        ic_blend_map, ic_f2a_map = {}, {}
        for m in PRIMARY_METRICS:
            vals_bl, vals_f2 = [], []
            for dt_s, (f3a, f2a) in pool_cache.items():
                if not (tr_start <= dt_s <= tr_end):
                    continue
                imap = ind_lookups[m].get(dt_s) or {}
                for df_p, acc in [(_interleave(f3a.head(8), f2a.head(8)), vals_bl), (f2a, vals_f2)]:
                    if len(df_p) < 5:
                        continue
                    xv = pd.Series([imap.get(str(ind), 0.5) for ind in df_p["industry"]], dtype=float)
                    yv = pd.Series([t_lk.get((dt_s, str(c)), np.nan) for c in df_p["code"]], dtype=float)
                    msk = xv.notna() & yv.notna()
                    if int(msk.sum()) >= 5 and xv[msk].nunique() >= 3 and yv[msk].nunique() >= 3:
                        icv = float(xv[msk].rank().corr(yv[msk].rank()))
                        if np.isfinite(icv):
                            acc.append(icv)
            ic_blend_map[m] = float(np.mean(vals_bl)) if vals_bl else 0.0
            ic_f2a_map[m] = float(np.mean(vals_f2)) if vals_f2 else 0.0

        rows_1x, rows_3x = {}, {}
        for cost_lbl, mult in [("1x", 1.0), ("3x_full", 3.0)]:
            with scale_costs(mult, "full"):
                sl_wb_f = bb_mod._build_ar46_panic_30m_sleeve_map(dates_f, env["breadth_map"], env["by_date_pit"], _sel_pan)
                for sp in specs:
                    sel_fn = make_schedule_selector(pool_cache, ind_lookups, lambda _d, s=sp: s)
                    nav_f, meta_f, _ = run_sim_window(env, start_date=tr_start, end_date=tr_end, sl_wb=sl_wb_f, sel_off_fn=sel_fn, name=f"f_{step}_{sp.spec_id}_{cost_lbl}")
                    ev = _eval_nav(nav_f)
                    (rows_1x if cost_lbl == "1x" else rows_3x)[sp.spec_id] = (ev, int(meta_f["stock_trades"]))

        raw_fold = []
        for sp in specs:
            e1, tr1 = rows_1x[sp.spec_id]
            e3, _ = rows_3x[sp.spec_id]
            raw_fold.append({
                "wf_step": step, "train_start": tr_start, "train_end": tr_end,
                "spec_id": sp.spec_id, "metric": sp.metric, "weight": sp.weight,
                "placement": sp.placement, "pool_rank": sp.pool_rank,
                "ret_1x": e1["cum_ret_pct"], "dd_1x": e1["max_dd_pct"], "calmar_1x": e1["calmar"], "sharpe_1x": e1["sharpe"],
                "ret_3x": e3["cum_ret_pct"], "dd_3x": e3["max_dd_pct"], "calmar_3x": e3["calmar"], "sharpe_3x": e3["sharpe"],
                "trades_1x": tr1,
                "prior_ic_blend": round(ic_blend_map.get(sp.metric, 0.0), 4),
                "prior_ic_f2a": round(ic_f2a_map.get(sp.metric, 0.0), 4),
            })

        df_scored, top_sp, gated_ok = score_fold_with_plateau(raw_fold)
        wf_forced[step] = top_sp
        wf_gated[step] = top_sp if gated_ok else spec_map["B0_baseline"]
        fold_gate_flags[step] = gated_ok
        fold_eval_rows.extend(df_scored.to_dict("records"))

        top_row = df_scored[df_scored["spec_id"] == top_sp.spec_id].iloc[0]
        b0_row = df_scored[df_scored["spec_id"] == "B0_baseline"].iloc[0]
        print(
            f"  [Fold {step:14s} | {tr_start}..{tr_end}] "
            f"Top={top_sp.spec_id:28s} | Cal1x={top_row['calmar_1x']:.2f}(B0={b0_row['calmar_1x']:.2f}) "
            f"Cal3x={top_row['calmar_3x']:.2f}(B0={b0_row['calmar_3x']:.2f}) "
            f"IC_bl={top_row['prior_ic_blend']:+.4f} IC_f2={top_row['prior_ic_f2a']:+.4f} | "
            f"Gate={'PASS' if gated_ok else 'FALLBACK_B0'}",
            flush=True,
        )

    _write_csv(fold_eval_rows, REPORT_DIR / "ar48_modern3l_training_folds.csv")

    # 3. Rolling 2Y -> Next 6M 纯样本外串联验证 (2024H1 -> 2024H2 -> 2025H1)
    # 2022~2023 现代预热期统一跑 B0_baseline，确保 2024-01-02 进入样本外时物理持仓完全一致！
    def _make_wf_sched(step_dict: dict[str, IndSpec]):
        def _fn(dt_s: str) -> IndSpec:
            if dt_s < "2024-01-02":
                return spec_map["B0_baseline"]
            if dt_s <= "2024-06-30":
                return step_dict["2024H1"]
            if dt_s <= "2024-12-31":
                return step_dict["2024H2"]
            return step_dict["2025H1"]
        return _fn

    frozen_spec = wf_forced[FINAL_FREEZE_FOLD["step"]]
    challengers: list[tuple[str, str, Any]] = [
        ("B0_baseline", "baseline", lambda _dt: spec_map["B0_baseline"]),
        ("WF_Roll2Y_Forced", "rolling_2y_6m", _make_wf_sched(wf_forced)),
        ("WF_Roll2Y_Gated", "rolling_2y_6m_gated", _make_wf_sched(wf_gated)),
        ("Static_Final2Y_Top1", "static_from_final_2y", lambda dt_s, s=frozen_spec: spec_map["B0_baseline"] if dt_s < "2024-01-02" else s),
    ]

    oos_rows: list[dict[str, Any]] = []
    b0_keys_by_cost: dict[str, set[tuple[str, str]]] = {}

    print("\n[Step 1.3] 现代样本外 Next-6M 物理单账户串联验真 (2024H1 -> 2024H2 -> 2025H1)...", flush=True)
    for cost_lbl, mult in [("1x", 1.0), ("3x_full", 3.0)]:
        with scale_costs(mult, "full"):
            sl_wb_c = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], _sel_pan)
            for cid, ctype, sched_fn in challengers:
                sel_fn = make_schedule_selector(pool_cache, ind_lookups, sched_fn)
                nav, meta, _ = run_sim_window(
                    env, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_wb_c,
                    sel_off_fn=sel_fn, name=f"l1_{cid}_{cost_lbl}", record_trades=True,
                )
                m_18m = slice_metrics(nav, dates, WF_OOS_START, PRE_VAULT_END)
                m_24h1 = slice_metrics(nav, dates, "2024-01-02", "2024-06-28")
                m_24h2 = slice_metrics(nav, dates, "2024-07-01", "2024-12-31")
                m_25h1 = slice_metrics(nav, dates, "2025-01-02", PRE_VAULT_END)

                trades = meta.get("trades", [])
                if cid == "B0_baseline":
                    b0_keys_by_cost[cost_lbl] = {
                        (str(t.get("entry_date") or ""), str(t.get("code") or ""))
                        for t in trades if t.get("leg") == "offensive_stock" and str(t.get("entry_date") or "") >= WF_OOS_START
                    }
                tr_18m = summarize_offensive_trades(
                    trades, b0_trade_keys=b0_keys_by_cost[cost_lbl], min_entry_date=WF_OOS_START, max_entry_date=PRE_VAULT_END
                )
                oos_rows.append({
                    "cid": cid, "ctype": ctype, "cost_tier": cost_lbl,
                    "oos18m_ret": m_18m["cum_ret_pct"], "oos18m_dd": m_18m["max_dd_pct"],
                    "oos18m_cal": m_18m["calmar"], "oos18m_sh": m_18m["sharpe"],
                    "ret_24H1": m_24h1["cum_ret_pct"], "ret_24H2": m_24h2["cum_ret_pct"], "ret_25H1": m_25h1["cum_ret_pct"],
                    "pf_18m": tr_18m["pf_pnl"], "ex3_pf_18m": tr_18m["pf_ex_top3"],
                    "n_tr_18m": tr_18m["n_off_records"], "ov_18m": tr_18m["overlap_vs_b0_pct"],
                })

    _write_csv(oos_rows, REPORT_DIR / "ar48_modern3l_wf_oos.csv")

    # 独立 Reset-Cash Next-6M 验证（杜绝单一路径依赖）
    indep_rows: list[dict[str, Any]] = []
    for cost_lbl, mult in [("1x", 1.0), ("3x_full", 3.0)]:
        with scale_costs(mult, "full"):
            for cid, ctype, sched_fn in challengers:
                sel_fn = make_schedule_selector(pool_cache, ind_lookups, sched_fn)
                prod_f = 1.0
                hy_rets = {}
                for fcfg in ROLLING_WF_STEPS:
                    st, sd, ed = fcfg["step"], fcfg["oos_start"], fcfg["oos_end"]
                    sl_s = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if sd <= d <= ed], env["breadth_map"], env["by_date_pit"], _sel_pan)
                    nav_s, _, _ = run_sim_window(env, start_date=sd, end_date=ed, sl_wb=sl_s, sel_off_fn=sel_fn, name=f"ind_{cid}_{st}_{cost_lbl}")
                    ev_s = _eval_nav(nav_s)
                    hy_rets[st] = ev_s["cum_ret_pct"]
                    prod_f *= (1.0 + ev_s["cum_ret_pct"] / 100.0)
                indep_rows.append({
                    "cid": cid, "ctype": ctype, "cost_tier": cost_lbl,
                    "chained_18m_ret": round((prod_f - 1.0) * 100.0, 2),
                    **{f"indep_{k}": v for k, v in hy_rets.items()},
                })
    _write_csv(indep_rows, REPORT_DIR / "ar48_modern3l_indep_6m_chain.csv")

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
            f"| IndepChain:{ri['chained_18m_ret']:+6.2f}% | 3x Cal:{r3['oos18m_cal']:4.2f} | PF:{r1['pf_18m']:.2f} Ex3:{r1['ex3_pf_18m']:.2f}",
            flush=True,
        )

    # 4. 判定 Layer 1 准入门禁
    wf1, wf3, wfi1 = df1.loc["WF_Roll2Y_Forced"], df3.loc["WF_Roll2Y_Forced"], ind1.loc["WF_Roll2Y_Forced"]
    cont_wins = int(wf1["ret_24H1"] > b0_1["ret_24H1"]) + int(wf1["ret_24H2"] > b0_1["ret_24H2"]) + int(wf1["ret_25H1"] > b0_1["ret_25H1"])
    indep_wins = int(wfi1["indep_2024H1"] > b0_ind1["indep_2024H1"]) + int(wfi1["indep_2024H2"] > b0_ind1["indep_2024H2"]) + int(wfi1["indep_2025H1"] > b0_ind1["indep_2025H1"])

    l1_checks = {
        "wf_oos_1x_calmar_and_ret": bool((wf1["oos18m_cal"] > b0_1["oos18m_cal"]) and (wf1["oos18m_ret"] >= b0_1["oos18m_ret"]) and (wf1["oos18m_dd"] <= b0_1["oos18m_dd"] + 0.50)),
        "wf_oos_3x_calmar": bool(wf3["oos18m_cal"] > b0_3["oos18m_cal"]),
        "wf_oos_halfyear_wins": bool((cont_wins >= 2) and (indep_wins >= 2) and (wfi1["chained_18m_ret"] >= b0_ind1["chained_18m_ret"])),
        "wf_oos_trade_quality": bool((wf1["pf_18m"] >= b0_1["pf_18m"] - 0.05) and (wf1["ex3_pf_18m"] >= b0_1["ex3_pf_18m"])),
        "final_2y_fold_plateau_and_ic": bool(fold_gate_flags[FINAL_FREEZE_FOLD["step"]]),
    }
    gate1_pass = all(l1_checks.values())

    sig_payload: dict[str, Any] = {
        "frozen_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "protocol": "AR4.8_Modern_3Layer_Gate_20261201_2133",
        "modern_train_window": f"{MODERN_START} ~ {PRE_VAULT_END}",
        "vault_range": f"{VAULT_START} ~ {VAULT_TARGET_END}",
        "frozen_challenger_id": f"Modern_{frozen_spec.spec_id}",
        "frozen_vault_spec": asdict(frozen_spec),
        "rolling_wf_forced_schedule": {k: asdict(v) for k, v in wf_forced.items()},
        "rolling_wf_gated_schedule": {k: asdict(v) for k, v in wf_gated.items()},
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
            "b0_indep_1x": b0_ind1.to_dict(),
            "wf_forced_indep_1x": wfi1.to_dict(),
        },
        "already_unlocked": False,
    }
    sig_canonical = json.dumps(sig_payload["frozen_vault_spec"], sort_keys=True, ensure_ascii=False)
    sig_payload["signature_sha256"] = hashlib.sha256(sig_canonical.encode("utf-8")).hexdigest()
    LOCK_PATH.write_text(json.dumps(sig_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== [Layer 1 冻结签字完成] -> {LOCK_PATH} ===", flush=True)
    print(f"  Final 2Y 冻结挑战者 : {frozen_spec.spec_id} -> {asdict(frozen_spec)}", flush=True)
    print(f"  签名 SHA256         : {sig_payload['signature_sha256']}", flush=True)
    for ck, cv in l1_checks.items():
        print(f"    {ck:32s}: {'PASS' if cv else 'FAIL'}", flush=True)
    print(f"  Layer 1 总门禁      : {'PASS' if gate1_pass else 'FAIL (Layer 1 已淘汰，若仍需一次性核对黑箱闭环证据需显式确认)'}", flush=True)
    print(f"  Elapsed             : {time.time() - t0:.1f}s", flush=True)


def run_phase_layer2_vault_unlock(*, allow_if_gate1_fail: bool = False) -> None:
    """第二层：严格一次性开箱近期 17 个月绝对黑箱金库（2025-07-01 ~ 2026-12-01），严禁二次重跑或改参。"""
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
    frozen_spec = IndSpec(**raw_spec)
    b0_spec = IndSpec("B0_baseline", "none", 0.0)
    wf_forced_sched = {k: IndSpec(**v) for k, v in lock["rolling_wf_forced_schedule"].items()}

    print(f"=== [Layer 2: One-Shot Black-Box Vault Unlock] {VAULT_START} ~ {VAULT_TARGET_END} ===", flush=True)
    print(f"  Frozen Challenger : {frozen_cid} | {raw_spec}", flush=True)
    print(f"  Signature SHA256  : {sig_check}", flush=True)

    env = load_isolated_modern_env(MODERN_START, VAULT_CACHE_END)
    env = extend_vault_env_to_target(env, VAULT_TARGET_END)
    dates = env["dates"]
    vault_end_actual = dates[-1]

    ind_lookups = build_causal_industry_lookups(dates, env["reg_map"], env["pit_df"], MODERN_START, vault_end_actual)
    pool_cache = build_offensive_pool_cache(dates, env["reg_map"], env["by_date_pit"], env["cd_lookup"])
    _sel_pan = build_panic_whitebox_selector(env["pv_corr_lookup"])

    # 连续调度：2022~2023 B0 -> 2024H1/24H2/25H1 各自滚动定型 -> 2025-07-01~2026-12-01 唯一冻结签名 frozen_spec
    def _cont_sched(dt_s: str) -> IndSpec:
        if dt_s < "2024-01-02":
            return b0_spec
        if dt_s <= "2024-06-30":
            return wf_forced_sched["2024H1"]
        if dt_s <= "2024-12-31":
            return wf_forced_sched["2024H2"]
        if dt_s <= PRE_VAULT_END:
            return wf_forced_sched["2025H1"]
        return frozen_spec

    vault_results: list[dict[str, Any]] = []
    trade_swaps: list[dict[str, Any]] = []

    for cost_mode, cost_lbl, mult in [("full", "1x", 1.0), ("full", "3x_full", 3.0), ("slippage_only", "3x_slip", 3.0)]:
        print(f"\n--- [Vault Cost Tier: {cost_lbl}] ---", flush=True)
        with scale_costs(mult, cost_mode):
            sl_wb_full = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], _sel_pan)
            b0_sel = make_schedule_selector(pool_cache, ind_lookups, lambda _d: b0_spec)
            ch_cont_sel = make_schedule_selector(pool_cache, ind_lookups, _cont_sched)
            ch_reset_sel = make_schedule_selector(pool_cache, ind_lookups, lambda _d: frozen_spec)

            # (V1) 连续现代账户接续（2022-01-04 ~ 2026-12-01，于 2025-06-30 收盘基准切出 17M 金库）
            nav_b0_c, meta_b0_c, _ = run_sim_window(env, start_date=MODERN_START, end_date=vault_end_actual, sl_wb=sl_wb_full, sel_off_fn=b0_sel, name=f"v_cont_b0_{cost_lbl}", record_trades=True)
            nav_ch_c, meta_ch_c, _ = run_sim_window(env, start_date=MODERN_START, end_date=vault_end_actual, sl_wb=sl_wb_full, sel_off_fn=ch_cont_sel, name=f"v_cont_ch_{cost_lbl}", record_trades=True)

            # (V2) 独立 Reset-Cash 金库（2025-07-01 ~ 2026-12-01 与 2026-01-05 ~ 2026-12-01 各自 1.0 起步）
            sl_v17 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if VAULT_START <= d <= vault_end_actual], env["breadth_map"], env["by_date_pit"], _sel_pan)
            nav_b0_r17, meta_b0_r17, _ = run_sim_window(env, start_date=VAULT_START, end_date=vault_end_actual, sl_wb=sl_v17, sel_off_fn=b0_sel, name=f"v_r17_b0_{cost_lbl}", record_trades=True)
            nav_ch_r17, meta_ch_r17, _ = run_sim_window(env, start_date=VAULT_START, end_date=vault_end_actual, sl_wb=sl_v17, sel_off_fn=ch_reset_sel, name=f"v_r17_ch_{cost_lbl}", record_trades=True)

            sl_v26 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if SUB_2026_START <= d <= vault_end_actual], env["breadth_map"], env["by_date_pit"], _sel_pan)
            nav_b0_r26, _, _ = run_sim_window(env, start_date=SUB_2026_START, end_date=vault_end_actual, sl_wb=sl_v26, sel_off_fn=b0_sel, name=f"v_r26_b0_{cost_lbl}")
            nav_ch_r26, _, _ = run_sim_window(env, start_date=SUB_2026_START, end_date=vault_end_actual, sl_wb=sl_v26, sel_off_fn=ch_reset_sel, name=f"v_r26_ch_{cost_lbl}")

            b0_vkeys = {(str(t.get("entry_date") or ""), str(t.get("code") or "")) for t in meta_b0_c.get("trades", []) if t.get("leg") == "offensive_stock" and str(t.get("entry_date") or "") >= VAULT_START}
            b0_rkeys = {(str(t.get("entry_date") or ""), str(t.get("code") or "")) for t in meta_b0_r17.get("trades", []) if t.get("leg") == "offensive_stock"}

            for label, nav_obj, meta_obj, r17_nav, r26_nav, is_ch in [
                ("B0_baseline", nav_b0_c, meta_b0_c, nav_b0_r17, nav_b0_r26, False),
                (frozen_cid, nav_ch_c, meta_ch_c, nav_ch_r17, nav_ch_r26, True),
            ]:
                m_c17 = slice_metrics(nav_obj, dates, VAULT_START, vault_end_actual)
                m_c17_1126 = slice_metrics(nav_obj, dates, VAULT_START, VAULT_CACHE_END)
                m_c25h2 = slice_metrics(nav_obj, dates, VAULT_START, "2025-12-31")
                m_c26 = slice_metrics(nav_obj, dates, SUB_2026_START, vault_end_actual)
                m_r17 = _eval_nav(r17_nav)
                m_r26 = _eval_nav(r26_nav)
                tr_v = summarize_offensive_trades(meta_obj.get("trades", []), b0_trade_keys=b0_vkeys, min_entry_date=VAULT_START, max_entry_date=vault_end_actual)
                tr_r17 = summarize_offensive_trades((meta_ch_r17 if is_ch else meta_b0_r17).get("trades", []), b0_trade_keys=b0_rkeys)

                row = {
                    "strategy": label, "cost_tier": cost_lbl, "vault_end": vault_end_actual,
                    "cont_v17_ret": m_c17["cum_ret_pct"], "cont_v17_dd": m_c17["max_dd_pct"], "cont_v17_cal": m_c17["calmar"], "cont_v17_sh": m_c17["sharpe"],
                    "cont_v17_to_1126_ret": m_c17_1126["cum_ret_pct"], "cont_v17_to_1126_cal": m_c17_1126["calmar"],
                    "cont_25h2_ret": m_c25h2["cum_ret_pct"], "cont_25h2_dd": m_c25h2["max_dd_pct"],
                    "cont_26_ret": m_c26["cum_ret_pct"], "cont_26_dd": m_c26["max_dd_pct"], "cont_26_cal": m_c26["calmar"],
                    "reset_v17_ret": m_r17["cum_ret_pct"], "reset_v17_dd": m_r17["max_dd_pct"], "reset_v17_cal": m_r17["calmar"], "reset_v17_sh": m_r17["sharpe"],
                    "reset_26_ret": m_r26["cum_ret_pct"], "reset_26_dd": m_r26["max_dd_pct"], "reset_26_cal": m_r26["calmar"],
                    "v_n_tr": tr_v["n_off_records"], "v_pf": tr_v["pf_pnl"], "v_ex3_pf": tr_v["pf_ex_top3"],
                    "v_pnl": tr_v["total_pnl_yuan"], "v_ov_pct": tr_v["overlap_vs_b0_pct"],
                    "r17_pf": tr_r17["pf_pnl"], "r17_ex3_pf": tr_r17["pf_ex_top3"],
                }
                vault_results.append(row)
                print(
                    f"  {label:28s} | Cont17m:{m_c17['cum_ret_pct']:+6.2f}% DD:{m_c17['max_dd_pct']:5.2f}% Cal:{m_c17['calmar']:4.2f} "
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

    _write_csv(vault_results, REPORT_DIR / "ar48_modern3l_vault_results.csv")
    _write_csv(trade_swaps, REPORT_DIR / "ar48_modern3l_vault_swaps_1x.csv")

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
        "layer2_trade_quality_ex_top3": bool(
            (c1["v_pf"] >= b1["v_pf"] - 0.05) and (c1["v_ex3_pf"] >= b1["v_ex3_pf"])
            and (swap_add_pnl >= swap_drop_pnl)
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
        "swap_net_diff_yuan_1x": round(swap_add_pnl - swap_drop_pnl, 1),
        "vault_results": vault_results,
        "trade_swaps_1x": trade_swaps,
    }
    RECEIPT_PATH.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== [Layer 2 One-Shot Vault Verdict: {verdict}] ===", flush=True)
    for gk, gv in gates.items():
        print(f"  {gk:36s}: {'PASS' if gv else 'FAIL'}", flush=True)
    print(f"  Vault 1x swap net PnL diff (added - dropped): {swap_add_pnl - swap_drop_pnl:+.1f} 元", flush=True)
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
