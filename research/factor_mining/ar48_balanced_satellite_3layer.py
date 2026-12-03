# -*- coding: utf-8 -*-
"""AR4.8 平衡震荡期（balanced）补充个股卫星腿离线研究（三层现代研究门禁 + 5 相位去运气 + 10万整手）。

严格遵循 AiStock 量化研究铁律：
1. 工程红线：纯离线研究脚本，零改动 services/、api/、scripts/pipeline_scheduler.py 或任何实盘参数；
2. 完整物理单账户 AR4.8 底座（AllVol_18% + CleanDual α=0.60 + 冰点 30m 透明白盒 + A0_Orig_15mClose + 15只核心ETF），
   启动即校验 B0_baseline 与 scripts.ar45_calmar_deep_research.simulate_ar45_physical 逐日净值 max_diff < 1e-12；
3. 三层现代研究门禁：
   - Layer 1 (--phase layer1_wf_freeze, 2022-01-04 ~ 2025-06-30)：物理截断零加载 2025-07+ 黑箱；
     跑完 25 组平衡卫星腿 × 5 相位均值去运气 + Rolling 2Y -> Next 6M 滚动 + 1x/3x 成本 + 10万整手，冻结唯一冠军锁；
   - Layer 2 (--phase layer2_vault_unlock, 2025-07-01 ~ 2026-11-26)：严格按冻结锁一次性开箱黑箱金库（1x/3x_full/3x_slip + Lot10w + 5相位），
     并补跑 2020~2021 远古压力底线检验（仅查是否爆仓，绝不参与选参）；严禁看黑箱改参；
   - Layer 3 (Live Shadow)：仅双层全过时才建议挂入 /g3/strategy-health 模拟影子盘观察。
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
LOCK_PATH = REPORT_DIR / "ar48_balanced_sat_frozen_lock.json"
RECEIPT_PATH = REPORT_DIR / "ar48_balanced_sat_vault_receipt.json"

BJ_TZ = timezone(timedelta(hours=8))

MODERN_START = "2022-01-04"
PRE_VAULT_END = "2025-06-30"
WF_OOS_START = "2024-01-02"
VAULT_START = "2025-07-01"
VAULT_END = "2026-11-26"
SUB_2026_START = "2026-01-05"
STRESS_START = "2020-01-02"
STRESS_END = "2021-12-31"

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
class BalSatSpec:
    """平衡期个股卫星腿低自由度规则签名。"""

    spec_id: str
    family: str  # "baseline" | "s10" | "s8" | "s3" | "combo"
    sat_cap: float = 0.0
    max_slots: int = 2
    max_hold_days: int = 5
    hard_stop_pct: float = -0.06
    trail_arm_pct: float = 0.06
    trail_dd_pct: float = 0.035
    ma20_exit_bias: float | None = None  # 例如 -2.0 表示 ma20_bias_pct >= -2.0% 即回归 MA20 止盈
    min_signals: int = 1
    require_turn_up: bool = False  # 宽度或上证止跌右侧
    no_crash_filter: bool = False  # 剔除 ret60>80% 或 dd_from_high20<-30% 的崩盘妖股
    deep_bias: bool = False        # S10 更深乖离 <= -12%
    min_breadth_s8: float = 0.0    # S8/S3 可选最低大盘宽度门禁
    exit_on_offensive: bool = True


@dataclass
class BalPos:
    code: str
    name: str
    industry: str
    shares: float
    entry_px: float
    entry_date: str
    signal_date: str
    peak_close: float
    last_close: float
    leg_tag: str
    days_held: int = 0


def make_candidate_grid() -> list[BalSatSpec]:
    """构建事前锁定的 25 组低自由度平衡期卫星腿候选矩阵（B0 + S10x12 + S8x6 + S3x4 + Combox2）。"""
    return [
        BalSatSpec(spec_id="B0_baseline", family="baseline"),
        # --- 流派 1：替补 10 · 超跌急杀乖离反弹 (12 组) ---
        BalSatSpec("S10_raw_c25_h3_sl8", "s10", sat_cap=0.25, max_slots=2, max_hold_days=3, hard_stop_pct=-0.08, trail_arm_pct=0.0, trail_dd_pct=0.0, ma20_exit_bias=-2.0, min_signals=1),
        BalSatSpec("S10_p20_c25_h3_sl8", "s10", sat_cap=0.25, max_slots=2, max_hold_days=3, hard_stop_pct=-0.08, trail_arm_pct=0.0, trail_dd_pct=0.0, ma20_exit_bias=-2.0, min_signals=20),
        BalSatSpec("S10_p40_c25_h3_sl8", "s10", sat_cap=0.25, max_slots=2, max_hold_days=3, hard_stop_pct=-0.08, trail_arm_pct=0.0, trail_dd_pct=0.0, ma20_exit_bias=-2.0, min_signals=40),
        BalSatSpec("S10_p20_turn_c25_h3_sl8", "s10", sat_cap=0.25, max_slots=2, max_hold_days=3, hard_stop_pct=-0.08, trail_arm_pct=0.0, trail_dd_pct=0.0, ma20_exit_bias=-2.0, min_signals=20, require_turn_up=True),
        BalSatSpec("S10_p20_c30_h5_tr", "s10", sat_cap=0.30, max_slots=3, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, ma20_exit_bias=-2.0, min_signals=20),
        BalSatSpec("S10_p40_c30_h5_tr", "s10", sat_cap=0.30, max_slots=3, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, ma20_exit_bias=-2.0, min_signals=40),
        BalSatSpec("S10_p20_turn_c30_h5_tr", "s10", sat_cap=0.30, max_slots=3, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, ma20_exit_bias=-2.0, min_signals=20, require_turn_up=True),
        BalSatSpec("S10_p20_nocrash_c25_h5_tr", "s10", sat_cap=0.25, max_slots=2, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, ma20_exit_bias=-2.0, min_signals=20, no_crash_filter=True),
        BalSatSpec("S10_p40_turn_nocrash_c30_h5", "s10", sat_cap=0.30, max_slots=3, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, ma20_exit_bias=-2.0, min_signals=40, require_turn_up=True, no_crash_filter=True),
        BalSatSpec("S10_raw_c30_h5_tr", "s10", sat_cap=0.30, max_slots=3, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, ma20_exit_bias=-2.0, min_signals=1),
        BalSatSpec("S10_p20_c15_h5_tr", "s10", sat_cap=0.15, max_slots=2, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, ma20_exit_bias=-2.0, min_signals=20),
        BalSatSpec("S10_deep12_p15_c25_h5_tr", "s10", sat_cap=0.25, max_slots=2, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, ma20_exit_bias=-2.0, min_signals=15, deep_bias=True),
        # --- 流派 2：替补 8 · 中小盘缩量锁筹反转 (6 组) ---
        BalSatSpec("S8_c25_h5_sl6", "s8", sat_cap=0.25, max_slots=2, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035),
        BalSatSpec("S8_c25_h5_sl8", "s8", sat_cap=0.25, max_slots=2, max_hold_days=5, hard_stop_pct=-0.08, trail_arm_pct=0.0, trail_dd_pct=0.0),
        BalSatSpec("S8_c30_h5_sl6", "s8", sat_cap=0.30, max_slots=3, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035),
        BalSatSpec("S8_c25_h10_sl8", "s8", sat_cap=0.25, max_slots=2, max_hold_days=10, hard_stop_pct=-0.08, trail_arm_pct=0.08, trail_dd_pct=0.04),
        BalSatSpec("S8_b30_c25_h5_sl6", "s8", sat_cap=0.25, max_slots=2, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, min_breadth_s8=30.0),
        BalSatSpec("S8_b30_c30_h10_sl8", "s8", sat_cap=0.30, max_slots=3, max_hold_days=10, hard_stop_pct=-0.08, trail_arm_pct=0.08, trail_dd_pct=0.04, min_breadth_s8=30.0),
        # --- 流派 3：替补 3 · 低估值困境反转 (4 组) ---
        BalSatSpec("S3_c25_h10_sl8", "s3", sat_cap=0.25, max_slots=2, max_hold_days=10, hard_stop_pct=-0.08, trail_arm_pct=0.08, trail_dd_pct=0.04),
        BalSatSpec("S3_c30_h10_sl8", "s3", sat_cap=0.30, max_slots=3, max_hold_days=10, hard_stop_pct=-0.08, trail_arm_pct=0.08, trail_dd_pct=0.04),
        BalSatSpec("S3_c25_h15_sl8", "s3", sat_cap=0.25, max_slots=2, max_hold_days=15, hard_stop_pct=-0.08, trail_arm_pct=0.08, trail_dd_pct=0.04),
        BalSatSpec("S3_b30_c25_h10_sl8", "s3", sat_cap=0.25, max_slots=2, max_hold_days=10, hard_stop_pct=-0.08, trail_arm_pct=0.08, trail_dd_pct=0.04, min_breadth_s8=30.0),
        # --- 流派 4：双引擎组合（急杀脉冲打 S10 + 温和横盘打 S8）(2 组) ---
        BalSatSpec("COMBO_s10p25_s8_c25_h5", "combo", sat_cap=0.25, max_slots=2, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, ma20_exit_bias=-2.0, min_signals=25),
        BalSatSpec("COMBO_s10p25_s8b32_c30_h5", "combo", sat_cap=0.30, max_slots=3, max_hold_days=5, hard_stop_pct=-0.06, trail_arm_pct=0.06, trail_dd_pct=0.035, ma20_exit_bias=-2.0, min_signals=25, min_breadth_s8=32.0),
    ]


def _write_csv(rows: list[dict[str, Any]], path: Path, cols: list[str] | None = None) -> None:
    if not rows:
        path.write_text("", encoding="utf-8-sig")
        return
    fieldnames = cols or list(rows[0].keys())
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def build_balanced_signal_cache(env: dict[str, Any], min_date: str, max_date: str) -> dict[str, Any]:
    """严格因果地为 [min_date, max_date] 的 balanced 日预计算 S10 / S8 / S3 候选列表、信号家数与 ma20_bias 映射。"""
    t0 = time.time()
    dates = [d for d in env["dates"] if min_date <= d <= max_date]
    reg_map = env["reg_map"]
    by_date_pit = env["by_date_pit"]

    # 读取严格截断在 [min_date, max_date] 的因果辅助因子列
    fp = pd.read_parquet(
        CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet",
        columns=[
            "code",
            "trade_date",
            "amt_ratio_5_20",
            "corr_pv_5d",
            "intra_minus_on_20d",
            "amt_cv_20d",
            "pit_ep_ann",
            "pit_np_qoq",
            "min_lot_yuan",
            "dd_from_high20_pct",
        ],
    )
    fp["trade_date"] = fp["trade_date"].astype(str).str[:10]
    fp = fp[(fp["trade_date"] >= min_date) & (fp["trade_date"] <= max_date)].copy()
    fp["code"] = fp["code"].astype(str)
    fp_by_dt = {dt: g for dt, g in fp.groupby("trade_date", sort=False)}

    # 提取上证指数日收盘（用于右侧企稳判断）
    day_df = env["day_df"]
    idx_close_map: dict[str, float] = {}
    if "idx_close" in day_df.columns:
        idx_close_map = dict(zip(day_df["trade_date"].astype(str).str[:10], pd.to_numeric(day_df["idx_close"], errors="coerce").fillna(0.0)))

    # 每日全市场 ma20_bias 速查（仅保留有需要判断 ma20_bias 止盈的日期）
    ma20_bias_lookup: dict[tuple[str, str], float] = {}

    s10_std: dict[str, tuple[list[dict[str, Any]], int]] = {}
    s10_nocrash: dict[str, tuple[list[dict[str, Any]], int]] = {}
    s10_deep: dict[str, tuple[list[dict[str, Any]], int]] = {}
    s8_cache: dict[str, tuple[list[dict[str, Any]], int]] = {}
    s3_cache: dict[str, tuple[list[dict[str, Any]], int]] = {}
    turn_up_map: dict[str, bool] = {}

    breadth_map = env["breadth_map"]
    bal_days = 0
    for idx_d, dt in enumerate(dates):
        # 计算右侧企稳标志（宽度不降 或 指数收涨）
        if idx_d > 0:
            prev_d = dates[idx_d - 1]
            b_now = float(breadth_map.get(dt, 0.0))
            b_prev = float(breadth_map.get(prev_d, 0.0))
            ic_now = float(idx_close_map.get(dt, 0.0))
            ic_prev = float(idx_close_map.get(prev_d, 0.0))
            turn_up_map[dt] = bool((b_now >= b_prev) or (ic_now > 0 and ic_prev > 0 and ic_now >= ic_prev))
        else:
            turn_up_map[dt] = False

        pit = by_date_pit.get(dt)
        if pit is None or pit.empty:
            continue

        # 维护 ma20_bias_lookup（所有非进攻/平衡态附近日期都记录，用于次日退出检查）
        if "ma20_bias_pct" in pit.columns:
            for c_val, b_val in zip(pit["code"].astype(str), pd.to_numeric(pit["ma20_bias_pct"], errors="coerce")):
                if pd.notna(b_val):
                    ma20_bias_lookup[(c_val, dt)] = float(b_val)

        if reg_map.get(dt) != "balanced":
            continue
        bal_days += 1

        f_sub = fp_by_dt.get(dt)
        if f_sub is None or f_sub.empty:
            continue

        base_cols = [
            c
            for c in [
                "code",
                "name",
                "industry",
                "close",
                "amt_20d_yi",
                "net_profit",
                "roe_pct",
                "has_earnings_mine",
                "ma20_bias_pct",
                "ret_1d_pct",
                "ret_5d_pct",
                "ret_20d_pct",
                "ret_60d_pct",
                "vol_20d_pct",
                "net_profit_qoq_pct",
                "dd_from_high20_pct",
            ]
            if c in pit.columns
        ]
        df = pit[base_cols].merge(
            f_sub[["code", "amt_ratio_5_20", "corr_pv_5d", "intra_minus_on_20d", "amt_cv_20d", "pit_ep_ann", "pit_np_qoq", "min_lot_yuan"]],
            on="code",
            how="inner",
        )
        # 统一实盘硬安全底线：流动性 >= 1亿 + 非业绩雷 + 盈利为正
        liq = df[
            (df["amt_20d_yi"].fillna(0.0) >= 1.0)
            & (~df["has_earnings_mine"].fillna(False).astype(bool))
            & (df["net_profit"].fillna(0.0) > 0.0)
        ].copy()
        if liq.empty:
            continue

        def _pack(sub_df: pd.DataFrame, score: pd.Series, top_n: int = 16) -> list[dict[str, Any]]:
            if sub_df.empty:
                return []
            tmp = sub_df.copy()
            tmp["_sc"] = score.values
            tmp = tmp.sort_values("_sc", ascending=False).head(top_n)
            return [
                {
                    "code": str(r["code"]),
                    "name": str(r.get("name") or r["code"]),
                    "ind": str(r.get("industry") or ""),
                    "min_lot_yuan": float(r.get("min_lot_yuan") or 0.0),
                }
                for _, r in tmp.iterrows()
            ]

        # 1) S10 标准（对齐 strategy_health_monitor.py 替补 10）
        m_s10 = (
            (liq["ma20_bias_pct"].fillna(999.0) <= -10.0)
            & (liq["ret_5d_pct"].fillna(999.0) <= -7.0)
            & (liq["amt_ratio_5_20"].fillna(999.0) <= 1.05)
            & (liq["ret_1d_pct"].fillna(-999.0) >= -5.0)
        )
        sub10 = liq.loc[m_s10]
        if not sub10.empty:
            sc10 = (
                0.50 * (-sub10["ma20_bias_pct"]).rank(pct=True)
                + 0.30 * (-sub10["amt_ratio_5_20"]).rank(pct=True)
                + 0.20 * sub10["roe_pct"].rank(pct=True).fillna(0.5)
            )
            s10_std[dt] = (_pack(sub10, sc10, 16), int(len(sub10)))

            # 1b) S10 防妖股崩盘变体
            m_nc = (sub10["ret_60d_pct"].fillna(0.0) <= 80.0) & (sub10["dd_from_high20_pct"].fillna(0.0) >= -30.0)
            sub10_nc = sub10.loc[m_nc]
            if not sub10_nc.empty:
                sc10_nc = (
                    0.50 * (-sub10_nc["ma20_bias_pct"]).rank(pct=True)
                    + 0.30 * (-sub10_nc["amt_ratio_5_20"]).rank(pct=True)
                    + 0.20 * sub10_nc["roe_pct"].rank(pct=True).fillna(0.5)
                )
                s10_nocrash[dt] = (_pack(sub10_nc, sc10_nc, 16), int(len(sub10_nc)))

            # 1c) S10 更深乖离 (<= -12%)
            sub10_dp = sub10[sub10["ma20_bias_pct"] <= -12.0]
            if not sub10_dp.empty:
                sc10_dp = (
                    0.50 * (-sub10_dp["ma20_bias_pct"]).rank(pct=True)
                    + 0.30 * (-sub10_dp["amt_ratio_5_20"]).rank(pct=True)
                    + 0.20 * sub10_dp["roe_pct"].rank(pct=True).fillna(0.5)
                )
                s10_deep[dt] = (_pack(sub10_dp, sc10_dp, 16), int(len(sub10_dp)))

        # 2) S8 缩量锁筹反转（对齐 strategy_health_monitor.py 替补 8）
        cv_cut = float(liq["amt_cv_20d"].quantile(0.65)) if liq["amt_cv_20d"].notna().sum() >= 10 else 999.0
        m_s8 = (liq["amt_cv_20d"].fillna(999.0) <= cv_cut) & (liq["ret_20d_pct"].between(-18.0, 10.0))
        sub8 = liq.loc[m_s8]
        if not sub8.empty:
            sc8 = (
                0.40 * (-sub8["intra_minus_on_20d"].fillna(0.0)).rank(pct=True)
                + 0.35 * (-sub8["corr_pv_5d"].fillna(0.0)).rank(pct=True)
                + 0.25 * (-sub8["vol_20d_pct"].fillna(sub8["vol_20d_pct"].median())).rank(pct=True)
            )
            s8_cache[dt] = (_pack(sub8, sc8, 16), int(len(sub8)))

        # 3) S3 低估值困境反转（对齐 strategy_health_monitor.py 替补 3）
        ep_ok = liq["pit_ep_ann"].notna() & (liq["pit_ep_ann"] > 0.0)
        if ep_ok.sum() >= 10:
            ep_cut = float(liq.loc[ep_ok, "pit_ep_ann"].quantile(0.65))  # 高 E/P = 低 PE 前 35%
            qoq_s = liq["pit_np_qoq"].fillna(liq["net_profit_qoq_pct"] if "net_profit_qoq_pct" in liq.columns else -999.0)
            m_s3 = (
                ep_ok
                & (liq["pit_ep_ann"] >= ep_cut)
                & (qoq_s > 0.0)
                & (liq["ret_60d_pct"].fillna(999.0) <= 10.0)
                & (liq["ret_5d_pct"].fillna(-999.0) >= -6.0)
            )
            sub3 = liq.loc[m_s3]
            if not sub3.empty:
                qoq_sub = qoq_s.loc[m_s3]
                sc3 = (
                    0.40 * sub3["pit_ep_ann"].rank(pct=True)
                    + 0.35 * qoq_sub.rank(pct=True)
                    + 0.25 * (-sub3["vol_20d_pct"].fillna(sub3["vol_20d_pct"].median())).rank(pct=True)
                )
                s3_cache[dt] = (_pack(sub3, sc3, 16), int(len(sub3)))

    print(
        f"[BalSignalCache] {min_date}~{max_date}: bal_days={bal_days}, "
        f"s10_days={len(s10_std)}, s8_days={len(s8_cache)}, s3_days={len(s3_cache)} ({time.time() - t0:.1f}s)",
        flush=True,
    )
    return {
        "s10_std": s10_std,
        "s10_nocrash": s10_nocrash,
        "s10_deep": s10_deep,
        "s8": s8_cache,
        "s3": s3_cache,
        "turn_up": turn_up_map,
        "ma20_bias_lookup": ma20_bias_lookup,
    }


def simulate_ar48_balanced_sat(
    env: dict[str, Any],
    bal_cache: dict[str, Any],
    *,
    start_date: str,
    end_date: str,
    sl_wb: dict[str, Any],
    spec: BalSatSpec,
    rebal_every: int = 5,
    anchor_phase: int = 0,
    lot_mode: bool = False,
    capital_yuan: float = 100_000.0,
    min_rebal_gap_yuan: float = 1800.0,
    spec_schedule_fn: Callable[[str], BalSatSpec] | None = None,
) -> tuple[pd.Series, dict[str, Any]]:
    """完整物理单账户 AR4.8 + 平衡期个股卫星腿仿真引擎。

    当 spec.family == 'baseline' 且 anchor_phase == 0 且 lot_mode == False 时，
    逐日净值与 scripts.ar45_calmar_deep_research.simulate_ar45_physical 精确一致 (max_diff < 1e-12)。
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
    ma20 = piv_c.rolling(20).mean()
    above_ma20 = piv_c > ma20
    vol20 = piv_c.pct_change(fill_method=None).rolling(20).std() * np.sqrt(242.0)
    risk_adj_mom = ret20 / (vol20 + 0.05)

    all_etfs = list(piv_c.columns)
    non_cn_broad = [c for c in all_etfs if code_to_class.get(c) != "cn_broad"]
    cn_broad_codes = [c for c in all_etfs if code_to_class.get(c) == "cn_broad"]
    hk_codes = {"513180.SH", "513050.SH"}
    bond_codes = {SAFE_BOND_CODE, "511090.SH"}

    s10_std = bal_cache["s10_std"]
    s10_nc = bal_cache["s10_nocrash"]
    s10_dp = bal_cache["s10_deep"]
    s8_c = bal_cache["s8"]
    s3_c = bal_cache["s3"]
    turn_up_map = bal_cache["turn_up"]
    ma20_bias_lookup = bal_cache["ma20_bias_lookup"]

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

    def _select_bal_candidates(dt: str, active_spec: BalSatSpec) -> tuple[list[dict[str, Any]], str]:
        if active_spec.family == "baseline" or active_spec.sat_cap <= 0.0:
            return [], ""
        b_now = float(breadth_map.get(dt, 0.0))
        if active_spec.family == "s10":
            if active_spec.require_turn_up and not turn_up_map.get(dt, False):
                return [], ""
            src = s10_dp if active_spec.deep_bias else (s10_nc if active_spec.no_crash_filter else s10_std)
            cands, cnt = src.get(dt, ([], 0))
            if cnt < active_spec.min_signals:
                return [], ""
            return cands, "s10"
        if active_spec.family == "s8":
            if b_now < active_spec.min_breadth_s8:
                return [], ""
            cands, cnt = s8_c.get(dt, ([], 0))
            return (cands, "s8") if cnt > 0 else ([], "")
        if active_spec.family == "s3":
            if b_now < active_spec.min_breadth_s8:
                return [], ""
            cands, cnt = s3_c.get(dt, ([], 0))
            return (cands, "s3") if cnt > 0 else ([], "")
        if active_spec.family == "combo":
            cands10, cnt10 = s10_std.get(dt, ([], 0))
            if cnt10 >= active_spec.min_signals and cands10:
                return cands10, "s10"
            if b_now >= active_spec.min_breadth_s8:
                cands8, cnt8 = s8_c.get(dt, ([], 0))
                if cnt8 > 0:
                    return cands8, "s8"
            return [], ""
        return [], ""

    cash = 1.0
    stock_pos: dict[str, StockPos] = {}
    bal_pos: dict[str, BalPos] = {}
    etf_shares: dict[str, float] = {}
    pending_stock_buys: list[dict[str, Any]] = []
    pending_bal_buys: list[dict[str, Any]] = []
    pending_bal_tag: str = ""
    etf_target_norm: dict[str, float] = {}

    days_since_rebal = rebal_every
    panic_ab_val = 0.0
    panic_cooldown_rem = 0
    panic_ab_triggers = 0
    stock_trades = 0
    bal_trades = 0
    bal_closed_rets: list[float] = []
    bal_exit_counts: dict[str, int] = {}
    bal_days_in_pos = 0
    bal_regime_days = 0
    bal_daily_rets: list[float] = []
    etf_order_count = 0
    nav_list: list[float] = [1.0]

    max_slots = 4
    hard_stop_pct = -0.10
    base_trail_pct = 0.10
    max_hold_days = 60

    def _sell_etfs_for_cash(dt: str, target_cash: float) -> None:
        nonlocal cash, etf_order_count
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
            gross_amt = sell_sh * e_op
            etf_shares[ec] -= sell_sh
            cash += gross_amt * (1.0 - etf_cost)
            etf_order_count += 1
            if etf_shares[ec] <= 1e-12:
                del etf_shares[ec]

    for i in range(1, len(dates)):
        prev_dt = dates[i - 1]
        dt = dates[i]
        reg_prev = reg_map.get(prev_dt, "balanced")
        sig_prev = sig_map.get(prev_dt, {})
        active_spec = spec_schedule_fn(prev_dt) if spec_schedule_fn is not None else spec

        # A. 除权除息（同步覆盖进攻仓与平衡卫星仓）
        for pos_dict in (stock_pos, bal_pos):
            for code, pos in pos_dict.items():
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

        # B. 评估 ETF 目标权重（严格保留 5 日轮动锁，零改动）
        days_since_rebal += 1
        need_etf_eval = (days_since_rebal >= rebal_every) or (not etf_target_norm)
        if reg_changed:
            need_etf_eval = True
        if need_etf_eval:
            etf_target_norm = _pick_etf_weighted(prev_dt, reg_prev, sig_prev)
            if anchor_phase > 0 and (i == 1 or reg_changed):
                days_since_rebal = anchor_phase
            else:
                days_since_rebal = 0

        # C1a. 进攻股票退出（原版 AR4.8 逻辑，零改动）
        dyn_stock_cap = etf3._cap_ar45(prev_dt, reg_prev, sig_prev)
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

        # C1b. 平衡卫星腿退出（独立账本，严格 T+1、跌停顺延）
        pab_ev = sl_wb_w.get(dt)
        pab_entering_today = bool(pab_ev is not None and pab_ev.get("is_entry") and panic_ab_val <= 1e-9 and (not is_off_prev))
        if bal_pos:
            to_sell_bal: list[tuple[str, str]] = []
            for code, bpos in bal_pos.items():
                px_t = px_lookup.get((code, dt))
                if px_t is None:
                    continue
                op, _hi, _lo, _cl, prev_cl = px_t
                if op <= 0 or (prev_cl > 0 and op <= prev_cl * 0.905):
                    continue
                ret_prev = (bpos.last_close / bpos.entry_px) - 1.0
                peak_gain = (bpos.peak_close / bpos.entry_px) - 1.0
                dd_peak = (bpos.last_close / bpos.peak_close) - 1.0
                prev_bias = ma20_bias_lookup.get((code, prev_dt))
                b_reason = ""
                if reg_prev in ("defensive", "extreme_panic"):
                    b_reason = "regime_def_exit"
                elif pab_entering_today:
                    b_reason = "yield_to_panic"
                elif is_off_prev and active_spec.exit_on_offensive:
                    b_reason = "yield_to_offensive"
                elif ret_prev <= active_spec.hard_stop_pct:
                    b_reason = "hard_stop"
                elif active_spec.trail_arm_pct > 0.0 and peak_gain >= active_spec.trail_arm_pct and dd_peak <= -active_spec.trail_dd_pct:
                    b_reason = "trail_stop"
                elif (
                    active_spec.ma20_exit_bias is not None
                    and bpos.leg_tag == "s10"
                    and prev_bias is not None
                    and prev_bias >= active_spec.ma20_exit_bias
                ):
                    b_reason = "ma20_reversion_tp"
                elif bpos.days_held >= active_spec.max_hold_days:
                    b_reason = "time_stop"
                if b_reason:
                    to_sell_bal.append((code, b_reason))

            for code, b_reason in to_sell_bal:
                bpos = bal_pos.pop(code)
                op = px_lookup[(code, dt)][0]
                proceeds = bpos.shares * op * (1.0 - sell_cost)
                cash += proceeds
                net_r = (op * (1.0 - sell_cost)) / (bpos.entry_px / (1.0 - buy_cost)) - 1.0
                bal_closed_rets.append(net_r)
                bal_exit_counts[b_reason] = bal_exit_counts.get(b_reason, 0) + 1

        cur_stock_val_open = sum(
            pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
            for c, pos in stock_pos.items()
        )
        cur_bal_val_open = sum(
            pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
            for c, pos in bal_pos.items()
        )
        cur_etf_val_open = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        total_eq_open = cash + cur_stock_val_open + cur_bal_val_open + cur_etf_val_open + panic_ab_val

        # B2. 冰点 30m 半仓资金划转（最高优先级）
        if pab_entering_today:
            target_pab = total_eq_open * 0.50
            _sell_etfs_for_cash(dt, target_pab)
            alloc_pab = min(target_pab, cash)
            if alloc_pab > 1e-6:
                cash -= alloc_pab
                panic_ab_val = alloc_pab
                panic_ab_triggers += 1
                panic_cooldown_rem = 6

        # C2a. 进攻个股开仓（原版 AR4.8 逻辑）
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
                _sell_etfs_for_cash(dt, target_notional)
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

        # C2b. 平衡期卫星腿开仓（仅 balanced + 无活跃冰点 + 无冰点 i+6 冷却锁）
        if (
            pending_bal_buys
            and reg_prev == "balanced"
            and active_spec.family != "baseline"
            and active_spec.sat_cap > 0.0
            and panic_ab_val <= 1e-9
            and panic_cooldown_rem <= 0
        ):
            b_slot_w = active_spec.sat_cap / max(1, active_spec.max_slots)
            for cand in pending_bal_buys:
                code = cand["code"]
                if code in bal_pos or code in stock_pos or len(bal_pos) >= active_spec.max_slots:
                    continue
                if cand["ind"] and any(p.industry == cand["ind"] for p in bal_pos.values()):
                    continue
                px_t = px_lookup.get((code, dt))
                if px_t is None:
                    continue
                op, _hi, _lo, _cl, prev_cl = px_t
                if op <= 0 or (prev_cl > 0 and op >= prev_cl * 1.095):
                    continue
                cur_bal_val_now = sum(
                    pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
                    for c, pos in bal_pos.items()
                )
                # 若进攻老仓尚在，扣减已占个股权重，绝不突破 sat_cap 总风险预算
                rem_budget = max(0.0, total_eq_open * active_spec.sat_cap - cur_bal_val_now - cur_stock_val_open)
                target_notional = min(total_eq_open * b_slot_w, rem_budget)
                if target_notional <= 1e-4:
                    break
                if lot_mode:
                    lot_sh = 100.0 / capital_yuan
                    lot_cost = lot_sh * op
                    if lot_cost > target_notional * 1.15:
                        continue
                    n_lots = max(1, int(target_notional / lot_cost))
                    desired_spend = n_lots * lot_cost
                    if desired_spend > rem_budget * 1.15:
                        continue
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
                        continue

                shares = (spend * (1.0 - buy_cost)) / op
                cash -= spend
                bal_pos[code] = BalPos(
                    code=code,
                    name=cand["name"],
                    industry=cand["ind"] or "未分类",
                    shares=shares,
                    entry_px=op,
                    entry_date=dt,
                    signal_date=prev_dt,
                    peak_close=op,
                    last_close=op,
                    leg_tag=pending_bal_tag,
                )
                bal_trades += 1
        pending_bal_buys = []
        pending_bal_tag = ""

        # C3. ETF 配置（剩余非个股资金全额投入现役 AllVol_18% 逆波 ETF）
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
                    gross_amt = sell_sh * e_op
                    etf_shares[ec] -= sell_sh
                    cash += gross_amt * (1.0 - etf_cost)
                    etf_order_count += 1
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
                    etf_order_count += 1

        # D. 收盘市值与冰点净值推进
        if panic_ab_val > 1e-9 and pab_ev is not None:
            panic_ab_val *= (1.0 + float(pab_ev.get("daily_ret", 0.0)))
            if pab_ev.get("is_exit"):
                cash += panic_ab_val
                panic_ab_val = 0.0
        elif panic_ab_val > 1e-9:
            cash += panic_ab_val
            panic_ab_val = 0.0

        if panic_ab_val <= 1e-9 and panic_cooldown_rem > 0:
            panic_cooldown_rem -= 1

        s_val_close = 0.0
        for code, pos in stock_pos.items():
            px_t = px_lookup.get((code, dt))
            if px_t is not None and px_t[3] > 0:
                pos.last_close = px_t[3]
                if pos.last_close > pos.peak_close:
                    pos.peak_close = pos.last_close
            pos.days_held += 1
            s_val_close += pos.shares * pos.last_close

        b_val_close = 0.0
        for code, bpos in bal_pos.items():
            px_t = px_lookup.get((code, dt))
            if px_t is not None and px_t[3] > 0:
                bpos.last_close = px_t[3]
                if bpos.last_close > bpos.peak_close:
                    bpos.peak_close = bpos.last_close
            bpos.days_held += 1
            b_val_close += bpos.shares * bpos.last_close

        if bal_pos:
            bal_days_in_pos += 1

        e_val_close = sum(sh * _etf_close(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        total_eq_close = cash + s_val_close + b_val_close + e_val_close + panic_ab_val
        nav_list.append(total_eq_close)

        if reg_prev == "balanced":
            bal_regime_days += 1
            bal_daily_rets.append(total_eq_close / max(1e-9, nav_list[-2]) - 1.0)

        # E. T日收盘选股（Strict T -> T+1）
        today_reg = reg_map.get(dt, "balanced")
        today_cap = etf3._cap_ar45(dt, today_reg, sig_map.get(dt, {}))
        if today_reg in ("offensive", "extreme_offensive") and today_cap > 0:
            cands = off_cands_cache.get(dt)
            if cands:
                pending_stock_buys = cands
        elif today_reg == "balanced" and active_spec.family != "baseline" and panic_ab_val <= 1e-9 and panic_cooldown_rem <= 0:
            next_spec = spec_schedule_fn(dt) if spec_schedule_fn is not None else spec
            bcands, btag = _select_bal_candidates(dt, next_spec)
            if bcands:
                pending_bal_buys = bcands
                pending_bal_tag = btag

    nav = pd.Series(nav_list, index=dates, dtype=float)
    bal_comp = 1.0
    for r in bal_daily_rets:
        bal_comp *= (1.0 + r)

    wins = [r for r in bal_closed_rets if r > 0]
    losses = [-r for r in bal_closed_rets if r < 0]
    pf = (sum(wins) / sum(losses)) if losses else (99.0 if wins else 0.0)
    win_rate = (len(wins) / len(bal_closed_rets) * 100.0) if bal_closed_rets else 0.0
    avg_ret = (float(np.mean(bal_closed_rets)) * 100.0) if bal_closed_rets else 0.0

    meta = {
        "spec_id": spec.spec_id,
        "family": spec.family,
        "stock_trades": stock_trades,
        "panic_ab_triggers": panic_ab_triggers,
        "bal_trades": bal_trades,
        "bal_closed": len(bal_closed_rets),
        "bal_win_rate_pct": round(win_rate, 1),
        "bal_avg_ret_pct": round(avg_ret, 2),
        "bal_pf": round(pf, 2),
        "bal_days_in_pos": bal_days_in_pos,
        "bal_regime_days": bal_regime_days,
        "bal_leg_comp_ret_pct": round((bal_comp - 1.0) * 100.0, 2),
        "etf_order_count": etf_order_count,
        "bal_exit_counts": bal_exit_counts,
    }
    return nav, meta


def verify_baseline_equivalence(env: dict[str, Any], bal_cache: dict[str, Any], sl_wb: dict[str, Any]) -> None:
    dates = env["dates"]
    sel_off = etf3.build_ar48_offensive_selector(env["cd_lookup"])
    nav_ref, meta_ref = simulate_ar45_physical(
        env["day_df"],
        env["sig_map"],
        env["by_date_pit"],
        env["px_lookup"],
        env["div_lookup"],
        env["piv_o"],
        env["piv_c"],
        env["code_to_class"],
        name="ref_b0",
        stock_cap_fn=etf3._cap_ar45,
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
    b0 = BalSatSpec("B0_baseline", "baseline")
    nav_new, meta_new = simulate_ar48_balanced_sat(env, bal_cache, start_date=dates[0], end_date=dates[-1], sl_wb=sl_wb, spec=b0)
    diff = float(np.max(np.abs(nav_ref.to_numpy() - nav_new.to_numpy())))
    assert diff < 1e-12, f"Equivalence mismatch! max_diff={diff}"
    assert meta_ref["stock_trades"] == meta_new["stock_trades"]
    assert meta_ref["panic_ab_triggers"] == meta_new["panic_ab_triggers"]
    print(f"[Equivalence PASS] {dates[0]}~{dates[-1]}: max_diff={diff:.2e}, stock_trades={meta_new['stock_trades']}, panic={meta_new['panic_ab_triggers']}", flush=True)


def run_phase_layer1() -> None:
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"=== [Layer 1: Modern Rolling 2Y + 5-Phase] {MODERN_START} ~ {PRE_VAULT_END}（黑箱 {VAULT_START}+ 零加载）===", flush=True)

    env = etf3.load_isolated_modern_env(MODERN_START, PRE_VAULT_END, include_commodity=True, use_layer1_cache=True)
    dates = env["dates"]
    assert min(dates) >= MODERN_START and max(dates) <= PRE_VAULT_END
    bal_cache = build_balanced_signal_cache(env, MODERN_START, PRE_VAULT_END)

    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])
    sl_wb_pre = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
    verify_baseline_equivalence(env, bal_cache, sl_wb_pre)

    specs = make_candidate_grid()
    spec_by_id = {s.spec_id: s for s in specs}
    b0_spec = spec_by_id["B0_baseline"]

    # 1. 全 25 组 × 5 相位均值总览 (3.5Y & 18m OOS, 1x / 3x_full / Lot10w)
    print("\n[Step 1.1] 25 组平衡期卫星腿 × 5 锚点相位去运气横向诊断 (2022-01 ~ 2025-06)...", flush=True)
    l1_summary_rows: list[dict[str, Any]] = []
    # 预先缓存 1x 和 3x 的 sl_wb
    with etf3.scale_costs(1.0, "full"):
        sl_1x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
        sl_18m_1x = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if d >= WF_OOS_START], env["breadth_map"], env["by_date_pit"], sel_pan)
    with etf3.scale_costs(3.0, "full"):
        sl_3x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)

    b0_phase_35y: list[float] = []
    b0_phase_18m: list[float] = []

    for sp in specs:
        r35_1x, dd35_1x, cal35_1x, sh35_1x = [], [], [], []
        r18_1x, cal18_1x = [], []
        cal35_3x = []
        bal_leg_rets = []
        meta0: dict[str, Any] = {}

        with etf3.scale_costs(1.0, "full"):
            for ph in range(5):
                nav, meta = simulate_ar48_balanced_sat(env, bal_cache, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_1x, spec=sp, anchor_phase=ph)
                ev = _eval_nav(nav)
                ev18 = etf3.slice_metrics(nav, dates, WF_OOS_START, PRE_VAULT_END)
                r35_1x.append(ev["cum_ret_pct"])
                dd35_1x.append(ev["max_dd_pct"])
                cal35_1x.append(ev["calmar"])
                sh35_1x.append(ev["sharpe"])
                r18_1x.append(ev18["cum_ret_pct"])
                cal18_1x.append(ev18["calmar"])
                bal_leg_rets.append(meta["bal_leg_comp_ret_pct"])
                if ph == 0:
                    meta0 = meta

            nav_lot, meta_lot = simulate_ar48_balanced_sat(
                env, bal_cache, start_date=WF_OOS_START, end_date=PRE_VAULT_END, sl_wb=sl_18m_1x, spec=sp,
                anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
            )
            ev_lot = _eval_nav(nav_lot)

        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = simulate_ar48_balanced_sat(env, bal_cache, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_3x, spec=sp, anchor_phase=ph)
                cal35_3x.append(_eval_nav(nav3)["calmar"])

        if sp.family == "baseline":
            b0_phase_35y = list(r35_1x)
            b0_phase_18m = list(r18_1x)

        win35 = sum(1 for a, b in zip(r35_1x, b0_phase_35y) if a > b + 1e-6)
        win18 = sum(1 for a, b in zip(r18_1x, b0_phase_18m) if a > b + 1e-6)

        row = {
            "spec_id": sp.spec_id,
            "family": sp.family,
            "sat_cap_pct": int(round(sp.sat_cap * 100)),
            "slots": sp.max_slots,
            "hold_d": sp.max_hold_days,
            "ret35_mean": round(float(np.mean(r35_1x)), 2),
            "ret35_p0": round(r35_1x[0], 2),
            "dd35_mean": round(float(np.mean(dd35_1x)), 2),
            "cal35_mean": round(float(np.mean(cal35_1x)), 3),
            "cal35_3x_mean": round(float(np.mean(cal35_3x)), 3),
            "sh35_mean": round(float(np.mean(sh35_1x)), 3),
            "win_ph_35y": win35,
            "ret18_mean": round(float(np.mean(r18_1x)), 2),
            "cal18_mean": round(float(np.mean(cal18_1x)), 3),
            "win_ph_18m": win18,
            "lot18_ret": ev_lot["cum_ret_pct"],
            "lot18_cal": ev_lot["calmar"],
            "bal_leg_ret_mean": round(float(np.mean(bal_leg_rets)), 2),
            "bal_trades": meta0.get("bal_trades", 0),
            "bal_win_rate": meta0.get("bal_win_rate_pct", 0.0),
            "bal_avg_ret": meta0.get("bal_avg_ret_pct", 0.0),
            "bal_pf": meta0.get("bal_pf", 0.0),
            "bal_days_in_pos": meta0.get("bal_days_in_pos", 0),
            "etf_orders_lot18": meta_lot.get("etf_order_count", 0),
        }
        l1_summary_rows.append(row)
        print(
            f"  {sp.spec_id:29s} | 3.5Y:{row['ret35_mean']:+6.2f}% DD:{row['dd35_mean']:5.2f}% Cal:{row['cal35_mean']:.3f} "
            f"3xCal:{row['cal35_3x_mean']:.3f} ({win35}/5) | 18m:{row['ret18_mean']:+6.2f}% ({win18}/5) | "
            f"BAL_leg:{row['bal_leg_ret_mean']:+6.2f}% tr={row['bal_trades']:3d} WR={row['bal_win_rate']:4.1f}% PF={row['bal_pf']:4.2f}",
            flush=True,
        )

    _write_csv(l1_summary_rows, REPORT_DIR / "ar48_balanced_sat_l1_5phase.csv")

    # 2. Rolling 2Y -> Next 6M 滚动训练选型（严格使用 5 相位均值 Calmar 评分，绝不单卡 phase=0）
    print("\n[Step 1.2] Rolling 2Y -> Next 6M 滚动训练定型（5相位均值 1x+3x 联合门禁）...", flush=True)
    fold_all_rows: list[dict[str, Any]] = []
    fold_picks: dict[str, dict[str, Any]] = {}

    for fcfg in ROLLING_WF_STEPS + [FINAL_FREEZE_FOLD]:
        step, tr_s, tr_e = fcfg["step"], fcfg["train_start"], fcfg["train_end"]
        dates_f = [d for d in dates if tr_s <= d <= tr_e]
        with etf3.scale_costs(1.0, "full"):
            sl_f1 = bb_mod._build_ar46_panic_30m_sleeve_map(dates_f, env["breadth_map"], env["by_date_pit"], sel_pan)
        with etf3.scale_costs(3.0, "full"):
            sl_f3 = bb_mod._build_ar46_panic_30m_sleeve_map(dates_f, env["breadth_map"], env["by_date_pit"], sel_pan)

        f_rows: list[dict[str, Any]] = []
        for sp in specs:
            c1s, r1s, d1s, sh1s, c3s = [], [], [], [], []
            bal_tr = 0
            with etf3.scale_costs(1.0, "full"):
                for ph in range(5):
                    nav, meta = simulate_ar48_balanced_sat(env, bal_cache, start_date=tr_s, end_date=tr_e, sl_wb=sl_f1, spec=sp, anchor_phase=ph)
                    ev = _eval_nav(nav)
                    c1s.append(ev["calmar"])
                    r1s.append(ev["cum_ret_pct"])
                    d1s.append(ev["max_dd_pct"])
                    sh1s.append(ev["sharpe"])
                    if ph == 0:
                        bal_tr = meta["bal_trades"]
            with etf3.scale_costs(3.0, "full"):
                for ph in range(5):
                    nav3, _ = simulate_ar48_balanced_sat(env, bal_cache, start_date=tr_s, end_date=tr_e, sl_wb=sl_f3, spec=sp, anchor_phase=ph)
                    c3s.append(_eval_nav(nav3)["calmar"])
            f_rows.append({
                "fold": step,
                "spec_id": sp.spec_id,
                "family": sp.family,
                "ret_1x": round(float(np.mean(r1s)), 2),
                "dd_1x": round(float(np.mean(d1s)), 2),
                "cal_1x": round(float(np.mean(c1s)), 4),
                "cal_3x": round(float(np.mean(c3s)), 4),
                "sh_1x": round(float(np.mean(sh1s)), 4),
                "bal_trades": bal_tr,
            })

        fdf = pd.DataFrame(f_rows)
        b0_r = fdf[fdf["spec_id"] == "B0_baseline"].iloc[0]
        fdf["d_cal1"] = fdf["cal_1x"] - float(b0_r["cal_1x"])
        fdf["d_cal3"] = fdf["cal_3x"] - float(b0_r["cal_3x"])
        fdf["d_dd"] = fdf["dd_1x"] - float(b0_r["dd_1x"])
        # 联合目标：1x Calmar 增量 + 3x Calmar 增量，且要求至少有 15 笔平衡交易 + 回撤恶化 <= +1.0pp
        fdf["score_J"] = 0.5 * fdf["d_cal1"] + 0.5 * fdf["d_cal3"] + 0.1 * (fdf["sh_1x"] - float(b0_r["sh_1x"]))
        active = fdf[(fdf["family"] != "baseline") & (fdf["bal_trades"] >= 10)].sort_values(["score_J", "d_cal3"], ascending=False)
        top = active.iloc[0]
        passed = bool((float(top["d_cal1"]) > 0.0) and (float(top["d_cal3"]) > 0.0) and (float(top["d_dd"]) <= 1.0))
        fold_picks[step] = {
            "top_spec_id": str(top["spec_id"]),
            "passed_gate": passed,
            "effective_spec_id": str(top["spec_id"]) if passed else "B0_baseline",
            "d_cal1": round(float(top["d_cal1"]), 4),
            "d_cal3": round(float(top["d_cal3"]), 4),
            "d_dd": round(float(top["d_dd"]), 2),
            "b0_ret": float(b0_r["ret_1x"]),
            "top_ret": float(top["ret_1x"]),
            "b0_cal1": float(b0_r["cal_1x"]),
            "top_cal1": float(top["cal_1x"]),
        }
        fold_all_rows.extend(fdf.to_dict("records"))
        print(
            f"  [{step:14s}] B0={b0_r['ret_1x']:+6.2f}%/Cal {b0_r['cal_1x']:.3f} | "
            f"Top1={top['spec_id']:28s} {top['ret_1x']:+6.2f}%/Cal {top['cal_1x']:.3f} "
            f"(dCal1={top['d_cal1']:+.3f}, dCal3={top['d_cal3']:+.3f}, dDD={top['d_dd']:+.2f}pp) -> {'PASS' if passed else 'FALLBACK_B0'}",
            flush=True,
        )

    _write_csv(fold_all_rows, REPORT_DIR / "ar48_balanced_sat_wf_folds.csv")

    # 3. 18m 滚动 OOS 串联验证（WF_Gated vs WF_Forced vs B0, 5相位均值）
    def _make_wf_sched(gated: bool) -> Callable[[str], BalSatSpec]:
        def _fn(dt: str) -> BalSatSpec:
            if dt < WF_OOS_START:
                return b0_spec
            for fc in ROLLING_WF_STEPS:
                if fc["oos_start"] <= dt <= fc["oos_end"]:
                    pk = fold_picks[fc["step"]]
                    sid = pk["effective_spec_id"] if gated else pk["top_spec_id"]
                    return spec_by_id[sid]
            return b0_spec
        return _fn

    wf_oos_rows: list[dict[str, Any]] = []
    print("\n[Step 1.3] 现代样本外 18m Rolling OOS 验证 (2024H1 -> 2024H2 -> 2025H1, 5相位均值)...", flush=True)
    for label, sched in [("B0_baseline", None), ("WF_Gated", _make_wf_sched(True)), ("WF_Forced", _make_wf_sched(False))]:
        r18_1x, c18_1x, dd18_1x, c18_3x = [], [], [], []
        h_rets = {"2024H1": [], "2024H2": [], "2025H1": []}
        with etf3.scale_costs(1.0, "full"):
            for ph in range(5):
                nav, _ = simulate_ar48_balanced_sat(env, bal_cache, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_1x, spec=b0_spec, anchor_phase=ph, spec_schedule_fn=sched)
                m18 = etf3.slice_metrics(nav, dates, WF_OOS_START, PRE_VAULT_END)
                r18_1x.append(m18["cum_ret_pct"])
                c18_1x.append(m18["calmar"])
                dd18_1x.append(m18["max_dd_pct"])
                for fc in ROLLING_WF_STEPS:
                    h_rets[fc["step"]].append(etf3.slice_metrics(nav, dates, fc["oos_start"], fc["oos_end"])["cum_ret_pct"])
            nav_lot, _ = simulate_ar48_balanced_sat(
                env, bal_cache, start_date=WF_OOS_START, end_date=PRE_VAULT_END, sl_wb=sl_18m_1x, spec=b0_spec,
                anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0, spec_schedule_fn=sched,
            )
            ev_lot = _eval_nav(nav_lot)
        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = simulate_ar48_balanced_sat(env, bal_cache, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_3x, spec=b0_spec, anchor_phase=ph, spec_schedule_fn=sched)
                c18_3x.append(etf3.slice_metrics(nav3, dates, WF_OOS_START, PRE_VAULT_END)["calmar"])
        row = {
            "challenger": label,
            "oos18_ret_mean": round(float(np.mean(r18_1x)), 2),
            "oos18_dd_mean": round(float(np.mean(dd18_1x)), 2),
            "oos18_cal_1x": round(float(np.mean(c18_1x)), 3),
            "oos18_cal_3x": round(float(np.mean(c18_3x)), 3),
            "h24_1": round(float(np.mean(h_rets["2024H1"])), 2),
            "h24_2": round(float(np.mean(h_rets["2024H2"])), 2),
            "h25_1": round(float(np.mean(h_rets["2025H1"])), 2),
            "lot18_ret": ev_lot["cum_ret_pct"],
            "lot18_cal": ev_lot["calmar"],
        }
        wf_oos_rows.append(row)
        print(
            f"  {label:12s} | 18m:{row['oos18_ret_mean']:+6.2f}% DD:{row['oos18_dd_mean']:5.2f}% "
            f"Cal1x:{row['oos18_cal_1x']:.3f} Cal3x:{row['oos18_cal_3x']:.3f} | "
            f"24H1:{row['h24_1']:+5.2f}% 24H2:{row['h24_2']:+5.2f}% 25H1:{row['h25_1']:+5.2f}% | Lot10w:{row['lot18_ret']:+6.2f}%",
            flush=True,
        )

    _write_csv(wf_oos_rows, REPORT_DIR / "ar48_balanced_sat_wf_oos.csv")

    # 4. 冻结唯一挑战者（以 VaultFreeze_2Y 排名第一且综合最优的规则签名冻结）
    vf = fold_picks["VaultFreeze_2Y"]
    frozen_spec = spec_by_id[vf["top_spec_id"]]
    # 同时记录 S10 家族单独第一名（便于专题归因，但不替代唯一冻结挑战者）
    df_l1 = pd.DataFrame(l1_summary_rows)
    s10_top_id = str(df_l1[df_l1["family"] == "s10"].sort_values(["cal35_3x_mean", "cal35_mean"], ascending=False).iloc[0]["spec_id"])

    b0_oos = next(x for x in wf_oos_rows if x["challenger"] == "B0_baseline")
    wf_f = next(x for x in wf_oos_rows if x["challenger"] == "WF_Forced")
    fr_l1 = df_l1[df_l1["spec_id"] == frozen_spec.spec_id].iloc[0].to_dict()
    b0_l1 = df_l1[df_l1["spec_id"] == "B0_baseline"].iloc[0].to_dict()

    l1_checks = {
        "wf_oos_cal1x_beat_b0": bool(wf_f["oos18_cal_1x"] > b0_oos["oos18_cal_1x"]),
        "wf_oos_cal3x_beat_b0": bool(wf_f["oos18_cal_3x"] > b0_oos["oos18_cal_3x"]),
        "wf_oos_lot10w_beat_b0": bool(wf_f["lot18_cal"] >= b0_oos["lot18_cal"]),
        "wf_half_year_win_ge2": bool(
            sum(1 for k in ("h24_1", "h24_2", "h25_1") if wf_f[k] > b0_oos[k]) >= 2
        ),
        "vault_freeze_fold_pass": bool(vf["passed_gate"]),
    }
    gate1_pass = all(l1_checks.values())

    lock_payload = {
        "schema": "ar48_balanced_sat_frozen_lock/1",
        "created_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "layer1_window": [MODERN_START, PRE_VAULT_END],
        "vault_window": [VAULT_START, VAULT_END],
        "gate1_pass": gate1_pass,
        "gate1_checks": l1_checks,
        "fold_picks": fold_picks,
        "frozen_challenger": asdict(frozen_spec),
        "s10_family_best_l1": asdict(spec_by_id[s10_top_id]),
        "frozen_l1_summary": fr_l1,
        "b0_l1_summary": b0_l1,
    }
    raw_sig = json.dumps(lock_payload["frozen_challenger"], sort_keys=True, ensure_ascii=False).encode("utf-8")
    lock_payload["frozen_sha256"] = hashlib.sha256(raw_sig).hexdigest()
    LOCK_PATH.write_text(json.dumps(lock_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(
        f"\n[Layer 1 DONE in {time.time() - t0:.1f}s] Gate1={'PASS' if gate1_pass else 'FAIL'} {l1_checks}\n"
        f"  Frozen Challenger: {frozen_spec.spec_id} (SHA256={lock_payload['frozen_sha256'][:12]}...)\n"
        f"  S10 Family Best L1: {s10_top_id}",
        flush=True,
    )


def run_phase_layer2_vault(allow_if_gate1_fail: bool = False) -> None:
    t0 = time.time()
    assert LOCK_PATH.is_file(), f"Missing frozen lock: {LOCK_PATH}"
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    if (not lock.get("gate1_pass")) and (not allow_if_gate1_fail):
        print("[Layer 2 BLOCKED] Layer 1 Gate FAIL. Pass --allow-if-gate1-fail for diagnostic one-shot unboxing.", flush=True)
        return

    frozen_spec = BalSatSpec(**lock["frozen_challenger"])
    s10_best_spec = BalSatSpec(**lock["s10_family_best_l1"])
    b0_spec = BalSatSpec("B0_baseline", "baseline")

    print(
        f"=== [Layer 2: One-Shot Black-Box Vault] {VAULT_START} ~ {VAULT_END} ===\n"
        f"  Frozen Challenger: {frozen_spec.spec_id} (SHA256={lock['frozen_sha256'][:12]}...)\n"
        f"  S10 Family Diagnostic: {s10_best_spec.spec_id}",
        flush=True,
    )

    # 加载包含黑箱段的完整现代环境 (2022-01-04 ~ 2026-11-26)
    env = etf3.load_isolated_modern_env(MODERN_START, VAULT_END, include_commodity=True, use_layer1_cache=False)
    dates = env["dates"]
    bal_cache = build_balanced_signal_cache(env, MODERN_START, VAULT_END)
    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])

    test_specs = [b0_spec, frozen_spec]
    if s10_best_spec.spec_id != frozen_spec.spec_id:
        test_specs.append(s10_best_spec)

    vault_rows: list[dict[str, Any]] = []
    for cost_mode, cost_lbl, mult in [("full", "1x", 1.0), ("full", "3x_full", 3.0), ("slippage_only", "3x_slip", 3.0)]:
        print(f"\n--- [Vault Cost Tier: {cost_lbl}] ---", flush=True)
        with etf3.scale_costs(mult, cost_mode):
            sl_v17 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if VAULT_START <= d <= VAULT_END], env["breadth_map"], env["by_date_pit"], sel_pan)
            sl_v26 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if SUB_2026_START <= d <= VAULT_END], env["breadth_map"], env["by_date_pit"], sel_pan)

            for sp in test_specs:
                r17s, dd17s, cal17s, sh17s = [], [], [], []
                r26s, dd26s, cal26s = [], [], []
                bal_leg_17 = []
                m0: dict[str, Any] = {}
                for ph in range(5):
                    nav17, meta17 = simulate_ar48_balanced_sat(env, bal_cache, start_date=VAULT_START, end_date=VAULT_END, sl_wb=sl_v17, spec=sp, anchor_phase=ph)
                    ev17 = _eval_nav(nav17)
                    r17s.append(ev17["cum_ret_pct"])
                    dd17s.append(ev17["max_dd_pct"])
                    cal17s.append(ev17["calmar"])
                    sh17s.append(ev17["sharpe"])
                    bal_leg_17.append(meta17["bal_leg_comp_ret_pct"])
                    if ph == 0:
                        m0 = meta17

                    nav26, _ = simulate_ar48_balanced_sat(env, bal_cache, start_date=SUB_2026_START, end_date=VAULT_END, sl_wb=sl_v26, spec=sp, anchor_phase=ph)
                    ev26 = _eval_nav(nav26)
                    r26s.append(ev26["cum_ret_pct"])
                    dd26s.append(ev26["max_dd_pct"])
                    cal26s.append(ev26["calmar"])

                nav_lot, meta_lot = simulate_ar48_balanced_sat(
                    env, bal_cache, start_date=VAULT_START, end_date=VAULT_END, sl_wb=sl_v17, spec=sp,
                    anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
                )
                ev_lot = _eval_nav(nav_lot)

                row = {
                    "cost_tier": cost_lbl,
                    "spec_id": sp.spec_id,
                    "v17_ret_mean": round(float(np.mean(r17s)), 2),
                    "v17_ret_p0": round(r17s[0], 2),
                    "v17_dd_mean": round(float(np.mean(dd17s)), 2),
                    "v17_cal_mean": round(float(np.mean(cal17s)), 3),
                    "v17_sh_mean": round(float(np.mean(sh17s)), 3),
                    "v26_ret_mean": round(float(np.mean(r26s)), 2),
                    "v26_dd_mean": round(float(np.mean(dd26s)), 2),
                    "v26_cal_mean": round(float(np.mean(cal26s)), 3),
                    "lot17_ret": ev_lot["cum_ret_pct"],
                    "lot17_dd": ev_lot["max_dd_pct"],
                    "lot17_cal": ev_lot["calmar"],
                    "bal_leg_ret_mean": round(float(np.mean(bal_leg_17)), 2),
                    "bal_trades": m0.get("bal_trades", 0),
                    "bal_win_rate": m0.get("bal_win_rate_pct", 0.0),
                    "bal_pf": m0.get("bal_pf", 0.0),
                    "etf_orders_lot17": meta_lot.get("etf_order_count", 0),
                }
                vault_rows.append(row)
                print(
                    f"  {sp.spec_id:29s} | V17:{row['v17_ret_mean']:+6.2f}% DD:{row['v17_dd_mean']:5.2f}% Cal:{row['v17_cal_mean']:.3f} | "
                    f"2026:{row['v26_ret_mean']:+6.2f}% DD:{row['v26_dd_mean']:5.2f}% Cal:{row['v26_cal_mean']:.3f} | "
                    f"Lot10w:{row['lot17_ret']:+6.2f}%/Cal:{row['lot17_cal']:.3f} | BAL:{row['bal_leg_ret_mean']:+6.2f}% tr={row['bal_trades']} PF={row['bal_pf']:.2f}",
                    flush=True,
                )

    # 额外：2020~2021 极端熊/震荡压力底线（只查是否爆仓，绝不参与选参）
    print(f"\n--- [Ancient Stress Floor: {STRESS_START} ~ {STRESS_END} (仅查风控底线，不选参)] ---", flush=True)
    env_st = etf3.load_isolated_modern_env(STRESS_START, STRESS_END, include_commodity=False, use_layer1_cache=False)
    bal_st = build_balanced_signal_cache(env_st, STRESS_START, STRESS_END)
    sel_pan_st = etf3.build_panic_whitebox_selector(env_st["pv_corr_lookup"])
    sl_st = bb_mod._build_ar46_panic_30m_sleeve_map(env_st["dates"], env_st["breadth_map"], env_st["by_date_pit"], sel_pan_st)
    stress_rows: list[dict[str, Any]] = []
    with etf3.scale_costs(1.0, "full"):
        for sp in test_specs:
            nav_st, meta_st = simulate_ar48_balanced_sat(env_st, bal_st, start_date=STRESS_START, end_date=STRESS_END, sl_wb=sl_st, spec=sp, anchor_phase=0)
            ev_st = _eval_nav(nav_st)
            srow = {
                "spec_id": sp.spec_id,
                "stress_ret_pct": ev_st["cum_ret_pct"],
                "stress_dd_pct": ev_st["max_dd_pct"],
                "stress_calmar": ev_st["calmar"],
                "bal_trades": meta_st["bal_trades"],
                "bal_pf": meta_st["bal_pf"],
            }
            stress_rows.append(srow)
            print(f"  {sp.spec_id:29s} | 2020~2021: {srow['stress_ret_pct']:+6.2f}% DD:{srow['stress_dd_pct']:5.2f}% Cal:{srow['stress_calmar']:.3f} tr={srow['bal_trades']} PF={srow['bal_pf']:.2f}", flush=True)

    _write_csv(vault_rows, REPORT_DIR / "ar48_balanced_sat_vault_results.csv")

    # 金库子门禁裁决（仅针对唯一冻结挑战者 frozen_spec）
    def _pick(tier: str, sid: str) -> dict[str, Any]:
        return next(x for x in vault_rows if x["cost_tier"] == tier and x["spec_id"] == sid)

    v1_b0, v1_ch = _pick("1x", "B0_baseline"), _pick("1x", frozen_spec.spec_id)
    v3f_b0, v3f_ch = _pick("3x_full", "B0_baseline"), _pick("3x_full", frozen_spec.spec_id)
    v3s_b0, v3s_ch = _pick("3x_slip", "B0_baseline"), _pick("3x_slip", frozen_spec.spec_id)

    vault_checks = {
        "v17_1x_calmar_beat": bool(v1_ch["v17_cal_mean"] > v1_b0["v17_cal_mean"]),
        "v17_3x_full_calmar_beat": bool(v3f_ch["v17_cal_mean"] > v3f_b0["v17_cal_mean"]),
        "v17_3x_slip_calmar_beat": bool(v3s_ch["v17_cal_mean"] > v3s_b0["v17_cal_mean"]),
        "v26_1x_calmar_beat": bool(v1_ch["v26_cal_mean"] >= v1_b0["v26_cal_mean"]),
        "lot10w_1x_calmar_beat": bool(v1_ch["lot17_cal"] > v1_b0["lot17_cal"]),
    }
    vault_pass = all(vault_checks.values())
    final_verdict = "GO_TO_LIVE_SHADOW" if (bool(lock.get("gate1_pass")) and vault_pass) else "NO_GO"

    receipt = {
        "schema": "ar48_balanced_sat_vault_receipt/1",
        "unboxed_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "frozen_spec_id": frozen_spec.spec_id,
        "frozen_sha256": lock["frozen_sha256"],
        "gate1_pass": bool(lock.get("gate1_pass")),
        "vault_pass": vault_pass,
        "vault_checks": vault_checks,
        "final_verdict": final_verdict,
        "vault_results": vault_rows,
        "stress_2020_2021": stress_rows,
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
