# -*- coding: utf-8 -*-
"""AR4.6-CleanDual 每日盘后影子打分、AI 排雷四层硬门禁联动与纸面净值对照追踪器。

功能：
1. 每日收盘后（严格遵守 15:05 未收盘拦截）用增量引擎秒级计算 93 因果特征，加载固化 Purged CleanDual 模型包；
2. 同步生成两套实盘级双轨对照清单（全部穿透现役 `evaluate_buy_risk_gate` AI 排雷硬门禁）：
   - 进攻腿：现役 `AR4.6` 基线 vs **`AR4.6-CleanDual` (`a = 0.60`)**（含逐股特征归因与排序变化）；
   - 冰点 30m 腿：现役 `AR4.6` 冰点 vs **透明双因子白盒 (`pit_roe*0.30 + (-corr_pv_5d)*0.25`)**；
3. 支持 `--backfill-days 20` 严格无前视回填最近 20 个交易日（使用 `cleandual_20260701` 模型回填至 2026-11-26，
   使用最新 `cleandual_20261127` 运行 2026-11-27 首期实时盘后影子对照），自动按次日开盘价结算 `T+1开 -> T+5收`
   及 `T+1开 -> 最新收盘` 纸面净值，写入 `shadow_ledger.csv`、`daily/YYYY-MM-DD.json` 与 `LATEST_SHADOW_BRIEF.md`！
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

import numpy as np
import pandas as pd

from research.factor_mining.ch_data_loader import ch_query_df
from research.factor_mining.panic_whitebox_scorer import (
    PANIC_MAX_LOT_YUAN,
    build_panic_whitebox_queue,
)
from research.factor_mining.shadow_incremental_features import (
    build_incremental_93_feature_panel,
    resolve_safe_latest_trade_date,
)
from research.factor_mining.shadow_model_trainer import (
    MODELS_ROOT,
    SHADOW_ROOT,
    load_cleandual_bundle,
    predict_cleandual_scores,
)

BJ_TZ = timezone(timedelta(hours=8))
DAILY_DIR = SHADOW_ROOT / "daily"
DAILY_DIR.mkdir(parents=True, exist_ok=True)


def _select_f2a_live_parity(day_df: pd.DataFrame) -> pd.DataFrame:
    """严格对齐现役 `ar3_dual_core_live.py` 的 F2A 业绩趋势主升筛股门槛。"""
    m = (
        (~day_df["has_earnings_mine"])
        & (day_df["pit_days_since_notice"] <= 185)
        & (day_df["net_profit_yoy_pct"] >= 30.0)
        & (day_df["revenue_yoy_pct"] >= 15.0)
        & (day_df["roe_pct"] >= 6.0)
        & (day_df["net_profit"] >= 50_000_000.0)
        & (day_df["amt_20d_yi"] >= 2.0)
        & (day_df["above_ma20"] > 0)
        & (day_df["ma_bull_align"] > 0)
        & (day_df["ret_20d_pct"].between(3.0, 35.0))
    )
    sub = day_df.loc[m].copy()
    if sub.empty:
        return sub
    sub["score"] = 0.55 * sub["rs20_rank"].fillna(0.5) + 0.45 * sub["np_yoy_rank"].fillna(0.5)
    return sub.sort_values("score", ascending=False)


def _select_f3a_live_parity(day_df: pd.DataFrame) -> pd.DataFrame:
    """严格对齐现役 `ar3_dual_core_live.py` 的 F3A 绩优回踩低吸筛股门槛（含 -20% A 字杀护栏）。"""
    m = (
        (~day_df["has_earnings_mine"])
        & (day_df["pit_days_since_notice"] <= 185)
        & (day_df["net_profit_yoy_pct"] >= 30.0)
        & (day_df["revenue_yoy_pct"] >= 15.0)
        & (day_df["roe_pct"] >= 8.0)
        & (day_df["net_profit"] >= 50_000_000.0)
        & (day_df["amt_20d_yi"] >= 2.0)
        & (day_df["ma20_gt_ma60"] > 0)
        & (day_df["ma10_bias_pct"].between(-3.0, 2.0))
        & (day_df["ret_1d_pct"] > 0.5)
        & (day_df["vol_ratio_20d"] <= 1.3)
        & (day_df["dd_from_high20_pct"] >= -20.0)
    )
    sub = day_df.loc[m].copy()
    if sub.empty:
        return sub
    sub["score"] = 0.50 * sub["np_yoy_rank"].fillna(0.5) + 0.50 * sub["rs20_rank"].fillna(0.5)
    return sub.sort_values("score", ascending=False)


def _augment_with_cleandual(sub_df: pd.DataFrame, alpha: float = 0.60) -> pd.DataFrame:
    if sub_df is None or sub_df.empty:
        return pd.DataFrame() if sub_df is None else sub_df.copy()
    out = sub_df.copy()
    out["base_score"] = out["score"].astype(float)
    if len(out) >= 2 and "cleandual_score" in out.columns:
        vals = pd.to_numeric(out["cleandual_score"], errors="coerce")
        cd_rk = vals.rank(pct=True).fillna(0.5) if vals.notna().sum() >= 2 else pd.Series(0.5, index=out.index)
    else:
        cd_rk = pd.Series(0.5, index=out.index)
    out["cd_pool_rank"] = cd_rk.astype(np.float32)
    out["score"] = out["base_score"] + float(alpha) * cd_rk
    return out.sort_values("score", ascending=False)


def _build_offensive_queue(
    f3a_df: pd.DataFrame,
    f2a_df: pd.DataFrame,
    *,
    saved_screening_doc: Optional[Mapping[str, Any]],
    recent_st_map: Optional[Mapping[str, Mapping[str, str]]],
    use_cleandual: bool,
    alpha: float = 0.60,
    max_slots: int = 4,
) -> dict[str, Any]:
    """拼装进攻腿 AB 混合队列，并全量穿透现役 `evaluate_buy_risk_gate`（AI 排雷四层硬门禁）。"""
    from services.g3.ai_screening import evaluate_buy_risk_gate

    a = _augment_with_cleandual(f3a_df, alpha=alpha) if use_cleandual else f3a_df.copy()
    b = _augment_with_cleandual(f2a_df, alpha=alpha) if use_cleandual else f2a_df.copy()
    if not a.empty:
        a["engine_src"] = "F3A"
    if not b.empty:
        b["engine_src"] = "F2A"

    f2a_codes = set(b["code"].astype(str)) if not b.empty else set()
    f3a_codes = set(a["code"].astype(str)) if not a.empty else set()

    # AB 交错合并（F3A[0], F2A[0], F3A[1], F2A[1]...）
    interleaved: list[dict[str, Any]] = []
    seen_c: set[str] = set()
    a_recs = a.head(16).to_dict(orient="records") if not a.empty else []
    b_recs = b.head(16).to_dict(orient="records") if not b.empty else []
    for idx in range(max(len(a_recs), len(b_recs))):
        for rlist in (a_recs, b_recs):
            if idx < len(rlist):
                rec = rlist[idx]
                c = str(rec["code"])
                if c not in seen_c:
                    interleaved.append(rec)
                    seen_c.add(c)

    allowed: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for raw_ord, rec in enumerate(interleaved, 1):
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
        both = (ts_code in f2a_codes) and (ts_code in f3a_codes)
        item = {
            "code": c6,
            "ts_code": ts_code,
            "name": nm,
            "industry": ind,
            "engine_src": "BOTH" if both else str(rec.get("engine_src") or ""),
            "close": round(cl, 2),
            "min_lot_yuan": min_lot_yuan,
            "executable_10w": bool(0 < min_lot_yuan <= PANIC_MAX_LOT_YUAN),
            "base_score": round(float(rec.get("base_score", rec.get("score", 0.0))) * 100.0, 2),
            "final_score": round(float(rec.get("score", 0.0)) * 100.0, 2),
            "rank_base60_mse": round(float(rec["rank_base60_mse"]) * 100.0, 1) if pd.notna(rec.get("rank_base60_mse")) else None,
            "rank_v2_ranker": round(float(rec["rank_v2_ranker"]) * 100.0, 1) if pd.notna(rec.get("rank_v2_ranker")) else None,
            "cleandual_pct": round(float(rec["cleandual_score"]) * 100.0, 1) if pd.notna(rec.get("cleandual_score")) else None,
            "np_yoy_pct": round(float(rec["net_profit_yoy_pct"]), 1) if pd.notna(rec.get("net_profit_yoy_pct")) else None,
            "roe_pct": round(float(rec["roe_pct"]), 1) if pd.notna(rec.get("roe_pct")) else None,
            "pit_deduct_ratio": round(float(rec["pit_deduct_ratio"]), 2) if pd.notna(rec.get("pit_deduct_ratio")) else None,
            "pit_fc_surprise": round(float(rec["pit_fc_surprise"]), 1) if pd.notna(rec.get("pit_fc_surprise")) else None,
            "ret_20d_pct": round(float(rec["ret_20d_pct"]), 2) if pd.notna(rec.get("ret_20d_pct")) else None,
            "ai_risk_light": ai_gate["risk_light"],
            "ai_catalyst_score": ai_gate["catalyst_score"],
            "ai_buy_action": ai_gate["buy_action"],
            "ai_hard_blocked": bool(ai_gate["hard_blocked"]),
            "ai_reason": ai_gate["reason"],
            "_raw_order": raw_ord,
        }
        if item["ai_hard_blocked"]:
            blocked.append(item)
        else:
            allowed.append(item)

    allowed.sort(key=lambda x: (1 if x["ai_buy_action"] == "demote_warn" else 0, x["_raw_order"]))

    exec_slots: list[dict[str, Any]] = []
    seen_inds: set[str] = set()
    for it in allowed:
        it.pop("_raw_order", None)
        ind = it["industry"]
        ind_dup = (ind != "未分类") and (ind in seen_inds)
        it["industry_duplicate"] = ind_dup
        if (not ind_dup) and len(exec_slots) < max_slots:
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
        "mode": f"ar46_cleandual_a{alpha:.2f}" if use_cleandual else "ar46_baseline",
        "exec_slots": exec_slots,
        "candidates": allowed[:12],
        "ai_blocked": blocked,
    }


def _evaluate_day_snapshot(
    day_df: pd.DataFrame,
    bench_row: Mapping[str, Any],
    bundle: dict[str, Any],
    *,
    saved_screening_doc: Optional[Mapping[str, Any]],
    recent_st_map: Optional[Mapping[str, Mapping[str, str]]],
) -> dict[str, Any]:
    dt = str(bench_row["trade_date"])
    liq = day_df[day_df["amt_20d_yi"] >= 2.0].copy()
    if liq.empty:
        return {"trade_date": dt, "available": False, "error": "流动性池为空"}

    # 在当日流动性池上计算现役 rs20_rank / np_yoy_rank（严格对齐 ar3_dual_core_live.py）
    liq["rs20_rank"] = liq["rs_20d_vs_hs300"].rank(pct=True)
    liq["np_yoy_rank"] = liq["net_profit_yoy_pct"].rank(pct=True)

    # 推理 CleanDual 评分
    preds = predict_cleandual_scores(liq, bundle)
    for col in preds.columns:
        liq[col] = preds[col].to_numpy()

    f2a_df = _select_f2a_live_parity(liq)
    f3a_df = _select_f3a_live_parity(liq)

    alpha = float(bundle["manifest"]["blend_spec"]["offensive_alpha"])
    off_base = _build_offensive_queue(
        f3a_df, f2a_df, saved_screening_doc=saved_screening_doc, recent_st_map=recent_st_map,
        use_cleandual=False, alpha=0.0,
    )
    off_cd = _build_offensive_queue(
        f3a_df, f2a_df, saved_screening_doc=saved_screening_doc, recent_st_map=recent_st_map,
        use_cleandual=True, alpha=alpha,
    )
    pan_base = build_panic_whitebox_queue(
        f3a_df, f2a_df, saved_screening_doc=saved_screening_doc, recent_st_map=recent_st_map,
        use_whitebox=False,
    )
    pan_wb = build_panic_whitebox_queue(
        f3a_df, f2a_df, saved_screening_doc=saved_screening_doc, recent_st_map=recent_st_map,
        use_whitebox=True,
    )

    return {
        "trade_date": dt,
        "available": True,
        "generated_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "model_version": bundle["manifest"]["version_tag"],
        "model_as_of_date": bundle["manifest"]["as_of_date"],
        "market_state": {
            "ar1_regime": str(bench_row.get("ar1_regime") or "balanced"),
            "market_above_ma20_pct": round(float(bench_row.get("market_above_ma20_pct") or 50.0), 2),
            "hs300_ret_20d": round(float(bench_row.get("hs300_ret_20d") or 0.0), 2),
            "f2a_hits": int(len(f2a_df)),
            "f3a_hits": int(len(f3a_df)),
            "liq200_count": int(len(liq)),
        },
        "offensive_baseline": off_base,
        "offensive_cleandual": off_cd,
        "panic_baseline": pan_base,
        "panic_whitebox": pan_wb,
    }


def _update_shadow_ledger(all_dates: list[str]) -> pd.DataFrame:
    """读取 `shadow/daily/*.json` 并按 ClickHouse 真实次日开盘价 -> 5日收盘/最新收盘自动结算纸面影子对照账本。"""
    daily_files = sorted(DAILY_DIR.glob("20*.json"))
    if not daily_files:
        return pd.DataFrame()

    docs = [json.loads(p.read_text(encoding="utf-8")) for p in daily_files]
    docs = [d for d in docs if d.get("available")]
    if not docs:
        return pd.DataFrame()

    min_dt = docs[0]["trade_date"]
    max_dt = docs[-1]["trade_date"]
    needed_codes: set[str] = set()
    for d in docs:
        for sec in ("offensive_baseline", "offensive_cleandual", "panic_baseline", "panic_whitebox"):
            for it in d.get(sec, {}).get("exec_slots", []):
                needed_codes.add(str(it["ts_code"]))

    px_map: dict[str, pd.DataFrame] = {}
    if needed_codes:
        sc = ",".join(f"'{c}'" for c in sorted(needed_codes))
        px_df = ch_query_df(
            f"""
            SELECT code, toString(trade_date) AS trade_date, toFloat64(open) AS open, toFloat64(close) AS close
            FROM stock.kline_daily FINAL
            WHERE code IN ({sc}) AND trade_date >= '{min_dt}' AND trade_date <= '{max_dt}'
            ORDER BY code, trade_date
            """,
            timeout=45,
        )
        for c, g in px_df.groupby("code", sort=False):
            px_map[str(c)] = g.reset_index(drop=True)

    def _calc_basket_fwd(slots: list[dict[str, Any]], sig_dt: str, horizon: int = 5) -> tuple[float | None, float | None, int]:
        rets_h, rets_latest = [], []
        for it in slots:
            g = px_map.get(str(it["ts_code"]))
            if g is None or g.empty:
                continue
            pos = g.index[g["trade_date"] == sig_dt].tolist()
            if not pos:
                continue
            i0 = pos[0]
            if i0 + 1 >= len(g):
                continue
            epx = float(g.loc[i0 + 1, "open"])
            if epx <= 0:
                continue
            c_last = float(g.iloc[-1]["close"])
            rets_latest.append((c_last / epx - 1.0) * 100.0 - 0.26)
            if i0 + 1 + horizon < len(g):
                c_h = float(g.loc[i0 + 1 + horizon, "close"])
                rets_h.append((c_h / epx - 1.0) * 100.0 - 0.26)
        r_h = round(float(np.mean(rets_h)), 2) if rets_h else None
        r_l = round(float(np.mean(rets_latest)), 2) if rets_latest else None
        return r_h, r_l, len(rets_latest)

    rows = []
    for d in docs:
        dt = d["trade_date"]
        ob = d["offensive_baseline"]["exec_slots"]
        oc = d["offensive_cleandual"]["exec_slots"]
        pb = d["panic_baseline"]["exec_slots"]
        pw = d["panic_whitebox"]["exec_slots"]

        ob_5d, ob_lat, n_ob = _calc_basket_fwd(ob, dt, 5)
        oc_5d, oc_lat, n_oc = _calc_basket_fwd(oc, dt, 5)
        pb_5d, pb_lat, _ = _calc_basket_fwd(pb, dt, 5)
        pw_5d, pw_lat, _ = _calc_basket_fwd(pw, dt, 5)

        ob_codes = [x["code"] for x in ob]
        oc_codes = [x["code"] for x in oc]
        overlap = len(set(ob_codes) & set(oc_codes))
        rows.append({
            "trade_date": dt,
            "model_ver": d["model_version"],
            "regime": d["market_state"]["ar1_regime"],
            "breadth_pct": d["market_state"]["market_above_ma20_pct"],
            "f2a_hits": d["market_state"]["f2a_hits"],
            "f3a_hits": d["market_state"]["f3a_hits"],
            "off_base_top4": ",".join(f"{x['code']}({x['name']})" for x in ob),
            "off_cd_top4": ",".join(f"{x['code']}({x['name']})" for x in oc),
            "off_overlap": f"{overlap}/{max(len(ob_codes), len(oc_codes), 1)}",
            "off_base_5d_pct": ob_5d,
            "off_cd_5d_pct": oc_5d,
            "off_diff_5d_pct": round(oc_5d - ob_5d, 2) if (oc_5d is not None and ob_5d is not None) else None,
            "off_base_to_latest_pct": ob_lat,
            "off_cd_to_latest_pct": oc_lat,
            "pan_base_top4": ",".join(f"{x['code']}({x['name']})" for x in pb),
            "pan_wb_top4": ",".join(f"{x['code']}({x['name']})" for x in pw),
            "pan_base_5d_pct": pb_5d,
            "pan_wb_5d_pct": pw_5d,
            "pan_diff_5d_pct": round(pw_5d - pb_5d, 2) if (pw_5d is not None and pb_5d is not None) else None,
            "ai_blocked_cnt": len(d["offensive_cleandual"]["ai_blocked"]),
            "settled_cnt": n_oc,
        })

    ledger = pd.DataFrame(rows)
    ledger.to_csv(SHADOW_ROOT / "shadow_ledger.csv", index=False, encoding="utf-8-sig")
    return ledger


def _write_latest_brief(latest_doc: dict[str, Any], ledger: pd.DataFrame) -> Path:
    dt = latest_doc["trade_date"]
    ms = latest_doc["market_state"]
    lines = [
        f"# AR4.6-CleanDual 每日盘后影子对照简报 ({dt})",
        "",
        f"- **推理模型**：`{latest_doc['model_version']}`（Purged 截断日 `< {latest_doc['model_as_of_date']}`）",
        f"- **市场状态**：`{ms['ar1_regime']}` | 市场宽度（站上 MA20）：`{ms['market_above_ma20_pct']}%` | 沪深300 20日：`{ms['hs300_ret_20d']:+.2f}%`",
        f"- **合格池规模**：流动性>=2亿 `{ms['liq200_count']}` 只 | F2A 命中 `{ms['f2a_hits']}` 只 | F3A 命中 `{ms['f3a_hits']}` 只",
        "",
        "## 一、进攻腿 Top 4 实盘可执行槽位对照（已穿透 AI 排雷四层硬门禁 + 145 行业互斥）",
        "",
        "### 1) `AR4.6-CleanDual` (`a = 0.60`) 影子候选",
        "| 槽位 | 代码 | 名称 | 行业 | 来源 | 现价 | 原始分 | CleanDual分 | Base60% / Ranker% | 扣非占比 | 预告惊喜 | AI排雷 |",
        "| :---: | :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for it in latest_doc["offensive_cleandual"]["exec_slots"]:
        lines.append(
            f"| #{it['slot_rank']} | `{it['code']}` | {it['name']} | {it['industry']} | {it['engine_src']} | {it['close']} | "
            f"{it['base_score']} | **{it['final_score']}** | {it['rank_base60_mse']} / {it['rank_v2_ranker']} | "
            f"{it['pit_deduct_ratio']} | {it['pit_fc_surprise']} | `{it['ai_risk_light']}` ({it['ai_buy_action']}) |"
        )
    lines += [
        "",
        "### 2) 现役 `AR4.6` 基线候选",
        "| 槽位 | 代码 | 名称 | 行业 | 来源 | 现价 | 原始分 | 扣非占比 | AI排雷 |",
        "| :---: | :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for it in latest_doc["offensive_baseline"]["exec_slots"]:
        lines.append(
            f"| #{it['slot_rank']} | `{it['code']}` | {it['name']} | {it['industry']} | {it['engine_src']} | {it['close']} | "
            f"{it['final_score']} | {it['pit_deduct_ratio']} | `{it['ai_risk_light']}` ({it['ai_buy_action']}) |"
        )

    lines += [
        "",
        "## 二、冰点 30m 透明白盒对照（`pit_roe*0.30 + (-corr_pv_5d)*0.25`，仅 `<=15,000元/手` 可执行）",
        "",
        "| 组别 | Top 4 可执行槽位 |",
        "| :--- | :--- |",
        f"| **冰点透明白盒** | " + ", ".join(f"`{x['code']}` {x['name']}(ROE={x['roe_pct']}%, pv5={x['corr_pv_5d']}, {x['ai_risk_light']})" for x in latest_doc["panic_whitebox"]["exec_slots"]) + " |",
        f"| 现役冰点基线 | " + ", ".join(f"`{x['code']}` {x['name']}(ROE={x['roe_pct']}%, pv5={x['corr_pv_5d']}, {x['ai_risk_light']})" for x in latest_doc["panic_baseline"]["exec_slots"]) + " |",
    ]

    if latest_doc["offensive_cleandual"]["ai_blocked"]:
        lines += ["", "## 三、AI 排雷硬拦截清单（零漏网核验）", ""]
        for b in latest_doc["offensive_cleandual"]["ai_blocked"]:
            lines.append(f"- **`{b['code']}` {b['name']}**（{b['industry']}）：`{b['ai_risk_light']}` — {b['ai_reason']}")

    if not ledger.empty:
        valid_off = ledger.dropna(subset=["off_diff_5d_pct"])
        valid_pan = ledger.dropna(subset=["pan_diff_5d_pct"])
        lines += [
            "",
            f"## 四、近期纸面影子账本滚动统计（已闭合 5 日样本：{len(valid_off)} 个交易日）",
            "",
        ]
        if not valid_off.empty:
            lines.append(
                f"- **进攻腿（CleanDual vs 现役基线）**：5 日均收益 `{valid_off['off_cd_5d_pct'].mean():+.2f}%` vs `{valid_off['off_base_5d_pct'].mean():+.2f}%` "
                f"（日均超额 **`{valid_off['off_diff_5d_pct'].mean():+.2f}%`** | 胜出天数 `{(valid_off['off_diff_5d_pct'] > 0).sum()}/{len(valid_off)}`）"
            )
        if not valid_pan.empty:
            lines.append(
                f"- **冰点白盒（ROE+短负量价 vs 现役基线）**：5 日均收益 `{valid_pan['pan_wb_5d_pct'].mean():+.2f}%` vs `{valid_pan['pan_base_5d_pct'].mean():+.2f}%` "
                f"（日均超额 **`{valid_pan['pan_diff_5d_pct'].mean():+.2f}%`** | 胜出天数 `{(valid_pan['pan_diff_5d_pct'] > 0).sum()}/{len(valid_pan)}`）"
            )

    brief_path = SHADOW_ROOT / "LATEST_SHADOW_BRIEF.md"
    brief_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return brief_path


def run_shadow(
    *,
    end_date: str | None = None,
    backfill_days: int = 1,
    backfill_model_dir: Path | None = None,
    latest_model_dir: Path | None = None,
) -> tuple[dict[str, Any], pd.DataFrame]:
    t0 = time.time()
    from services.g3.ai_screening import load_recent_st_alias_map, load_saved_screening

    saved_doc = load_saved_screening()
    recent_st_map = load_recent_st_alias_map()
    latest_dt = resolve_safe_latest_trade_date(end_date)

    fac_recent, bench_recent = build_incremental_93_feature_panel(
        end_date=latest_dt, keep_last_n_days=max(backfill_days, 1)
    )
    bundle_latest = load_cleandual_bundle(latest_model_dir or (MODELS_ROOT / "latest"))
    bundle_bf = load_cleandual_bundle(backfill_model_dir) if backfill_model_dir else bundle_latest

    dates = bench_recent["trade_date"].astype(str).tolist()[-max(backfill_days, 1):]
    bench_map = {str(r["trade_date"]): r for r in bench_recent.to_dict(orient="records")}

    latest_doc: dict[str, Any] = {}
    for dt in dates:
        day_df = fac_recent[fac_recent["trade_date"] == dt]
        # 严格零前视：如果模型截断日 >= dt，则自动使用更早的 backfill 模型（如 cleandual_20260701）
        use_bundle = bundle_latest if dt >= bundle_latest["manifest"]["as_of_date"] else bundle_bf
        assert use_bundle["manifest"]["as_of_date"] <= dt or dt >= use_bundle["manifest"]["purged_audit"]["es_max_exit_date"], (
            f"模型 {use_bundle['manifest']['version_tag']} 存在前视风险于 {dt}"
        )
        doc = _evaluate_day_snapshot(
            day_df,
            bench_map[dt],
            use_bundle,
            saved_screening_doc=saved_doc,
            recent_st_map=recent_st_map,
        )
        out_p = DAILY_DIR / f"{dt}.json"
        out_p.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        latest_doc = doc

    ledger = _update_shadow_ledger(dates)
    brief_path = _write_latest_brief(latest_doc, ledger)
    print(f"[影子打分与账本更新完成] dates={dates[0]}~{dates[-1]} ({len(dates)}日, {time.time()-t0:.1f}s) -> {brief_path}", flush=True)
    return latest_doc, ledger


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="AR4.6-CleanDual 每日盘后影子打分与回填追踪器")
    ap.add_argument("--end-date", default=None, help="指定结束交易日 YYYY-MM-DD（默认最新已收盘日）")
    ap.add_argument("--backfill-days", type=int, default=1, help="回填最近 N 个交易日（默认 1 = 仅最新日）")
    ap.add_argument("--backfill-model", default="cleandual_20260701", help="历史回填使用的无前视 Purged 模型版本目录名")
    args = ap.parse_args()
    bf_dir = (MODELS_ROOT / args.backfill_model) if (args.backfill_days > 1 and (MODELS_ROOT / args.backfill_model).exists()) else None
    run_shadow(end_date=args.end_date, backfill_days=args.backfill_days, backfill_model_dir=bf_dir)
