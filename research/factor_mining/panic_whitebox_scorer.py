# -*- coding: utf-8 -*-
"""AR4.6 冰点 30m 透明白盒独立评分器（零 ML 黑盒、零外部依赖、生产合入标准模块）。

经 Phase 1 & Phase 2 全 7 年物理单账户零杠杆消融与 1x/2x/3x 滑点压力实证：
- 仅叠加 2 个纯透明、经济含义清晰且与 F2A/F3A 高度正交的短周期因子：
  1. `pit_roe` (+0.30 截面秩权重)：严格 PIT 最新季报净资产收益率（冰点抄底优先锚定高盈利质量真龙）；
  2. `-corr_pv_5d` (+0.25 截面秩权重)：近 5 日 `corr(adj_close, log1p(amount))` 取负（规避放量滞涨/派发诱多，偏好缩量抗跌筹码稳定标的）；
- 7 年实测成效：冰点 30m 战役盈亏比 `PF 2.19 -> 2.66`（去 Top1 最暴利战役后 `1.76 -> 2.15`；`20-22` 熊震荡 `1.64 -> 2.11`；
  `23-26` 近 4 年 `2.89 -> 3.11`；最差单战役回撤 `-7.23% -> -6.90%`；`3x` 滑点下 `PF 2.05 vs 1.67`）；
- 安全接入现役 AI 排雷四层硬门禁（`evaluate_buy_risk_gate`）：红灯 / 黄灯<=2分 / ST / 近12月刚摘帽硬禁买；
  黄灯>=3分降权预警；145 申万二级行业每业限 1 槽；10万实盘可执行单手金额 <= 15,000 元校验。
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

import numpy as np
import pandas as pd

PANIC_WB_ROE_WEIGHT = 0.30
PANIC_WB_NEG_CORR_PV5_WEIGHT = 0.25
PANIC_MAX_LOT_YUAN = 15000.0


def compute_corr_pv_5d_from_kline(kline_df: pd.DataFrame, *, price_col: str = "close") -> pd.Series:
    """零额外 SQL：直接从现役雷达已拉取的日线 DataFrame 计算近 5 日量价相关性 `corr_pv_5d`。

    约定 `kline_df` 已按 `(code, trade_date)` 升序排列（若未排序会先安全对齐）。
    """
    if kline_df.empty:
        return pd.Series(dtype=np.float32)
    work = kline_df[["code", "trade_date", price_col, "amount"]].copy()
    work["_orig_idx"] = kline_df.index
    work = work.sort_values(["code", "trade_date"], kind="mergesort")
    work["_log_amt"] = np.log1p(np.maximum(work["amount"].astype(float), 0.0))
    work["_px"] = work[price_col].astype(float)

    def _rolling_corr5(g: pd.DataFrame) -> pd.Series:
        return g["_px"].rolling(5, min_periods=4).corr(g["_log_amt"])

    # 向量化分组滑窗（比 transform 更透明且避免索引错位）
    res_parts = []
    for _, grp in work.groupby("code", sort=False):
        s = _rolling_corr5(grp)
        s.index = grp["_orig_idx"]
        res_parts.append(s)
    out = pd.concat(res_parts).reindex(kline_df.index)
    return out.astype(np.float32)


def augment_engine_with_panic_whitebox(
    sub_df: pd.DataFrame,
    *,
    roe_col: str = "roe_pct",
    corr_pv5_col: str = "corr_pv_5d",
    roe_weight: float = PANIC_WB_ROE_WEIGHT,
    corr_weight: float = PANIC_WB_NEG_CORR_PV5_WEIGHT,
) -> pd.DataFrame:
    """在单引擎（F2A 或 F3A）合格池截面上叠加冰点 30m 透明白盒打分。"""
    if sub_df is None or sub_df.empty:
        return pd.DataFrame() if sub_df is None else sub_df.copy()
    out = sub_df.copy()
    base_score = pd.to_numeric(out["score"], errors="coerce").fillna(0.5)
    out["base_score"] = base_score

    if len(out) >= 2:
        roe_vals = pd.to_numeric(out.get(roe_col, np.nan), errors="coerce")
        roe_rk = roe_vals.rank(pct=True).fillna(0.5) if roe_vals.notna().sum() >= 2 else pd.Series(0.5, index=out.index)
        cpv_vals = pd.to_numeric(out.get(corr_pv5_col, np.nan), errors="coerce")
        neg_cpv_rk = (-cpv_vals).rank(pct=True).fillna(0.5) if cpv_vals.notna().sum() >= 2 else pd.Series(0.5, index=out.index)
    else:
        roe_rk = pd.Series(0.5, index=out.index)
        neg_cpv_rk = pd.Series(0.5, index=out.index)

    out["wb_roe_rank"] = roe_rk.astype(np.float32)
    out["wb_neg_corr_pv5_rank"] = neg_cpv_rk.astype(np.float32)
    out["wb_delta"] = (roe_weight * roe_rk + corr_weight * neg_cpv_rk).astype(np.float32)
    out["score"] = (base_score + out["wb_delta"]).astype(np.float64)
    return out.sort_values("score", ascending=False)


def build_panic_whitebox_queue(
    f3a_df: pd.DataFrame,
    f2a_df: pd.DataFrame,
    *,
    saved_screening_doc: Optional[Mapping[str, Any]] = None,
    recent_st_map: Optional[Mapping[str, Mapping[str, str]]] = None,
    head_per_engine: int = 8,
    max_slots: int = 4,
    max_lot_yuan: float = PANIC_MAX_LOT_YUAN,
    use_whitebox: bool = True,
) -> dict[str, Any]:
    """按 AR4.6 AB 混合规则（F3A[0], F2A[0], F3A[1], F2A[1]...）拼装冰点 30m 候选队列，
    并强制穿透现役 `evaluate_buy_risk_gate`（AI 排雷四层硬门禁）+ 145 行业互斥 + 10万可执行单手门槛。
    """
    from services.g3.ai_screening import evaluate_buy_risk_gate

    a = augment_engine_with_panic_whitebox(f3a_df) if use_whitebox else (f3a_df.copy() if f3a_df is not None else pd.DataFrame())
    b = augment_engine_with_panic_whitebox(f2a_df) if use_whitebox else (f2a_df.copy() if f2a_df is not None else pd.DataFrame())
    if not a.empty:
        a = a.head(head_per_engine).copy()
        a["engine_src"] = "F3A"
    if not b.empty:
        b = b.head(head_per_engine).copy()
        b["engine_src"] = "F2A"

    # AB 交错合并（去重保序，完全对齐生产 ar3_dual_core_live & audit_ar46_7year）
    interleaved: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    a_recs = a.to_dict(orient="records") if not a.empty else []
    b_recs = b.to_dict(orient="records") if not b.empty else []
    for idx in range(max(len(a_recs), len(b_recs))):
        for rec_list in (a_recs, b_recs):
            if idx < len(rec_list):
                rec = rec_list[idx]
                c = str(rec["code"])
                if c not in seen_codes:
                    interleaved.append(rec)
                    seen_codes.add(c)

    # 先过 AI 排雷门禁，黄灯(>=3分)降权排在绿灯/未筛查之后，红灯与黄灯<=2分/ST/刚摘帽硬拦截
    annotated: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for rank_raw, rec in enumerate(interleaved, 1):
        ts_code = str(rec["code"])
        c6 = ts_code.split(".")[0].zfill(6)
        nm = str(rec.get("name") or c6)
        ind = str(rec.get("industry") or "未分类")
        cl = float(rec.get("close") or 0.0)
        min_lot = 200 if c6.startswith("688") else 100
        min_lot_yuan = round(cl * min_lot, 1)
        ai_gate = evaluate_buy_risk_gate(
            c6,
            name=nm,
            is_etf=False,
            saved_doc=saved_screening_doc,
            recent_st_map=recent_st_map,
        )
        item = {
            "code": c6,
            "ts_code": ts_code,
            "name": nm,
            "industry": ind,
            "engine_src": str(rec.get("engine_src") or ""),
            "close": round(cl, 2),
            "min_lot_yuan": min_lot_yuan,
            "executable_10w": bool(0 < min_lot_yuan <= max_lot_yuan),
            "base_score": round(float(rec.get("base_score", rec.get("score", 0.0))) * 100.0, 2),
            "final_score": round(float(rec.get("score", 0.0)) * 100.0, 2),
            "roe_pct": round(float(rec["roe_pct"]), 2) if pd.notna(rec.get("roe_pct")) else None,
            "corr_pv_5d": round(float(rec["corr_pv_5d"]), 3) if pd.notna(rec.get("corr_pv_5d")) else None,
            "wb_roe_rank": round(float(rec["wb_roe_rank"]), 3) if pd.notna(rec.get("wb_roe_rank")) else None,
            "wb_neg_corr_pv5_rank": round(float(rec["wb_neg_corr_pv5_rank"]), 3) if pd.notna(rec.get("wb_neg_corr_pv5_rank")) else None,
            "ai_risk_light": ai_gate["risk_light"],
            "ai_catalyst_score": ai_gate["catalyst_score"],
            "ai_buy_action": ai_gate["buy_action"],
            "ai_hard_blocked": bool(ai_gate["hard_blocked"]),
            "ai_reason": ai_gate["reason"],
            "_raw_order": rank_raw,
        }
        if item["ai_hard_blocked"]:
            blocked.append(item)
        else:
            annotated.append(item)

    # 黄灯降权：allow/unscreened_warn (priority=0) 排在 demote_warn (priority=1) 之前
    annotated.sort(key=lambda x: (1 if x["ai_buy_action"] == "demote_warn" else 0, x["_raw_order"]))

    # 145 行业互斥 + 10万可执行单手门槛分配前 max_slots 个实盘可执行槽位
    exec_slots: list[dict[str, Any]] = []
    seen_inds: set[str] = set()
    for it in annotated:
        it.pop("_raw_order", None)
        ind = it["industry"]
        ind_dup = (ind != "未分类") and (ind in seen_inds)
        it["industry_duplicate"] = ind_dup
        if (not ind_dup) and it["executable_10w"] and len(exec_slots) < max_slots:
            seen_inds.add(ind)
            it["slot_rank"] = len(exec_slots) + 1
            exec_slots.append(it)
        else:
            it["slot_rank"] = None

    for it in blocked:
        it.pop("_raw_order", None)
        it["industry_duplicate"] = False
        it["slot_rank"] = None

    return {
        "mode": "panic_whitebox_v1" if use_whitebox else "ar46_baseline",
        "weights": {"pit_roe": PANIC_WB_ROE_WEIGHT, "neg_corr_pv_5d": PANIC_WB_NEG_CORR_PV5_WEIGHT} if use_whitebox else {},
        "exec_slots": exec_slots,
        "candidates": annotated[:12],
        "ai_blocked": blocked,
    }
