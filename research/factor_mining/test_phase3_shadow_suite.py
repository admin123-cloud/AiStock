# -*- coding: utf-8 -*-
"""Phase 3 冰点透明白盒 & AR4.6-CleanDual 影子系统隔离单元与安全门禁验证（零触碰生产运行态）。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from research.factor_mining.panic_whitebox_scorer import (
    augment_engine_with_panic_whitebox,
    build_panic_whitebox_queue,
    compute_corr_pv_5d_from_kline,
)
from research.factor_mining.shadow_cleandual_runner import _build_offensive_queue
from research.factor_mining.shadow_model_trainer import MODELS_ROOT, load_cleandual_bundle


def test_corr_pv_5d_pure_kline_formula() -> None:
    dates = [f"2026-11-0{i}" for i in range(1, 8)]
    # 股票 A：价涨量增（正相关 -> +1）；股票 B：价涨量缩（负相关 -> -1）
    df = pd.DataFrame({
        "code": ["000001.SZ"] * 7 + ["000002.SZ"] * 7,
        "trade_date": dates * 2,
        "close": [10, 11, 12, 13, 14, 15, 16] + [10, 11, 12, 13, 14, 15, 16],
        "amount": [1e8, 2e8, 3e8, 4e8, 5e8, 6e8, 7e8] + [7e8, 6e8, 5e8, 4e8, 3e8, 2e8, 1e8],
    })
    s = compute_corr_pv_5d_from_kline(df)
    assert float(s.iloc[6]) > 0.95
    assert float(s.iloc[13]) < -0.95


def test_panic_whitebox_ranking_and_ai_four_layer_gate() -> None:
    # 构造 6 只同基础分股票，检验：
    # 1) 红灯必拦；2) 黄灯<=2必拦；3) 近12月刚摘帽未洗白必拦；4) 黄灯>=3降权；
    # 5) 超过15000元/手不分配冰点槽位；6) 行业互斥；7) 高ROE + 负量价相关拿 #1！
    f2a = pd.DataFrame([
        {"code": "000001.SZ", "name": "真龙绿灯", "industry": "电子", "close": 25.0, "score": 0.80, "roe_pct": 25.0, "corr_pv_5d": -0.80},
        {"code": "000002.SZ", "name": "量价派发", "industry": "医药", "close": 25.0, "score": 0.80, "roe_pct": 8.0, "corr_pv_5d": +0.90},
        {"code": "000003.SZ", "name": "红灯雷股", "industry": "化工", "close": 20.0, "score": 0.99, "roe_pct": 30.0, "corr_pv_5d": -0.90},
        {"code": "000004.SZ", "name": "黄灯低催", "industry": "机械", "close": 20.0, "score": 0.98, "roe_pct": 28.0, "corr_pv_5d": -0.85},
        {"code": "000005.SZ", "name": "刚摘帽股", "industry": "计算机", "close": 18.0, "score": 0.97, "roe_pct": 26.0, "corr_pv_5d": -0.80},
        {"code": "000006.SZ", "name": "黄灯高催", "industry": "军工", "close": 20.0, "score": 0.96, "roe_pct": 24.0, "corr_pv_5d": -0.75},
        {"code": "688007.SH", "name": "高价科创", "industry": "电力", "close": 100.0, "score": 0.95, "roe_pct": 29.0, "corr_pv_5d": -0.90},
        {"code": "000008.SZ", "name": "同业次优", "industry": "电子", "close": 20.0, "score": 0.82, "roe_pct": 22.0, "corr_pv_5d": -0.70},
    ])
    mock_doc = {
        "decision_date": "2026-11-27",
        "items_by_code": {
            "000001": {"risk_light": "green", "catalyst_score": 4, "risk_flags": [], "one_line_thesis": "景气度高"},
            "000002": {"risk_light": "green", "catalyst_score": 4, "risk_flags": [], "one_line_thesis": "稳健"},
            "000003": {"risk_light": "red", "catalyst_score": 1, "risk_flags": ["立案调查"], "one_line_thesis": "禁买"},
            "000004": {"risk_light": "yellow", "catalyst_score": 2, "risk_flags": ["减持"], "one_line_thesis": "催化不足"},
            "000006": {"risk_light": "yellow", "catalyst_score": 4, "risk_flags": ["解禁"], "one_line_thesis": "强催化但需警示"},
        },
    }
    mock_st = {"000005": {"old_name": "ST摘帽", "last_st_at": "2026-06-01"}}

    q = build_panic_whitebox_queue(
        pd.DataFrame(), f2a, saved_screening_doc=mock_doc, recent_st_map=mock_st, max_slots=4, use_whitebox=True
    )
    blocked_codes = {x["code"] for x in q["ai_blocked"]}
    assert blocked_codes == {"000003", "000004", "000005"}

    slot_codes = [x["code"] for x in q["exec_slots"]]
    # 高价科创 (100*200=20000 > 15000) 不入冰点可执行槽位；000008 与 000001 同属电子行业被互斥；
    # 000006 黄灯高催被降权到绿灯 000001 & 000002 之后！
    assert "688007" not in slot_codes
    assert "000008" not in slot_codes
    assert slot_codes[0] == "000001"
    assert slot_codes.index("000002") < slot_codes.index("000006")


def test_offensive_cleandual_override_and_risk_gate() -> None:
    f2a = pd.DataFrame([
        {
            "code": "000010.SZ", "name": "高基低质", "industry": "A", "close": 20.0,
            "score": 0.90, "cleandual_score": 0.10, "rank_base60_mse": 0.10, "rank_v2_ranker": 0.10,
            "net_profit_yoy_pct": 50.0, "roe_pct": 10.0, "pit_deduct_ratio": 0.30, "pit_fc_surprise": 0.0, "ret_20d_pct": 15.0,
        },
        {
            "code": "000011.SZ", "name": "真龙高质", "industry": "B", "close": 20.0,
            "score": 0.85, "cleandual_score": 0.98, "rank_base60_mse": 0.96, "rank_v2_ranker": 0.99,
            "net_profit_yoy_pct": 80.0, "roe_pct": 22.0, "pit_deduct_ratio": 0.98, "pit_fc_surprise": 35.0, "ret_20d_pct": 12.0,
        },
        {
            "code": "000012.SZ", "name": "*ST必拦", "industry": "C", "close": 10.0,
            "score": 0.99, "cleandual_score": 0.99, "rank_base60_mse": 0.99, "rank_v2_ranker": 0.99,
            "net_profit_yoy_pct": 99.0, "roe_pct": 25.0, "pit_deduct_ratio": 1.0, "pit_fc_surprise": 50.0, "ret_20d_pct": 10.0,
        },
    ])
    q = _build_offensive_queue(
        pd.DataFrame(), f2a, saved_screening_doc={"decision_date": "2026-11-27", "items_by_code": {}},
        recent_st_map={}, use_cleandual=True, alpha=0.60, max_slots=4,
    )
    assert [x["code"] for x in q["ai_blocked"]] == ["000012"]
    assert q["exec_slots"][0]["code"] == "000011"
    assert q["exec_slots"][1]["code"] == "000010"


def test_cleandual_exported_bundle_purged_and_sha256_verified() -> None:
    latest_dir = MODELS_ROOT / "latest"
    assert (latest_dir / "manifest.json").exists(), f"latest 模型包尚未导出: {latest_dir}"
    b = load_cleandual_bundle(latest_dir)
    m = b["manifest"]
    assert m["purged_audit"]["strictly_purged"] is True
    assert m["purged_audit"]["fit_max_exit_date"] < m["as_of_date"]
    assert m["purged_audit"]["es_max_exit_date"] < m["as_of_date"]
    assert len(b["boosters"]["base60_mse"]) == 3
    assert len(b["boosters"]["v2_ranker"]) == 3
