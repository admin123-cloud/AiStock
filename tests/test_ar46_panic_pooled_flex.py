# -*- coding: utf-8 -*-
"""AR4.6 极端冰点 4 槽池化弹性整手分配器（pooled_flex + 自适应单手门槛）单元测试。"""
from __future__ import annotations

from services.mining.panic_rebound_monitor import (
    PANIC_MAX_LOT_YUAN,
    PANIC_SLOT_FLEX_MULT,
    PANIC_STOCK_BUDGET_PCT,
    allocate_panic_ab_pooled_flex,
)


def test_pooled_flex_10w_real_four_stocks_high_utilization_and_strict_50pct_cap():
    """以 2026-11-26 真实 4 只冰点真龙验证：总花费严守 50% 上限、单槽严守 1.25x、整手利用率显著高于 strict_slot。"""
    cands = [
        {"code": "301697", "name": "贝特利", "industry": "化工", "price": 26.04},
        {"code": "000711", "name": "京蓝科技", "industry": "环境保护", "price": 4.27},
        {"code": "301606", "name": "绿联科技", "industry": "元器件", "price": 62.40},
        {"code": "600801", "name": "华新建材", "industry": "建材", "price": 27.19},
    ]
    res = allocate_panic_ab_pooled_flex(
        cands,
        total_assets=101600.0,
        target_weight_pct=float(PANIC_STOCK_BUDGET_PCT),
        max_slots=4,
        flex_mult=PANIC_SLOT_FLEX_MULT,
        max_lot_yuan_floor=PANIC_MAX_LOT_YUAN,
    )
    assert res["mode"] == "pooled_flex"
    assert len(res["picked"]) == 4
    assert res["total_allocated_yuan"] <= res["total_budget_yuan"] + 1e-6
    assert res["effective_weight_pct"] <= 50.0
    assert res["utilization_pct"] >= 97.0
    for row in res["picked"]:
        assert row["suggested_shares"] >= 100
        assert row["suggested_shares"] % 100 == 0
        assert row["est_amount"] <= res["slot_cap_yuan"] + 1e-6


def test_pooled_flex_adaptive_lot_cap_10w_vs_30w():
    """验证自适应单手门槛：10万账户放行 1.68万/手、跳过 2.2万/手；30万账户自动放行 2.2万/手。"""
    cands = [
        {"code": "300001", "name": "高价A", "industry": "电子", "price": 220.0},   # 22,000/手
        {"code": "300002", "name": "中价B", "industry": "通信", "price": 168.0},   # 16,800/手
        {"code": "000001", "name": "低价C", "industry": "化工", "price": 20.0},    # 2,000/手
        {"code": "000002", "name": "低价D", "industry": "医药", "price": 15.0},    # 1,500/手
        {"code": "000003", "name": "低价E", "industry": "机械", "price": 10.0},    # 1,000/手
    ]
    res_10w = allocate_panic_ab_pooled_flex(cands, total_assets=100000.0)
    codes_10w = [x["code"] for x in res_10w["picked"]]
    assert "300001" not in codes_10w
    assert "300002" in codes_10w
    assert len(codes_10w) == 4
    assert res_10w["total_allocated_yuan"] <= 50000.0 + 1e-6
    assert any(s["code"] == "300001" for s in res_10w["skipped_over_lot"])

    res_30w = allocate_panic_ab_pooled_flex(cands, total_assets=300000.0)
    codes_30w = [x["code"] for x in res_30w["picked"]]
    assert "300001" in codes_30w
    assert len(codes_30w) == 4
    assert res_30w["total_allocated_yuan"] <= 150000.0 + 1e-6


def test_pooled_flex_star_market_200_min_and_industry_dedup():
    """验证科创板 688 起步 200 股、1 股步长，以及同行业限 1 只与涨停跳过。"""
    cands = [
        {"code": "688100", "name": "科创A", "industry": "半导体", "price": 50.0},      # 200股=10,000元
        {"code": "688200", "name": "科创同业", "industry": "半导体", "price": 30.0},    # 同业跳过
        {"code": "688300", "name": "科创超高", "industry": "软件", "price": 120.0},    # 200股=24,000元超限
        {"code": "300100", "name": "涨停票", "industry": "军工", "price": 20.0, "near_limit": True},
        {"code": "000100", "name": "主板B", "industry": "建材", "price": 25.0},
    ]
    res = allocate_panic_ab_pooled_flex(cands, total_assets=100000.0)
    codes = [x["code"] for x in res["picked"]]
    assert codes == ["688100", "000100"]
    star_row = res["picked"][0]
    assert star_row["min_lot_shares"] == 200
    assert star_row["suggested_shares"] >= 200
    assert star_row["est_amount"] <= res["slot_cap_yuan"] + 1e-6


