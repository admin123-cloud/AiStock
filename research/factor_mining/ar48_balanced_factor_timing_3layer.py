# -*- coding: utf-8 -*-
"""AR4.8 平衡期（balanced）方案一：三风格多弱信号 + 因子拥挤度动态择时离线研究（三层现代门禁 + 5 相位去运气）。

核心方法论（严格纯因果、零未来信息、低自由度防过拟合）：
1. 三条正交平衡期风格腿（宽池 Top30 算因子信号防个股噪声，实盘精选 2~3 只同行业限 1）：
   - MAINLINE（强主线行业龙头）：当期最强 Top5 行业 + 站上 MA20 + 非短期暴涨 + 行业内高流动性龙头
   - VALUE_QUAL（低估值质量反转）：低 PE(高 E/P 前35%) + 盈利环比改善 + 60日未大涨 + 质量 ROE 排序
   - OVERSOLD（超跌急杀乖离反弹）：破 MA20>=10% + 5日急跌>=7% + 缩量止跌 + 防妖股腰斩
2. 四维纯因果滚动弱信号（240 交易日滚动历史分位，绝不混入未来信息）：
   - 信号 1 风格动量 S_mom：风格宽池近 20/40 日相对全市场等权超额收益的滚动分位
   - 信号 2 风格估值 S_val：风格宽池中位 E/P 相对全市场中位 E/P 估值差的滚动分位（越便宜分越高）
   - 信号 3 因子拥挤度反向分 S_crowd = 1 - Crowd：
       Crowd = 1/3 * [pctile(相对换手量能比) + pctile(相对波动率) + pctile(相对Beta)]
       拥挤度 > 0.80 触发过热降权/禁买护栏
   - 信号 4 机会成本/市场环境门禁：可选「防守 ETF 贫瘠度门禁」（仅当防守 ETF 组合中十年国债被迫高配 >= 50% 时激活，避免与强趋势商品/黄金抢资金）
3. 双维透明评估（破除 AR4.8 过拟合锚定偏差）：
   - 诊断 A：独立评估平衡期「等权 3 风格 vs 单信号择时 vs 3 弱信号合成择时」的纯因子择时夏普、回撤与换手；
   - 诊断 B：合入完整物理单账户 AR4.8（等价校验 max_diff < 1e-12）执行「第一层 2022~2025H1 Rolling 2Y + 5相位均值 -> 第二层 2025-07~2026-11 黑箱金库一次性开箱 + 2020~2021 压力底线」。
4. 工程隔离红线：纯离线研究脚本，零改动 services/、api/、scripts/pipeline_scheduler.py 或实盘参数。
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
LOCK_PATH = REPORT_DIR / "ar48_bal_ft_frozen_lock.json"
RECEIPT_PATH = REPORT_DIR / "ar48_bal_ft_vault_receipt.json"

BJ_TZ = timezone(timedelta(hours=8))

STYLES = ("mainline", "value_qual", "oversold")

MODERN_START = "2022-01-04"
PRE_VAULT_END = "2025-06-30"
WF_OOS_START = "2024-01-02"
VAULT_START = "2025-07-01"
VAULT_END = "2026-11-26"
SUB_2026_START = "2026-01-05"
STRESS_START = "2020-01-02"
STRESS_END = "2021-12-31"
# 宽池滚动分位预热起点（确保 2022-01-04 起即具备完整 240 交易日纯因果历史分布）
WARMUP_START = "2020-01-02"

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
class FactorTimingSpec:
    """平衡期三风格因子拥挤度择时候选规则签名（事前锁定、低自由度）。"""

    spec_id: str
    mode: str  # "baseline" | "ew_3style" | "mom_only" | "crowd_only" | "val_only" | "combo3_top1" | "combo3_wt"
    rebal_days: int = 20          # 择时重评周期：20(月度) | 10(双周)
    mom_win: int = 20             # 因子动量窗口：20 | 40
    sat_cap: float = 0.0          # 平衡期卫星仓上限：0.25 | 0.30 | 0.35
    max_slots: int = 3            # 实盘槽位：2 | 3
    score_thresh: float = 0.50    # 激活最低综合分门槛（低于此值休眠回防守 ETF）
    crowd_cap: float = 0.80       # 因子拥挤度硬上限（>0.80 过热禁买）
    barren_bond_min: float = 0.0  # ETF 贫瘠度门禁：0.0(不限) | 0.50(仅十年国债权重>=50%时开攻击腿)
    hard_stop_pct: float = -0.08
    trail_arm_pct: float = 0.08
    trail_dd_pct: float = 0.04
    hold_days_override: int = 0   # 0 表示随风格自适应（oversold=5d, mainline/value=rebal_days）


@dataclass
class SatPos:
    code: str
    name: str
    industry: str
    style: str
    shares: float
    entry_px: float
    entry_date: str
    signal_date: str
    peak_close: float
    last_close: float
    max_hold: int
    days_held: int = 0


def make_candidate_grid() -> list[FactorTimingSpec]:
    """事前锁定 18 组高解释性方案：基线 + 等权对照 + 单信号消融 + 3信号合成(月度/双周 × 休眠门槛 × ETF贫瘠门禁 × 仓位)。"""
    return [
        FactorTimingSpec("B0_baseline", "baseline"),
        # 对照组 1：3 风格静态等权（无择时）
        FactorTimingSpec("EW_3style_m20_c30", "ew_3style", rebal_days=20, sat_cap=0.30, max_slots=3, score_thresh=0.0, crowd_cap=1.0),
        # 对照组 2：单一弱信号消融（验证“单信号弱 vs 多弱信号合成”）
        FactorTimingSpec("ONLY_mom_m20_c30", "mom_only", rebal_days=20, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.55, crowd_cap=1.0),
        FactorTimingSpec("ONLY_crowd_m20_c30", "crowd_only", rebal_days=20, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.55, crowd_cap=0.80),
        FactorTimingSpec("ONLY_val_m20_c30", "val_only", rebal_days=20, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.55, crowd_cap=1.0),
        # 核心组 A：3 弱信号合成(动量+估值+拥挤度) · Top1 精选 + 休眠开关（月度 20d）
        FactorTimingSpec("FT3_top1_m20_t50_c25", "combo3_top1", rebal_days=20, mom_win=20, sat_cap=0.25, max_slots=2, score_thresh=0.50, crowd_cap=0.80),
        FactorTimingSpec("FT3_top1_m20_t55_c30", "combo3_top1", rebal_days=20, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.55, crowd_cap=0.80),
        FactorTimingSpec("FT3_top1_m20_t60_c30", "combo3_top1", rebal_days=20, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.60, crowd_cap=0.75),
        FactorTimingSpec("FT3_top1_m20_w40_t55_c30", "combo3_top1", rebal_days=20, mom_win=40, sat_cap=0.30, max_slots=3, score_thresh=0.55, crowd_cap=0.80),
        # 核心组 B：3 弱信号合成 · 双周 10d 滚动
        FactorTimingSpec("FT3_top1_m10_t55_c25", "combo3_top1", rebal_days=10, mom_win=20, sat_cap=0.25, max_slots=2, score_thresh=0.55, crowd_cap=0.80),
        FactorTimingSpec("FT3_top1_m10_t60_c30", "combo3_top1", rebal_days=10, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.60, crowd_cap=0.75),
        # 核心组 C：3 弱信号合成 · 得分动态配权（多风格按得分分配权重，过热风格降权归零）
        FactorTimingSpec("FT3_wt_m20_t50_c30", "combo3_wt", rebal_days=20, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.50, crowd_cap=0.80),
        FactorTimingSpec("FT3_wt_m10_t50_c30", "combo3_wt", rebal_days=10, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.50, crowd_cap=0.80),
        # 核心组 D：3 弱信号合成 + 「防守 ETF 贫瘠度门禁」（仅当国债被迫权重>=50%时释放平衡攻击腿！）
        FactorTimingSpec("FT3_barren_m20_t50_c30", "combo3_top1", rebal_days=20, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.50, crowd_cap=0.80, barren_bond_min=0.50),
        FactorTimingSpec("FT3_barren_m20_t55_c30", "combo3_top1", rebal_days=20, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.55, crowd_cap=0.80, barren_bond_min=0.50),
        FactorTimingSpec("FT3_barren_m20_t60_c35", "combo3_top1", rebal_days=20, mom_win=20, sat_cap=0.35, max_slots=3, score_thresh=0.60, crowd_cap=0.75, barren_bond_min=0.50),
        FactorTimingSpec("FT3_barren_m10_t55_c30", "combo3_top1", rebal_days=10, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.55, crowd_cap=0.80, barren_bond_min=0.50),
        FactorTimingSpec("FT3_barren_wt_m20_t50_c30", "combo3_wt", rebal_days=20, mom_win=20, sat_cap=0.30, max_slots=3, score_thresh=0.50, crowd_cap=0.80, barren_bond_min=0.50),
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


def _rolling_pctile(series: pd.Series, window: int = 240, min_periods: int = 40) -> pd.Series:
    """严格纯因果滚动历史分位（仅使用 <= t 的数据，返回 [0, 1]）。"""
    vals = series.to_numpy(dtype=float)
    out = np.full(len(vals), np.nan, dtype=float)
    for idx in range(len(vals)):
        v = vals[idx]
        if np.isnan(v):
            continue
        w = vals[max(0, idx - window + 1) : idx + 1]
        w = w[~np.isnan(w)]
        if len(w) >= min_periods:
            out[idx] = float(np.mean(w <= v))
    return pd.Series(out, index=series.index)


def build_factor_timing_cache(max_date: str) -> dict[str, Any]:
    """严格物理截断至 <= max_date，构建三风格宽池纯因果每日指标、择时得分与 Top16 候选池。

    预热期从 2020-01-02 起加载（仅用于计算滚动 240 日历史分位与宽池动量，绝不泄露 > max_date 数据）。
    """
    t0 = time.time()
    fp_cols = [
        "code",
        "name",
        "industry",
        "trade_date",
        "amount",
        "amt_20d_yi",
        "amt_ratio_5_20",
        "neg_ret_std_20d",
        "neg_beta_60d",
        "pit_ep_ann",
        "pit_np_qoq",
        "roe_pct",
        "above_ma20",
        "ret_1d_pct",
        "ret_20d_pct",
        "dd_from_high20_pct",
        "has_earnings_mine",
        "net_profit",
        "min_lot_yuan",
        "ar1_regime",
    ]
    # 读取 factor_panel_v2（严格截断 <= max_date）
    fp = pd.read_parquet(CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet", columns=fp_cols)
    fp["trade_date"] = fp["trade_date"].astype(str).str[:10]
    fp = fp[(fp["trade_date"] >= WARMUP_START) & (fp["trade_date"] <= max_date)].copy()
    fp["code"] = fp["code"].astype(str)

    # 补充 ma20_bias_pct / ret_5d_pct / ret_60d_pct（来自 research_panel 或直接用 factor_panel 里的 rev_5d/dist 等）
    # 核查：factor_panel_v2 有 rev_5d (= -ret_5d), mom_skip5_60d, dist_ma60_pct; 为 100% 对齐替补10口径，从 ar46_7yr_sim_env 的 pit_df 或补读计算
    extra_cols = ["code", "trade_date", "rev_5d", "mom_skip5_60d", "ma_slope_20d", "rsv_20d", "vwap_dev_20d"]
    fp_ex = pd.read_parquet(CACHE_DIR / "factor_panel_v2_7yr_2020_2026.parquet", columns=extra_cols)
    fp_ex["trade_date"] = fp_ex["trade_date"].astype(str).str[:10]
    fp_ex = fp_ex[(fp_ex["trade_date"] >= WARMUP_START) & (fp_ex["trade_date"] <= max_date)].copy()
    fp_ex["code"] = fp_ex["code"].astype(str)
    fp = fp.merge(fp_ex, on=["code", "trade_date"], how="left")

    # 从 research_panel_7yr 获取 adj_close 计算精确 ma20_bias_pct, ret_5d_pct, ret_60d_pct 及真实当日收益 ret_1d_real
    rp = pd.read_parquet(
        CACHE_DIR / "research_panel_7yr_2020-01-02_2026-11-26.parquet",
        columns=["code", "trade_date", "adj_close", "adj_prev_close"],
    )
    rp["trade_date"] = rp["trade_date"].astype(str).str[:10]
    rp = rp[(rp["trade_date"] >= WARMUP_START) & (rp["trade_date"] <= max_date)].copy()
    rp["code"] = rp["code"].astype(str)
    rp = rp.sort_values(["code", "trade_date"]).reset_index(drop=True)
    g = rp.groupby("code", sort=False)
    ma20_s = g["adj_close"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    rp["ma20_bias_pct"] = (rp["adj_close"] / ma20_s - 1.0) * 100.0
    rp["ret_5d_pct"] = (rp["adj_close"] / g["adj_close"].shift(5) - 1.0) * 100.0
    rp["ret_60d_pct"] = (rp["adj_close"] / g["adj_close"].shift(60) - 1.0) * 100.0
    rp["real_ret_1d"] = np.where(rp["adj_prev_close"] > 0, rp["adj_close"] / rp["adj_prev_close"] - 1.0, 0.0)

    df_all = fp.merge(rp[["code", "trade_date", "ma20_bias_pct", "ret_5d_pct", "ret_60d_pct", "real_ret_1d"]], on=["code", "trade_date"], how="inner")
    all_dates = sorted(df_all["trade_date"].unique().tolist())

    # 逐日构建 3 条风格宽池(Top 30) 与次日宽池真实收益（严格 T-1 选池 -> T 日收益）
    prev_pools: dict[str, list[str]] = {s: [] for s in STYLES}
    daily_records: list[dict[str, Any]] = []
    style_cands: dict[str, dict[str, list[dict[str, Any]]]] = {s: {} for s in STYLES}
    style_counts: dict[str, dict[str, int]] = {s: {} for s in STYLES}

    for dt, g_dt in df_all.groupby("trade_date", sort=True):
        # 1) 用 T 日全市场真实收益给 T-1 选出的三条风格宽池记账（零未来信息！）
        ret_map = dict(zip(g_dt["code"], g_dt["real_ret_1d"].fillna(0.0)))
        mkt_ret = float(g_dt["real_ret_1d"].clip(-0.20, 0.20).mean())
        rec: dict[str, Any] = {"trade_date": dt, "mkt_ret": mkt_ret}
        for s in STYLES:
            p_codes = prev_pools[s]
            if p_codes:
                vals = [float(np.clip(ret_map.get(c, 0.0), -0.20, 0.20)) for c in p_codes if c in ret_map]
                s_ret = float(np.mean(vals)) if vals else 0.0
            else:
                s_ret = 0.0
            rec[f"{s}_ret"] = s_ret
            rec[f"{s}_ex_ret"] = s_ret - mkt_ret

        # 2) T 日收盘构建三条风格宽池 & 计算当日相对全市场的估值、拥挤度原始值
        liq = g_dt[
            (g_dt["amt_20d_yi"].fillna(0.0) >= 1.0)
            & (~g_dt["has_earnings_mine"].fillna(False).astype(bool))
            & (g_dt["net_profit"].fillna(0.0) > 0.0)
        ].copy()

        if liq.empty:
            for s in STYLES:
                prev_pools[s] = []
                rec[f"{s}_ep_rel"] = np.nan
                rec[f"{s}_amt_rel"] = np.nan
                rec[f"{s}_vol_rel"] = np.nan
                rec[f"{s}_beta_rel"] = np.nan
            daily_records.append(rec)
            continue

        liq["vol_20d"] = (-liq["neg_ret_std_20d"]).clip(lower=1e-4)
        liq["beta_60d"] = -liq["neg_beta_60d"]

        mkt_ep = float(liq["pit_ep_ann"].median())
        mkt_amt_r = float(liq["amt_ratio_5_20"].median())
        mkt_vol = float(liq["vol_20d"].median())
        mkt_beta = float(liq["beta_60d"].median())

        def _extract(sub: pd.DataFrame, score: pd.Series, sname: str) -> None:
            if sub.empty:
                prev_pools[sname] = []
                rec[f"{sname}_ep_rel"] = np.nan
                rec[f"{sname}_amt_rel"] = np.nan
                rec[f"{sname}_vol_rel"] = np.nan
                rec[f"{sname}_beta_rel"] = np.nan
                style_counts[sname][dt] = 0
                return
            tmp = sub.copy()
            tmp["_sc"] = score.values
            tmp = tmp.sort_values("_sc", ascending=False)
            top30 = tmp.head(30)
            prev_pools[sname] = top30["code"].tolist()
            style_counts[sname][dt] = int(len(sub))
            rec[f"{sname}_ep_rel"] = float(top30["pit_ep_ann"].median() - mkt_ep)
            rec[f"{sname}_amt_rel"] = float(top30["amt_ratio_5_20"].median() / max(1e-4, mkt_amt_r))
            rec[f"{sname}_vol_rel"] = float(top30["vol_20d"].median() / max(1e-4, mkt_vol))
            rec[f"{sname}_beta_rel"] = float(top30["beta_60d"].median() - mkt_beta)

            # 仅在 balanced 日保存 Top 16 实盘精选候选（极大节省内存）
            if str(g_dt["ar1_regime"].iloc[0]) == "balanced":
                style_cands[sname][dt] = [
                    {
                        "code": str(r["code"]),
                        "name": str(r.get("name") or r["code"]),
                        "ind": str(r.get("industry") or ""),
                        "min_lot_yuan": float(r.get("min_lot_yuan") or 0.0),
                    }
                    for _, r in tmp.head(16).iterrows()
                ]

        # 风格 A: MAINLINE（强主线行业龙头）
        ind_grp = liq[liq["industry"].astype(str) != ""].groupby("industry")["ret_20d_pct"].agg(["mean", "count"])
        top5_inds = set(ind_grp[ind_grp["count"] >= 5].sort_values("mean", ascending=False).head(5).index.tolist())
        sub_m = liq[
            liq["industry"].isin(top5_inds)
            & (liq["above_ma20"] > 0)
            & (liq["ret_5d_pct"].fillna(999.0) <= 20.0)
        ].copy()
        if not sub_m.empty:
            ind_med = sub_m.groupby("industry")["amt_20d_yi"].transform("median")
            sub_m = sub_m[sub_m["amt_20d_yi"] >= ind_med]
        if not sub_m.empty:
            sc_m = (
                0.45 * sub_m["ret_20d_pct"].rank(pct=True)
                + 0.35 * sub_m["amt_20d_yi"].rank(pct=True)
                + 0.20 * sub_m["roe_pct"].rank(pct=True).fillna(0.5)
            )
            _extract(sub_m, sc_m, "mainline")
        else:
            _extract(pd.DataFrame(), pd.Series(dtype=float), "mainline")

        # 风格 B: VALUE_QUAL（低估值质量反转）
        ep_ok = liq["pit_ep_ann"].notna() & (liq["pit_ep_ann"] > 0.0)
        if ep_ok.sum() >= 10:
            ep_cut = float(liq.loc[ep_ok, "pit_ep_ann"].quantile(0.65))
            sub_v = liq[
                ep_ok
                & (liq["pit_ep_ann"] >= ep_cut)
                & (liq["pit_np_qoq"].fillna(-999.0) > 0.0)
                & (liq["ret_60d_pct"].fillna(999.0) <= 15.0)
                & (liq["ret_5d_pct"].fillna(-999.0) >= -6.0)
            ]
            if not sub_v.empty:
                sc_v = (
                    0.40 * sub_v["pit_ep_ann"].rank(pct=True)
                    + 0.35 * sub_v["pit_np_qoq"].rank(pct=True)
                    + 0.25 * sub_v["roe_pct"].rank(pct=True).fillna(0.5)
                )
                _extract(sub_v, sc_v, "value_qual")
            else:
                _extract(pd.DataFrame(), pd.Series(dtype=float), "value_qual")
        else:
            _extract(pd.DataFrame(), pd.Series(dtype=float), "value_qual")

        # 风格 C: OVERSOLD（超跌急杀乖离反弹 · 含防妖股腰斩）
        sub_o = liq[
            (liq["ma20_bias_pct"].fillna(999.0) <= -10.0)
            & (liq["ret_5d_pct"].fillna(999.0) <= -7.0)
            & (liq["amt_ratio_5_20"].fillna(999.0) <= 1.05)
            & (liq["ret_1d_pct"].fillna(-999.0) >= -5.0)
            & (liq["ret_60d_pct"].fillna(0.0) <= 80.0)
            & (liq["dd_from_high20_pct"].fillna(0.0) >= -30.0)
        ]
        if not sub_o.empty:
            sc_o = (
                0.50 * (-sub_o["ma20_bias_pct"]).rank(pct=True)
                + 0.30 * (-sub_o["amt_ratio_5_20"]).rank(pct=True)
                + 0.20 * sub_o["roe_pct"].rank(pct=True).fillna(0.5)
            )
            _extract(sub_o, sc_o, "oversold")
        else:
            _extract(pd.DataFrame(), pd.Series(dtype=float), "oversold")

        daily_records.append(rec)

    ts_df = pd.DataFrame(daily_records).set_index("trade_date").sort_index()

    # 3) 计算严格纯因果 240 日滚动分位（动量 20d/40d、估值、三合一拥挤度、3弱信号等权合成得分）
    for s in STYLES:
        ex_s = ts_df[f"{s}_ex_ret"].fillna(0.0)
        ts_df[f"{s}_mom20_raw"] = (1.0 + ex_s).rolling(20, min_periods=10).apply(np.prod, raw=True) - 1.0
        ts_df[f"{s}_mom40_raw"] = (1.0 + ex_s).rolling(40, min_periods=20).apply(np.prod, raw=True) - 1.0
        ts_df[f"{s}_s_mom20"] = _rolling_pctile(ts_df[f"{s}_mom20_raw"], 240, 40).fillna(0.5)
        ts_df[f"{s}_s_mom40"] = _rolling_pctile(ts_df[f"{s}_mom40_raw"], 240, 40).fillna(0.5)
        ts_df[f"{s}_s_val"] = _rolling_pctile(ts_df[f"{s}_ep_rel"].ffill(), 240, 40).fillna(0.5)

        c_amt = _rolling_pctile(ts_df[f"{s}_amt_rel"].ffill(), 240, 40).fillna(0.5)
        c_vol = _rolling_pctile(ts_df[f"{s}_vol_rel"].ffill(), 240, 40).fillna(0.5)
        c_beta = _rolling_pctile(ts_df[f"{s}_beta_rel"].ffill(), 240, 40).fillna(0.5)
        ts_df[f"{s}_crowd"] = (c_amt + c_vol + c_beta) / 3.0
        ts_df[f"{s}_s_crowd"] = 1.0 - ts_df[f"{s}_crowd"]

        ts_df[f"{s}_combo20"] = (ts_df[f"{s}_s_mom20"] + ts_df[f"{s}_s_val"] + ts_df[f"{s}_s_crowd"]) / 3.0
        ts_df[f"{s}_combo40"] = (ts_df[f"{s}_s_mom40"] + ts_df[f"{s}_s_val"] + ts_df[f"{s}_s_crowd"]) / 3.0

    # 转为极速字典查询
    signals_by_dt: dict[str, dict[str, float]] = {
        dt: {k: float(v) for k, v in row.items() if pd.notna(v)}
        for dt, row in ts_df.to_dict(orient="index").items()
    }

    print(
        f"[FactorTimingCache] {WARMUP_START}~{max_date} ({len(all_dates)}d) built in {time.time() - t0:.1f}s "
        f"| bal_cands: mainline={len(style_cands['mainline'])}, value={len(style_cands['value_qual'])}, oversold={len(style_cands['oversold'])}",
        flush=True,
    )
    return {
        "ts_df": ts_df,
        "signals_by_dt": signals_by_dt,
        "style_cands": style_cands,
        "style_counts": style_counts,
    }


def diagnose_pure_factor_timing_in_balanced(
    ft_cache: dict[str, Any],
    reg_map: dict[str, str],
    start_date: str,
    end_date: str,
) -> list[dict[str, Any]]:
    """诊断 A（脱离 AR4.8 独立评估）：检验 3 风格宽池本身在 balanced 期，单信号 vs 3 信号合成 vs 等权的效果！"""
    ts = ft_cache["ts_df"].loc[start_date:end_date].copy()
    dates = ts.index.tolist()
    bal_mask = [reg_map.get(d, "balanced") == "balanced" for d in dates]
    if sum(bal_mask) < 20:
        return []

    # 模拟宽池月度（20日）调权：扣除真实单边 0.25% 换手成本，仅在 balanced 日计收益
    modes = [
        ("EW_3style_wide", "ew"),
        ("MAINLINE_wide", "mainline"),
        ("VALUE_QUAL_wide", "value_qual"),
        ("OVERSOLD_wide", "oversold"),
        ("TIMING_mom_only", "mom"),
        ("TIMING_crowd_only", "crowd"),
        ("TIMING_val_only", "val"),
        ("TIMING_combo3_top1", "combo3_top1"),
        ("TIMING_combo3_wt", "combo3_wt"),
    ]
    rows: list[dict[str, Any]] = []
    for label, m in modes:
        nav = [1.0]
        cur_w = {s: 0.0 for s in STYLES}
        days_cnt = 0
        total_turn = 0.0
        active_days = 0
        for idx in range(1, len(dates)):
            prev_d, dt = dates[idx - 1], dates[idx]
            is_bal = reg_map.get(prev_d, "balanced") == "balanced"
            if not is_bal:
                nav.append(nav[-1])
                continue
            days_cnt += 1
            if days_cnt == 1 or (days_cnt - 1) % 20 == 0:
                row_p = ts.loc[prev_d]
                new_w = {s: 0.0 for s in STYLES}
                if m == "ew":
                    new_w = {s: 1.0 / 3.0 for s in STYLES}
                elif m in STYLES:
                    new_w[m] = 1.0
                else:
                    sc_map = {}
                    for s in STYLES:
                        cr = float(row_p.get(f"{s}_crowd", 0.5))
                        if m == "mom":
                            sc = float(row_p.get(f"{s}_s_mom20", 0.5))
                        elif m == "crowd":
                            sc = float(row_p.get(f"{s}_s_crowd", 0.5))
                        elif m == "val":
                            sc = float(row_p.get(f"{s}_s_val", 0.5))
                        else:
                            sc = float(row_p.get(f"{s}_combo20", 0.5))
                            if cr > 0.80:
                                sc = 0.0
                        sc_map[s] = sc
                    if m == "combo3_wt":
                        pos_sc = {s: max(0.0, v - 0.45) for s, v in sc_map.items()}
                        ssum = sum(pos_sc.values())
                        if ssum > 1e-6:
                            new_w = {s: v / ssum for s, v in pos_sc.items()}
                    else:
                        best_s = max(sc_map, key=lambda k: sc_map[k])
                        if sc_map[best_s] >= 0.55:
                            new_w[best_s] = 1.0
                turn = sum(abs(new_w[s] - cur_w[s]) for s in STYLES) / 2.0
                total_turn += turn
                cur_w = new_w
            else:
                turn = 0.0
            day_r = sum(cur_w[s] * float(ts.loc[dt, f"{s}_ret"]) for s in STYLES) - turn * 0.0025
            if sum(cur_w.values()) > 0.01:
                active_days += 1
            nav.append(nav[-1] * (1.0 + day_r))
        # 按实际 balanced 天数折算指标
        bal_rets = [nav[k] / nav[k - 1] - 1.0 for k in range(1, len(nav)) if reg_map.get(dates[k - 1], "balanced") == "balanced"]
        s_nav = pd.Series(np.cumprod([1.0] + [1.0 + r for r in bal_rets]))
        cum = (s_nav.iloc[-1] - 1.0) * 100.0
        dd = float((1.0 - s_nav / s_nav.cummax()).max() * 100.0)
        arr = np.array(bal_rets)
        sh = float((arr.mean() / (arr.std() + 1e-9)) * np.sqrt(242.0))
        rows.append({
            "strategy": label,
            "bal_days": len(bal_rets),
            "active_days": active_days,
            "cum_ret_pct": round(cum, 2),
            "max_dd_pct": round(dd, 2),
            "sharpe": round(sh, 3),
            "turnover_sum": round(total_turn, 2),
        })
    return rows


def decide_style_weights(sig_row: dict[str, float], spec: FactorTimingSpec, style_counts_dt: dict[str, int]) -> dict[str, float]:
    """根据 T 日纯因果多弱信号得分决定三条风格的相对权重（总和 <= 1.0，余量休眠回防守 ETF）。"""
    if spec.mode == "baseline" or spec.sat_cap <= 0.0:
        return {}
    if spec.mode == "ew_3style":
        avail = [s for s in STYLES if style_counts_dt.get(s, 0) >= 2]
        return {s: 1.0 / len(avail) for s in avail} if avail else {}

    scores: dict[str, float] = {}
    for s in STYLES:
        cnt = style_counts_dt.get(s, 0)
        # 超跌急杀需要成批错杀脉冲 (>= 15 只)，避免个股孤立暴雷
        if s == "oversold" and cnt < 15:
            continue
        if cnt < 2:
            continue
        cr = float(sig_row.get(f"{s}_crowd", 0.5))
        if cr > spec.crowd_cap:
            continue
        if spec.mode == "mom_only":
            sc = float(sig_row.get(f"{s}_s_mom{spec.mom_win}", 0.5))
        elif spec.mode == "crowd_only":
            sc = float(sig_row.get(f"{s}_s_crowd", 0.5))
        elif spec.mode == "val_only":
            sc = float(sig_row.get(f"{s}_s_val", 0.5))
        else:
            sc = float(sig_row.get(f"{s}_combo{spec.mom_win}", 0.5))
        if sc >= spec.score_thresh:
            scores[s] = sc

    if not scores:
        return {}
    if spec.mode == "combo3_wt":
        # 按超出门槛的净得分加权，强风格高权、弱风格低权
        excess = {s: max(0.02, v - spec.score_thresh + 0.05) for s, v in scores.items()}
        tot = sum(excess.values())
        return {s: v / tot for s, v in excess.items()}
    best_s = max(scores, key=lambda k: scores[k])
    return {best_s: 1.0}


def simulate_ar48_factor_timing(
    env: dict[str, Any],
    ft_cache: dict[str, Any],
    *,
    start_date: str,
    end_date: str,
    sl_wb: dict[str, Any],
    spec: FactorTimingSpec,
    rebal_every: int = 5,
    anchor_phase: int = 0,
    lot_mode: bool = False,
    capital_yuan: float = 100_000.0,
    min_rebal_gap_yuan: float = 1800.0,
    spec_schedule_fn: Callable[[str], FactorTimingSpec] | None = None,
) -> tuple[pd.Series, dict[str, Any]]:
    """完整物理单账户 AR4.8 + 平衡期三风格因子拥挤度择时仿真引擎。"""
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

    signals_by_dt = ft_cache["signals_by_dt"]
    style_cands = ft_cache["style_cands"]
    style_counts = ft_cache["style_counts"]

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

    cash = 1.0
    stock_pos: dict[str, StockPos] = {}
    sat_pos: dict[str, SatPos] = {}
    etf_shares: dict[str, float] = {}
    pending_stock_buys: list[dict[str, Any]] = []
    pending_sat_orders: list[tuple[dict[str, Any], str, float, int]] = []  # (cand, style, slot_weight, max_hold)
    etf_target_norm: dict[str, float] = {}

    days_since_rebal = rebal_every
    days_since_ft_eval = 999
    active_style_weights: dict[str, float] = {}
    panic_ab_val = 0.0
    panic_cooldown_rem = 0
    panic_ab_triggers = 0
    stock_trades = 0
    sat_trades = 0
    sat_closed_rets: list[float] = []
    sat_style_trades: dict[str, int] = {s: 0 for s in STYLES}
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

        # A. 除权除息
        for pos_dict in (stock_pos, sat_pos):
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

        # B. 评估 ETF 目标权重（5 日轮动锁，零改动）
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

        # C1a. 进攻股票退出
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

        # C1b. 平衡卫星腿退出
        pab_ev = sl_wb_w.get(dt)
        pab_entering_today = bool(pab_ev is not None and pab_ev.get("is_entry") and panic_ab_val <= 1e-9 and (not is_off_prev))
        if sat_pos:
            to_sell_sat: list[tuple[str, str]] = []
            for code, spos in sat_pos.items():
                px_t = px_lookup.get((code, dt))
                if px_t is None:
                    continue
                op, _hi, _lo, _cl, prev_cl = px_t
                if op <= 0 or (prev_cl > 0 and op <= prev_cl * 0.905):
                    continue
                ret_prev = (spos.last_close / spos.entry_px) - 1.0
                peak_gain = (spos.peak_close / spos.entry_px) - 1.0
                dd_peak = (spos.last_close / spos.peak_close) - 1.0
                s_reason = ""
                if reg_prev in ("defensive", "extreme_panic"):
                    s_reason = "regime_def_exit"
                elif pab_entering_today:
                    s_reason = "yield_to_panic"
                elif is_off_prev:
                    s_reason = "yield_to_offensive"
                elif ret_prev <= active_spec.hard_stop_pct:
                    s_reason = "hard_stop"
                elif active_spec.trail_arm_pct > 0.0 and peak_gain >= active_spec.trail_arm_pct and dd_peak <= -active_spec.trail_dd_pct:
                    s_reason = "trail_stop"
                elif spos.days_held >= spos.max_hold:
                    s_reason = "rebal_expire"
                elif (days_since_ft_eval == 0) and (spos.style not in active_style_weights):
                    s_reason = "style_rotated_out"
                if s_reason:
                    to_sell_sat.append((code, s_reason))
            for code, _ in to_sell_sat:
                spos = sat_pos.pop(code)
                op = px_lookup[(code, dt)][0]
                cash += spos.shares * op * (1.0 - sell_cost)
                net_r = (op * (1.0 - sell_cost)) / (spos.entry_px / (1.0 - buy_cost)) - 1.0
                sat_closed_rets.append(net_r)

        cur_stock_val_open = sum(
            pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
            for c, pos in stock_pos.items()
        )
        cur_sat_val_open = sum(
            pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
            for c, pos in sat_pos.items()
        )
        cur_etf_val_open = sum(sh * _etf_open(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        total_eq_open = cash + cur_stock_val_open + cur_sat_val_open + cur_etf_val_open + panic_ab_val

        # B2. 冰点 30m 半仓资金划转
        if pab_entering_today:
            target_pab = total_eq_open * 0.50
            _sell_etfs_for_cash(dt, target_pab)
            alloc_pab = min(target_pab, cash)
            if alloc_pab > 1e-6:
                cash -= alloc_pab
                panic_ab_val = alloc_pab
                panic_ab_triggers += 1
                panic_cooldown_rem = 6

        # C2a. 进攻个股开仓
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

        # C2b. 平衡卫星腿开仓（按月/双周择时得分分配仓位，同行业限 1）
        if (
            pending_sat_orders
            and reg_prev == "balanced"
            and active_spec.mode != "baseline"
            and active_spec.sat_cap > 0.0
            and panic_ab_val <= 1e-9
            and panic_cooldown_rem <= 0
        ):
            for cand, st_tag, slot_ratio, mh in pending_sat_orders:
                code = cand["code"]
                if code in sat_pos or code in stock_pos or len(sat_pos) >= active_spec.max_slots:
                    continue
                if cand["ind"] and any(p.industry == cand["ind"] for p in sat_pos.values()):
                    continue
                px_t = px_lookup.get((code, dt))
                if px_t is None:
                    continue
                op, _hi, _lo, _cl, prev_cl = px_t
                if op <= 0 or (prev_cl > 0 and op >= prev_cl * 1.095):
                    continue
                cur_sat_val_now = sum(
                    pos.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else pos.last_close)
                    for c, pos in sat_pos.items()
                )
                rem_budget = max(0.0, total_eq_open * active_spec.sat_cap - cur_sat_val_now - cur_stock_val_open)
                target_notional = min(total_eq_open * slot_ratio, rem_budget)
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
                sat_pos[code] = SatPos(
                    code=code,
                    name=cand["name"],
                    industry=cand["ind"] or "未分类",
                    style=st_tag,
                    shares=shares,
                    entry_px=op,
                    entry_date=dt,
                    signal_date=prev_dt,
                    peak_close=op,
                    last_close=op,
                    max_hold=mh,
                )
                sat_trades += 1
                sat_style_trades[st_tag] = sat_style_trades.get(st_tag, 0) + 1
        pending_sat_orders = []

        # C3. ETF 配置（剩余资金全额投入现役 AllVol_18% 逆波 ETF）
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

        # D. 收盘市值与冰点推进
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

        sat_val_close = 0.0
        for code, spos in sat_pos.items():
            px_t = px_lookup.get((code, dt))
            if px_t is not None and px_t[3] > 0:
                spos.last_close = px_t[3]
                if spos.last_close > spos.peak_close:
                    spos.peak_close = spos.last_close
            spos.days_held += 1
            sat_val_close += spos.shares * spos.last_close

        e_val_close = sum(sh * _etf_close(dt, c) for c, sh in etf_shares.items() if sh > 1e-12)
        total_eq_close = cash + s_val_close + sat_val_close + e_val_close + panic_ab_val
        nav_list.append(total_eq_close)

        if reg_prev == "balanced":
            bal_daily_rets.append(total_eq_close / max(1e-9, nav_list[-2]) - 1.0)

        # E. T日收盘选股（Strict T -> T+1）
        today_reg = reg_map.get(dt, "balanced")
        today_sig = sig_map.get(dt, {})
        today_cap = etf3._cap_ar45(dt, today_reg, today_sig)
        next_spec = spec_schedule_fn(dt) if spec_schedule_fn is not None else spec

        if today_reg in ("offensive", "extreme_offensive") and today_cap > 0:
            cands = off_cands_cache.get(dt)
            if cands:
                pending_stock_buys = cands
            days_since_ft_eval = 999
            active_style_weights = {}
        elif today_reg == "balanced" and next_spec.mode != "baseline" and panic_ab_val <= 1e-9 and panic_cooldown_rem <= 0:
            days_since_ft_eval += 1
            if days_since_ft_eval >= next_spec.rebal_days:
                days_since_ft_eval = 0
                # 检查 ETF 贫瘠度门禁（仅当当前防守 ETF 目标中十年国债被迫权重 >= barren_bond_min 时才开攻击腿）
                etf_today_w = _pick_etf_weighted(dt, today_reg, today_sig)
                bond_w_today = float(etf_today_w.get(SAFE_BOND_CODE, 0.0))
                if bond_w_today >= next_spec.barren_bond_min:
                    sig_row = signals_by_dt.get(dt, {})
                    cnt_dt = {s: style_counts[s].get(dt, 0) for s in STYLES}
                    active_style_weights = decide_style_weights(sig_row, next_spec, cnt_dt)
                else:
                    active_style_weights = {}

            # 若有激活风格且尚有空槽，生成次日开盘买单
            if active_style_weights and len(sat_pos) < next_spec.max_slots:
                orders: list[tuple[dict[str, Any], str, float, int]] = []
                # 按权重分配槽位
                sorted_styles = sorted(active_style_weights.items(), key=lambda x: x[1], reverse=True)
                rem_slots = next_spec.max_slots - len(sat_pos)
                if len(sorted_styles) == 1:
                    st_name, _ = sorted_styles[0]
                    slot_w_s = next_spec.sat_cap / max(1, next_spec.max_slots)
                    mh = next_spec.hold_days_override or (5 if st_name == "oversold" else next_spec.rebal_days)
                    for c in style_cands[st_name].get(dt, [])[:8]:
                        orders.append((c, st_name, slot_w_s, mh))
                else:
                    # 多风格动态配权：按权重依次轮流排入候选，每风格按比例给预算
                    for st_name, sw in sorted_styles:
                        if rem_slots <= 0:
                            break
                        n_for_s = max(1, int(round(next_spec.max_slots * sw)))
                        slot_w_s = (next_spec.sat_cap * sw) / max(1, n_for_s)
                        mh = next_spec.hold_days_override or (5 if st_name == "oversold" else next_spec.rebal_days)
                        for c in style_cands[st_name].get(dt, [])[: n_for_s + 2]:
                            orders.append((c, st_name, slot_w_s, mh))
                pending_sat_orders = orders
        else:
            days_since_ft_eval = 999
            active_style_weights = {}

    nav = pd.Series(nav_list, index=dates, dtype=float)
    bal_comp = 1.0
    for r in bal_daily_rets:
        bal_comp *= (1.0 + r)
    wins = [r for r in sat_closed_rets if r > 0]
    losses = [-r for r in sat_closed_rets if r < 0]
    pf = (sum(wins) / sum(losses)) if losses else (99.0 if wins else 0.0)
    win_rate = (len(wins) / len(sat_closed_rets) * 100.0) if sat_closed_rets else 0.0

    meta = {
        "spec_id": spec.spec_id,
        "mode": spec.mode,
        "stock_trades": stock_trades,
        "panic_ab_triggers": panic_ab_triggers,
        "sat_trades": sat_trades,
        "sat_win_rate_pct": round(win_rate, 1),
        "sat_pf": round(pf, 2),
        "sat_style_trades": sat_style_trades,
        "bal_leg_comp_ret_pct": round((bal_comp - 1.0) * 100.0, 2),
        "etf_order_count": etf_order_count,
    }
    return nav, meta


def verify_baseline_equivalence(env: dict[str, Any], ft_cache: dict[str, Any], sl_wb: dict[str, Any]) -> None:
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
    b0 = FactorTimingSpec("B0_baseline", "baseline")
    nav_new, meta_new = simulate_ar48_factor_timing(env, ft_cache, start_date=dates[0], end_date=dates[-1], sl_wb=sl_wb, spec=b0)
    diff = float(np.max(np.abs(nav_ref.to_numpy() - nav_new.to_numpy())))
    assert diff < 1e-12, f"Equivalence mismatch! max_diff={diff}"
    assert meta_ref["stock_trades"] == meta_new["stock_trades"]
    assert meta_ref["panic_ab_triggers"] == meta_new["panic_ab_triggers"]
    print(f"[Equivalence PASS] {dates[0]}~{dates[-1]}: max_diff={diff:.2e}, stock_trades={meta_new['stock_trades']}, panic={meta_new['panic_ab_triggers']}", flush=True)


def run_phase_layer1() -> None:
    t0 = time.time()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"=== [Layer 1: 方案一 · 三风格多弱信号+拥挤度择时] {MODERN_START} ~ {PRE_VAULT_END}（黑箱 {VAULT_START}+ 零加载）===", flush=True)

    env = etf3.load_isolated_modern_env(MODERN_START, PRE_VAULT_END, include_commodity=True, use_layer1_cache=True)
    dates = env["dates"]
    ft_cache = build_factor_timing_cache(max_date=PRE_VAULT_END)

    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])
    sl_wb_pre = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
    verify_baseline_equivalence(env, ft_cache, sl_wb_pre)

    # 诊断 A：脱离 AR4.8 独立检验 3 风格宽池多弱信号择时 vs 等权 vs 单信号
    print("\n[Diag A] 独立宽池检验（脱离 AR4.8 · 仅统计 balanced 期 383 天，扣 0.25% 换手摩擦）...", flush=True)
    diag_rows = diagnose_pure_factor_timing_in_balanced(ft_cache, env["reg_map"], MODERN_START, PRE_VAULT_END)
    for dr in diag_rows:
        print(
            f"  {dr['strategy']:22s} | act={dr['active_days']:3d}/{dr['bal_days']}d | "
            f"cum={dr['cum_ret_pct']:+6.2f}% | DD={dr['max_dd_pct']:5.2f}% | Sh={dr['sharpe']:+6.3f} | turn={dr['turnover_sum']:5.2f}",
            flush=True,
        )
    _write_csv(diag_rows, REPORT_DIR / "ar48_bal_ft_l1_pure_diag.csv")

    specs = make_candidate_grid()
    spec_by_id = {s.spec_id: s for s in specs}
    b0_spec = spec_by_id["B0_baseline"]

    with etf3.scale_costs(1.0, "full"):
        sl_1x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)
        sl_18m_1x = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if d >= WF_OOS_START], env["breadth_map"], env["by_date_pit"], sel_pan)
    with etf3.scale_costs(3.0, "full"):
        sl_3x = bb_mod._build_ar46_panic_30m_sleeve_map(dates, env["breadth_map"], env["by_date_pit"], sel_pan)

    # Step 1.1: 全 18 组 × 5 相位均值横向诊断
    print("\n[Step 1.1] 18 组方案合入 AR4.8 物理单账户 × 5 锚点相位去运气 (2022-01 ~ 2025-06)...", flush=True)
    l1_rows: list[dict[str, Any]] = []
    b0_ph35, b0_ph18 = [], []

    for sp in specs:
        r35, dd35, cal35, sh35, r18, cal18, cal35_3x, bal_legs = [], [], [], [], [], [], [], []
        meta0: dict[str, Any] = {}
        with etf3.scale_costs(1.0, "full"):
            for ph in range(5):
                nav, meta = simulate_ar48_factor_timing(env, ft_cache, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_1x, spec=sp, anchor_phase=ph)
                ev = _eval_nav(nav)
                ev18 = etf3.slice_metrics(nav, dates, WF_OOS_START, PRE_VAULT_END)
                r35.append(ev["cum_ret_pct"])
                dd35.append(ev["max_dd_pct"])
                cal35.append(ev["calmar"])
                sh35.append(ev["sharpe"])
                r18.append(ev18["cum_ret_pct"])
                cal18.append(ev18["calmar"])
                bal_legs.append(meta["bal_leg_comp_ret_pct"])
                if ph == 0:
                    meta0 = meta
            nav_lot, _ = simulate_ar48_factor_timing(
                env, ft_cache, start_date=WF_OOS_START, end_date=PRE_VAULT_END, sl_wb=sl_18m_1x, spec=sp,
                anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
            )
            ev_lot = _eval_nav(nav_lot)
        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = simulate_ar48_factor_timing(env, ft_cache, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_3x, spec=sp, anchor_phase=ph)
                cal35_3x.append(_eval_nav(nav3)["calmar"])

        if sp.mode == "baseline":
            b0_ph35, b0_ph18 = list(r35), list(r18)
        w35 = sum(1 for a, b in zip(r35, b0_ph35) if a > b + 1e-6)
        w18 = sum(1 for a, b in zip(r18, b0_ph18) if a > b + 1e-6)
        st_tr = meta0.get("sat_style_trades") or {}
        row = {
            "spec_id": sp.spec_id,
            "mode": sp.mode,
            "ret35_mean": round(float(np.mean(r35)), 2),
            "dd35_mean": round(float(np.mean(dd35)), 2),
            "cal35_mean": round(float(np.mean(cal35)), 3),
            "cal35_3x_mean": round(float(np.mean(cal35_3x)), 3),
            "sh35_mean": round(float(np.mean(sh35)), 3),
            "win_ph_35y": w35,
            "ret18_mean": round(float(np.mean(r18)), 2),
            "cal18_mean": round(float(np.mean(cal18)), 3),
            "win_ph_18m": w18,
            "lot18_ret": ev_lot["cum_ret_pct"],
            "lot18_cal": ev_lot["calmar"],
            "bal_leg_ret_mean": round(float(np.mean(bal_legs)), 2),
            "sat_trades": meta0.get("sat_trades", 0),
            "sat_wr": meta0.get("sat_win_rate_pct", 0.0),
            "sat_pf": meta0.get("sat_pf", 0.0),
            "tr_mainline": st_tr.get("mainline", 0),
            "tr_value": st_tr.get("value_qual", 0),
            "tr_oversold": st_tr.get("oversold", 0),
        }
        l1_rows.append(row)
        print(
            f"  {sp.spec_id:27s} | 3.5Y:{row['ret35_mean']:+6.2f}% DD:{row['dd35_mean']:5.2f}% Cal:{row['cal35_mean']:.3f} "
            f"3xCal:{row['cal35_3x_mean']:.3f} ({w35}/5) | 18m:{row['ret18_mean']:+6.2f}% ({w18}/5) | "
            f"BAL:{row['bal_leg_ret_mean']:+6.2f}% tr={row['sat_trades']:3d}(M{row['tr_mainline']}/V{row['tr_value']}/O{row['tr_oversold']}) PF={row['sat_pf']:4.2f}",
            flush=True,
        )
    _write_csv(l1_rows, REPORT_DIR / "ar48_bal_ft_l1_5phase.csv")

    # Step 1.2: Rolling 2Y -> Next 6M 滚动定型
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
            tr0 = 0
            with etf3.scale_costs(1.0, "full"):
                for ph in range(5):
                    nav, meta = simulate_ar48_factor_timing(env, ft_cache, start_date=tr_s, end_date=tr_e, sl_wb=sl_f1, spec=sp, anchor_phase=ph)
                    ev = _eval_nav(nav)
                    c1s.append(ev["calmar"])
                    r1s.append(ev["cum_ret_pct"])
                    d1s.append(ev["max_dd_pct"])
                    sh1s.append(ev["sharpe"])
                    if ph == 0:
                        tr0 = meta["sat_trades"]
            with etf3.scale_costs(3.0, "full"):
                for ph in range(5):
                    nav3, _ = simulate_ar48_factor_timing(env, ft_cache, start_date=tr_s, end_date=tr_e, sl_wb=sl_f3, spec=sp, anchor_phase=ph)
                    c3s.append(_eval_nav(nav3)["calmar"])
            f_rows.append({
                "fold": step, "spec_id": sp.spec_id, "mode": sp.mode,
                "ret_1x": round(float(np.mean(r1s)), 2), "dd_1x": round(float(np.mean(d1s)), 2),
                "cal_1x": round(float(np.mean(c1s)), 4), "cal_3x": round(float(np.mean(c3s)), 4),
                "sh_1x": round(float(np.mean(sh1s)), 4), "sat_trades": tr0,
            })
        fdf = pd.DataFrame(f_rows)
        b0_r = fdf[fdf["spec_id"] == "B0_baseline"].iloc[0]
        fdf["d_cal1"] = fdf["cal_1x"] - float(b0_r["cal_1x"])
        fdf["d_cal3"] = fdf["cal_3x"] - float(b0_r["cal_3x"])
        fdf["d_dd"] = fdf["dd_1x"] - float(b0_r["dd_1x"])
        fdf["score_J"] = 0.5 * fdf["d_cal1"] + 0.5 * fdf["d_cal3"] + 0.1 * (fdf["sh_1x"] - float(b0_r["sh_1x"]))
        # 仅在多弱信号组合族 (combo3_top1 / combo3_wt) 里选优，保证方案一纯粹性
        active = fdf[fdf["mode"].isin(["combo3_top1", "combo3_wt"]) & (fdf["sat_trades"] >= 6)].sort_values(["score_J", "d_cal3"], ascending=False)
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
        }
        fold_rows_all.extend(fdf.to_dict("records"))
        print(
            f"  [{step:14s}] B0={b0_r['ret_1x']:+6.2f}%/Cal {b0_r['cal_1x']:.3f} | "
            f"Top1={top['spec_id']:26s} {top['ret_1x']:+6.2f}%/Cal {top['cal_1x']:.3f} "
            f"(dCal1={top['d_cal1']:+.3f}, dCal3={top['d_cal3']:+.3f}, dDD={top['d_dd']:+.2f}pp) -> {'PASS' if passed else 'FALLBACK_B0'}",
            flush=True,
        )
    _write_csv(fold_rows_all, REPORT_DIR / "ar48_bal_ft_wf_folds.csv")

    # Step 1.3: 18m 滚动 OOS
    def _make_wf_sched(gated: bool) -> Callable[[str], FactorTimingSpec]:
        def _fn(dt: str) -> FactorTimingSpec:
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
                nav, _ = simulate_ar48_factor_timing(env, ft_cache, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_1x, spec=b0_spec, anchor_phase=ph, spec_schedule_fn=sched)
                m18 = etf3.slice_metrics(nav, dates, WF_OOS_START, PRE_VAULT_END)
                r18.append(m18["cum_ret_pct"])
                dd18.append(m18["max_dd_pct"])
                c18_1.append(m18["calmar"])
                for fc in ROLLING_WF_STEPS:
                    h_rets[fc["step"]].append(etf3.slice_metrics(nav, dates, fc["oos_start"], fc["oos_end"])["cum_ret_pct"])
            nav_lot, _ = simulate_ar48_factor_timing(
                env, ft_cache, start_date=WF_OOS_START, end_date=PRE_VAULT_END, sl_wb=sl_18m_1x, spec=b0_spec,
                anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0, spec_schedule_fn=sched,
            )
            ev_lot = _eval_nav(nav_lot)
        with etf3.scale_costs(3.0, "full"):
            for ph in range(5):
                nav3, _ = simulate_ar48_factor_timing(env, ft_cache, start_date=MODERN_START, end_date=PRE_VAULT_END, sl_wb=sl_3x, spec=b0_spec, anchor_phase=ph, spec_schedule_fn=sched)
                c18_3.append(etf3.slice_metrics(nav3, dates, WF_OOS_START, PRE_VAULT_END)["calmar"])
        row = {
            "challenger": label,
            "oos18_ret_mean": round(float(np.mean(r18)), 2),
            "oos18_dd_mean": round(float(np.mean(dd18)), 2),
            "oos18_cal_1x": round(float(np.mean(c18_1)), 3),
            "oos18_cal_3x": round(float(np.mean(c18_3)), 3),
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
    _write_csv(wf_oos_rows, REPORT_DIR / "ar48_bal_ft_wf_oos.csv")

    vf = fold_picks["VaultFreeze_2Y"]
    frozen_spec = spec_by_id[vf["top_spec_id"]]
    df_l1 = pd.DataFrame(l1_rows)
    barren_best_id = str(
        df_l1[df_l1["spec_id"].str.startswith("FT3_barren")].sort_values(["cal35_3x_mean", "cal35_mean"], ascending=False).iloc[0]["spec_id"]
    )

    b0_oos = next(x for x in wf_oos_rows if x["challenger"] == "B0_baseline")
    wf_f = next(x for x in wf_oos_rows if x["challenger"] == "WF_Forced")
    l1_checks = {
        "wf_oos_cal1x_beat_b0": bool(wf_f["oos18_cal_1x"] > b0_oos["oos18_cal_1x"]),
        "wf_oos_cal3x_beat_b0": bool(wf_f["oos18_cal_3x"] > b0_oos["oos18_cal_3x"]),
        "wf_oos_lot10w_beat_b0": bool(wf_f["lot18_cal"] >= b0_oos["lot18_cal"]),
        "wf_half_year_win_ge2": bool(sum(1 for k in ("h24_1", "h24_2", "h25_1") if wf_f[k] > b0_oos[k]) >= 2),
        "vault_freeze_fold_pass": bool(vf["passed_gate"]),
    }
    gate1_pass = all(l1_checks.values())

    lock_payload = {
        "schema": "ar48_bal_ft_frozen_lock/1",
        "created_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "gate1_pass": gate1_pass,
        "gate1_checks": l1_checks,
        "fold_picks": fold_picks,
        "frozen_challenger": asdict(frozen_spec),
        "barren_best_l1": asdict(spec_by_id[barren_best_id]),
        "pure_diag_l1": diag_rows,
    }
    raw_sig = json.dumps(lock_payload["frozen_challenger"], sort_keys=True, ensure_ascii=False).encode("utf-8")
    lock_payload["frozen_sha256"] = hashlib.sha256(raw_sig).hexdigest()
    LOCK_PATH.write_text(json.dumps(lock_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"\n[Layer 1 DONE in {time.time() - t0:.1f}s] Gate1={'PASS' if gate1_pass else 'FAIL'} {l1_checks}\n"
        f"  Frozen Challenger: {frozen_spec.spec_id} (SHA256={lock_payload['frozen_sha256'][:12]}...)\n"
        f"  Barren Gate Best L1: {barren_best_id}",
        flush=True,
    )


def run_phase_layer2_vault(allow_if_gate1_fail: bool = False) -> None:
    t0 = time.time()
    assert LOCK_PATH.is_file(), f"Missing frozen lock: {LOCK_PATH}"
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    if (not lock.get("gate1_pass")) and (not allow_if_gate1_fail):
        print("[Layer 2 BLOCKED] Gate 1 FAIL. Pass --allow-if-gate1-fail for diagnostic one-shot unboxing.", flush=True)
        return

    frozen_spec = FactorTimingSpec(**lock["frozen_challenger"])
    barren_spec = FactorTimingSpec(**lock["barren_best_l1"])
    b0_spec = FactorTimingSpec("B0_baseline", "baseline")
    ew_spec = FactorTimingSpec("EW_3style_m20_c30", "ew_3style", rebal_days=20, sat_cap=0.30, max_slots=3, score_thresh=0.0, crowd_cap=1.0)

    print(
        f"=== [Layer 2: 方案一黑箱金库一次性开箱] {VAULT_START} ~ {VAULT_END} ===\n"
        f"  Frozen Challenger: {frozen_spec.spec_id} (SHA256={lock['frozen_sha256'][:12]}...)",
        flush=True,
    )
    env = etf3.load_isolated_modern_env(MODERN_START, VAULT_END, include_commodity=True, use_layer1_cache=False)
    dates = env["dates"]
    ft_cache = build_factor_timing_cache(max_date=VAULT_END)
    sel_pan = etf3.build_panic_whitebox_selector(env["pv_corr_lookup"])

    print("\n[Diag A - Vault] 独立宽池在金库 balanced 期表现...", flush=True)
    diag_v = diagnose_pure_factor_timing_in_balanced(ft_cache, env["reg_map"], VAULT_START, VAULT_END)
    for dr in diag_v:
        print(
            f"  {dr['strategy']:22s} | act={dr['active_days']:3d}/{dr['bal_days']}d | "
            f"cum={dr['cum_ret_pct']:+6.2f}% | DD={dr['max_dd_pct']:5.2f}% | Sh={dr['sharpe']:+6.3f}",
            flush=True,
        )

    test_specs = [b0_spec, ew_spec, frozen_spec]
    if barren_spec.spec_id not in {s.spec_id for s in test_specs}:
        test_specs.append(barren_spec)

    vault_rows: list[dict[str, Any]] = []
    for cost_mode, cost_lbl, mult in [("full", "1x", 1.0), ("full", "3x_full", 3.0), ("slippage_only", "3x_slip", 3.0)]:
        print(f"\n--- [Vault Cost Tier: {cost_lbl}] ---", flush=True)
        with etf3.scale_costs(mult, cost_mode):
            sl_v17 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if VAULT_START <= d <= VAULT_END], env["breadth_map"], env["by_date_pit"], sel_pan)
            sl_v26 = bb_mod._build_ar46_panic_30m_sleeve_map([d for d in dates if SUB_2026_START <= d <= VAULT_END], env["breadth_map"], env["by_date_pit"], sel_pan)

            for sp in test_specs:
                r17, dd17, cal17, sh17, r26, dd26, cal26, bal17 = [], [], [], [], [], [], [], []
                m0: dict[str, Any] = {}
                for ph in range(5):
                    nav17, meta17 = simulate_ar48_factor_timing(env, ft_cache, start_date=VAULT_START, end_date=VAULT_END, sl_wb=sl_v17, spec=sp, anchor_phase=ph)
                    ev17 = _eval_nav(nav17)
                    r17.append(ev17["cum_ret_pct"])
                    dd17.append(ev17["max_dd_pct"])
                    cal17.append(ev17["calmar"])
                    sh17.append(ev17["sharpe"])
                    bal17.append(meta17["bal_leg_comp_ret_pct"])
                    if ph == 0:
                        m0 = meta17
                    nav26, _ = simulate_ar48_factor_timing(env, ft_cache, start_date=SUB_2026_START, end_date=VAULT_END, sl_wb=sl_v26, spec=sp, anchor_phase=ph)
                    ev26 = _eval_nav(nav26)
                    r26.append(ev26["cum_ret_pct"])
                    dd26.append(ev26["max_dd_pct"])
                    cal26.append(ev26["calmar"])

                nav_lot, _ = simulate_ar48_factor_timing(
                    env, ft_cache, start_date=VAULT_START, end_date=VAULT_END, sl_wb=sl_v17, spec=sp,
                    anchor_phase=0, lot_mode=True, capital_yuan=100_000.0, min_rebal_gap_yuan=1800.0,
                )
                ev_lot = _eval_nav(nav_lot)
                st_tr = m0.get("sat_style_trades") or {}
                row = {
                    "cost_tier": cost_lbl,
                    "spec_id": sp.spec_id,
                    "v17_ret_mean": round(float(np.mean(r17)), 2),
                    "v17_dd_mean": round(float(np.mean(dd17)), 2),
                    "v17_cal_mean": round(float(np.mean(cal17)), 3),
                    "v26_ret_mean": round(float(np.mean(r26)), 2),
                    "v26_dd_mean": round(float(np.mean(dd26)), 2),
                    "v26_cal_mean": round(float(np.mean(cal26)), 3),
                    "lot17_ret": ev_lot["cum_ret_pct"],
                    "lot17_cal": ev_lot["calmar"],
                    "bal_leg_ret_mean": round(float(np.mean(bal17)), 2),
                    "sat_trades": m0.get("sat_trades", 0),
                    "sat_pf": m0.get("sat_pf", 0.0),
                    "tr_mix": f"M{st_tr.get('mainline', 0)}/V{st_tr.get('value_qual', 0)}/O{st_tr.get('oversold', 0)}",
                }
                vault_rows.append(row)
                print(
                    f"  {sp.spec_id:27s} | V17:{row['v17_ret_mean']:+6.2f}% DD:{row['v17_dd_mean']:5.2f}% Cal:{row['v17_cal_mean']:.3f} | "
                    f"2026:{row['v26_ret_mean']:+6.2f}% Cal:{row['v26_cal_mean']:.3f} | Lot10w:{row['lot17_ret']:+6.2f}%/Cal:{row['lot17_cal']:.3f} | "
                    f"BAL:{row['bal_leg_ret_mean']:+6.2f}% tr={row['sat_trades']}({row['tr_mix']}) PF={row['sat_pf']:.2f}",
                    flush=True,
                )

    # 远古 2020~2021 压力底线
    print(f"\n--- [Ancient Stress Floor: {STRESS_START} ~ {STRESS_END}] ---", flush=True)
    env_st = etf3.load_isolated_modern_env(STRESS_START, STRESS_END, include_commodity=False, use_layer1_cache=False)
    sel_pan_st = etf3.build_panic_whitebox_selector(env_st["pv_corr_lookup"])
    sl_st = bb_mod._build_ar46_panic_30m_sleeve_map(env_st["dates"], env_st["breadth_map"], env_st["by_date_pit"], sel_pan_st)
    stress_rows = []
    with etf3.scale_costs(1.0, "full"):
        for sp in test_specs:
            nav_st, meta_st = simulate_ar48_factor_timing(env_st, ft_cache, start_date=STRESS_START, end_date=STRESS_END, sl_wb=sl_st, spec=sp, anchor_phase=0)
            ev_st = _eval_nav(nav_st)
            srow = {
                "spec_id": sp.spec_id, "stress_ret_pct": ev_st["cum_ret_pct"],
                "stress_dd_pct": ev_st["max_dd_pct"], "stress_calmar": ev_st["calmar"],
                "sat_trades": meta_st["sat_trades"], "sat_pf": meta_st["sat_pf"],
            }
            stress_rows.append(srow)
            print(f"  {sp.spec_id:27s} | 2020~2021:{srow['stress_ret_pct']:+6.2f}% DD:{srow['stress_dd_pct']:5.2f}% Cal:{srow['stress_calmar']:.3f} tr={srow['sat_trades']} PF={srow['sat_pf']:.2f}", flush=True)

    _write_csv(vault_rows, REPORT_DIR / "ar48_bal_ft_vault_results.csv")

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
        "schema": "ar48_bal_ft_vault_receipt/1",
        "unboxed_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "frozen_spec_id": frozen_spec.spec_id,
        "frozen_sha256": lock["frozen_sha256"],
        "gate1_pass": bool(lock.get("gate1_pass")),
        "vault_pass": vault_pass,
        "vault_checks": vault_checks,
        "final_verdict": final_verdict,
        "pure_diag_vault": diag_v,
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
