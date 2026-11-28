# -*- coding: utf-8 -*-
"""策略生命体征心电图与市场风格显微镜单元测试（纯内存隔离，不触碰生产队列）。"""
from __future__ import annotations

import pandas as pd

from services.mining.strategy_health_monitor import (
    _simulate_etf_defense_series,
    compute_rolling_pf_stats,
    evaluate_overall_health_verdict,
)


def test_compute_rolling_pf_stats_lights_and_cusum() -> None:
    # 构造 15 笔高胜率盈利股票闭环单 + 1 笔 ETF 单（应被过滤不计入个股腿 PF）
    good_trades = [
        {"leg": "cross_asset_etf", "exit_date": "2026-09-01", "ret_pct": -10.0, "status": "closed"},
    ] + [
        {
            "leg": "offensive_stock" if i % 3 else "panic_30m_stock",
            "exit_date": f"2026-10-{i+1:02d}",
            "code": f"6000{i:02d}",
            "name": f"测试股{i}",
            "ret_pct": 6.0 if i % 3 != 0 else -3.0,
            "status": "closed",
        }
        for i in range(15)
    ]
    res = compute_rolling_pf_stats(good_trades, window=15)
    assert res["sample_count"] == 15
    assert res["light"] == "green"
    assert res["latest_pf"] == 4.0
    assert res["panic_recent_count"] == 5
    assert len(res["series"]) == 15
    assert res["series"][-1]["cusum_ret_pct"] == 45.0

    # 连续亏损应亮红灯
    bad_trades = [
        {"leg": "offensive_stock", "exit_date": f"2026-10-{i+1:02d}", "ret_pct": -4.0 if i < 10 else 1.5, "status": "closed"}
        for i in range(15)
    ]
    res_bad = compute_rolling_pf_stats(bad_trades, window=15)
    assert res_bad["light"] == "red"
    assert res_bad["latest_pf"] < 1.0


def test_evaluate_overall_health_verdict_rules() -> None:
    assert evaluate_overall_health_verdict(ic_light="green", excess_light="green", pf_light="green", slip_light="unknown")["status"] == "HEALTHY"
    assert evaluate_overall_health_verdict(ic_light="yellow", excess_light="yellow", pf_light="green", slip_light="unknown")["status"] == "CAUTION"
    assert evaluate_overall_health_verdict(ic_light="red", excess_light="green", pf_light="green", slip_light="unknown")["status"] == "CAUTION"
    assert evaluate_overall_health_verdict(ic_light="red", excess_light="red", pf_light="green", slip_light="unknown")["status"] == "FUSE_TO_B0"
    assert evaluate_overall_health_verdict(ic_light="green", excess_light="red", pf_light="red", slip_light="unknown")["status"] == "FUSE_TO_B0"


def test_simulate_etf_defense_series_excludes_hk_and_respects_bond_fallback() -> None:
    dts = [f"2026-01-{d:02d}" for d in range(1, 31)] + [f"2026-02-{d:02d}" for d in range(1, 29)] + [f"2026-03-{d:02d}" for d in range(1, 25)]
    rows = []
    for idx, d in enumerate(dts):
        # 511260 国债稳步上行；513180 恒生科技剧烈暴涨但必须被 B0 排除
        rows.append({"code": "511260.SH", "name": "十年国债ETF", "asset_class": "bond", "trade_date": d, "open": 100.0 + idx * 0.05, "close": 100.0 + idx * 0.05})
        rows.append({"code": "513180.SH", "name": "恒生科技ETF", "asset_class": "overseas", "trade_date": d, "open": 1.0 + idx * 0.03, "close": 1.0 + idx * 0.03})
    df = pd.DataFrame(rows)
    nav, holds = _simulate_etf_defense_series(df, dts, mode="b0_lowvol")
    assert len(nav) == len(dts)
    assert float(nav.iloc[-1]) > 1.0
    assert all(h["ts_code"] != "513180.SH" for h in holds)