def test_panic_campaign_freezes_defensive_etf_and_premarket_pause_policy(tmp_path):
    """验证：1) 活跃冰点战役期间冻结非国债目标 ETF（如 512890）底仓不误催卖；2) push_policy 暂停盘前/盘后直推。"""
    import json
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch

    from services.g3 import acct1_intraday_advisor as adv
    from services.mining.ar3_rebalance_compiler import compile_ar3_rebalance_plan

    bj = timezone(timedelta(hours=8))
    now = datetime(2026, 11, 27, 9, 35, 0, tzinfo=bj)
    (tmp_path / "active_panic_campaign.json").write_text(
        json.dumps(
            {
                "schema": "ar46_panic_campaign/1",
                "account_id": "acct1",
                "status": "active",
                "entry_date": "2026-11-26",
                "max_hold_trading_days": 5,
                "cooldown_trading_days": 6,
                "positions": {
                    "600801": {"code": "600801", "name": "华新建材", "entry_price": 27.188, "shares": 400, "peak_price": 27.2, "screening_violation": False, "status": "open"},
                    "301606": {"code": "301606", "name": "绿联科技", "entry_price": 62.406, "shares": 200, "peak_price": 62.406, "screening_violation": False, "status": "open"},
                    "301697": {"code": "301697", "name": "贝特利", "entry_price": 26.043, "shares": 400, "peak_price": 26.043, "screening_violation": False, "status": "open"},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    overview = {
        "accounts": [
            {
                "account_id": "acct1",
                "label": "广发证券-曾",
                "capital": {"total_assets": 101183.56, "available_cash": 14000.0, "market_value": 87183.56},
                "holdings": [
                    {"code": "511260", "name": "十年国债", "quantity": 200, "available_quantity": 200, "current_price": 135.9, "cost_price": 136.115, "market_value": 27180.0},
                    {"code": "512890", "name": "红利低波", "quantity": 20700, "available_quantity": 20700, "current_price": 1.256, "cost_price": 1.269, "market_value": 25999.2},
                    {"code": "600801", "name": "华新建材", "quantity": 400, "available_quantity": 400, "current_price": 27.0, "cost_price": 27.188, "market_value": 10800.0},
                    {"code": "301606", "name": "绿联科技", "quantity": 200, "available_quantity": 200, "current_price": 61.5, "cost_price": 62.406, "market_value": 12300.0},
                    {"code": "301697", "name": "贝特利", "quantity": 400, "available_quantity": 400, "current_price": 25.5, "cost_price": 26.043, "market_value": 10200.0},
                ],
            }
        ]
    }
    radar = {
        "regime": "defensive",
        "is_offensive": False,
        "config": {"max_slots": 4, "stock_budget_cap_pct": 50},
        "etf_radar": {
            "panic_triggered": False,
            "targets": [
                {"code": "511260", "name": "十年国债ETF", "close": 135.9, "ma20": 135.5, "basket_weight_pct": 73.5},
                {"code": "512890", "name": "红利低波ETF", "close": 1.256, "ma20": 1.25, "basket_weight_pct": 26.5},
            ],
        },
        "stock_radar": {"available": True, "is_panic_ab_active": False, "exec_queue": [], "f2a_candidates": [], "f3a_candidates": []},
    }
    with patch("services.mining.ar3_rebalance_compiler.fetch_batch_live_quotes", return_value={"600801": {"price": 26.5}}):
        plan = compile_ar3_rebalance_plan(
            market_gate={"regime": "defensive", "regime_label": "防守退潮", "sources": {"breadth": {"above_ma20_pct": 7.1}}},
            account_id="acct1",
            persist=False,
            ar3_radar=radar,
            accounts_overview=overview,
            panic_campaign_dir=tmp_path,
            now_bj=now,
        )
    sell_codes = [s["code"] for s in plan["sell_orders"]]
    assert "512890" not in sell_codes
    h600801 = next(h for h in plan["account"]["holdings"] if h["code"] == "600801")
    assert h600801["current_price"] == 26.5
    assert h600801["profit_pct"] == round((26.5 / 27.188 - 1.0) * 100.0, 2)

    (tmp_path / "push_policy.json").write_text(
        json.dumps({"pause_intraday_auto_push": True, "pause_premarket_auto_push": True, "pause_postclose_auto_push": True}),
        encoding="utf-8",
    )
    with patch.object(adv, "send_wechat_notification") as mock_wx:
        r_pre = adv.run_acct1_advisor(mode="premarket", dry_run=False, now_bj=now, base_dir=tmp_path, overview_override=overview, radar_override=radar)
        assert r_pre["notify"]["detail"] == "paused_by_policy"
        mock_wx.assert_not_called()


def test_f3a_ashape_drawdown_guard_constant():
    """验证 F3A 极端 A 字杀尾部护栏阈值锁定在 -20.0%（严禁过紧至 -15% 误杀黄金洗盘真龙）。"""
    from services.mining.ar3_dual_core_live import F3A_MAX_DD_FROM_HIGH20_PCT

    assert F3A_MAX_DD_FROM_HIGH20_PCT == -20.0
