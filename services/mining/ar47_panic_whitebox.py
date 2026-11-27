# -*- coding: utf-8 -*-
"""AR4.7 冰点 30m 透明双因子白盒评分模块（零 ML 依赖、零额外 SQL，后端与 Worker 通用）。

7 年零杠杆物理单账户实证：
- 仅作用于极端冰点（前日市场宽度 <= 18% 且盘中 30m 放量阳线确认）短持有腿（<= 5 日）；
- 在现役 F2A / F3A 合格池内部叠加两个高正交透明因子：
  1. `pit_roe` (+0.30 池内百分位)：严格 PIT 最新季报净资产收益率；
  2. `-corr_pv_5d` (+0.25 池内百分位)：近 5 日量价相关性取负（规避放量滞涨/派发，偏好缩量抗跌）。
- 7 年冰点盈亏比 PF 2.19 -> 2.66（去 Top1: 1.76 -> 2.15；3x 滑点: 2.05 vs 1.67；最差单战役 -7.23% -> -6.90%）。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

PANIC_WB_ROE_WEIGHT = 0.30
PANIC_WB_NEG_CORR_PV5_WEIGHT = 0.25


def compute_corr_pv_5d_from_kline(
    kline_df: pd.DataFrame,
    *,
    price_col: str = "close",
) -> pd.Series:
    """直接基于现有 70 日日线 DataFrame 向量化计算近 5 日量价相关性 `corr_pv_5d`。"""
    if kline_df is None or kline_df.empty:
        return pd.Series(dtype=np.float32)

    work = kline_df[["code", "trade_date", price_col, "amount"]].copy()
    work["_orig_idx"] = kline_df.index
    work = work.sort_values(["code", "trade_date"], kind="mergesort")
    work["_px"] = pd.to_numeric(work[price_col], errors="coerce").astype(float)
    work["_log_amt"] = np.log1p(np.maximum(pd.to_numeric(work["amount"], errors="coerce").fillna(0.0).astype(float), 0.0))

    parts: list[pd.Series] = []
    for _, grp in work.groupby("code", sort=False):
        s = grp["_px"].rolling(5, min_periods=4).corr(grp["_log_amt"])
        s.index = grp["_orig_idx"]
        parts.append(s)

    if not parts:
        return pd.Series(np.nan, index=kline_df.index, dtype=np.float32)
    return pd.concat(parts).reindex(kline_df.index).astype(np.float32)


def apply_panic_whitebox_rerank(
    sub_df: pd.DataFrame,
    *,
    roe_col: str = "roe_pct",
    corr_pv5_col: str = "corr_pv_5d",
    roe_weight: float = PANIC_WB_ROE_WEIGHT,
    corr_weight: float = PANIC_WB_NEG_CORR_PV5_WEIGHT,
) -> pd.DataFrame:
    """在冰点 30m 合格池（F2A 或 F3A）内部叠加透明白盒重排，不改动海选门槛与 AI 排雷门禁。"""
    if sub_df is None or sub_df.empty:
        return pd.DataFrame() if sub_df is None else sub_df.copy()

    out = sub_df.copy()
    base_s = pd.to_numeric(out["score"], errors="coerce").fillna(0.5)
    out["ar47_base_score"] = base_s

    if len(out) >= 2:
        roe_v = pd.to_numeric(out.get(roe_col, np.nan), errors="coerce")
        roe_rk = roe_v.rank(pct=True).fillna(0.5) if roe_v.notna().sum() >= 2 else pd.Series(0.5, index=out.index)
        cpv_v = pd.to_numeric(out.get(corr_pv5_col, np.nan), errors="coerce")
        neg_cpv_rk = (-cpv_v).rank(pct=True).fillna(0.5) if cpv_v.notna().sum() >= 2 else pd.Series(0.5, index=out.index)
    else:
        roe_rk = pd.Series(0.5, index=out.index)
        neg_cpv_rk = pd.Series(0.5, index=out.index)

    out["ar47_wb_roe_pct"] = (roe_rk * 100.0).astype(np.float32)
    out["ar47_wb_neg_pv5_pct"] = (neg_cpv_rk * 100.0).astype(np.float32)
    out["score"] = (base_s + float(roe_weight) * roe_rk + float(corr_weight) * neg_cpv_rk).astype(np.float64)
    return out.sort_values("score", ascending=False)
